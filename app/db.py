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
import re
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from itertools import chain
from pathlib import Path
from typing import Iterator, NamedTuple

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
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_username ON users(username COLLATE BINARY)",
    "CREATE TABLE IF NOT EXISTS merchants ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL UNIQUE REFERENCES users(id), "
    "store_name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', "
    "review_status TEXT NOT NULL DEFAULT 'pending', reject_reason TEXT, "
    "enabled INTEGER NOT NULL DEFAULT 1, business_status TEXT NOT NULL DEFAULT 'open', "
    "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_merchants_user_id ON merchants(user_id COLLATE BINARY)",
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
    "idempotency_key TEXT NOT NULL UNIQUE, cancel_reason TEXT, "
    "pay_expire_at TEXT NOT NULL, "
    "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_order_no ON orders(order_no COLLATE BINARY)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_idempotency_key ON orders(idempotency_key COLLATE BINARY)",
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

# 仅提取本模块固定建表声明中的列，排除表级约束及默认值表达式。
_REQUIRED_COLUMNS = frozenset(
    (table, column)
    for statement in _DDL_STATEMENTS
    for table in re.findall(r"^CREATE TABLE IF NOT EXISTS (\w+) \(", statement)
    for column in re.findall(r"[(,]\s*(\w+)\s+(?:INTEGER|TEXT)\b", statement)
)

_DROP_INDEX_SQL: dict[str, str] = {
    "idx_users_username": 'DROP INDEX "idx_users_username"',
    "idx_merchants_user_id": 'DROP INDEX "idx_merchants_user_id"',
    "idx_merchants_review_enabled": 'DROP INDEX "idx_merchants_review_enabled"',
    "idx_categories_status_sort": 'DROP INDEX "idx_categories_status_sort"',
    "idx_dishes_store_onsale": 'DROP INDEX "idx_dishes_store_onsale"',
    "idx_dishes_store_name_spec": 'DROP INDEX "idx_dishes_store_name_spec"',
    "idx_cart_items_quad": 'DROP INDEX "idx_cart_items_quad"',
    "idx_cart_items_user": 'DROP INDEX "idx_cart_items_user"',
    "idx_orders_order_no": 'DROP INDEX "idx_orders_order_no"',
    "idx_orders_idempotency_key": 'DROP INDEX "idx_orders_idempotency_key"',
    "idx_orders_user_status": 'DROP INDEX "idx_orders_user_status"',
    "idx_orders_store_status": 'DROP INDEX "idx_orders_store_status"',
    "idx_order_items_order": 'DROP INDEX "idx_order_items_order"',
    "idx_payments_idempotency_key": 'DROP INDEX "idx_payments_idempotency_key"',
    "idx_payments_order_status": 'DROP INDEX "idx_payments_order_status"',
    "idx_audit_logs_created": 'DROP INDEX "idx_audit_logs_created"',
}

_QUOTED_IDENTIFIER = r"""(?:"(?:""|[^"])*"|'(?:''|[^'])*'|`(?:``|[^`])*`|\[[^\]]*\])"""
_DDL_IDENTIFIER = rf"(?:{_QUOTED_IDENTIFIER}|[\w$\x80-\U0010ffff]+)"
_CHILD_DDL_TOKEN = re.compile(
    rf"--[^\n]*|/\*.*?\*/|{_DDL_IDENTIFIER}", re.ASCII | re.DOTALL,
)
_INDEX_HEADER = re.compile(
    r"CREATE\s+(?P<unique>UNIQUE\s+)?INDEX\s+"
    rf"(?P<name>{_DDL_IDENTIFIER})\s+ON\s+(?P<table>{_DDL_IDENTIFIER})\s*\(",
    re.ASCII | re.IGNORECASE,
)
_TRIGGER_HEADER = re.compile(
    r"CREATE\s+TRIGGER\s+"
    rf"(?P<name>{_DDL_IDENTIFIER})\s+(?:(?:BEFORE|AFTER)\s+)?"
    rf"(?:INSERT|DELETE|UPDATE(?:\s+OF\s+{_DDL_IDENTIFIER}(?:\s*,\s*{_DDL_IDENTIFIER})*)?)"
    rf"\s+ON\s+(?P<table>{_DDL_IDENTIFIER})(?=\s)",
    re.ASCII | re.IGNORECASE,
)

_CATEGORY_TRIGGERS: tuple[str, ...] = (
    "CREATE TRIGGER wp3_categories_enabled_insert "
    "AFTER INSERT ON categories "
    "WHEN NEW.enabled != CASE WHEN NEW.status = 'enabled' THEN 1 ELSE 0 END "
    "BEGIN UPDATE categories SET status = 'disabled', enabled = 0 "
    "WHERE id = NEW.id; END",
    "CREATE TRIGGER wp3_categories_enabled_update "
    "AFTER UPDATE OF status, enabled ON categories "
    "WHEN NEW.enabled != CASE WHEN NEW.status = 'enabled' THEN 1 ELSE 0 END "
    "BEGIN UPDATE categories SET "
    "status = CASE WHEN NEW.status IS OLD.status AND NEW.enabled IS NOT OLD.enabled "
    "THEN CASE WHEN NEW.enabled = 1 THEN 'enabled' ELSE 'disabled' END ELSE NEW.status END, "
    "enabled = CASE WHEN NEW.status IS OLD.status AND NEW.enabled IS NOT OLD.enabled "
    "THEN NEW.enabled ELSE CASE WHEN NEW.status = 'enabled' THEN 1 ELSE 0 END END "
    "WHERE id = NEW.id; END",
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
            if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                conn.execute("PRAGMA journal_mode = WAL").fetchone()
            # 健康库只读检查，预检结束后才为实际迁移申请写锁。
            if not _schema_ready(conn) or not _seeds_ready(conn):
                with transaction(conn):
                    # 等待写锁期间，其他进程可能已经完成初始化。
                    if not _seeds_ready(conn):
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


def _seeds_ready(conn: sqlite3.Connection) -> bool:
    tables = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'"
    )}
    return (
        set(TABLE_NAMES).issubset(tables)
        and "wp3_seed_state" in tables
        and conn.execute(
            "SELECT 1 FROM wp3_seed_state WHERE name = ?", (_DISH_SEED_VERSION,)
        ).fetchone() is not None
        and _seed_owners(conn).keys() == _SEED_ROLES.keys()
    )


def _column_defaults(conn: sqlite3.Connection, table: str) -> dict[str, str | None]:
    return dict(conn.execute(
        "SELECT lower(name), dflt_value FROM pragma_table_info(?, 'main')", (table,)
    ))


def _child_ddl_ready(conn: sqlite3.Connection, table: str) -> bool:
    definition = conn.execute(
        "SELECT sql FROM main.sqlite_master WHERE type = 'table' AND name = ? COLLATE NOCASE",
        (table,),
    ).fetchone()
    if definition is None or not definition[0]:
        return False
    # 注释、字符串及带引号的标识符整体匹配，避免将其中的字样误认成独立关键字。
    tokens = {token.upper() for token in _CHILD_DDL_TOKEN.findall(definition[0]) if token.isascii()}
    # SQLite 仅允许 INTEGER PRIMARY KEY 声明 AUTOINCREMENT，调用方另行核实单列主键 id。
    # 购物车目标定义没有 CHECK，旧版数量上限仍须通过重建移除。
    return "AUTOINCREMENT" in tokens and (table != "cart_items" or "CHECK" not in tokens)


