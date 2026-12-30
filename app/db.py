"""苍穹外卖数据层（WP3）：唯一 sqlite3.connect() 出口与九表幂等初始化。

职责边界（repo_layout）：
    * get_connection()  —— APP_DB_PATH 覆盖、WAL、foreign_keys=ON、busy_timeout
    * transaction()     —— BEGIN IMMEDIATE → COMMIT / 异常 ROLLBACK
    * init_db(conn)     —— 幂等建九表与索引并写入种子数据
    * now_iso()         —— ISO-8601 时间戳（UTC 偏移）
    * hash_password()   —— PBKDF2-HMAC-SHA256 加盐哈希（种子口令）
"""

from __future__ import annotations

import hashlib
import os
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = BASE_DIR / "sky.db"
_INIT_LOCK = threading.RLock()

PBKDF2_ITERATIONS = 240000
BUSY_TIMEOUT_MS = 5000
PAY_EXPIRE_MINUTES = 15
_DISH_SEED_VERSION = "dishes_v1_2"

TABLE_NAMES: tuple[str, ...] = (
    "users",
    "merchants",
    "categories",
    "dishes",
    "cart_items",
    "orders",
    "order_items",
    "payments",
    "audit_logs",
)

_DDL_STATEMENTS: tuple[str, ...] = (
    "CREATE TABLE IF NOT EXISTS users ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL UNIQUE, "
    "password_hash TEXT NOT NULL, salt TEXT NOT NULL, "
    "role TEXT NOT NULL DEFAULT 'customer', enabled INTEGER NOT NULL DEFAULT 1, "
    "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_username ON users(username)",
    "CREATE TABLE IF NOT EXISTS merchants ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL UNIQUE REFERENCES users(id), "
    "store_name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', "
    "review_status TEXT NOT NULL DEFAULT 'pending', reject_reason TEXT, "
    "enabled INTEGER NOT NULL DEFAULT 1, business_status TEXT NOT NULL DEFAULT 'open', "
    "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_merchants_user_id ON merchants(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_merchants_review_enabled ON merchants(review_status, enabled)",
    "CREATE TABLE IF NOT EXISTS categories ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, sort INTEGER NOT NULL DEFAULT 0, "
    "status TEXT NOT NULL DEFAULT 'enabled', enabled INTEGER NOT NULL DEFAULT 1, "
    "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_categories_status_sort ON categories(status, sort)",
    "CREATE TABLE IF NOT EXISTS dishes ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, store_id INTEGER NOT NULL REFERENCES merchants(id), "
    "category_id INTEGER NOT NULL REFERENCES categories(id), name TEXT NOT NULL, "
    "price INTEGER NOT NULL, description TEXT NOT NULL DEFAULT '', spec TEXT NOT NULL DEFAULT 'standard', "
    "on_sale INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_dishes_store_onsale ON dishes(store_id, on_sale)",
    "CREATE INDEX IF NOT EXISTS idx_dishes_store_name_spec ON dishes(store_id, name, spec)",
    "CREATE TABLE IF NOT EXISTS cart_items ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL REFERENCES users(id), "
    "store_id INTEGER NOT NULL REFERENCES merchants(id), dish_id INTEGER NOT NULL REFERENCES dishes(id), "
    "spec TEXT NOT NULL, quantity INTEGER NOT NULL, "
    "created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')), "
    "UNIQUE(user_id, store_id, dish_id, spec))",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_cart_items_quad ON cart_items(user_id, store_id, dish_id, spec)",
    "CREATE INDEX IF NOT EXISTS idx_cart_items_user ON cart_items(user_id)",
    "CREATE TABLE IF NOT EXISTS orders ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, order_no TEXT NOT NULL UNIQUE, "
    "user_id INTEGER NOT NULL REFERENCES users(id), store_id INTEGER NOT NULL REFERENCES merchants(id), "
    "address TEXT NOT NULL, contact TEXT NOT NULL, total_amount INTEGER NOT NULL, status TEXT NOT NULL, "
    "idempotency_key TEXT NOT NULL UNIQUE, cancel_reason TEXT, pay_expire_at TEXT NOT NULL, "
    "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_order_no ON orders(order_no)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_idempotency_key ON orders(idempotency_key)",
    "CREATE INDEX IF NOT EXISTS idx_orders_user_status ON orders(user_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_orders_store_status ON orders(store_id, status)",
    "CREATE TABLE IF NOT EXISTS order_items ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER NOT NULL REFERENCES orders(id), "
    "dish_id INTEGER NOT NULL REFERENCES dishes(id), dish_name TEXT NOT NULL, "
    "price INTEGER NOT NULL, unit_price_snapshot INTEGER NOT NULL, spec TEXT NOT NULL, "
    "quantity INTEGER NOT NULL, created_at TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_order_items_order ON order_items(order_id)",
    "CREATE TABLE IF NOT EXISTS payments ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER NOT NULL REFERENCES orders(id), "
    "user_id INTEGER NOT NULL REFERENCES users(id), amount INTEGER NOT NULL, "
    "payment_no TEXT NOT NULL UNIQUE, "
    "idempotency_key TEXT NOT NULL UNIQUE, result TEXT NOT NULL, status TEXT NOT NULL, "
    "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_payments_idempotency_key ON payments(idempotency_key)",
    "CREATE INDEX IF NOT EXISTS idx_payments_order_status ON payments(order_id, status)",
    "CREATE TABLE IF NOT EXISTS audit_logs ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, actor_user_id INTEGER NOT NULL, actor_role TEXT NOT NULL, "
    "action TEXT NOT NULL, target_type TEXT NOT NULL, target_id TEXT NOT NULL, result TEXT NOT NULL, "
    "detail TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_audit_logs_created ON audit_logs(created_at)",
)

