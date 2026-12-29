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

# 种子商家：判定键为关联 users.username。
_SEED_MERCHANTS: tuple[dict[str, object], ...] = (
    {
        "username": "merchant1",
        "password": "merchant123",
        "store_name": "川味人家川菜馆",
        "description": "地道川菜，麻辣鲜香",
        "review_status": "approved",
        "business_status": "open",
        "enabled": 1,
    },
    {
        "username": "merchant2",
        "password": "merchant123",
        "store_name": "粤鲜小馆",
        "description": "广式小炒，清淡鲜美",
        "review_status": "approved",
        "business_status": "open",
        "enabled": 1,
    },
    {
        "username": "merchant3",
        "password": "merchant123",
        "store_name": "待审小铺",
        "description": "入驻审核演示店铺",
        "review_status": "pending",
        "business_status": "open",
        "enabled": 1,
    },
    {
        "username": "merchant4",
        "password": "merchant123",
        "store_name": "湘辣小馆",
        "description": "现炒湘菜，剁椒鲜辣下饭",
        "review_status": "approved",
        "business_status": "open",
        "enabled": 1,
    },
    {
        "username": "merchant5",
        "password": "merchant123",
        "store_name": "樱花定食屋",
        "description": "日式简餐，照烧豚骨现做",
        "review_status": "approved",
        "business_status": "open",
        "enabled": 1,
    },
    {
        "username": "merchant6",
        "password": "merchant123",
        "store_name": "橙光茶饮铺",
        "description": "鲜果茶饮，清甜现摇不腻",
        "review_status": "approved",
        "business_status": "open",
        "enabled": 1,
    },
    {
        "username": "merchant7",
        "password": "merchant123",
        "store_name": "老街手工面",
        "description": "手擀鲜面，醇厚老汤慢熬",
        "review_status": "approved",
        "business_status": "open",
        "enabled": 1,
    },
    {
        "username": "merchant8",
        "password": "merchant123",
        "store_name": "青禾轻食社",
        "description": "低卡沙拉，均衡高蛋白餐",
        "review_status": "approved",
        "business_status": "open",
        "enabled": 1,
    },
    {
        "username": "merchant9",
        "password": "merchant123",
        "store_name": "麦香烘焙坊",
        "description": "当日现烤，酥香面包甜点",
        "review_status": "approved",
        "business_status": "open",
        "enabled": 1,
    },
)

_SEED_ADMIN: dict[str, object] = {"username": "admin", "password": "admin123"}
_SEED_CUSTOMERS: tuple[dict[str, object], ...] = (
    {"username": "customer1", "password": "customer123"},
    {"username": "customer2", "password": "customer123"},
)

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
            missing_tables = not set(TABLE_NAMES).issubset({row["name"] for row in rows})
            if missing_tables:
                init_db(conn)
            else:
                init_schema(conn)
                seed_users = [str(_SEED_ADMIN["username"])]
                seed_users.extend(str(item["username"]) for item in _SEED_CUSTOMERS)
                seed_users.extend(str(item["username"]) for item in _SEED_MERCHANTS)
                users = {
                    row["username"] for row in conn.execute("SELECT username FROM users")
                }
                merchants = {
                    row["username"]
                    for row in conn.execute(
                        "SELECT u.username FROM users u JOIN merchants m ON m.user_id = u.id"
                    )
                }
                if not set(seed_users).issubset(users) or not {
                    str(item["username"]) for item in _SEED_MERCHANTS
                }.issubset(merchants):
                    init_db(conn)
        return conn
    except BaseException:
        conn.close()
        raise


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
                "WHERE status != 'enabled' OR enabled = 0"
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


def _seed_user(conn: sqlite3.Connection, username: str, password: str, role: str) -> int:
    row = conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
    if row is not None:
        return int(row["id"])
    password_hash, salt = hash_password(password)
    created_at = now_iso()
    cur = conn.execute(
        "INSERT INTO users (username, password_hash, salt, role, enabled, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, 1, ?, ?)",
        (username, password_hash, salt, role, created_at, created_at),
    )
    return int(cur.lastrowid)


def _seed_merchants(conn: sqlite3.Connection) -> dict[str, int]:
    mapping: dict[str, int] = {}
    for spec in _SEED_MERCHANTS:
        username = str(spec["username"])
        user_id = _seed_user(conn, username, str(spec["password"]), "merchant")
        row = conn.execute("SELECT id FROM merchants WHERE user_id = ?", (user_id,)).fetchone()
        if row is None:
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
            mapping[username] = int(cur.lastrowid)
        else:
            mapping[username] = int(row["id"])
    return mapping


def _seed_dishes(
    conn: sqlite3.Connection,
    store_ids: dict[str, int],
    category_ids: dict[str, int],
) -> int:
    inserted = 0
    for spec in _SEED_DISHES:
        store_id = store_ids[str(spec["store"])]
        category_id = category_ids[str(spec["category"])]
        name = str(spec["name"])
        row = conn.execute(
            "SELECT id FROM dishes WHERE store_id = ? AND name = ? AND spec = ?",
            (store_id, name, "standard"),
        ).fetchone()
        if row is None:
            created_at = now_iso()
            conn.execute(
                "INSERT INTO dishes (store_id, category_id, name, price, description, spec, on_sale, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'standard', ?, ?, ?)",
                (
                    store_id,
                    category_id,
                    name,
                    int(spec["price"]),
                    str(spec.get("description", "")),
                    int(spec["on_sale"]),
                    created_at,
                    created_at,
                ),
            )
            inserted += 1
    return inserted


def init_db(conn: sqlite3.Connection) -> dict[str, int]:
    """幂等建表并写入种子数据，多次调用不翻倍。

    返回各表行数统计，便于启动日志与测试断言。
    """
    with transaction(conn):
        init_schema(conn)
        conn.execute("CREATE TABLE IF NOT EXISTS wp3_seed_state (name TEXT PRIMARY KEY)")
        seeded = conn.execute(
            "SELECT 1 FROM wp3_seed_state WHERE name = ?", ("dishes",)
        ).fetchone()
        _seed_user(conn, str(_SEED_ADMIN["username"]), str(_SEED_ADMIN["password"]), "admin")
        for customer in _SEED_CUSTOMERS:
            _seed_user(conn, str(customer["username"]), str(customer["password"]), "customer")
        category_ids = _seed_category_ids(conn)
        store_ids = _seed_merchants(conn)
        if seeded is None:
            _seed_dishes(conn, store_ids, category_ids)
            conn.execute("INSERT INTO wp3_seed_state (name) VALUES (?)", ("dishes",))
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