def _cart_ready(conn: sqlite3.Connection) -> bool:
    if not _child_ddl_ready(conn, "cart_items"):
        return False
    # SQLite 优先匹配 INT，再匹配 CHAR、CLOB、TEXT，仅保留亲和性正确的非空列。
    non_null_defaults = dict(conn.execute(
        "SELECT lower(name), dflt_value FROM pragma_table_info('cart_items', 'main') WHERE \"notnull\" = 1 "
        "AND CASE "
        "WHEN instr(UPPER(type), 'INT') THEN lower(name) IN ('user_id', 'store_id', 'dish_id', 'quantity') "
        "WHEN instr(UPPER(type), 'CHAR') OR instr(UPPER(type), 'CLOB') OR instr(UPPER(type), 'TEXT') "
        "THEN lower(name) IN ('spec', 'created_at') ELSE 0 END"
    ))
    default = non_null_defaults.get("created_at")
    if default is None or default.upper() == "NULL":
        return False
    primary_key = dict(conn.execute(
        "SELECT lower(name), UPPER(type) FROM pragma_table_info('cart_items', 'main') WHERE pk > 0"
    ))
    if primary_key != {"id": "INTEGER"}:
        return False
    required = ("user_id", "store_id", "dish_id", "spec")
    required_columns = set(required)
    if not (required_columns | {"quantity"}).issubset(non_null_defaults):
        return False
    foreign_keys = conn.execute(
        "SELECT lower(\"from\"), lower(\"table\"), lower(\"to\"), seq "
        "FROM pragma_foreign_key_list('cart_items', 'main')"
    ).fetchall()
    # 每个单列外键只有一条 seq = 0 的记录。
    if len(foreign_keys) != 3 or {tuple(row) for row in foreign_keys} != {
        ("user_id", "users", "id", 0),
        ("store_id", "merchants", "id", 0),
        ("dish_id", "dishes", "id", 0),
    }:
        return False
    has_required_key = False
    for origin, name, unique, partial in conn.execute(
        "SELECT origin, lower(name), \"unique\", partial FROM pragma_index_list('cart_items', 'main')"
    ).fetchall():
        if origin == "pk":
            # 单列 id INTEGER PRIMARY KEY 是 rowid 的别名，不应存在独立主键索引。
            return False
        if origin == "c" and name not in ("idx_cart_items_quad", "idx_cart_items_user"):
            # 外部索引属于业务策略，须保留以便写入冲突时返回 409 并回滚全部购物车改动。
            continue
        # 两个应用独立索引由 _index_repairs 按固定 DDL 校验和修复，不能替代表级约束。
        if origin != "u" or not unique or partial:
            continue
        key = conn.execute(
            "SELECT lower(name), lower(coll) FROM pragma_index_xinfo(?, 'main') "
            "WHERE \"key\" = 1 ORDER BY seqno", (name,)
        ).fetchall()
        columns = tuple(column for column, _ in key)
        # 含单列主键的约束天然冗余，其余约束必须按 BINARY 覆盖完整四元组。
        if "id" in columns:
            continue
        binary_columns = {column for column, coll in key if coll == "binary"}
        if not required_columns.issubset(binary_columns):
            return False
        if columns == required:
            has_required_key = True
    return has_required_key


def _unquote_identifier(identifier: str) -> str:
    if identifier[0] == "[":
        return identifier[1:-1]
    if identifier[0] in ('"', "'", "`"):
        return identifier[1:-1].replace(identifier[0] * 2, identifier[0])
    return identifier


def _external_objects(
    conn: sqlite3.Connection, table: str
) -> dict[tuple[str, str], tuple[str, int | None, int | None]]:
    """仅在重建事务内核验本表的外部显式索引和触发器。"""
    objects: dict[tuple[str, str], tuple[str, int | None, int | None]] = {}
    for kind, name, index_key, statement, unique, partial in conn.execute(
        "SELECT m.type, m.name, lower(m.name), m.sql, i.\"unique\", i.partial "
        "FROM main.sqlite_master AS m LEFT JOIN pragma_index_list(?, 'main') AS i "
        "ON m.type = 'index' AND i.name = m.name AND i.origin = 'c' "
        "WHERE m.type IN ('index', 'trigger') AND m.tbl_name = ? COLLATE NOCASE "
        "AND m.sql IS NOT NULL ORDER BY m.rowid",
        (table, table),
    ):
        # 固定应用索引由 _index_repairs 校验归属并按原 DDL 恢复。
        if kind == "index" and index_key in _DROP_INDEX_SQL:
            continue
        pattern = _INDEX_HEADER if kind == "index" else _TRIGGER_HEADER
        header = pattern.match(statement) if isinstance(statement, str) else None
        if header is None or "\x00" in statement:
            raise sqlite3.DatabaseError(f"无法安全恢复 {table} 的 {kind} {name!r}")
        if kind == "index" and unique != bool(header["unique"]):
            raise sqlite3.DatabaseError(f"索引 {name!r} 的唯一性与目录不符")
        owner = _unquote_identifier(header["table"])
        if not owner.isascii() or owner.lower() != table or _unquote_identifier(header["name"]) != name:
            raise sqlite3.DatabaseError(f"{kind} {name!r} 的名称或所属表与目录不符")
        # 目录原文不含最外层结束符，允许字符串及触发器体内的分号。
        if any(
            sqlite3.complete_statement(statement[:pos + 1])
            for pos, char in enumerate(statement) if char == ";"
        ):
            raise sqlite3.DatabaseError(f"{kind} {name!r} 含额外语句")
        objects[kind, name] = (statement, unique, partial)
    return objects


@contextmanager
def _preserve_table_state(conn: sqlite3.Connection, source: str, target: str) -> Iterator[None]:
    """在原迁移事务内保留自增序列及外部业务对象，恢复失败时由调用方回滚。"""
    if conn.execute(
        "SELECT lower(name) FROM pragma_table_xinfo(?, 'main') "
        "EXCEPT SELECT lower(name) FROM pragma_table_xinfo(?, 'main') LIMIT 1",
        (source, target),
    ).fetchone() is not None:
        raise sqlite3.IntegrityError(f"{source} 含迁移表无法保留的列")
    objects = _external_objects(conn, source)
    _preserve_sequence(conn, source, target)
    yield
    # 逐条执行已核验的目录原文，复制数据期间不触发业务操作。
    for statement, _, _ in objects.values():
        conn.execute(statement)
    if _external_objects(conn, source) != objects:
        raise sqlite3.DatabaseError(f"{source} 的外部索引或触发器恢复后定义不一致")


def _category_column_checks(conn: sqlite3.Connection) -> dict[str, bool]:
    """缺列不返回对应键，已存在的列同时核对类型、非空约束和默认值。"""
    expected = {"status": ("TEXT", "'enabled'"), "enabled": ("INTEGER", "1")}
    return {
        name: not_null == 1 and (kind, default) == expected[name]
        for name, kind, not_null, default in conn.execute(
            "SELECT lower(name), upper(type), \"notnull\", dflt_value "
            "FROM pragma_table_info('categories', 'main') WHERE lower(name) IN ('status', 'enabled')"
        )
    }


def _categories_ready(conn: sqlite3.Connection) -> bool:
    if _category_column_checks(conn) != {"status": True, "enabled": True}:
        return False
    definitions = {
        " ".join(row[0].split()) for row in conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'trigger' "
            "AND tbl_name = 'categories' AND sql IS NOT NULL"
        )
    }
    return all(sql in definitions for sql in _CATEGORY_TRIGGERS) and conn.execute(
        "SELECT 1 FROM categories "
        "WHERE (status IS NOT 'enabled' OR enabled IS NOT 1) "
        "AND (status IS NOT 'disabled' OR enabled IS NOT 0) LIMIT 1"
    ).fetchone() is None


def _index_repairs(conn: sqlite3.Connection) -> list[str]:
    """对照固定 DDL 检查缺失及同名过期索引。"""
    # 使用 SQLite 的 ASCII 大小写规则，避免 Unicode 折叠误认外部索引。
    # users.username、merchants.user_id、orders.order_no 和 orders.idempotency_key
    # 均由固定的单列唯一索引防重，存量重复键会使 CREATE UNIQUE INDEX 报错并回滚。
    # payments.payment_no 的表级 UNIQUE 由 _payments_ready 单独核验。
    existing = dict(conn.execute(
        "SELECT lower(name), lower(tbl_name) FROM main.sqlite_master "
        "WHERE type = 'index' AND sql IS NOT NULL"
    ))
    repairs: list[str] = []
    for statement in _DDL_STATEMENTS:
        kind, _, definition = statement.partition(" IF NOT EXISTS ")
        if kind not in ("CREATE INDEX", "CREATE UNIQUE INDEX"):
            continue
        # 索引名只取自本模块的固定 DDL，SQLite 保存定义时会去掉 IF NOT EXISTS。
        name, _, target = definition.partition(" ON ")
        if name in existing:
            table, _, columns = target.partition("(")
            owner = existing[name]
            if owner != table:
                raise sqlite3.IntegrityError(f"受管索引 {name} 已被其他表 {owner} 占用")
            # SQL 文本相同也可能继承旧列的排序规则，始终核对实际键列及索引属性。
            keys = conn.execute(
                "SELECT lower(x.name), x.\"desc\", lower(x.coll) FROM pragma_index_list(?, 'main') AS i "
                "JOIN pragma_index_xinfo(i.name, 'main') AS x ON x.\"key\" = 1 "
                "WHERE lower(i.name) = ? AND i.origin = 'c' AND i.\"unique\" = ? AND i.partial = 0 "
                "ORDER BY x.seqno",
                (table, name, kind == "CREATE UNIQUE INDEX"),
            )
            expected_keys = [
                (col.strip().removesuffix(" COLLATE BINARY"), 0, "binary")
                for col in columns.removesuffix(")").split(",")
            ]
            if [tuple(row) for row in keys] == expected_keys:
                continue
            repairs.append(_DROP_INDEX_SQL[name])
        repairs.append(statement)
    return repairs