# 种子全局分类：判定键为 name。
_SEED_CATEGORIES: tuple[tuple[str, int], ...] = (
    ("热销", 10),
    ("川菜", 20),
    ("粤菜", 30),
    ("饮品", 40),
    ("湘菜", 50),
    ("日料", 60),
    ("面食", 70),
    ("轻食", 80),
    ("烘焙", 90),
    ("甜品", 100),
)

# 保留原始账号和门店顺序，初始化口令仅在创建账号时读取。
_SEED_MERCHANTS: tuple[dict[str, object], ...] = tuple(
    {
        "username": username,
        "store_name": store_name,
        "description": description,
        "review_status": review_status,
        "business_status": "open",
        "enabled": 1,
    }
    for username, store_name, description, review_status in (
        ("merchant1", "川味人家川菜馆", "地道川菜，麻辣鲜香", "approved"),
        ("merchant2", "粤鲜小馆", "广式小炒，清淡鲜美", "approved"),
        ("merchant3", "待审小铺", "入驻审核演示店铺", "pending"),
        ("merchant4", "湘辣小馆", "现炒湘菜，剁椒鲜辣下饭", "approved"),
        ("merchant5", "樱花定食屋", "日式简餐，照烧豚骨现做", "approved"),
        ("merchant6", "橙光茶饮铺", "鲜果茶饮，清甜现摇不腻", "approved"),
        ("merchant7", "老街手工面", "手擀鲜面，醇厚老汤慢熬", "approved"),
        ("merchant8", "青禾轻食社", "低卡沙拉，均衡高蛋白餐", "approved"),
        ("merchant9", "麦香烘焙坊", "当日现烤，酥香面包甜点", "approved"),
    )
)
_SEED_ADMIN = {"username": "admin"}
_SEED_CUSTOMERS = ({"username": "customer1"}, {"username": "customer2"})
_SEED_STORES = {str(item["username"]): item for item in _SEED_MERCHANTS}
_SEED_ROLES = {
    _SEED_ADMIN["username"]: "admin",
    **{item["username"]: "customer" for item in _SEED_CUSTOMERS},
    **{username: "merchant" for username in _SEED_STORES},
}