# 仅原设计存在已删除菜品时使用。具名约束和完整表声明共同标识本程序生成的兼容表。
_HISTORICAL_ITEMS_SQL = (
    "CREATE TABLE wp3_order_items_migration ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER NOT NULL REFERENCES orders(id), "
    "dish_id INTEGER NOT NULL CONSTRAINT wp3_historical_dish CHECK (dish_id > 0), "
    "dish_name TEXT NOT NULL, price INTEGER NOT NULL, unit_price_snapshot INTEGER NOT NULL, "
    "spec TEXT NOT NULL, quantity INTEGER NOT NULL, created_at TEXT NOT NULL)"
)

_EXPIRY_GUARDS = (
    (
        "DROP TRIGGER main.wp3_orders_expiry_insert",
        "CREATE TRIGGER wp3_orders_expiry_insert BEFORE INSERT ON orders "
        "WHEN NEW.pay_expire_at IS NULL OR length(NEW.pay_expire_at) = 0 "
        "BEGIN SELECT RAISE(ABORT, 'NOT NULL constraint failed: orders.pay_expire_at'); END",
    ),
    (
        "DROP TRIGGER main.wp3_orders_expiry_update",
        "CREATE TRIGGER wp3_orders_expiry_update BEFORE UPDATE ON orders "
        "WHEN NEW.pay_expire_at IS NULL OR length(NEW.pay_expire_at) = 0 "
        "BEGIN SELECT RAISE(ABORT, 'NOT NULL constraint failed: orders.pay_expire_at'); END",
    ),
)

_HISTORICAL_ITEM_GUARDS = (
    (
        "DROP TRIGGER main.wp3_items_dish_insert",
        "CREATE TRIGGER wp3_items_dish_insert BEFORE INSERT ON order_items "
        "WHEN NOT EXISTS (SELECT 1 FROM orders AS o JOIN dishes AS d ON d.store_id = o.store_id "
        "WHERE o.id = NEW.order_id AND d.id = NEW.dish_id) "
        "BEGIN SELECT RAISE(ABORT, 'FOREIGN KEY constraint failed'); END",
    ),
    (
        "DROP TRIGGER main.wp3_items_dish_update",
        "CREATE TRIGGER wp3_items_dish_update BEFORE UPDATE OF order_id, dish_id ON order_items "
        "WHEN (NEW.order_id IS NOT OLD.order_id OR NEW.dish_id IS NOT OLD.dish_id) "
        "AND NOT EXISTS (SELECT 1 FROM orders AS o JOIN dishes AS d ON d.store_id = o.store_id "
        "WHERE o.id = NEW.order_id AND d.id = NEW.dish_id) "
        "BEGIN SELECT RAISE(ABORT, 'FOREIGN KEY constraint failed'); END",
    ),
    (
        "DROP TRIGGER main.wp3_items_dish_delete",
        "CREATE TRIGGER wp3_items_dish_delete BEFORE DELETE ON dishes "
        "WHEN EXISTS (SELECT 1 FROM order_items WHERE dish_id = OLD.id) "
        "BEGIN SELECT RAISE(ABORT, 'FOREIGN KEY constraint failed'); END",
    ),
    (
        "DROP TRIGGER main.wp3_items_dish_parent_update",
        "CREATE TRIGGER wp3_items_dish_parent_update BEFORE UPDATE ON dishes "
        "WHEN (NEW.id IS NOT OLD.id OR NEW.store_id IS NOT OLD.store_id) "
        "AND EXISTS (SELECT 1 FROM order_items WHERE dish_id IN (OLD.id, NEW.id)) "
        "BEGIN SELECT RAISE(ABORT, 'FOREIGN KEY constraint failed'); END",
    ),
    # AFTER INSERT 能核实自动分配的实际编号，也覆盖 INSERT OR REPLACE。
    (
        "DROP TRIGGER main.wp3_items_dish_parent_insert",
        "CREATE TRIGGER wp3_items_dish_parent_insert AFTER INSERT ON dishes "
        "WHEN EXISTS (SELECT 1 FROM order_items WHERE dish_id = NEW.id) "
        "BEGIN SELECT RAISE(ABORT, 'FOREIGN KEY constraint failed'); END",
    ),
    (
        "DROP TRIGGER main.wp3_items_order_parent_update",
        "CREATE TRIGGER wp3_items_order_parent_update BEFORE UPDATE ON orders "
        "WHEN (NEW.id IS NOT OLD.id OR NEW.store_id IS NOT OLD.store_id) "
        "AND EXISTS (SELECT 1 FROM order_items WHERE order_id IN (OLD.id, NEW.id)) "
        "BEGIN SELECT RAISE(ABORT, 'FOREIGN KEY constraint failed'); END",
    ),
    (
        "DROP TRIGGER main.wp3_items_order_parent_insert",
        "CREATE TRIGGER wp3_items_order_parent_insert AFTER INSERT ON orders "
        "WHEN EXISTS (SELECT 1 FROM order_items WHERE order_id = NEW.id) "
        "BEGIN SELECT RAISE(ABORT, 'FOREIGN KEY constraint failed'); END",
    ),
)


def _historical_order_items(conn: sqlite3.Connection) -> bool:
    definition = conn.execute(
        "SELECT sql FROM main.sqlite_master WHERE type = 'table' AND lower(name) = 'order_items'"
    ).fetchone()
    # ALTER TABLE RENAME 会为表名加引号，括号内的完整声明保持不变。
    return bool(
        definition and definition[0]
        and definition[0].partition("(")[2] == _HISTORICAL_ITEMS_SQL.partition("(")[2]
    )


def _has_missing_order_dish(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM order_items AS i LEFT JOIN dishes AS d ON d.id = i.dish_id "
        "WHERE d.id IS NULL LIMIT 1"
    ).fetchone() is not None


def _expiry_needs_guards(conn: sqlite3.Connection) -> bool | None:
    """无默认值使用原生约束，非空旧表补列的空默认值必须由触发器封锁。"""
    column = conn.execute(
        "SELECT dflt_value IS NOT NULL FROM pragma_table_info('orders', 'main') "
        "WHERE lower(name) = 'pay_expire_at' AND upper(type) = 'TEXT' AND \"notnull\" = 1 "
        "AND (dflt_value IS NULL OR dflt_value IN (?, ?))", ("''", '""'),
    ).fetchone()
    return None if column is None else bool(column[0])


def _order_trigger_repairs(conn: sqlite3.Connection, *, expiry: bool, history: bool) -> list[str]:
    """只核对固定应用触发器的归属和完整定义，所有执行语句均来自静态声明。"""
    installed = {
        name: (owner, sql) for name, owner, sql in conn.execute(
            "SELECT lower(name), lower(tbl_name), sql FROM main.sqlite_master WHERE type = 'trigger'"
        )
    }
    repairs: list[str] = []
    for guards, required in ((_EXPIRY_GUARDS, expiry), (_HISTORICAL_ITEM_GUARDS, history)):
        for drop, create in guards:
            header = _TRIGGER_HEADER.match(create)
            if header is None:
                raise sqlite3.DatabaseError("受管订单触发器声明无效")
            name = header["name"]
            current = installed.get(name)
            if current is not None:
                if current[0] != header["table"]:
                    raise sqlite3.IntegrityError(f"受管触发器 {name} 已被其他表占用")
                if required and current[1] == create:
                    continue
                repairs.append(drop)
            if required:
                repairs.append(create)
    return repairs


def _check_order_item_links(conn: sqlite3.Connection) -> None:
    """仅在迁移或恢复兼容保护时核实历史快照和门店归属。"""
    if conn.execute(
        "SELECT 1 FROM order_items AS i LEFT JOIN orders AS o ON o.id = i.order_id "
        "LEFT JOIN merchants AS m ON m.id = o.store_id LEFT JOIN dishes AS d ON d.id = i.dish_id "
        "WHERE o.id IS NULL OR m.id IS NULL OR (d.id IS NOT NULL AND d.store_id IS NOT o.store_id) "
        "OR (d.id IS NULL AND (typeof(i.dish_id) <> 'integer' OR i.dish_id <= 0 "
        "OR typeof(i.dish_name) <> 'text' OR length(trim(i.dish_name)) = 0 "
        "OR typeof(i.spec) <> 'text' "
        "OR typeof(i.created_at) <> 'text' OR length(trim(i.created_at)) = 0 "
        "OR typeof(i.price) <> 'integer' OR i.price < 0 "
        "OR typeof(i.unit_price_snapshot) <> 'integer' OR i.unit_price_snapshot < 0 "
        "OR typeof(i.quantity) <> 'integer' OR i.quantity <= 0)) "
        "UNION ALL SELECT 1 FROM order_items AS i JOIN orders AS o ON o.id = i.order_id "
        "GROUP BY i.dish_id HAVING COUNT(DISTINCT o.store_id) > 1 LIMIT 1"
    ).fetchone() is not None:
        raise sqlite3.IntegrityError("历史订单明细快照不完整、订单不存在或菜品归属冲突")