# 种子菜品：判定键 (store_id, name, spec)，价格以整型「分」计。
_SEED_DISHES: tuple[dict[str, object], ...] = (
    {
        "store": "merchant1", "category": "川菜", "name": "宫保鸡丁",
        "price": 2800, "on_sale": 1, "description": "鸡丁嫩滑配香脆花生，酸甜微辣",
    },
    {
        "store": "merchant1", "category": "川菜", "name": "麻婆豆腐",
        "price": 1800, "on_sale": 1, "description": "嫩豆腐裹满麻辣肉末红油",
    },
    {
        "store": "merchant1", "category": "饮品", "name": "酸梅汤",
        "price": 800, "on_sale": 1, "description": "古法熬制，解辣生津",
    },
    {
        "store": "merchant1", "category": "川菜", "name": "水煮牛肉",
        "price": 4600, "on_sale": 1, "description": "鲜嫩牛肉配豆芽莴笋，麻辣鲜烫",
    },
    {
        "store": "merchant1", "category": "热销", "name": "夫妻肺片",
        "price": 3200, "on_sale": 1, "description": "红油秘制拌汁，牛舌牛肚脆嫩",
    },
    {
        "store": "merchant1", "category": "甜品", "name": "红糖糍粑",
        "price": 1600, "on_sale": 1, "description": "外酥里糯，浇淋手工黄豆粉红糖",
    },
    {
        "store": "merchant2", "category": "粤菜", "name": "白切鸡",
        "price": 3800, "on_sale": 1, "description": "皮爽肉滑，配姜葱蓉蘸碟",
    },
    {
        "store": "merchant2", "category": "粤菜", "name": "豉汁排骨",
        "price": 3200, "on_sale": 1, "description": "广式蒸笼排骨，蒜香豉味浓郁",
    },
    {
        "store": "merchant2", "category": "饮品", "name": "冻柠茶",
        "price": 1000, "on_sale": 0, "description": "港式锡兰红茶配香水柠檬",
    },
    {
        "store": "merchant2", "category": "粤菜", "name": "水晶虾饺",
        "price": 2800, "on_sale": 1, "description": "晶莹澄皮裹整颗鲜虾仁",
    },
    {
        "store": "merchant2", "category": "热销", "name": "干炒牛河",
        "price": 3000, "on_sale": 1, "description": "猛火镬气十足，河粉干爽嫩滑",
    },
    {
        "store": "merchant2", "category": "甜品", "name": "双皮奶",
        "price": 1500, "on_sale": 1, "description": "顺德水牛奶蒸制，奶香丝滑",
    },
    {
        "store": "merchant3", "category": "热销", "name": "招牌炒饭",
        "price": 2000, "on_sale": 1, "description": "粒粒分明蛋炒饭",
    },
    {
        "store": "merchant4", "category": "湘菜", "name": "剁椒鱼头",
        "price": 5800, "on_sale": 1, "description": "现剁坛子红椒清蒸鲜鱼头",
    },
    {
        "store": "merchant4", "category": "湘菜", "name": "农家小炒肉",
        "price": 3400, "on_sale": 1, "description": "螺丝椒爆炒五花肉，锅气满满",
    },
    {
        "store": "merchant4", "category": "湘菜", "name": "小炒黄牛肉",
        "price": 4800, "on_sale": 1, "description": "小米辣蒜香猛火快炒嫩牛肉",
    },
    {
        "store": "merchant4", "category": "热销", "name": "擂椒皮蛋",
        "price": 2200, "on_sale": 1, "description": "炭烤青椒手擂溏心皮蛋",
    },
    {
        "store": "merchant4", "category": "甜品", "name": "手搓冰粉",
        "price": 1200, "on_sale": 1, "description": "配山楂碎、葡萄干与红糖浆",
    },
    {
        "store": "merchant5", "category": "日料", "name": "照烧鸡排饭",
        "price": 3600, "on_sale": 1, "description": "焦香鸡腿排淋秘制照烧酱配温泉蛋",
    },
    {
        "store": "merchant5", "category": "日料", "name": "豚骨叉烧拉面",
        "price": 3800, "on_sale": 1, "description": "12 小时熬制奶白豚骨高汤",
    },
    {
        "store": "merchant5", "category": "日料", "name": "鳗鱼玉子饭",
        "price": 4800, "on_sale": 1, "description": "蒲烧鳗鱼配厚蛋烧与越光米",
    },
    {
        "store": "merchant5", "category": "热销", "name": "章鱼小丸子",
        "price": 1800, "on_sale": 1, "description": "木鱼花海苔碎配日式照烧酱",
    },
    {
        "store": "merchant5", "category": "甜品", "name": "抹茶大福",
        "price": 1600, "on_sale": 1, "description": "宇治抹茶皮裹淡奶油红豆馅",
    },
    {
        "store": "merchant6", "category": "饮品", "name": "杨枝甘露",
        "price": 2200, "on_sale": 1, "description": "大颗台农芒、西柚粒配丝滑椰奶",
    },
    {
        "store": "merchant6", "category": "饮品", "name": "满杯鲜橙",
        "price": 1800, "on_sale": 1, "description": "现切鲜橙暴打四季春茶底",
    },
    {
        "store": "merchant6", "category": "饮品", "name": "桂花乌龙",
        "price": 1500, "on_sale": 1, "description": "清香干桂花融汇高山乌龙茶",
    },
    {
        "store": "merchant6", "category": "甜品", "name": "芒芒冰酪",
        "price": 2400, "on_sale": 1, "description": "绵密酸奶冰酪配新鲜芒果丁",
    },
    {
        "store": "merchant7", "category": "面食", "name": "红烧牛肉面",
        "price": 2800, "on_sale": 1, "description": "大块牛腱慢炖，手擀面筋道弹牙",
    },
    {
        "store": "merchant7", "category": "面食", "name": "重庆酸辣粉",
        "price": 1900, "on_sale": 1, "description": "纯红薯粉配香醋红油与脆豌豆",
    },
    {
        "store": "merchant7", "category": "面食", "name": "葱油拌面",
        "price": 1600, "on_sale": 1, "description": "慢炸香葱油拌手擀细面",
    },
    {
        "store": "merchant7", "category": "热销", "name": "香卤溏心蛋",
        "price": 500, "on_sale": 1, "description": "老卤汁浸润 6 小时",
    },
    {
        "store": "merchant8", "category": "轻食", "name": "烟熏鸡胸沙拉",
        "price": 3200, "on_sale": 1, "description": "低脂鸡胸配牛油果、圣女果与油醋汁",
    },
    {
        "store": "merchant8", "category": "轻食", "name": "牛油果全麦吐司",
        "price": 2600, "on_sale": 1, "description": "现烤全麦厚吐司叠水波蛋与牛油果",
    },
    {
        "store": "merchant8", "category": "轻食", "name": "黑椒牛肉谷物碗",
        "price": 3800, "on_sale": 1, "description": "藜麦糙米打底配黑椒牛肉与西兰花",
    },
    {
        "store": "merchant8", "category": "饮品", "name": "鲜榨阳光橙汁",
        "price": 1800, "on_sale": 1, "description": "不加水不加糖，当日鲜果冷榨",
    },
    {
        "store": "merchant9", "category": "烘焙", "name": "海盐黄油可颂",
        "price": 1400, "on_sale": 1, "description": "法国黄油层层起酥，外脆内软",
    },
    {
        "store": "merchant9", "category": "烘焙", "name": "蒜香法棍切片",
        "price": 1600, "on_sale": 1, "description": "欧式脆皮法棍抹现调欧芹蒜蓉酱",
    },
    {
        "store": "merchant9", "category": "甜品", "name": "巴斯克芝士",
        "price": 2800, "on_sale": 1, "description": "焦香表面配流心乳酪内馅",
    },
    {
        "store": "merchant9", "category": "甜品", "name": "草莓奶油千层",
        "price": 3000, "on_sale": 1, "description": "薄嫩可丽饼夹动物奶油与鲜草莓",
    },
    {
        "store": "merchant9", "category": "饮品", "name": "手冲澳白拿铁",
        "price": 2200, "on_sale": 1, "description": "中深烘拼配浓缩配绵密热奶泡",
    },
)

# 与 app/auth.py 同口径的口令派生，仅在种子首次插入时生成。
def hash_password(password: str) -> tuple[str, str]:
    """派生 PBKDF2-HMAC-SHA256 口令摘要与随机盐。

    盐以 16 字节原始数据参与 PBKDF2，再以十六进制文本落库；
    与 app.auth.verify_password 的 bytes.fromhex(salt) 校验口径一致。
    """
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS
    ).hex()
    return digest, salt.hex()