def _order_child_ready(
    conn: sqlite3.Connection, table: str, integers: set[str], texts: set[str], reference: tuple[str, str]
) -> bool:
    """核对支付和订单明细表的单列自增主键、必需列及两个单列外键。"""
    if not _child_ddl_ready(conn, table):
        return False
    columns = conn.execute(
        "SELECT lower(name), upper(type), \"notnull\", pk FROM pragma_table_info(?, 'main')", (table,)
    ).fetchall()
    if {name: kind for name, kind, _, pk in columns if pk} != {"id": "INTEGER"}:
        return False
    required = {name: kind for name, kind, not_null, _ in columns if not_null}
    if any(required.get(name) != "INTEGER" for name in integers):
        return False
    if any(required.get(name) != "TEXT" for name in texts):
        return False
    foreign_keys = conn.execute(
        "SELECT lower(\"from\"), lower(\"table\"), lower(\"to\"), seq, on_update, on_delete "
        "FROM pragma_foreign_key_list(?, 'main')", (table,)
    ).fetchall()
    if table == "order_items" and any(tuple(row[4:]) != ("NO ACTION", "NO ACTION") for row in foreign_keys):
        return False
    return len(foreign_keys) == 2 and {tuple(row[:4]) for row in foreign_keys} == {
        ("order_id", "orders", "id", 0),
        (*reference, "id", 0),
    }


def _order_items_ready(conn: sqlite3.Connection) -> bool:
    return _order_child_ready(
        conn, "order_items", {"order_id", "dish_id", "price", "unit_price_snapshot", "quantity"},
        {"dish_name", "spec", "created_at"}, ("dish_id", "dishes"),
    ) or (_historical_order_items(conn) and _has_missing_order_dish(conn))


def _audit_detail_ready(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM pragma_table_info('audit_logs', 'main') "
        "WHERE lower(name) = 'detail' AND upper(type) = 'TEXT' AND \"notnull\" = 1 "
        "AND dflt_value IN (?, ?)", ("''", '""'),
    ).fetchone() is not None


def _payments_ready(conn: sqlite3.Connection) -> bool:
    """按支付表声明核验必需列、外键及两个独立的单列 UNIQUE 约束。"""
    keys = {"payment_no", "idempotency_key"}
    if not _order_child_ready(
        conn, "payments", {"order_id", "user_id", "amount"},
        keys | {"result", "status", "created_at", "updated_at"}, ("user_id", "users"),
    ):
        return False
    # 独立索引、部分索引和复合唯一键均不能替代表内声明的单列约束。
    unique_columns = {(name, coll) for name, coll in conn.execute(
        "SELECT min(lower(x.name)), min(lower(x.coll)) FROM pragma_index_list('payments', 'main') AS i "
        "JOIN pragma_index_xinfo(i.name, 'main') AS x ON x.\"key\" = 1 "
        "WHERE i.origin = 'u' AND i.\"unique\" = 1 AND i.partial = 0 "
        "GROUP BY i.name HAVING COUNT(*) = 1"
    ) if name in keys}
    return unique_columns == {(name, "binary") for name in keys}


def _missing_columns(conn: sqlite3.Connection) -> frozenset[tuple[str, str]]:
    """一次只读查询核对九张业务表，包括未被索引覆盖的列。"""
    rows = conn.execute(
        "SELECT lower(t.name), lower(c.name) FROM main.sqlite_master AS t "
        "CROSS JOIN pragma_table_info(t.name, 'main') AS c "
        "WHERE t.type = 'table' AND lower(t.name) IN (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        TABLE_NAMES,
    )
    return _REQUIRED_COLUMNS.difference(map(tuple, rows))


def _schema_ready(conn: sqlite3.Connection) -> bool:
    # origin='c' 的购物车索引仅管理 idx_cart_items_quad 和 idx_cart_items_user。
    # 固定 DDL 核对列顺序、唯一性及非部分索引要求，外部索引不触发迁移。
    if _index_repairs(conn) or _missing_columns(conn):
        return False
    # _cart_ready 仅依据 origin='u' 的表级 UNIQUE 确认四元组并排除更严格的子集约束。
    expiry = _expiry_needs_guards(conn)
    return (
        expiry is not None
        and not _order_trigger_repairs(conn, expiry=expiry, history=_historical_order_items(conn))
        and _cart_ready(conn)
        and _categories_ready(conn)
        and _payments_ready(conn)
        and _order_items_ready(conn)
        and _audit_detail_ready(conn)
    )


def _migrate_category_columns(conn: sqlite3.Connection) -> None:
    """在迁移事务内原地补齐或修正分类状态列，保留父表、主键和自增序列。"""
    checks = _category_column_checks(conn)
    add_status = "ALTER TABLE categories ADD COLUMN status TEXT NOT NULL DEFAULT 'enabled'"
    add_enabled = "ALTER TABLE categories ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1"
    if "status" not in checks:
        conn.execute(add_status)
    if "enabled" not in checks:
        conn.execute(add_enabled)
    if all(checks.values()):
        # 缺列已按目标声明补齐，旧字段或不一致记录沿用停用优先的规则。
        conn.execute(
            "UPDATE categories SET status = 'disabled', enabled = 0 "
            "WHERE (status IS NOT 'enabled' OR enabled IS NOT 1) "
            "AND (status IS NOT 'disabled' OR enabled IS NOT 0)"
        )
        return

    # 替换过期列前保存所有应停用的分类。新列的默认值恰好对应其余启用记录。
    disabled = conn.execute(
        "SELECT id FROM categories WHERE status COLLATE BINARY IS NOT 'enabled' OR enabled IS NOT 1"
    ).fetchall()
    # 只移除本表的受管索引，随后由 _index_repairs 恢复。外部依赖阻止删列时原子回滚。
    if conn.execute(
        "SELECT 1 FROM pragma_index_list('categories', 'main') "
        "WHERE origin = 'c' AND lower(name) = 'idx_categories_status_sort'"
    ).fetchone() is not None:
        conn.execute(_DROP_INDEX_SQL["idx_categories_status_sort"])
    if checks.get("status") is False:
        conn.execute("ALTER TABLE categories DROP COLUMN status")
        conn.execute(add_status)
    if checks.get("enabled") is False:
        conn.execute("ALTER TABLE categories DROP COLUMN enabled")
        conn.execute(add_enabled)
    if disabled:
        changes = conn.total_changes
        restored = conn.executemany(
            "UPDATE categories SET status = 'disabled', enabled = 0 WHERE id = ?", disabled
        )
        if restored.rowcount != len(disabled) or conn.total_changes - changes != len(disabled):
            raise sqlite3.IntegrityError("分类状态恢复不完整或产生额外写入，无法无损迁移")