def now_iso() -> str:
    """返回可被 datetime.fromisoformat 解析的 ISO-8601 时间戳。"""
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def pay_expire_at_from(created_at: str) -> str:
    """按 created_at 派生支付过期时间（+15 分钟），保持 ISO-8601。"""
    base = datetime.fromisoformat(created_at)
    return (base + timedelta(minutes=PAY_EXPIRE_MINUTES)).isoformat()


def get_connection(db_path: str | os.PathLike[str] | None = None) -> sqlite3.Connection:
    """唯一 sqlite3.connect() 出口，并在初始化不完整时补齐种子。"""
    if db_path is None:
        raw = os.environ.get("APP_DB_PATH")
        target = Path(raw).expanduser() if raw else DEFAULT_DB_PATH
    else:
        target = Path(db_path).expanduser()
    if str(target) != ":memory:":
        target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), timeout=BUSY_TIMEOUT_MS / 1000.0)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        with _INIT_LOCK:
            conn.execute("PRAGMA journal_mode = WAL")
            rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
            tables = {row["name"] for row in rows}
            if (
                not set(TABLE_NAMES).issubset(tables)
                or "wp3_seed_state" not in tables
                or conn.execute(
                    "SELECT 1 FROM wp3_seed_state WHERE name = ?", (_DISH_SEED_VERSION,)
                ).fetchone() is None
                or _seed_owners(conn).keys() != _SEED_ROLES.keys()
            ):
                init_db(conn)
            else:
                init_schema(conn)
        return conn
    except BaseException:
        conn.close()
        raise


def _preserve_sequence(conn: sqlite3.Connection, source: str, target: str) -> None:
    """复制完成后保留两表的最大自增计数，随迁移表改名生效。"""
    sequence = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) FROM sqlite_sequence WHERE name IN (?, ?)",
        (source, target),
    ).fetchone()[0]
    cursor = conn.execute(
        "UPDATE sqlite_sequence SET seq = ? WHERE name = ?", (sequence, target)
    )
    if cursor.rowcount == 0:
        conn.execute(
            "INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)", (target, sequence)
        )


def init_schema(conn: sqlite3.Connection) -> None:
    """幂等创建和迁移表，迁移失败时回滚全部结构变更。"""
    conn.execute("SAVEPOINT wp3_schema")
    try:
        for statement in _DDL_STATEMENTS:
            conn.execute(statement)

        cart_columns = {row[1]: row for row in conn.execute("PRAGMA table_info(cart_items)")}
        has_quad_constraint = any(
            row["unique"] == 1
            and row["origin"] == "u"
            and [col["name"] for col in conn.execute(
                "SELECT name FROM pragma_index_info(?) ORDER BY seqno", (row["name"],)
            )] == ["user_id", "store_id", "dish_id", "spec"]
            for row in conn.execute("PRAGMA index_list(cart_items)")
        )
        if cart_columns["created_at"][4] is None or not has_quad_constraint:
            conn.execute(
                "CREATE TABLE wp3_cart_items_migration ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL REFERENCES users(id), "
                "store_id INTEGER NOT NULL REFERENCES merchants(id), "
                "dish_id INTEGER NOT NULL REFERENCES dishes(id), spec TEXT NOT NULL, "
                "quantity INTEGER NOT NULL, "
                "created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')), "
                "UNIQUE(user_id, store_id, dish_id, spec))"
            )
            conn.execute(
                "INSERT INTO wp3_cart_items_migration "
                "(id, user_id, store_id, dish_id, spec, quantity, created_at) "
                "SELECT id, user_id, store_id, dish_id, spec, quantity, created_at FROM cart_items"
            )
            _preserve_sequence(conn, "cart_items", "wp3_cart_items_migration")
            conn.execute("DROP TABLE cart_items")
            conn.execute("ALTER TABLE wp3_cart_items_migration RENAME TO cart_items")
            conn.execute(
                "CREATE UNIQUE INDEX idx_cart_items_quad ON cart_items(user_id, store_id, dish_id, spec)"
            )
            conn.execute("CREATE INDEX idx_cart_items_user ON cart_items(user_id)")


        category_columns = {row[1] for row in conn.execute("PRAGMA table_info(categories)")}
        conn.execute("DROP TRIGGER IF EXISTS wp3_categories_enabled_insert")
        conn.execute("DROP TRIGGER IF EXISTS wp3_categories_enabled_update")
        if "enabled" not in category_columns:
            conn.execute("ALTER TABLE categories ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1")
            conn.execute(
                "UPDATE categories SET enabled = CASE WHEN status = 'enabled' THEN 1 ELSE 0 END"
            )
        else:
            conn.execute(
                "UPDATE categories SET status = 'disabled', enabled = 0 "
                "WHERE (status != 'enabled' OR enabled = 0) "
                "AND (status != 'disabled' OR enabled != 0)"
            )
        conn.execute(
            "CREATE TRIGGER wp3_categories_enabled_insert "
            "AFTER INSERT ON categories "
            "WHEN NEW.enabled != CASE WHEN NEW.status = 'enabled' THEN 1 ELSE 0 END "
            "BEGIN UPDATE categories SET status = 'disabled', enabled = 0 "
            "WHERE id = NEW.id; END"
        )
        conn.execute(
            "CREATE TRIGGER wp3_categories_enabled_update "
            "AFTER UPDATE OF status, enabled ON categories "
            "WHEN NEW.enabled != CASE WHEN NEW.status = 'enabled' THEN 1 ELSE 0 END "
            "BEGIN UPDATE categories SET "
            "status = CASE WHEN NEW.status IS OLD.status AND NEW.enabled IS NOT OLD.enabled "
            "THEN CASE WHEN NEW.enabled = 1 THEN 'enabled' ELSE 'disabled' END ELSE NEW.status END, "
            "enabled = CASE WHEN NEW.status IS OLD.status AND NEW.enabled IS NOT OLD.enabled "
            "THEN NEW.enabled ELSE CASE WHEN NEW.status = 'enabled' THEN 1 ELSE 0 END END "
            "WHERE id = NEW.id; END"
        )

        payment_columns = {row[1] for row in conn.execute("PRAGMA table_info(payments)")}
        if "payment_no" not in payment_columns:
            conn.execute(
                "CREATE TABLE wp3_payments_migration ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER NOT NULL REFERENCES orders(id), "
                "user_id INTEGER NOT NULL REFERENCES users(id), amount INTEGER NOT NULL, "
                "payment_no TEXT NOT NULL UNIQUE, idempotency_key TEXT NOT NULL UNIQUE, "
                "result TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
            )
            conn.execute(
                "INSERT INTO wp3_payments_migration "
                "(id, order_id, user_id, amount, payment_no, idempotency_key, result, status, created_at, updated_at) "
                "SELECT id, order_id, user_id, amount, 'LEGACY-' || id, "
                "idempotency_key, result, status, created_at, updated_at FROM payments"
            )
            _preserve_sequence(conn, "payments", "wp3_payments_migration")
            conn.execute("DROP TABLE payments")
            conn.execute("ALTER TABLE wp3_payments_migration RENAME TO payments")
            conn.execute(
                "CREATE UNIQUE INDEX idx_payments_idempotency_key ON payments(idempotency_key)"
            )
            conn.execute("CREATE INDEX idx_payments_order_status ON payments(order_id, status)")
        conn.execute("RELEASE SAVEPOINT wp3_schema")
    except BaseException:
        conn.execute("ROLLBACK TO SAVEPOINT wp3_schema")
        conn.execute("RELEASE SAVEPOINT wp3_schema")
        raise


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """外层使用立即事务，嵌套调用使用保存点隔离回滚。"""
    nested = conn.in_transaction
    if nested:
        conn.execute("SAVEPOINT wp3_transaction")
    else:
        conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        if nested:
            conn.execute("RELEASE SAVEPOINT wp3_transaction")
        else:
            conn.commit()
    except BaseException:
        if nested:
            conn.execute("ROLLBACK TO SAVEPOINT wp3_transaction")
            conn.execute("RELEASE SAVEPOINT wp3_transaction")
        else:
            conn.rollback()
        raise


def _seed_category_ids(conn: sqlite3.Connection) -> dict[str, int]:
    mapping: dict[str, int] = {}
    for name, sort in _SEED_CATEGORIES:
        row = conn.execute("SELECT id FROM categories WHERE name = ?", (name,)).fetchone()
        if row is None:
            created_at = now_iso()
            cur = conn.execute(
                "INSERT INTO categories (name, sort, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (name, sort, "enabled", created_at, created_at),
            )
            mapping[name] = int(cur.lastrowid)
        else:
            mapping[name] = int(row["id"])
    return mapping


def _demo_seed_mode(*, use_default: bool = False) -> bool:
    """生产环境禁用演示后缀，仅自动化测试允许使用默认登录约定。"""
    environment = os.environ.get("APP_ENV", "").strip().lower()
    if environment in {"prod", "production"}:
        return False
    if environment == "demo" or os.environ.get("STUDIO_PREVIEW_MODE") == "1":
        return not use_default
    return environment in {"test", "testing"} or (
        not environment and bool(os.environ.get("PYTEST_CURRENT_TEST"))
    )


def _seed_password(username: str, role: str) -> str:
    """首次创建优先使用逐账号配置，普通环境缺省生成独立随机口令。"""
    key = f"APP_SEED_{username.upper()}_PASSWORD"
    configured = os.environ.get(key)
    if configured is None:
        suffix = os.environ.get("APP_DEMO_PASSWORD_SUFFIX", "")
        use_default = not suffix.strip()
        if not _demo_seed_mode(use_default=use_default):
            return secrets.token_urlsafe(24)
        if use_default:
            # 仅冻结自动化测试沿用原有登录约定。
            suffix = "123"
        configured = role + suffix
    if len(configured.strip()) < 6:
        raise ValueError(f"{key} 初始化口令至少需要 6 位")
    return configured


def _seed_owners(conn: sqlite3.Connection) -> dict[str, int]:
    """读取已核实的账号与门店绑定，非商家对应门店号 0。"""
    # 沿用单列状态表，以 owner:<逻辑账号>:<门店号>=<用户号> 保存稳定归属。
    rows = conn.execute(
        "SELECT s.name, u.id, u.role, COALESCE(m.id, 0) "
        "FROM wp3_seed_state s "
        "JOIN users u ON u.id = CAST(substr(s.name, instr(s.name, '=') + 1) AS INTEGER) "
        "LEFT JOIN merchants m ON m.user_id = u.id "
        "WHERE s.name GLOB 'owner:*:*=*'"
    )
    owners: dict[str, int] = {}
    for marker, user_id, role, store_id in rows:
        _, username, binding = marker.split(":", 2)
        if (
            role == _SEED_ROLES.get(username)
            and (role == "merchant") == (store_id != 0)
            and binding == f"{store_id}={user_id}"
        ):
            owners[username] = int(store_id)
    return owners