def _migrate_order_items(conn: sqlite3.Connection) -> None:
    """仅从历史明细价格和所属订单创建时间恢复缺失的快照字段。"""
    columns = _column_defaults(conn, "order_items")
    base_columns = {"id", "order_id", "dish_id", "dish_name", "price", "spec", "quantity"}
    if not base_columns.issubset(columns):
        raise sqlite3.IntegrityError("订单明细缺少必要的历史快照字段")
    history = _has_missing_order_dish(conn)
    if history:
        # 必须在补列之前核实原设计的七列、单列主键和唯一的订单外键。
        # 已声明菜品外键的损坏库不能借兼容迁移绕过其原有约束。
        source = {tuple(row) for row in conn.execute(
            "SELECT lower(name), upper(type), pk FROM pragma_table_xinfo('order_items', 'main')"
        )}
        references = [tuple(row) for row in conn.execute(
            "SELECT lower(\"from\"), lower(\"table\"), lower(\"to\"), seq "
            "FROM pragma_foreign_key_list('order_items', 'main')"
        )]
        if source != {
            ("id", "INTEGER", 1), ("order_id", "INTEGER", 0), ("dish_id", "INTEGER", 0),
            ("dish_name", "TEXT", 0), ("price", "INTEGER", 0), ("spec", "TEXT", 0),
            ("quantity", "INTEGER", 0),
        } or references != [("order_id", "orders", "id", 0)]:
            raise sqlite3.IntegrityError("缺失菜品的订单明细不符合原设计，无法安全迁移")
    original = {
        "has_snapshot": "unit_price_snapshot" in columns,
        "has_time": "created_at" in columns,
    }
    # 补齐固定 SELECT 所需的列，已有列中的 NULL 仍由目标表约束拒绝。
    if not original["has_snapshot"]:
        conn.execute("ALTER TABLE order_items ADD COLUMN unit_price_snapshot INTEGER")
    if not original["has_time"]:
        conn.execute("ALTER TABLE order_items ADD COLUMN created_at TEXT")
    standard_table = (
        "CREATE TABLE wp3_order_items_migration ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER NOT NULL REFERENCES orders(id), "
        "dish_id INTEGER NOT NULL REFERENCES dishes(id), dish_name TEXT NOT NULL, "
        "price INTEGER NOT NULL, unit_price_snapshot INTEGER NOT NULL, spec TEXT NOT NULL, "
        "quantity INTEGER NOT NULL, created_at TEXT NOT NULL)"
    )
    conn.execute(_HISTORICAL_ITEMS_SQL if history else standard_table)
    copied = conn.execute(
        "INSERT INTO wp3_order_items_migration "
        "(id, order_id, dish_id, dish_name, price, unit_price_snapshot, spec, quantity, created_at) "
        "SELECT i.id, i.order_id, i.dish_id, i.dish_name, i.price, "
        "CASE WHEN :has_snapshot THEN i.unit_price_snapshot ELSE i.price END, i.spec, i.quantity, "
        "CASE WHEN :has_time THEN i.created_at ELSE o.created_at END "
        "FROM order_items AS i LEFT JOIN orders AS o ON o.id = i.order_id",
        original,
    )
    if copied.rowcount != conn.execute("SELECT COUNT(*) FROM order_items").fetchone()[0]:
        raise sqlite3.IntegrityError("订单明细迁移前后行数不一致")
    # EXCEPT 不对比较值施加列亲和性，避免复制时发生隐式转换而丢失原值。
    if conn.execute(
        "SELECT id, order_id, dish_id, dish_name, price, unit_price_snapshot, spec, quantity, created_at "
        "FROM wp3_order_items_migration EXCEPT "
        "SELECT i.id, i.order_id, i.dish_id, i.dish_name, i.price, "
        "CASE WHEN :has_snapshot THEN i.unit_price_snapshot ELSE i.price END, i.spec, i.quantity, "
        "CASE WHEN :has_time THEN i.created_at ELSE o.created_at END "
        "FROM order_items AS i LEFT JOIN orders AS o ON o.id = i.order_id "
        "WHERE typeof(i.id) = 'integer' AND typeof(i.order_id) = 'integer' AND typeof(i.dish_id) = 'integer' "
        "AND typeof(i.price) = 'integer' AND typeof(i.quantity) = 'integer' "
        "AND typeof(i.dish_name) = 'text' AND typeof(i.spec) = 'text' "
        "AND i.price >= 0 AND i.quantity > 0 "
        "AND (NOT :has_snapshot OR (typeof(i.unit_price_snapshot) = 'integer' AND i.unit_price_snapshot >= 0)) "
        "AND typeof(CASE WHEN :has_time THEN i.created_at ELSE o.created_at END) = 'text' LIMIT 1",
        original,
    ).fetchone() is not None:
        raise sqlite3.IntegrityError("订单明细主键、历史价格、数量或快照无法无损迁移")
    if conn.execute("PRAGMA foreign_key_check(wp3_order_items_migration)").fetchone() is not None:
        raise sqlite3.IntegrityError("订单明细引用的订单或菜品不存在，无法无损迁移")
    with _preserve_table_state(conn, "order_items", "wp3_order_items_migration"):
        conn.execute("DROP TABLE order_items")
        conn.execute("ALTER TABLE wp3_order_items_migration RENAME TO order_items")


def _dish_counters(conn: sqlite3.Connection) -> tuple[int, int]:
    sequence, last_id = conn.execute(
        "SELECT COALESCE((SELECT MAX(seq) FROM sqlite_sequence WHERE name = 'dishes'), 0), "
        "COALESCE(MAX(id), 0) FROM dishes"
    ).fetchone()
    if not isinstance(sequence, int) or sequence < 0 or not isinstance(last_id, int):
        raise sqlite3.IntegrityError("菜品自增序列或主键异常，无法安全分配菜号")
    return sequence, max(0, last_id)


def _dish_insert_plan(conn: sqlite3.Connection, pending: int | None) -> list[tuple[int, int]]:
    """按可用区间返回段前水位和补种数，最后一段保留给后续自动分配。"""
    floor = max(_dish_counters(conn))
    # 高于真实水位的明细菜号均为历史孤号。只遍历实际保留号，不遍历编号空洞。
    reserved = (row[0] for row in conn.execute(
        "SELECT DISTINCT dish_id FROM order_items WHERE dish_id > ? ORDER BY dish_id", (floor,)
    ))
    plan: list[tuple[int, int]] = []
    resume = floor
    longest = 0
    # 右边界仅参与 Python 整数运算，不向 SQLite 绑定超出有符号整数范围的值。
    for stop in chain(reserved, (1 << 63,)):
        available = stop - floor - 1
        if pending and available:
            count = min(pending, available)
            plan.append((floor, count))
            pending -= count
            floor += count
            available -= count
        if available > longest:
            resume, longest = floor, available
            # 尚未核实待补种量时，仅越过紧邻水位的连续保留号，保留全部可用空间。
            if pending is None:
                break
        floor = stop
    if pending or not longest:
        raise sqlite3.IntegrityError("菜品可用编号不足，无法完成补种并保留后续自增空间")
    # 为普通 INSERT 选择最长的连续可用区间，等长时保留较低水位。
    plan.append((resume, 0))
    return plan


def _advance_dish_sequence(conn: sqlite3.Connection, floor: int) -> None:
    """仅在原事务内向前调整水位，绝不回退已使用的菜号。"""
    if not floor:
        return
    row = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'dishes'").fetchone()
    if row is None:
        conn.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('dishes', ?)", (floor,))
    elif row[0] < floor:
        conn.execute("UPDATE sqlite_sequence SET seq = ? WHERE name = 'dishes' AND seq < ?", (floor, floor))


def _migrate_audit_detail(conn: sqlite3.Connection) -> None:
    count = conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0]
    if "detail" not in _column_defaults(conn, "audit_logs"):
        # 原设计缺列时原地补齐，保留全部历史记录、业务对象和自增序列。
        conn.execute("ALTER TABLE audit_logs ADD COLUMN detail TEXT NOT NULL DEFAULT ''")
        if conn.execute("SELECT COUNT(*) FROM audit_logs WHERE detail = ''").fetchone()[0] != count:
            raise sqlite3.IntegrityError("审计明细补列后记录不一致")
        return
    # 已有 detail 但声明过期时保留原值，不能将已有 NULL 猜测为空字符串。
    conn.execute(
        "CREATE TABLE wp3_audit_logs_migration ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, actor_user_id INTEGER NOT NULL, actor_role TEXT NOT NULL, "
        "action TEXT NOT NULL, target_type TEXT NOT NULL, target_id TEXT NOT NULL, result TEXT NOT NULL, "
        "detail TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)"
    )
    copied = conn.execute(
        "INSERT INTO wp3_audit_logs_migration "
        "(id, actor_user_id, actor_role, action, target_type, target_id, result, detail, created_at) "
        "SELECT id, actor_user_id, actor_role, action, target_type, target_id, result, detail, created_at "
        "FROM audit_logs"
    )
    if copied.rowcount != count or conn.execute(
        "SELECT id, actor_user_id, actor_role, action, target_type, target_id, result, detail, created_at "
        "FROM wp3_audit_logs_migration EXCEPT "
        "SELECT id, actor_user_id, actor_role, action, target_type, target_id, result, detail, created_at "
        "FROM audit_logs WHERE typeof(id) = 'integer' AND typeof(detail) = 'text' LIMIT 1"
    ).fetchone() is not None:
        raise sqlite3.IntegrityError("审计记录无法无损迁移")
    with _preserve_table_state(conn, "audit_logs", "wp3_audit_logs_migration"):
        conn.execute("DROP TABLE audit_logs")
        conn.execute("ALTER TABLE wp3_audit_logs_migration RENAME TO audit_logs")


def _migrate_order_expiry(conn: sqlite3.Connection) -> None:
    """仅在缺少支付期限列时原位恢复，保留订单主键及全部子表引用。"""
    expected: list[tuple[str, int, str]] = []
    for order_id, created_at in conn.execute("SELECT id, created_at FROM orders ORDER BY id"):
        try:
            created = datetime.fromisoformat(created_at)
            deadline = pay_expire_at_from(created_at)
            expires = datetime.fromisoformat(deadline)
            if (
                created.utcoffset() is None or expires.utcoffset() != created.utcoffset()
                or expires - created != timedelta(minutes=PAY_EXPIRE_MINUTES)
            ):
                raise ValueError("订单时间缺少时区或支付期限不一致")
        except (TypeError, ValueError, OverflowError) as exc:
            raise sqlite3.IntegrityError(f"订单 {order_id} 的创建时间异常，无法恢复支付期限") from exc
        expected.append((deadline, order_id, created_at))

    if not expected:
        conn.execute(
            "ALTER TABLE orders ADD COLUMN pay_expire_at TEXT NOT NULL"
        )
        return
    # SQLite 为非空表原位增加 NOT NULL 列需要常量默认值，随后逐单写入真实期限。
    conn.execute("ALTER TABLE orders ADD COLUMN pay_expire_at TEXT NOT NULL DEFAULT ''")
    changes = conn.total_changes
    updated = conn.executemany(
        "UPDATE orders SET pay_expire_at = ? "
        "WHERE id = ? AND created_at = ? AND pay_expire_at = ''",
        expected,
    )
    if updated.rowcount != len(expected) or conn.total_changes - changes != len(expected):
        raise sqlite3.IntegrityError("订单支付期限恢复不完整或产生额外写入")
    actual = conn.execute("SELECT pay_expire_at, id, created_at FROM orders ORDER BY id")
    if list(map(tuple, actual)) != expected:
        raise sqlite3.IntegrityError("订单支付期限、主键或原创建时间复核失败")


def init_schema(conn: sqlite3.Connection) -> None:
    """外层立即事务内复查并迁移，已有事务使用保存点隔离回滚。"""
    with transaction(conn):
        if _schema_ready(conn):
            return
        # 缺失整张父表时，不能把随后创建的空菜品表当作历史删除的证据。
        tables = {row[0] for row in conn.execute(
            "SELECT lower(name) FROM main.sqlite_master WHERE type = 'table'"
        )}
        if (
            "order_items" in tables and not {"orders", "dishes"}.issubset(tables)
            and conn.execute("SELECT 1 FROM order_items LIMIT 1").fetchone() is not None
        ):
            raise sqlite3.IntegrityError("已有订单明细缺少原始订单表或菜品表")
        # 先补表和旧列，待表迁移完成后统一核对索引。
        for statement in _DDL_STATEMENTS:
            if statement.startswith("CREATE TABLE "):
                conn.execute(statement)

        rebuild_items = not _order_items_ready(conn)
        history = not rebuild_items and _historical_order_items(conn)
        # 先移除过期定义和重建期间会引用已删除表的受管触发器，外部对象保持原有保护。
        for statement in _order_trigger_repairs(conn, expiry=bool(_expiry_needs_guards(conn)), history=history):
            if statement.startswith("DROP TRIGGER "):
                conn.execute(statement)

        if not _cart_ready(conn):
            cart_columns = _column_defaults(conn, "cart_items")
            missing = {"id", "user_id", "store_id", "dish_id", "quantity"} - cart_columns.keys()
            if missing:
                raise sqlite3.IntegrityError(f"购物车缺少必需列 {', '.join(sorted(missing))}，无法无损迁移")
            # GLOB 遇到 NUL 会提前停止，须显式排除。合法十进制文本由新表 INTEGER 列无损转换。
            if conn.execute(
                "SELECT 1 FROM cart_items WHERE NOT ("
                "(typeof(quantity) = 'integer' AND quantity BETWEEN 1 AND 99) OR "
                "(typeof(quantity) = 'text' AND instr(quantity, char(0)) = 0 "
                "AND (quantity GLOB '[1-9]' OR quantity GLOB '[1-9][0-9]'))"
                ") LIMIT 1"
            ).fetchone() is not None:
                raise sqlite3.IntegrityError("购物车条目数量必须为 1 至 99 的整数，无法无损迁移")
            # 防止新表为旧记录的 NULL 主键自动分配新编号。
            if conn.execute("SELECT 1 FROM cart_items WHERE id IS NULL LIMIT 1").fetchone() is not None:
                raise sqlite3.IntegrityError("购物车条目缺少 ID，无法无损迁移")
            conn.execute(
                "CREATE TABLE wp3_cart_items_migration ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL REFERENCES users(id), "
                "store_id INTEGER NOT NULL REFERENCES merchants(id), "
                "dish_id INTEGER NOT NULL REFERENCES dishes(id), spec TEXT NOT NULL, "
                "quantity INTEGER NOT NULL, "
                "created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')), "
                "UNIQUE(user_id, store_id, dish_id, spec))"
            )
            if "spec" not in cart_columns:
                conn.execute("ALTER TABLE cart_items ADD COLUMN spec TEXT NOT NULL DEFAULT 'standard'")
            if "created_at" in cart_columns:
                conn.execute(
                    "INSERT INTO wp3_cart_items_migration "
                    "(id, user_id, store_id, dish_id, spec, quantity, created_at) "
                    "SELECT id, user_id, store_id, dish_id, COALESCE(spec, 'standard'), quantity, "
                    "COALESCE(created_at, strftime('%Y-%m-%dT%H:%M:%SZ', 'now')) FROM cart_items"
                )
            else:
                conn.execute(
                    "INSERT INTO wp3_cart_items_migration "
                    "(id, user_id, store_id, dish_id, spec, quantity) "
                    "SELECT id, user_id, store_id, dish_id, COALESCE(spec, 'standard'), quantity FROM cart_items"
                )
            # 外层事务可能延迟外键检查，在替换旧表前确认没有孤儿行。
            if conn.execute("PRAGMA foreign_key_check(wp3_cart_items_migration)").fetchone() is not None:
                raise sqlite3.IntegrityError("购物车条目引用的用户、店铺或菜品不存在，无法无损迁移")
            if conn.execute(
                "SELECT 1 FROM wp3_cart_items_migration AS c JOIN dishes AS d ON d.id = c.dish_id "
                "WHERE c.store_id IS NOT d.store_id "
                "UNION ALL SELECT 1 FROM wp3_cart_items_migration "
                "GROUP BY user_id HAVING COUNT(DISTINCT store_id) > 1 LIMIT 1"
            ).fetchone() is not None:
                raise sqlite3.IntegrityError("同一用户的购物车跨店或菜品归属与店铺不符，无法无损迁移")
            with _preserve_table_state(conn, "cart_items", "wp3_cart_items_migration"):
                conn.execute("DROP TABLE cart_items")
                conn.execute("ALTER TABLE wp3_cart_items_migration RENAME TO cart_items")

        if not _categories_ready(conn):
            conn.execute("DROP TRIGGER IF EXISTS wp3_categories_enabled_insert")
            conn.execute("DROP TRIGGER IF EXISTS wp3_categories_enabled_update")
            _migrate_category_columns(conn)
            for statement in _CATEGORY_TRIGGERS:
                conn.execute(statement)

        if rebuild_items:
            _migrate_order_items(conn)
            history = _historical_order_items(conn)
        if rebuild_items or history:
            _check_order_item_links(conn)
        if not _audit_detail_ready(conn):
            _migrate_audit_detail(conn)

        if not _payments_ready(conn):
            payment_columns = _column_defaults(conn, "payments")
            original = {
                "has_user": "user_id" in payment_columns,
                "has_result": "result" in payment_columns,
                "has_status": "status" in payment_columns,
            }
            # 先记录原始列集合，再补齐固定查询所需的列，不更新原表记录。
            if not original["has_user"]:
                conn.execute("ALTER TABLE payments ADD COLUMN user_id INTEGER")
            if not original["has_result"]:
                conn.execute("ALTER TABLE payments ADD COLUMN result TEXT")
            if not original["has_status"]:
                conn.execute("ALTER TABLE payments ADD COLUMN status TEXT")
            if "payment_no" not in payment_columns:
                conn.execute("ALTER TABLE payments ADD COLUMN payment_no TEXT")
            conn.execute(
                "CREATE TABLE wp3_payments_migration ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER NOT NULL REFERENCES orders(id), "
                "user_id INTEGER NOT NULL REFERENCES users(id), amount INTEGER NOT NULL, "
                "payment_no TEXT NOT NULL UNIQUE, idempotency_key TEXT NOT NULL UNIQUE, "
                "result TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
            )
            # 仅缺列时推断归属、结果或状态。已有状态原样复制，包括由目标表拒绝的 NULL。
            copied = conn.execute(
                "INSERT INTO wp3_payments_migration "
                "(id, order_id, user_id, amount, payment_no, idempotency_key, result, status, "
                "created_at, updated_at) "
                "SELECT p.id, p.order_id, CASE WHEN :has_user THEN p.user_id ELSE o.user_id END, "
                "p.amount, COALESCE(p.payment_no, 'LEGACY-' || p.id), p.idempotency_key, "
                "CASE WHEN :has_result THEN p.result "
                "WHEN p.status COLLATE BINARY = 'failed' THEN 'failed' "
                "WHEN p.status COLLATE BINARY IN ('success', 'refunded') THEN 'success' END, "
                "CASE WHEN :has_status THEN p.status "
                "WHEN p.result COLLATE BINARY = 'failed' THEN 'failed' "
                "WHEN p.result COLLATE BINARY = 'success' THEN CASE "
                "WHEN o.status COLLATE BINARY = 'cancelled' THEN 'refunded' "
                "WHEN o.status COLLATE BINARY IN ('pending_accept', 'accepted', 'delivering', 'completed') "
                "THEN 'success' END END, p.created_at, p.updated_at "
                "FROM payments AS p LEFT JOIN orders AS o ON o.id = p.order_id",
                original,
            )
            if copied.rowcount != conn.execute("SELECT COUNT(*) FROM payments").fetchone()[0]:
                raise sqlite3.IntegrityError("支付记录迁移前后行数不一致")
            # 先完成目标表的约束检查，再逐项核对原有支付字段，避免掩盖原生 NOT NULL 错误。
            if conn.execute(
                "SELECT 1 FROM payments AS p LEFT JOIN wp3_payments_migration AS m ON m.id = p.id "
                "WHERE m.id IS NULL OR typeof(p.id) <> 'integer' OR typeof(p.amount) <> 'integer' "
                "OR m.amount IS NOT p.amount OR typeof(m.payment_no) <> 'text' "
                "OR m.payment_no IS NOT COALESCE(p.payment_no, 'LEGACY-' || p.id) "
                "OR (p.payment_no IS NOT NULL AND typeof(p.payment_no) <> 'text') "
                "OR typeof(p.order_id) <> 'integer' OR m.order_id IS NOT p.order_id "
                "OR typeof(p.idempotency_key) <> 'text' OR m.idempotency_key IS NOT p.idempotency_key "
                "OR typeof(p.created_at) <> 'text' OR typeof(p.updated_at) <> 'text' "
                "OR m.created_at IS NOT p.created_at OR m.updated_at IS NOT p.updated_at "
                "OR (:has_user AND (typeof(p.user_id) <> 'integer' OR m.user_id IS NOT p.user_id)) "
                "OR (:has_result AND m.result IS NOT p.result) "
                "OR (:has_status AND m.status IS NOT p.status) LIMIT 1",
                original,
            ).fetchone() is not None:
                raise sqlite3.IntegrityError("支付记录的主键、金额、业务键或历史字段无法无损迁移")
            # 退款保留原成功结果。同一订单只能存在一笔成功支付，失败重试可有多笔。
            if conn.execute(
                "SELECT 1 FROM wp3_payments_migration AS m LEFT JOIN orders AS o ON o.id = m.order_id "
                "WHERE m.user_id IS NOT o.user_id "
                "OR typeof(m.amount) <> 'integer' OR m.amount < 0 "
                "OR typeof(o.total_amount) <> 'integer' OR o.total_amount < 0 "
                "OR m.amount IS NOT o.total_amount OR m.status IS NOT CASE "
                "WHEN m.result = 'failed' THEN 'failed' "
                "WHEN m.result = 'success' AND o.status COLLATE BINARY = 'cancelled' THEN 'refunded' "
                "WHEN m.result = 'success' AND o.status COLLATE BINARY "
                "IN ('pending_accept', 'accepted', 'delivering', 'completed') THEN 'success' END "
                "UNION ALL SELECT 1 FROM wp3_payments_migration WHERE result = 'success' "
                "GROUP BY order_id HAVING COUNT(*) > 1 LIMIT 1"
            ).fetchone() is not None:
                raise sqlite3.IntegrityError("支付归属、金额、状态或成功记录数量与订单不符，无法无损迁移")
            if conn.execute("PRAGMA foreign_key_check(wp3_payments_migration)").fetchone() is not None:
                raise sqlite3.IntegrityError("支付记录引用的订单或用户不存在，无法无损迁移")
            with _preserve_table_state(conn, "payments", "wp3_payments_migration"):
                conn.execute("DROP TABLE payments")
                conn.execute("ALTER TABLE wp3_payments_migration RENAME TO payments")

        # 先沿用各子表的专项迁移及原生约束检查，再核对剩余缺列。
        missing_columns = _missing_columns(conn)
        unsupported = missing_columns - {("orders", "pay_expire_at")}
        if unsupported:
            fields = ", ".join(f"{table}.{column}" for table, column in sorted(unsupported))
            raise sqlite3.IntegrityError(f"缺少无法无损恢复的必需列 {fields}")
        if ("orders", "pay_expire_at") in missing_columns:
            _migrate_order_expiry(conn)

        expiry = _expiry_needs_guards(conn)
        if expiry is None:
            raise sqlite3.IntegrityError("订单支付期限列的类型、非空约束或默认值不符合要求")
        if expiry and conn.execute(
            "SELECT 1 FROM orders WHERE pay_expire_at IS NULL OR length(pay_expire_at) = 0 LIMIT 1"
        ).fetchone() is not None:
            raise sqlite3.IntegrityError("已有订单缺少有效支付期限，无法无损恢复")
        for statement in _order_trigger_repairs(conn, expiry=expiry, history=history):
            conn.execute(statement)
        for statement in _index_repairs(conn):
            conn.execute(statement)
        if not _schema_ready(conn):
            raise sqlite3.DatabaseError("迁移后数据库结构仍未就绪，已中止迁移")
        if history:
            versioned = "wp3_seed_state" in tables and conn.execute(
                "SELECT 1 FROM wp3_seed_state WHERE name = ?", (_DISH_SEED_VERSION,)
            ).fetchone() is not None
            floor, _ = _dish_insert_plan(conn, 0 if versioned else None)[0]
            _advance_dish_sequence(conn, floor)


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
        # SQLite 中断写入时可能已回滚整个事务，此时保存点也已失效。
        if not conn.in_transaction:
            raise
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