def _seed_user(
    conn: sqlite3.Connection, username: str, initialized: bool, *, create: bool = True
) -> tuple[int, int]:
    """核对旧账号角色及门店归属。只读模式未命中时返回 (0, 0)。"""
    role = _SEED_ROLES[username]
    spec = _SEED_STORES.get(username)
    row = conn.execute(
        "SELECT u.id, u.role, m.id AS store_id, m.store_name, m.description "
        "FROM users u LEFT JOIN merchants m ON m.user_id = u.id "
        "WHERE u.username = ?",
        (username,),
    ).fetchone()
    if row is not None and row["role"] == role:
        if spec is None and row["store_id"] is None:
            return int(row["id"]), 0
        if spec is not None and row["store_id"] is not None:
            store_id = int(row["store_id"])
            actions = {
                record[0] for record in conn.execute(
                    "SELECT DISTINCT action FROM audit_logs "
                    "WHERE target_type = 'merchant' AND target_id = ? AND result = 'success' "
                    "AND (action = 'merchant.create' OR "
                    "(action = 'merchant.store.update' AND actor_user_id = ? AND actor_role = 'merchant'))",
                    (str(store_id), row["id"]),
                )
            }
            original_slot = username == f"merchant{store_id}"
            same_description = row["description"] == spec["description"]
            updated_by_owner = "merchant.store.update" in actions
            if original_slot:
                known_store = store_id in (1, 2, 3) or (
                    initialized and (same_description or updated_by_owner)
                )
            else:
                known_store = initialized and updated_by_owner
            if "merchant.create" not in actions and (
                row["store_name"] == spec["store_name"] or known_store
            ):
                return int(row["id"]), store_id

    if not create:
        return 0, 0

    login = username
    suffix = 0
    while row is not None:
        suffix += 1
        login = f"{username}_seed_{suffix}"
        row = conn.execute("SELECT 1 FROM users WHERE username = ?", (login,)).fetchone()
    password_hash, salt = hash_password(_seed_password(username, role))
    created_at = now_iso()
    cur = conn.execute(
        "INSERT INTO users (username, password_hash, salt, role, enabled, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, 1, ?, ?)",
        (login, password_hash, salt, role, created_at, created_at),
    )
    return int(cur.lastrowid), 0


def _seed_merchants(conn: sqlite3.Connection, *, initialized: bool = False) -> dict[str, int]:
    """按原顺序初始化管理员、顾客及商家，持久登记已验证的归属。"""
    owners = _seed_owners(conn)
    for username in _SEED_ROLES:
        if username in owners:
            continue
        user_id, store_id = _seed_user(conn, username, initialized)
        spec = _SEED_STORES.get(username)
        if spec is not None and not store_id:
            created_at = now_iso()
            cur = conn.execute(
                "INSERT INTO merchants (user_id, store_name, description, review_status, reject_reason, "
                "enabled, business_status, created_at, updated_at) VALUES (?, ?, ?, ?, NULL, ?, ?, ?, ?)",
                (
                    user_id,
                    str(spec["store_name"]),
                    str(spec["description"]),
                    str(spec["review_status"]),
                    int(spec["enabled"]),
                    str(spec["business_status"]),
                    created_at,
                    created_at,
                ),
            )
            store_id = int(cur.lastrowid)
        conn.execute(
            "DELETE FROM wp3_seed_state WHERE name GLOB ?", (f"owner:{username}:*",)
        )
        conn.execute(
            "INSERT INTO wp3_seed_state (name) VALUES (?)",
            (f"owner:{username}:{store_id}={user_id}",),
        )
        owners[username] = store_id
    return {username: owners[username] for username in _SEED_STORES}


def _pending_dish_seeds(conn: sqlite3.Connection) -> tuple[dict[str, object], ...] | None:
    """在补建门店前识别旧库。空批次仅登记版本，None 表示已完成迁移。"""
    flags = {row[0] for row in conn.execute("SELECT name FROM wp3_seed_state")}
    if _DISH_SEED_VERSION in flags:
        return None

    # 首批菜品可能已被商家改名、换规格或删除，升级只追加 V1.2 的增量。
    original = {
        "merchant1": {"宫保鸡丁", "麻婆豆腐", "酸梅汤"},
        "merchant2": {"白切鸡", "豉汁排骨", "冻柠茶"},
        "merchant3": {"招牌炒饭"},
    }
    sequence, last_id = conn.execute(
        "SELECT COALESCE((SELECT seq FROM sqlite_sequence WHERE name = 'dishes'), 0), "
        "COALESCE(MAX(id), 0) FROM dishes"
    ).fetchone()
    high_water = max(int(sequence), int(last_id))
    if "dishes" not in flags and high_water == 0:
        return _SEED_DISHES

    legacy = tuple(
        dish for dish in _SEED_DISHES
        if dish["name"] in original.get(str(dish["store"]), ())
    )
    additions = tuple(dish for dish in _SEED_DISHES if dish not in legacy)
    batch_size = len(_SEED_DISHES)

    # 商家自行增删菜品也会抬高历史编号，补店前先核实扩展店归属。
    # 已有绑定兼容隔离账号，旧库复用原账号校验且不创建任何记录。
    store_ids = _seed_owners(conn)
    for username in _SEED_STORES:
        if username not in store_ids:
            _, store_ids[username] = _seed_user(conn, username, initialized=True, create=False)

    # 批量读取留存菜品和成功审计，保留自建菜的门店归属以核对历史判重。
    owners: dict[int, int] = {}
    present: dict[tuple[int, str, str], set[int]] = {}
    for dish_id, store_id, name, spec in conn.execute(
        "SELECT id, store_id, name, spec FROM dishes"
    ):
        owners[dish_id] = store_id
        present.setdefault((store_id, name, spec), set()).add(dish_id)

    created: dict[int, int | None] = {}
    changed: dict[int, set[int]] = {}
    for action, dish_id, store_id in conn.execute(
        "SELECT DISTINCT a.action, CAST(a.target_id AS INTEGER), m.id "
        "FROM audit_logs a LEFT JOIN merchants m ON m.user_id = a.actor_user_id "
        "WHERE a.target_type = 'dish' AND a.result = 'success' "
        "AND a.action IN ('merchant.dish.create', 'merchant.dish.update', 'merchant.dish.delete')"
    ):
        if action == "merchant.dish.create":
            created[dish_id] = store_id
        elif store_id is not None and (
            action == "merchant.dish.delete" or owners.get(dish_id) == store_id
        ):
            # 删除后从操作者恢复归属，已编辑的留存行允许改名或更换规格。
            owners.setdefault(dish_id, store_id)
            changed.setdefault(store_id, set()).add(dish_id)

    # 连续的商家自建尾号不能用于证明种子批次已写完。
    last_seed_id = high_water
    while last_seed_id in created:
        last_seed_id -= 1

    def seed_key(dish: dict[str, object]) -> tuple[int, str, str]:
        return (
            store_ids[str(dish["store"])], str(dish["name"]),
            str(dish.get("spec", "standard")),
        )

    extra_keys = tuple(map(seed_key, additions))
    full = tuple(map(seed_key, _SEED_DISHES))
    appended = tuple(map(seed_key, legacy)) + extra_keys

    # V1.0～V1.2 只在缺少 dishes 标记时同事务写入整批菜品和标记。
    # 已标记的旧库经 V1.2 启动只补店。追加布局用于识别导入的混合旧库。
    def support(layout: tuple[tuple[int, str, str], ...]) -> int:
        return sum(
            (owners.get(pos) == key[0]) + (pos in present.get(key, ()))
            for pos, key in enumerate(layout, 1) if pos not in created
        )

    layout = max((full, appended), key=support)
    slots = {pos: key for pos, key in enumerate(layout, 1) if key in extra_keys}
    original_slots = {
        (key[0], pos) for pos, key in enumerate(layout, 1) if pos not in slots
    }
    matches = {
        dish_id: pos for pos, key in slots.items()
        for dish_id in present.get(key, ())
    }
    # 留存的自建同键菜已参与判重，仅用未改动的实际种子行定位批次。
    anchors = {
        dish_id: pos for dish_id, pos in matches.items()
        if dish_id not in created and dish_id not in changed.get(owners[dish_id], ())
    }
    offsets = {dish_id - pos for dish_id, pos in anchors.items()}

    stores_ready = all(store_ids[username] > 0 for username in _SEED_STORES)
    # 整批识别还须逐项核对归属和业务证据，历史编号只限定批次范围。
    if (
        "dishes" in flags and stores_ready and len(offsets) <= 1
        and last_seed_id >= batch_size
    ):
        offset = next(iter(offsets), last_seed_id - batch_size if layout is appended else 0)
        # 原版从编号 1 核验整批，追加导入只核验原七道之后的增量。
        if layout is full:
            in_range = offset == 0
            batch = enumerate(full, 1)
        else:
            in_range = 0 <= offset <= last_seed_id - batch_size
            batch = enumerate(extra_keys, len(legacy) + offset + 1)
        # 每个位置均须有对应业务键或同店成功删改审计，空号不作为证据。
        if in_range and all(
            dish_id not in created and owners.get(dish_id) == key[0]
            and (dish_id in present.get(key, ()) or dish_id in changed.get(key[0], ()))
            for dish_id, key in batch
        ):
            return ()

    # 在真实锚点之间按全店目录顺序回放。自建菜占用编号，先前已存在的
    # 同键菜只跳过目录位置，两个游标分别推进，不按历史最大编号遍历。
    def replay(
        start: tuple[int, int], stop: tuple[int, int]
    ) -> Iterator[tuple[int, int]]:
        start_id, start_pos = start
        stop_id, stop_pos = stop
        step = 1 if start_pos < stop_pos else -1
        dish_id = start_id + step
        for pos in range(start_pos + step, stop_pos, step):
            key = layout[pos - 1]
            # 稀疏段从右侧真实锚点校正时，只核对该锚点所属门店。
            if step < 0 and key[0] != owners[start_id]:
                break
            while dish_id in created:
                dish_id += step
            if (stop_id - dish_id) * step <= 0:
                break
            if any(
                0 < i < dish_id and created.get(i) == key[0]
                for i in present.get(key, ())
            ):
                continue
            if (
                pos in slots and owners.get(dish_id) == key[0]
                and dish_id in changed.get(key[0], ())
                and (key[0], dish_id) not in original_slots
            ):
                yield dish_id, pos
            dish_id += step

    # 追加布局的原七道菜固定保留。每个锚点确定下一段的编号和目录起点。
    begin = len(legacy) if layout is appended else 0
    left = (begin, begin)
    end = (max(owners, default=0) + 1, batch_size + 1)
    assigned: dict[int, int] = {}
    for right in sorted(anchors.items()) + [end]:
        if right[0] <= left[0] or right[1] <= left[1]:
            continue
        for dish_id, pos in replay(left, right):
            assigned[dish_id] = pos
            left = (dish_id, pos)
        # 只校正尚未分配的区间，避免同一条审计或目录位置重复占用。
        if right != end:
            assigned.update(replay(right, left))
        left = right

    covered = set(present)
    covered.update(slots[pos] for pos in assigned.values())

    pending = tuple(
        dish for dish, key in zip(additions, extra_keys)
        if not key[0] or key not in covered
    )
    if not (pending and stores_ready and created and anchors and last_seed_id >= batch_size):
        return pending

    # 留存自建菜已按实际三元组计入 covered。只有成功的 merchant.dish.delete
    # 才会在 owners 中补回已不存在的编号及其门店归属。
    first = min(anchors)
    live_ids = {i for ids in present.values() for i in ids}
    prior_deletes = {
        i: owners[i] for i in owners.keys() - live_ids
        if len(legacy) < i < first and created.get(i) == owners[i]
    }
    if not prior_deletes:
        return pending

    # 导入库若保留了同店订单快照，按菜号核实历史业务键。
    snapshots: dict[int, set[tuple[int, str, str]]] = {}
    for i, owner, name, spec in conn.execute(
        "SELECT DISTINCT oi.dish_id, o.store_id, oi.dish_name, oi.spec "
        "FROM order_items oi JOIN orders o ON o.id = oi.order_id "
        "WHERE oi.dish_id BETWEEN ? AND ?",
        (min(prior_deletes), max(prior_deletes)),
    ):
        if prior_deletes.get(i) == owner:
            snapshots.setdefault(i, set()).add((owner, name, spec))

    skipped = {slots[pos] for i, pos in matches.items() if i in created and i < first}
    for keys in snapshots.values():
        if len(keys) == 1:
            skipped.update(keys)
    pending = tuple(dish for dish in pending if seed_key(dish) not in skipped)

    # V1.2 对已有 dishes 标记的旧库只补店。手工导入时，
    # 自建菜的删除审计缺少原菜名和规格，不能据此排除同店缺项。
    return pending