# 原始空库按账号和门店各自的声明顺序分配编号，仅用于核验旧库归属。
_ORIGINAL_MERCHANT_BINDINGS = {
    username: (tuple(_SEED_ROLES).index(username) + 1, store_id)
    for store_id, username in enumerate(_SEED_STORES, 1)
}


# 原七道菜在 V1.2 全量目录中的位置，V1.1 则依次占用编号 1 至 7。
_LEGACY_DISH_POSITIONS = (1, 2, 3, 7, 8, 9, 13)


class _DishSeedSource(NamedTuple):
    flags: set[str]
    high_water: int
    bindings: dict[str, tuple[int, int]]


def _dish_seed_source(conn: sqlite3.Connection) -> _DishSeedSource:
    """在补建账号、门店和菜品之前，只读核实原版整批及其稳定归属。"""
    flags = {row[0] for row in conn.execute("SELECT name FROM wp3_seed_state")}
    if _DISH_SEED_VERSION in flags:
        return _DishSeedSource(flags, 0, {})
    sequence, last_id = _dish_counters(conn)
    if sequence > last_id and conn.execute(
        "SELECT 1 FROM order_items WHERE dish_id = ? LIMIT 1", (sequence,)
    ).fetchone() is not None:
        # 旧迁移可能已把孤立历史菜号写入序列，该水位不能证明种子批次曾经写完。
        sequence = last_id
    unconfirmed = _DishSeedSource(flags, max(sequence, last_id), {})
    batch_size = len(_SEED_DISHES)
    if (
        "dishes" not in flags or sequence < batch_size
        or any(str(flag).startswith("owner:") for flag in flags)
    ):
        return unconfirmed

    # 直接核对原始账号顺序、角色和用户与门店的绑定，不依赖可编辑的店名及介绍。
    expected = [
        (user_id, username, role, _ORIGINAL_MERCHANT_BINDINGS.get(username, (0, 0))[1])
        for user_id, (username, role) in enumerate(_SEED_ROLES.items(), 1)
    ]
    accounts = conn.execute(
        "SELECT u.id, u.username, u.role, COALESCE(m.id, 0) FROM users AS u "
        "LEFT JOIN merchants AS m ON m.user_id = u.id WHERE u.id BETWEEN 1 AND ? ORDER BY u.id",
        (len(expected),),
    )
    if list(map(tuple, accounts)) != expected:
        return unconfirmed

    live: dict[int, int] = {}
    evidence: set[int] = set()
    previous_time = None
    for pos, store_id, name, spec, created_at in conn.execute(
        "SELECT id, store_id, name, spec, julianday(created_at) FROM dishes "
        "WHERE id BETWEEN 1 AND ? ORDER BY id", (batch_size,)
    ):
        dish = _SEED_DISHES[pos - 1]
        if store_id != _ORIGINAL_MERCHANT_BINDINGS[str(dish["store"])][1]:
            return unconfirmed
        # 原版逐条取时，UTC 顺序允许跨秒和不同时区。展示字段的修改不否决原位归属。
        if created_at is None or (previous_time is not None and created_at < previous_time):
            return unconfirmed
        previous_time = created_at
        live[pos] = store_id
        if (name, spec) == (dish["name"], dish.get("spec", "standard")):
            evidence.add(pos)

    for action, pos, actor_id, actor_role in conn.execute(
        "SELECT action, CAST(target_id AS INTEGER), actor_user_id, actor_role FROM audit_logs "
        "WHERE result = 'success' AND ((target_type = 'merchant' AND action = 'merchant.create' "
        "AND CAST(target_id AS INTEGER) BETWEEN 1 AND ?) OR (target_type = 'dish' "
        "AND action IN ('merchant.dish.create', 'merchant.dish.update', 'merchant.dish.delete') "
        "AND CAST(target_id AS INTEGER) BETWEEN 1 AND ?))",
        (len(_SEED_STORES), batch_size),
    ):
        if action in ("merchant.create", "merchant.dish.create"):
            return unconfirmed
        username = str(_SEED_DISHES[pos - 1]["store"])
        if actor_role != "merchant" or actor_id != _ORIGINAL_MERCHANT_BINDINGS[username][0]:
            return unconfirmed
        if action == "merchant.dish.delete" or pos in live:
            evidence.add(pos)

    # 原七道的移位、旧店穿插增量和扩展店跨店连续布局共同佐证同一批次。
    # 空号、单个尾项及自建菜不能独立证明整批，也无需每家扩展店都留有菜品。
    boundary = _LEGACY_DISH_POSITIONS[-1]
    shifted = any(
        old_pos != pos and pos in live and pos in evidence
        for old_pos, pos in enumerate(_LEGACY_DISH_POSITIONS, 1)
    )
    interleaved = any(pos < boundary and pos not in _LEGACY_DISH_POSITIONS for pos in evidence)
    expanded = {live[pos] for pos in evidence if pos > boundary and pos in live}
    continuation = any(
        store_id in expanded and live.get(pos + 1) in expanded and live.get(pos + 1) != store_id
        for pos, store_id in live.items() if pos > boundary
    )
    if not shifted or not continuation:
        return unconfirmed
    if not interleaved and not set(_LEGACY_DISH_POSITIONS).issubset(evidence):
        return unconfirmed
    return _DishSeedSource(flags, unconfirmed.high_water, dict(_ORIGINAL_MERCHANT_BINDINGS))


def _has_original_store_dishes(conn: sqlite3.Connection, username: str, store_id: int) -> bool:
    """整批归属未确认时，单独核实该店完整的原位业务键，排除自建菜。"""
    original = {
        (pos, dish["name"], dish.get("spec", "standard"))
        for pos, dish in enumerate(_SEED_DISHES, 1) if dish["store"] == username
    }
    rows = conn.execute(
        "SELECT d.id, d.name, d.spec FROM dishes AS d "
        "WHERE d.store_id = ? AND d.id BETWEEN 1 AND ? "
        "AND NOT EXISTS (SELECT 1 FROM audit_logs AS a "
        "WHERE a.target_type = 'dish' AND a.action = 'merchant.dish.create' "
        "AND a.result = 'success' AND CAST(a.target_id AS INTEGER) = d.id)",
        (store_id, len(_SEED_DISHES)),
    )
    return bool(original) and original.issubset(map(tuple, rows))


def _seed_user(
    conn: sqlite3.Connection, username: str, initialized: bool, *, create: bool = True,
    source: _DishSeedSource | None = None,
) -> tuple[int, int]:
    """核对旧账号角色及门店归属。只读模式未命中时返回 (0, 0)。"""
    if initialized and source is None:
        source = _dish_seed_source(conn)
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
                or (source is not None and source.bindings.get(username) == (row["id"], store_id))
                or (
                    initialized and (row["id"], store_id) == _ORIGINAL_MERCHANT_BINDINGS[username]
                    and _has_original_store_dishes(conn, username, store_id)
                )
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


def _seed_merchants(
    conn: sqlite3.Connection, *, initialized: bool = False, source: _DishSeedSource | None = None,
) -> dict[str, int]:
    """按原顺序初始化管理员、顾客及商家，持久登记已验证的归属。"""
    if initialized and source is None:
        source = _dish_seed_source(conn)
    owners = _seed_owners(conn)
    for username in _SEED_ROLES:
        if username in owners:
            continue
        user_id, store_id = _seed_user(conn, username, initialized, source=source)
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


def _pending_dish_seeds(
    conn: sqlite3.Connection, *, source: _DishSeedSource | None = None,
) -> tuple[dict[str, object], ...] | None:
    """在补建门店前识别旧库。空批次仅登记版本，None 表示已完成迁移。"""
    if source is None:
        source = _dish_seed_source(conn)
    flags = source.flags
    if _DISH_SEED_VERSION in flags:
        return None
    high_water = source.high_water
    if "dishes" not in flags and high_water == 0:
        return _SEED_DISHES

    # 原七道保持旧版顺序，已有 owner 的导入布局继续按业务键及审计逐项核实。
    legacy = tuple(_SEED_DISHES[pos - 1] for pos in _LEGACY_DISH_POSITIONS)
    additions = tuple(dish for dish in _SEED_DISHES if dish not in legacy)
    batch_size = len(_SEED_DISHES)
    store_ids = _seed_owners(conn)
    for username in _SEED_STORES:
        if username not in store_ids:
            binding = _seed_user(conn, username, initialized=True, create=False, source=source)
            store_ids[username] = binding[1]
    if source.bindings and all(
        store_ids[username] == binding[1] for username, binding in source.bindings.items()
    ):
        return ()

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
    history = _historical_order_items(conn)
    if not dishes and not history:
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
    statement = (
        "INSERT INTO dishes (store_id, category_id, name, price, description, spec, on_sale, "
        "created_at, updated_at) SELECT ?, ?, ?, ?, ?, ?, ?, ?, ? "
        "WHERE NOT EXISTS ("
        "SELECT 1 FROM dishes WHERE store_id = ? AND name = ? AND spec = ?)"
    )
    if not history:
        return conn.executemany(statement, rows).rowcount

    # 只为实际缺失的业务键分配编号，先核实全部区间，再按保留号分段自动插入。
    rows = [
        row for row in rows if conn.execute(
            "SELECT 1 FROM dishes WHERE store_id = ? AND name = ? AND spec = ? LIMIT 1",
            row[-3:],
        ).fetchone() is None
    ]
    inserted = 0
    for floor, count in _dish_insert_plan(conn, len(rows)):
        _advance_dish_sequence(conn, floor)
        if count:
            cursor = conn.executemany(statement, rows[inserted:inserted + count])
            if cursor.rowcount != count:
                raise sqlite3.IntegrityError("历史菜号预留期间补种数量不一致，已中止迁移")
            inserted += count
    return inserted


def init_db(conn: sqlite3.Connection) -> dict[str, int]:
    """幂等建表并写入种子数据，多次调用不翻倍。

    返回各表行数统计，便于启动日志与测试断言。
    """
    with transaction(conn):
        init_schema(conn)
        conn.execute("CREATE TABLE IF NOT EXISTS wp3_seed_state (name TEXT PRIMARY KEY)")
        # 补建任何种子前固定来源证据，账号只读核验和实际登记使用同一份归属。
        source = _dish_seed_source(conn)
        pending_dishes = _pending_dish_seeds(conn, source=source)
        category_ids = _seed_category_ids(conn)
        store_ids = _seed_merchants(conn, initialized=pending_dishes != _SEED_DISHES, source=source)
        if pending_dishes is not None:
            if pending_dishes and _historical_order_items(conn):
                # 旧库未登记种子版本时，同店历史孤立快照也能证明该业务键曾经存在。
                deleted_keys = {tuple(row) for row in conn.execute(
                    "SELECT DISTINCT o.store_id, i.dish_name, i.spec FROM order_items AS i "
                    "JOIN orders AS o ON o.id = i.order_id LEFT JOIN dishes AS d ON d.id = i.dish_id "
                    "WHERE d.id IS NULL"
                )}
                pending_dishes = tuple(
                    dish for dish in pending_dishes
                    if (store_ids[str(dish["store"])], dish["name"], dish.get("spec", "standard")) not in deleted_keys
                )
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