def _seed_dishes(
    conn: sqlite3.Connection,
    store_ids: dict[str, int],
    category_ids: dict[str, int],
    dishes: tuple[dict[str, object], ...] = _SEED_DISHES,
) -> int:
    if not dishes:
        return 0
    rows = []
    created_at = now_iso()
    for dish in dishes:
        store_id = store_ids[str(dish["store"])]
        category_id = category_ids[str(dish["category"])]
        name = str(dish["name"])
        spec = str(dish.get("spec", "standard"))
        rows.append((
            store_id, category_id, name, int(dish["price"]),
            str(dish.get("description", "")), spec, int(dish["on_sale"]),
            created_at, created_at, store_id, name, spec,
        ))
    cursor = conn.executemany(
        "INSERT INTO dishes (store_id, category_id, name, price, description, spec, on_sale, "
        "created_at, updated_at) SELECT ?, ?, ?, ?, ?, ?, ?, ?, ? "
        "WHERE NOT EXISTS ("
        "SELECT 1 FROM dishes WHERE store_id = ? AND name = ? AND spec = ?)",
        rows,
    )
    return cursor.rowcount


def init_db(conn: sqlite3.Connection) -> dict[str, int]:
    """幂等建表并写入种子数据，多次调用不翻倍。

    返回各表行数统计，便于启动日志与测试断言。
    """
    with transaction(conn):
        init_schema(conn)
        conn.execute("CREATE TABLE IF NOT EXISTS wp3_seed_state (name TEXT PRIMARY KEY)")
        pending_dishes = _pending_dish_seeds(conn)
        category_ids = _seed_category_ids(conn)
        # 部分补菜的旧库同样沿用迁移前核实的门店归属。
        store_ids = _seed_merchants(conn, initialized=pending_dishes != _SEED_DISHES)
        if pending_dishes is not None:
            _seed_dishes(conn, store_ids, category_ids, pending_dishes)
            conn.execute(
                "INSERT OR IGNORE INTO wp3_seed_state (name) VALUES (?), (?)",
                ("dishes", _DISH_SEED_VERSION),
            )
    return table_counts(conn)


def table_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """返回九张核心表的记录数，用于幂等验证。"""
    rows = conn.execute(
        "SELECT 'users' AS name, COUNT(*) AS n FROM users "
        "UNION ALL SELECT 'merchants', COUNT(*) FROM merchants "
        "UNION ALL SELECT 'categories', COUNT(*) FROM categories "
        "UNION ALL SELECT 'dishes', COUNT(*) FROM dishes "
        "UNION ALL SELECT 'cart_items', COUNT(*) FROM cart_items "
        "UNION ALL SELECT 'orders', COUNT(*) FROM orders "
        "UNION ALL SELECT 'order_items', COUNT(*) FROM order_items "
        "UNION ALL SELECT 'payments', COUNT(*) FROM payments "
        "UNION ALL SELECT 'audit_logs', COUNT(*) FROM audit_logs"
    ).fetchall()
    return {row["name"]: int(row["n"]) for row in rows}


def bootstrap(db_path: str | os.PathLike[str] | None = None) -> sqlite3.Connection:
    """打开连接并完成幂等初始化，返回可用连接。"""
    conn = get_connection(db_path)
    try:
        init_db(conn)
        return conn
    except BaseException:
        conn.close()
        raise
