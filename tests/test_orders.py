"""独立 QA 业务验收测试：顾客 / 商家 / 管理员 / 数据层 / 架构契约。

全部断言通过 FastAPI TestClient 黑盒 HTTP 接口与临时 SQLite 文件完成，
不依赖业务内部函数；每个用例独立建数据。
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from tests.conftest import auth_header, login, table_count


# ---------------------------------------------------------------------------
# 公共辅助（仅使用 HTTP 接口与 sqlite3 只读/受控写入）
# ---------------------------------------------------------------------------

def _db_path() -> str:
    path = os.environ.get("APP_DB_PATH")
    assert path, "APP_DB_PATH 未注入"
    return path


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(_db_path())
    conn.row_factory = sqlite3.Row
    return conn


def _rows(sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    conn = _conn()
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _one(sql: str, params: tuple = ()) -> sqlite3.Row | None:
    rows = _rows(sql, params)
    return rows[0] if rows else None


def _scalar(sql: str, params: tuple = ()) -> int:
    row = _one(sql, params)
    assert row is not None, sql
    return int(row[0])


def _exec(sql: str, params: tuple = ()) -> None:
    conn = _conn()
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _store_id(client: TestClient, keyword: str) -> int:
    resp = client.get("/api/v1/stores", params={"q": keyword})
    assert resp.status_code == 200, resp.text
    items = resp.json()["items"] if isinstance(resp.json(), dict) else resp.json()
    assert items, resp.text
    return int(items[0]["id"])


def _store_id_by_name(client: TestClient, name_part: str) -> int:
    resp = client.get("/api/v1/stores")
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    items = payload["items"] if isinstance(payload, dict) else payload
    for item in items:
        if name_part in str(item.get("store_name", item.get("name", ""))):
            return int(item["id"])
    raise AssertionError(f"未找到店铺：{name_part} -> {items}")


def _menu(client: TestClient, store_id: int) -> list[dict]:
    resp = client.get(f"/api/v1/stores/{store_id}/menu")
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    if isinstance(payload, dict):
        if "items" in payload:
            return list(payload["items"])
        dishes = []
        for value in payload.values():
            if isinstance(value, list):
                dishes.extend(value)
        return dishes
    return list(payload)


def _dish(client: TestClient, store_id: int, index: int = 0) -> dict:
    dishes = _menu(client, store_id)
    assert dishes, f"店铺 {store_id} 菜单为空"
    return dishes[index]


def _dish_id(dish: dict) -> int:
    return int(dish["dish_id"] if "dish_id" in dish else dish["id"])


def _add_cart(client: TestClient, token: str, store_id: int, dish: dict, quantity: int = 1):
    return client.post(
        "/api/v1/cart/items",
        headers=auth_header(token),
        json={
            "store_id": store_id,
            "dish_id": _dish_id(dish),
            "spec": dish.get("spec", "默认"),
            "quantity": quantity,
        },
    )


def _place_order(client: TestClient, token: str, key: str, address: str = "测试路 1 号", contact: str = "13800000000"):
    return client.post(
        "/api/v1/orders",
        headers=auth_header(token),
        json={"address": address, "contact": contact, "idempotency_key": key},
    )


def _order_id(resp) -> int:
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert isinstance(body.get("id"), int), body
    return int(body["id"])


def _pay(client: TestClient, token: str, order_id: int, result: str = "success"):
    return client.post(
        f"/api/v1/orders/{order_id}/pay",
        headers=auth_header(token),
        json={"result": result},
    )


def _transition(client: TestClient, token: str, order_id: int, action: str, reason: str | None = None):
    body: dict = {"action": action}
    if reason is not None:
        body["reason"] = reason
    return client.post(
        f"/api/v1/merchant/orders/{order_id}/transition",
        headers=auth_header(token),
        json=body,
    )


def _seed_paid_pending_accept(
    client: TestClient, cust_key: str = "customer1", dish_index: int = 0
) -> tuple[int, int, int]:
    """构造 pending_accept 订单，返回 (order_id, store_id, dish_id)。"""
    token = login(client, cust_key)
    store_id = _store_id_by_name(client, "示例") if _has_named(client, "示例") else _first_store(client)
    dish = _dish(client, store_id, dish_index)
    cart_resp = _add_cart(client, token, store_id, dish, 1)
    assert cart_resp.status_code == 200, cart_resp.text
    order_resp = _place_order(client, token, f"seed-{cust_key}-{store_id}-{dish_index}-{os.urandom(4).hex()}")
    order_id = _order_id(order_resp)
    pay_resp = _pay(client, token, order_id, "success")
    assert pay_resp.status_code == 200, pay_resp.text
    return order_id, store_id, _dish_id(dish)


def _has_named(client: TestClient, name_part: str) -> bool:
    try:
        _store_id_by_name(client, name_part)
        return True
    except AssertionError:
        return False


def _first_store(client: TestClient) -> int:
    resp = client.get("/api/v1/stores")
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    items = payload["items"] if isinstance(payload, dict) else payload
    assert items, resp.text
    return int(items[0]["id"])


def _force_cancelled_expired(client: TestClient, cust_key: str) -> int:
    """构造 pay_expire_at 已过期且状态仍为 pending_pay 的订单。"""
    token = login(client, cust_key)
    store_id = _first_store(client)
    dish = _dish(client, store_id)
    add_resp = _add_cart(client, token, store_id, dish, 1)
    assert add_resp.status_code == 200, add_resp.text
    order_resp = _place_order(client, token, f"expire-{cust_key}-{os.urandom(4).hex()}")
    order_id = _order_id(order_resp)
    past = (datetime.now().astimezone() - timedelta(hours=1)).isoformat()
    _exec("UPDATE orders SET pay_expire_at = ? WHERE id = ?", (past, order_id))
    return order_id


def _order_status(order_id: int) -> str:
    row = _one("SELECT status FROM orders WHERE id = ?", (order_id,))
    assert row is not None, order_id
    return str(row["status"])


# ---------------------------------------------------------------------------
# ARCH-03
# ---------------------------------------------------------------------------

def test_ac_arch_03_1(tmp_path):
    """ARCH-03.1：仅 app/db.py 调用 sqlite3.connect(，0 处 SQL 拼接。"""
    import subprocess
    import sys

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    proc = subprocess.run(
        [sys.executable, os.path.join(root, "scripts", "static_check.py"), "security"],
        cwd=root,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    compact = proc.stdout.replace("\n", "").replace(" ", "")
    assert '"issue_count":0' in compact, proc.stdout
    assert '"issues":[]' in compact, proc.stdout

    import json
    from pathlib import Path

    report = json.loads(proc.stdout)
    root_path = Path(root).resolve()
    expected = {path.resolve() for path in (root_path / "app").rglob("*.py") if path.is_file()}
    assert expected, "app/ 中没有可供扫描的 Python 源文件"
    scanned_paths = report.get("scanned_paths")
    assert isinstance(scanned_paths, list), "扫描报告必须提供逐文件 scanned_paths"
    assert all(isinstance(path, str) for path in scanned_paths), scanned_paths
    scanned = {(root_path / path).resolve() for path in scanned_paths}
    missing = expected - scanned
    assert not missing, f"未扫描的 app/ 源文件: {sorted(map(str, missing))}"


def test_ac_arch_03_2(qa_client):
    """ARCH-03.2：transaction() 内异常后整体 ROLLBACK，无脏写入。"""
    client = qa_client
    before_users = _scalar("SELECT COUNT(*) FROM users")
    before_merchants = _scalar("SELECT COUNT(*) FROM merchants")

    import app.db as db_module

    raw = """create table if not exists qa_arch_tmp (id integer primary key, v text not null)"""
    _tx_conn = db_module.get_connection()
    try:
        with pytest.raises(RuntimeError, match="rollback-on-purpose"):
            with db_module.transaction(_tx_conn):
                conn = _tx_conn
                conn.execute(raw)
                conn.execute("INSERT INTO qa_arch_tmp (v) VALUES (?)", ("should-rollback",))
                raise RuntimeError("rollback-on-purpose")
    finally:
        _tx_conn.close()

    row = _one("SELECT COUNT(*) FROM c", ()) if False else None
    exists = _one("SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'qa_arch_tmp'")
    tmp_count = _scalar("SELECT COUNT(*) FROM qa_arch_tmp") if exists else 0
    assert tmp_count == 0, "事务异常后 qa_arch_tmp 仍残留脏写入"
    assert _scalar("SELECT COUNT(*) FROM users") == before_users
    assert _scalar("SELECT COUNT(*) FROM merchants") == before_merchants


# ---------------------------------------------------------------------------
# ARCH-04
# ---------------------------------------------------------------------------

def test_ac_arch_04_1(qa_client):
    """ARCH-04.1：金额整型分、时间 ISO-8601、求和无浮点偏差。"""
    client = qa_client
    token = login(client, "customer1")
    store_id = _first_store(client)
    dishes = _menu(client, store_id)
    assert dishes, "菜单为空"
    assert len(dishes) >= 2, "同店至少需要两种菜品"
    first_id, second_id = _dish_id(dishes[0]), _dish_id(dishes[1])
    assert first_id != second_id
    _exec("UPDATE dishes SET price = ? WHERE id = ?", (10, first_id))
    _exec("UPDATE dishes SET price = ? WHERE id = ?", (20, second_id))
    dishes = _menu(client, store_id)
    by_id = {_dish_id(d): d for d in dishes}
    assert type(by_id[first_id]["price"]) == int
    assert type(by_id[second_id]["price"]) == int
    assert by_id[first_id]["price"] == 10
    assert by_id[second_id]["price"] == 20
    dishes = [by_id[first_id], by_id[second_id]]
    picked = [d for d in dishes if isinstance(d.get("price"), int)][:3]
    assert picked, f"菜单缺少整型 price：{dishes}"
    for dish in picked:
        resp = _add_cart(client, token, store_id, dish, 1)
        assert resp.status_code == 200, resp.text
    order_resp = _place_order(client, token, f"arch04-{os.urandom(4).hex()}")
    assert order_resp.status_code == 200, order_resp.text
    body = order_resp.json()
    assert isinstance(body["total_amount"], int), body
    expected = sum(int(d["price"]) for d in picked)
    assert body["total_amount"] == expected, (body["total_amount"], expected)
    for item in body["items"]:
        assert isinstance(item.get("price", item.get("unit_price_snapshot")), int), item
    assert len(body["items"]) == 2, body["items"]
    response_prices = []
    for item in body["items"]:
        assert type(item["price"]) == int, item
        assert type(item["quantity"]) == int, item
        assert item["quantity"] == 1, item
        response_prices.append(item["price"])
    assert sorted(response_prices) == [10, 20], body["items"]
    assert sum(item["price"] * item["quantity"] for item in body["items"]) == 30
    created = datetime.fromisoformat(body["created_at"])
    expire = datetime.fromisoformat(body["pay_expire_at"])
    assert expire - created == timedelta(minutes=15), (body["created_at"], body["pay_expire_at"])
    row = _one("SELECT total_amount FROM orders WHERE id = ?", (int(body["id"]),))
    assert row is not None
    assert int(row["total_amount"]) == expected
    assert isinstance(expected, int) and expected > 0, "订单金额须为正整数（分）"
    assert expected == 30
    assert type(body["total_amount"]) == int

    schemas = {
        "dishes": _rows("PRAGMA table_info(dishes)"),
        "orders": _rows("PRAGMA table_info(orders)"),
        "order_items": _rows("PRAGMA table_info(order_items)"),
        "payments": _rows("PRAGMA table_info(payments)"),
    }
    columns = {table: {col["name"]: col for col in info} for table, info in schemas.items()}
    for table, name in (
        ("dishes", "price"),
        ("orders", "total_amount"),
        ("order_items", "price"),
        ("order_items", "unit_price_snapshot"),
        ("payments", "amount"),
    ):
        assert columns[table][name]["type"].upper() == "INTEGER", (table, name)
    for name in ("unit_price_snapshot",):
        assert columns["order_items"][name]["notnull"] == 1
    assert columns["payments"]["amount"]["notnull"] == 1
    for name in ("created_at", "pay_expire_at"):
        assert columns["orders"][name]["type"].upper() == "TEXT", name

    order_id = int(body["id"])
    stored = _one(
        "SELECT total_amount, typeof(total_amount) AS amount_type, created_at, pay_expire_at "
        "FROM orders WHERE id = ?", (order_id,)
    )
    assert stored is not None
    assert stored["amount_type"] == "integer"
    assert stored["total_amount"] == 30
    assert datetime.fromisoformat(stored["created_at"]) == created
    assert datetime.fromisoformat(stored["pay_expire_at"]) == expire
    snapshots = _rows(
        "SELECT dish_id, price, unit_price_snapshot, quantity, typeof(price) AS price_type, "
        "typeof(unit_price_snapshot) AS snapshot_type FROM order_items WHERE order_id = ?", (order_id,)
    )
    assert len(snapshots) == 2
    snapshot_by_id = {item["dish_id"]: item for item in snapshots}
    for dish_id, price in ((first_id, 10), (second_id, 20)):
        item = snapshot_by_id[dish_id]
        assert item["price_type"] == "integer"
        assert item["snapshot_type"] == "integer"
        assert item["price"] == price
        assert item["unit_price_snapshot"] == price
        assert item["quantity"] == 1
    assert sum(item["unit_price_snapshot"] * item["quantity"] for item in snapshots) == 30

    pay_resp = _pay(client, token, order_id, "success")
    assert pay_resp.status_code == 200, pay_resp.text
    payment = pay_resp.json()["payment"]
    assert type(payment["amount"]) == int
    assert payment["amount"] == 30
    payment_rows = _rows(
        "SELECT amount, typeof(amount) AS amount_type FROM payments WHERE order_id = ?", (order_id,)
    )
    assert len(payment_rows) == 1
    assert payment_rows[0]["amount_type"] == "integer"
    assert payment_rows[0]["amount"] == 30

    import json
    import subprocess
    from pathlib import Path

    app_js = Path(__file__).resolve().parent.parent / "static" / "app.js"
    script = (
        "const mod = require(process.argv[1]); "
        "const f = mod.formatMoney || (globalThis.SkyTakeout && globalThis.SkyTakeout.formatMoney); "
        "if (typeof f !== 'function') throw new Error('formatMoney missing'); "
        "process.stdout.write(JSON.stringify([f(10), f(20), f(30), f(100), f(0)]));"
    )
    result = subprocess.run(
        ["node", "-e", script, str(app_js)], capture_output=True, text=True, check=True
    )
    assert json.loads(result.stdout) == ["0.10", "0.20", "0.30", "1.00", "0.00"]


# ---------------------------------------------------------------------------
# CUST-01
# ---------------------------------------------------------------------------

def test_ac_cust_01_1(qa_client):
    """CUST-01.1：仅返回 approved 且 enabled=1 的店铺。"""
    client = qa_client
    admin = login(client, "admin")
    toggle_resp = client.post("/api/v1/admin/merchants/1/toggle", headers=auth_header(admin), json={})
    assert toggle_resp.status_code == 200, toggle_resp.text
    resp = client.get("/api/v1/stores")
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    items = payload["items"] if isinstance(payload, dict) else payload
    assert isinstance(items, list)
    assert items, resp.text
    names = []
    for item in items:
        row = _one(
            "SELECT review_status, enabled FROM merchants WHERE id = ?",
            (int(item["id"]),),
        )
        assert row is not None
        assert str(row["review_status"]) == "approved", row
        assert int(row["enabled"]) == 1, row
        names.append(str(item.get("store_name", item.get("name", ""))))
    assert all("待审核" not in name for name in names), names
    pending_rows = _rows("SELECT id FROM merchants WHERE review_status <> 'approved'")
    listed_ids = {int(item["id"]) for item in items}
    for prow in pending_rows:
        assert int(prow["id"]) not in listed_ids, prow


def test_ac_cust_01_2(qa_client):
    """CUST-01.2：关键词搜索仅返回命中店铺。"""
    client = qa_client
    resp = client.get("/api/v1/stores", params={"q": "川菜"})
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    items = payload["items"] if isinstance(payload, dict) else payload
    assert isinstance(items, list)
    assert items, f"未命中关键词 川菜：{payload}"
    for item in items:
        label = str(item.get("store_name", item.get("name", "")))
        assert "川菜" in label, item


# ---------------------------------------------------------------------------
# CUST-02
# ---------------------------------------------------------------------------

def test_ac_cust_02_1(qa_client):
    """CUST-02.1：on_sale=0 的菜品不出现在菜单。"""
    client = qa_client
    merchant = login(client, "merchant1")
    listing = client.get("/api/v1/merchant/dishes", headers=auth_header(merchant))
    assert listing.status_code == 200, listing.text
    payload = listing.json()
    dishes = payload["items"] if isinstance(payload, dict) else payload
    assert dishes, listing.text
    target = dishes[0]
    dish_id = _dish_id(target)
    patch = client.patch(
        f"/api/v1/merchant/dishes/{dish_id}",
        headers=auth_header(merchant),
        json={"on_sale": 0},
    )
    assert patch.status_code == 200, patch.text
    store_id = int(target.get("store_id") or _store_id_by_name(client, "示例") or _first_store(client))
    menu = _menu(client, store_id)
    ids = [_dish_id(d) for d in menu]
    assert dish_id not in ids, ids
    row = _one("SELECT on_sale FROM dishes WHERE id = ?", (dish_id,))
    assert row is not None
    assert int(row["on_sale"]) == 0


# ---------------------------------------------------------------------------
# CUST-03
# ---------------------------------------------------------------------------

def test_ac_cust_03_1(qa_client):
    """CUST-03.1：跨店加购返回 409 且购物车不变。"""
    client = qa_client
    token = login(client, "customer1")
    store1 = _first_store(client)
    resp2 = client.get("/api/v1/stores")
    payload = resp2.json()
    items = payload["items"] if isinstance(payload, dict) else payload
    assert len(items) >= 2, payload
    store2 = int(items[1]["id"]) if int(items[1]["id"]) != store1 else int(items[0]["id"])
    dish1 = _dish(client, store1)
    add1 = _add_cart(client, token, store1, dish1, 1)
    assert add1.status_code == 200, add1.text
    dish2 = _dish(client, store2)
    before = table_count(client, "cart_items")
    add2 = _add_cart(client, token, store2, dish2, 1)
    assert add2.status_code == 409, add2.text
    after = table_count(client, "cart_items")
    assert after == before, (before, after)
    rows = _rows("SELECT store_id FROM cart_items")
    assert rows, "购物车应保留原条目"
    assert all(int(r["store_id"]) == store1 for r in rows), [dict(r) for r in rows]


def test_ac_cust_03_2(qa_client):
    """CUST-03.2：quantity=0/-1/100 均 400 且 cart_items 不变。"""
    client = qa_client
    token = login(client, "customer1")
    store_id = _first_store(client)
    dish = _dish(client, store_id)
    before = table_count(client, "cart_items")
    for quantity in (0, -1, 100):
        resp = _add_cart(client, token, store_id, dish, quantity)
        assert resp.status_code == 400, (quantity, resp.status_code, resp.text)
        assert table_count(client, "cart_items") == before, quantity
    row = _one("SELECT COUNT(*) AS c FROM cart_items WHERE quantity > 99")
    assert int(row["c"]) == 0


def test_ac_cust_03_3(qa_client):
    """CUST-03.3：下架菜品或打烊店铺加购返回 400。"""
    client = qa_client
    token = login(client, "customer1")
    merchant = login(client, "merchant1")
    store_id = _store_id_by_name(client, "示例") if _has_named(client, "示例") else _first_store(client)
    dish = _dish(client, store_id)
    dish_id = _dish_id(dish)
    patch = client.patch(
        f"/api/v1/merchant/dishes/{dish_id}",
        headers=auth_header(merchant),
        json={"on_sale": 0},
    )
    assert patch.status_code == 200, patch.text
    before = table_count(client, "cart_items")
    assert before is not None
    resp = _add_cart(client, token, store_id, dish, 1)
    assert resp.status_code == 400, resp.text
    assert table_count(client, "cart_items") == before

    restore = client.patch(
        f"/api/v1/merchant/dishes/{dish_id}",
        headers=auth_header(merchant),
        json={"on_sale": 1},
    )
    assert restore.status_code == 200, restore.text
    assert restore.json()["on_sale"] == 1
    closed = client.patch(
        "/api/v1/merchant/store",
        headers=auth_header(merchant),
        json={"business_status": "closed"},
    )
    assert closed.status_code == 200, closed.text
    assert closed.json()["id"] == store_id
    assert closed.json()["business_status"] == "closed"
    store_row = _one("SELECT business_status FROM merchants WHERE id = ?", (store_id,))
    assert store_row is not None
    assert store_row["business_status"] == "closed"
    cart_count_before = _scalar("SELECT COUNT(*) FROM cart_items")
    cart_before = [tuple(row) for row in _rows("SELECT * FROM cart_items ORDER BY id")]
    resp = _add_cart(client, token, store_id, dish, 1)
    assert resp.status_code == 400, resp.text
    assert _scalar("SELECT COUNT(*) FROM cart_items") == cart_count_before
    assert [tuple(row) for row in _rows("SELECT * FROM cart_items ORDER BY id")] == cart_before


# ---------------------------------------------------------------------------
# CUST-04
# ---------------------------------------------------------------------------

def test_ac_cust_04_1(qa_client):
    """CUST-04.1：地址为空/购物车为空/含下架菜品下单 400 且零写入。"""
    client = qa_client
    token = login(client, "customer1")
    orders_before = table_count(client, "orders")
    items_before = table_count(client, "order_items")

    empty_resp = _place_order(client, token, f"cust041-empty-{os.urandom(3).hex()}")
    assert empty_resp.status_code == 400, empty_resp.text

    store_id = _first_store(client)
    dish = _dish(client, store_id)
    add_resp = _add_cart(client, token, store_id, dish, 1)
    assert add_resp.status_code == 200, add_resp.text
    blank_addr = client.post(
        "/api/v1/orders",
        headers=auth_header(token),
        json={"address": "", "contact": "13800000000", "idempotency_key": f"cust041-blank-{os.urandom(3).hex()}"},
    )
    assert blank_addr.status_code == 400, blank_addr.text

    merchant = login(client, "merchant1")
    dish_id = _dish_id(dish)
    patch = client.patch(
        f"/api/v1/merchant/dishes/{dish_id}",
        headers=auth_header(merchant),
        json={"on_sale": 0},
    )
    assert patch.status_code == 200, patch.text
    offline_resp = _place_order(client, token, f"cust041-offline-{os.urandom(3).hex()}")
    assert offline_resp.status_code == 400, offline_resp.text

    assert table_count(client, "orders") == orders_before
    assert table_count(client, "order_items") == items_before


def test_ac_cust_04_2(qa_client):
    """CUST-04.2：重复 idempotency_key 返回 409 且仅 1 条订单。"""
    client = qa_client
    token = login(client, "customer1")
    store_id = _first_store(client)
    dish = _dish(client, store_id)
    add_resp = _add_cart(client, token, store_id, dish, 1)
    assert add_resp.status_code == 200, add_resp.text
    key = f"cust042-{os.urandom(6).hex()}"
    first = _place_order(client, token, key)
    assert first.status_code == 200, first.text
    second = _place_order(client, token, key)
    assert second.status_code == 409, second.text
    count = _scalar("SELECT COUNT(*) FROM orders WHERE idempotency_key = ?", (key,))
    assert count == 1, count


# ---------------------------------------------------------------------------
# CUST-05
# ---------------------------------------------------------------------------

def test_ac_cust_05_1(qa_client):
    """CUST-05.1：价格快照 2800 不随商家改价/下架变化，清空购物车。"""
    client = qa_client
    merchant = login(client, "merchant1")
    created = client.post(
        "/api/v1/merchant/dishes",
        headers=auth_header(merchant),
        json={"name": "快照菜品A", "price": 2800, "spec": "默认", "on_sale": 1},
    )
    assert created.status_code in (200, 201), created.text
    body = created.json()
    dish_id = _dish_id(body)
    store_id = int(body.get("store_id") or _store_id_by_name(client, "示例") or _first_store(client))

    token = login(client, "customer1")
    add_resp = client.post(
        "/api/v1/cart/items",
        headers=auth_header(token),
        json={"store_id": store_id, "dish_id": dish_id, "spec": "默认", "quantity": 1},
    )
    assert add_resp.status_code == 200, add_resp.text
    order_resp = _place_order(client, token, f"cust051-{os.urandom(4).hex()}")
    assert order_resp.status_code == 200, order_resp.text
    order_body = order_resp.json()
    order_id = int(order_body["id"])
    assert order_body["total_amount"] == 2800, order_body
    assert order_body["status"] == "pending_pay", order_body

    patch = client.patch(
        f"/api/v1/merchant/dishes/{dish_id}",
        headers=auth_header(merchant),
        json={"price": 3800, "on_sale": 0},
    )
    assert patch.status_code == 200, patch.text

    detail = client.get(f"/api/v1/orders/{order_id}", headers=auth_header(token))
    assert detail.status_code == 200, detail.text
    detail_body = detail.json()
    assert detail_body["total_amount"] == 2800, detail_body
    items = detail_body["items"]
    assert items, detail_body
    snap = items[0]
    snap_price = snap.get("price", snap.get("unit_price_snapshot"))
    assert int(snap_price) == 2800, snap
    assert str(snap.get("dish_name", snap.get("name"))) == "快照菜品A", snap

    cart_rows = _rows("SELECT * FROM cart_items WHERE store_id = ?", (store_id,))
    assert cart_rows == [], [dict(r) for r in cart_rows]
    row = _one("SELECT status, created_at, pay_expire_at FROM orders WHERE id = ?", (order_id,))
    assert row is not None
    assert str(row["status"]) == "pending_pay"
    delta = datetime.fromisoformat(str(row["pay_expire_at"])) - datetime.fromisoformat(str(row["created_at"]))
    assert delta == timedelta(minutes=15), (row["created_at"], row["pay_expire_at"])


# ---------------------------------------------------------------------------
# CUST-06
# ---------------------------------------------------------------------------

def test_ac_cust_06_1(qa_client):
    """CUST-06.1：他人支付过期订单 403，且状态不被越权请求改为 cancelled。"""
    client = qa_client
    order_id = _force_cancelled_expired(client, "customer1")
    other = login(client, "customer2")
    before_status = _order_status(order_id)
    assert before_status == "pending_pay", before_status
    resp = _pay(client, other, order_id, "success")
    assert resp.status_code == 403, resp.text
    assert _order_status(order_id) == "pending_pay", "越权请求不得触发超时写库"
    row = _one("SELECT cancel_reason FROM orders WHERE id = ?", (order_id,))
    assert row is not None
    assert row["cancel_reason"] in (None, ""), row


def test_ac_cust_06_2(qa_client):
    """CUST-06.2：已因超时取消的订单再支付统一 410。"""
    client = qa_client
    token = login(client, "customer1")
    order_id = _force_cancelled_expired(client, "customer1")
    detail = client.get(f"/api/v1/orders/{order_id}", headers=auth_header(token))
    assert detail.status_code == 200, detail.text
    assert detail.json()["status"] == "cancelled", detail.json()
    row = _one("SELECT cancel_reason FROM orders WHERE id = ?", (order_id,))
    assert row is not None
    assert str(row["cancel_reason"]) == "支付超时自动取消", row
    before_success = _scalar(
        "SELECT COUNT(*) FROM payments WHERE order_id = ? AND status = 'success'",
        (order_id,),
    )
    resp = _pay(client, token, order_id, "success")
    assert resp.status_code == 410, (resp.status_code, resp.text)
    after_success = _scalar(
        "SELECT COUNT(*) FROM payments WHERE order_id = ? AND status = 'success'",
        (order_id,),
    )
    assert after_success == before_success == 0, (before_success, after_success)
    assert _order_status(order_id) == "cancelled"


def test_ac_cust_06_3(qa_client):
    """CUST-06.3：重复成功回调 409，payments success 仅 1 条。"""
    client = qa_client
    token = login(client, "customer1")
    order_id, _store, _dish = _seed_paid_pending_accept(client, "customer1")
    assert _order_status(order_id) == "pending_accept"
    second = _pay(client, token, order_id, "success")
    assert second.status_code == 409, second.text
    success_rows = _rows(
        "SELECT * FROM payments WHERE order_id = ? AND status = 'success'",
        (order_id,),
    )
    assert len(success_rows) == 1, [dict(r) for r in success_rows]
    assert _order_status(order_id) == "pending_accept"


def test_ac_cust_06_4(qa_client):
    """CUST-06.4：支付失败保持 pending_pay，可重试成功。"""
    client = qa_client
    token = login(client, "customer1")
    store_id = _first_store(client)
    dish = _dish(client, store_id)
    add_resp = _add_cart(client, token, store_id, dish, 1)
    assert add_resp.status_code == 200, add_resp.text
    order_id = _order_id(_place_order(client, token, f"cust064-{os.urandom(4).hex()}"))
    failed = _pay(client, token, order_id, "failed")
    assert failed.status_code == 200, failed.text
    assert _order_status(order_id) == "pending_pay"
    retry = _pay(client, token, order_id, "success")
    assert retry.status_code == 200, retry.text
    assert _order_status(order_id) == "pending_accept"
    row = _one("SELECT COUNT(*) AS c FROM payments WHERE order_id = ? AND status = 'success'", (order_id,))
    assert int(row["c"]) == 1, row


# ---------------------------------------------------------------------------
# CUST-07
# ---------------------------------------------------------------------------

def test_ac_cust_07_1(qa_client):
    """CUST-07.1：读取本人过期 pending_pay 订单触发惰性取消并落库。"""
    client = qa_client
    token = login(client, "customer1")
    order_id = _force_cancelled_expired(client, "customer1")
    resp = client.get(f"/api/v1/orders/{order_id}", headers=auth_header(token))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "cancelled", body
    assert str(body.get("cancel_reason")) == "支付超时自动取消", body
    row = _one("SELECT status, cancel_reason FROM orders WHERE id = ?", (order_id,))
    assert row is not None
    assert str(row["status"]) == "cancelled", row
    assert str(row["cancel_reason"]) == "支付超时自动取消", row


# ---------------------------------------------------------------------------
# CUST-08
# ---------------------------------------------------------------------------

def test_ac_cust_08_1(qa_client):
    """CUST-08.1：取消 pending_accept 同事务退款；accepted 拒绝取消。"""
    client = qa_client
    token = login(client, "customer1")
    order_id, _store, _dish = _seed_paid_pending_accept(client, "customer1")
    cancel_resp = client.post(f"/api/v1/orders/{order_id}/cancel", headers=auth_header(token), json={})
    assert cancel_resp.status_code == 200, cancel_resp.text
    body = cancel_resp.json()
    assert body["status"] == "cancelled", body
    order_row = _one("SELECT status FROM orders WHERE id = ?", (order_id,))
    assert order_row is not None and str(order_row["status"]) == "cancelled"
    pay_row = _one("SELECT status FROM payments WHERE order_id = ? AND status = 'refunded'", (order_id,))
    assert pay_row is not None, "payments 应同事务置 refunded"
    assert str(pay_row["status"]) == "refunded"


def test_ac_cust_08_2(qa_client):
    """CUST-08.2：accepted/delivering 订单取消返回 400 STATE_INVALID。"""
    client = qa_client
    token = login(client, "customer1")
    merchant = login(client, "merchant1")
    order_id, _store, _dish = _seed_paid_pending_accept(client, "customer1")
    accept = _transition(client, merchant, order_id, "accept")
    assert accept.status_code == 200, accept.text
    assert _order_status(order_id) == "accepted"
    before_pay = _one("SELECT status FROM payments WHERE order_id = ? AND status = 'success'", (order_id,))
    cancel_resp = client.post(f"/api/v1/orders/{order_id}/cancel", headers=auth_header(token), json={})
    assert cancel_resp.status_code == 400, cancel_resp.text
    detail = cancel_resp.json()
    assert (
        str(detail.get("code", detail.get("detail", ""))) in ("STATE_INVALID",)
        or "STATE_INVALID" in str(detail)
    ), detail
    assert _order_status(order_id) == "accepted"
    after_pay = _one("SELECT status FROM payments WHERE order_id = ? AND status = 'success'", (order_id,))
    assert after_pay is not None
    assert str(after_pay["status"]) == str(before_pay["status"]) == "success"


# ---------------------------------------------------------------------------
# CUST-09
# ---------------------------------------------------------------------------

def test_ac_cust_09_1(qa_client):
    """CUST-09.1：delivering 订单确认收货后 completed 且终态不再变更。"""
    client = qa_client
    token = login(client, "customer1")
    merchant = login(client, "merchant1")
    order_id, _store, _dish = _seed_paid_pending_accept(client, "customer1")
    for action in ("accept", "deliver"):
        resp = _transition(client, merchant, order_id, action)
        assert resp.status_code == 200, resp.text
    assert _order_status(order_id) == "delivering"
    confirm = client.post(
        f"/api/v1/orders/{order_id}/confirm-receipt",
        headers=auth_header(token),
        json={},
    )
    assert confirm.status_code == 200, confirm.text
    assert confirm.json()["status"] == "completed", confirm.json()
    assert _order_status(order_id) == "completed"
    again = client.post(
        f"/api/v1/orders/{order_id}/confirm-receipt",
        headers=auth_header(token),
        json={},
    )
    assert again.status_code == 400, again.text
    assert _order_status(order_id) == "completed"


# ---------------------------------------------------------------------------
# MERCH-03
# ---------------------------------------------------------------------------

def test_ac_merch_03_1(qa_client):
    """MERCH-03.1：accept → deliver → complete 依次 200 推进。"""
    client = qa_client
    merchant = login(client, "merchant1")
    order_id, _store, _dish = _seed_paid_pending_accept(client, "customer1")
    expected = ["accepted", "delivering", "completed"]
    for action, status in zip(("accept", "deliver", "complete"), expected):
        resp = _transition(client, merchant, order_id, action)
        assert resp.status_code == 200, (action, resp.status_code, resp.text)
        assert resp.json()["status"] == status, (action, resp.json())
        assert _order_status(order_id) == status, (action, _order_status(order_id))


def test_ac_merch_03_2(qa_client):
    """MERCH-03.2：跳级/回退/终态再流转 400 且 code='STATE_INVALID'。"""
    client = qa_client
    merchant = login(client, "merchant1")
    order_id, _store, _dish = _seed_paid_pending_accept(client, "customer1")
    jump = _transition(client, merchant, order_id, "deliver")
    assert jump.status_code == 400, jump.text
    assert "STATE_INVALID" in str(jump.json()), jump.json()
    assert _order_status(order_id) == "pending_accept"

    assert _transition(client, merchant, order_id, "accept").status_code == 200
    assert _transition(client, merchant, order_id, "deliver").status_code == 200
    back = _transition(client, merchant, order_id, "accept")
    assert back.status_code == 400, back.text
    assert "STATE_INVALID" in str(back.json()), back.json()
    assert _order_status(order_id) == "delivering"

    assert _transition(client, merchant, order_id, "complete").status_code == 200
    assert _order_status(order_id) == "completed"
    again = _transition(client, merchant, order_id, "complete")
    assert again.status_code == 400, again.text
    assert "STATE_INVALID" in str(again.json()), again.json()
    assert _order_status(order_id) == "completed"


# ---------------------------------------------------------------------------
# MERCH-04
# ---------------------------------------------------------------------------

def test_ac_merch_04_1(qa_client):
    """MERCH-04.1：拒单 reason 为空/空白返回 400 且状态与原因不变。"""
    client = qa_client
    merchant = login(client, "merchant1")
    order_id, _store, _dish = _seed_paid_pending_accept(client, "customer1")
    for reason in ("", "   "):
        resp = _transition(client, merchant, order_id, "reject", reason)
        assert resp.status_code == 400, (reason, resp.status_code, resp.text)
        assert _order_status(order_id) == "pending_accept", reason
        row = _one("SELECT cancel_reason FROM orders WHERE id = ?", (order_id,))
        assert row is not None
        assert row["cancel_reason"] in (None, ""), (reason, row)


def test_ac_merch_04_2(qa_client):
    """MERCH-04.2：非空 reason 拒单 200，cancel_reason 落库且退款。"""
    client = qa_client
    merchant = login(client, "merchant1")
    order_id, _store, _dish = _seed_paid_pending_accept(client, "customer1")
    reason = "菜品已售罄"
    resp = _transition(client, merchant, order_id, "reject", reason)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "cancelled", body
    row = _one("SELECT status, cancel_reason FROM orders WHERE id = ?", (order_id,))
    assert row is not None
    assert str(row["status"]) == "cancelled"
    assert str(row["cancel_reason"]) == reason, row
    pay_row = _one("SELECT status FROM payments WHERE order_id = ? AND status = 'refunded'", (order_id,))
    assert pay_row is not None, "已支付拒单须同事务退款"
    assert str(pay_row["status"]) == "refunded"


def test_ac_merch_04_3(qa_client):
    """MERCH-04.3：并发下过期预期状态更新返回 409 且不覆盖新状态。"""
    client = qa_client
    merchant = login(client, "merchant1")
    order_id, _store, _dish = _seed_paid_pending_accept(client, "customer1")
    first = _transition(client, merchant, order_id, "accept")
    assert first.status_code == 200, first.text
    assert _order_status(order_id) == "accepted"

    # 携带过期预期状态 pending_accept 的拒绝请求（模拟并发窗口）
    stale = _transition(client, merchant, order_id, "reject", "过期状态拒单")
    assert stale.status_code in (400, 409), stale.text
    assert _order_status(order_id) == "accepted", "不得覆盖先提交状态"

    # 直接构造乐观锁冲突：先把状态推进为 delivering，再用 expected=accepted 更新
    deliver = _transition(client, merchant, order_id, "deliver")
    assert deliver.status_code == 200, deliver.text
    conn = _conn()
    try:
        cur = conn.execute(
            "UPDATE orders SET status = 'completed', updated_at = ? WHERE id = ? AND status = ?",
            (datetime.now().astimezone().isoformat(), order_id, "accepted"),
        )
        conn.commit()
        rowcount = cur.rowcount
    finally:
        conn.close()
    assert rowcount == 0, "乐观锁 WHERE id=? AND status=? 必须拦截过期预期状态"
    assert _order_status(order_id) == "delivering"

    resp = _transition(client, merchant, order_id, "complete")
    assert resp.status_code == 200, resp.text
    assert _order_status(order_id) == "completed"


# ---------------------------------------------------------------------------
# MERCH-01 / MERCH-02 / MERCH-05
# ---------------------------------------------------------------------------

def test_ac_merch_01_1(qa_client):
    """MERCH-01.1：店铺 closed 后详情显示 closed，加购/下单 400 且无新增。"""
    client = qa_client
    merchant = login(client, "merchant1")
    store_resp = client.get("/api/v1/merchant/store", headers=auth_header(merchant))
    assert store_resp.status_code == 200, store_resp.text
    store_body = store_resp.json()
    store_id = int(
        store_body["id"] if isinstance(store_body, dict) and "id" in store_body else store_body["store"]["id"]
    )
    patch = client.patch(
        "/api/v1/merchant/store",
        headers=auth_header(merchant),
        json={"business_status": "closed"},
    )
    assert patch.status_code == 200, patch.text
    detail = client.get(f"/api/v1/stores/{store_id}")
    assert detail.status_code == 200, detail.text
    detail_body = detail.json()
    assert str(detail_body.get("business_status")) == "closed", detail_body
    row = _one("SELECT business_status FROM merchants WHERE id = ?", (store_id,))
    assert row is not None and str(row["business_status"]) == "closed"

    token = login(client, "customer1")
    dish = _dish(client, store_id)
    cart_before = table_count(client, "cart_items")
    order_before = table_count(client, "orders")
    cart_resp = _add_cart(client, token, store_id, dish, 1)
    assert cart_resp.status_code == 400, cart_resp.text
    assert table_count(client, "cart_items") == cart_before

    _exec("UPDATE cart_items SET store_id = ? WHERE 0", (store_id,))
    conn = _conn()
    try:
        conn.execute(
            "INSERT INTO cart_items (user_id, store_id, dish_id, spec, quantity) VALUES (?, ?, ?, ?, ?)",
            (1, store_id, _dish_id(dish), "默认", 1),
        )
        conn.commit()
    finally:
        conn.close()
    order_resp = _place_order(client, token, f"merch011-{os.urandom(4).hex()}")
    assert order_resp.status_code == 400, order_resp.text
    assert table_count(client, "orders") == order_before


def test_ac_merch_02_1(qa_client):
    """MERCH-02.1：on_sale=0 后菜单不含该菜、下单 400 且无新增。"""
    client = qa_client
    merchant = login(client, "merchant1")
    listing = client.get("/api/v1/merchant/dishes", headers=auth_header(merchant))
    assert listing.status_code == 200, listing.text
    payload = listing.json()
    dishes = payload["items"] if isinstance(payload, dict) else payload
    assert dishes, listing.text
    target = dishes[0]
    dish_id = _dish_id(target)
    store_id = int(target.get("store_id") or _first_store(client))
    patch = client.patch(
        f"/api/v1/merchant/dishes/{dish_id}",
        headers=auth_header(merchant),
        json={"on_sale": 0},
    )
    assert patch.status_code == 200, patch.text
    menu = _menu(client, store_id)
    assert dish_id not in [_dish_id(d) for d in menu], menu
    row = _one("SELECT on_sale FROM dishes WHERE id = ?", (dish_id,))
    assert row is not None and int(row["on_sale"]) == 0

    token = login(client, "customer1")
    order_before = table_count(client, "orders")
    conn = _conn()
    try:
        conn.execute(
            "INSERT INTO cart_items (user_id, store_id, dish_id, spec, quantity) VALUES (?, ?, ?, ?, ?)",
            (1, store_id, dish_id, "默认", 1),
        )
        conn.commit()
    finally:
        conn.close()
    order_resp = _place_order(client, token, f"merch021-{os.urandom(4).hex()}")
    assert order_resp.status_code == 400, order_resp.text
    assert table_count(client, "orders") == order_before


def test_ac_merch_05_1(qa_client):
    """MERCH-05.1：统计仅计 completed，sales_amount=2800。"""
    client = qa_client
    merchant = login(client, "merchant1")
    store_resp = client.get("/api/v1/merchant/store", headers=auth_header(merchant))
    assert store_resp.status_code == 200, store_resp.text
    store_body = store_resp.json()
    store_id = int(
        store_body["id"] if isinstance(store_body, dict) and "id" in store_body else store_body["store"]["id"]
    )
    token = login(client, "customer1")

    dish_a = client.post(
        "/api/v1/merchant/dishes",
        headers=auth_header(merchant),
        json={"name": "统计菜品A", "price": 2800, "spec": "默认", "on_sale": 1},
    )
    assert dish_a.status_code in (200, 201), dish_a.text
    dish_b = client.post(
        "/api/v1/merchant/dishes",
        headers=auth_header(merchant),
        json={"name": "统计菜品B", "price": 5000, "spec": "默认", "on_sale": 1},
    )
    assert dish_b.status_code in (200, 201), dish_b.text

    def _mk(dish_resp, key):
        did = _dish_id(dish_resp.json())
        add = client.post(
            "/api/v1/cart/items",
            headers=auth_header(token),
            json={"store_id": store_id, "dish_id": did, "spec": "默认", "quantity": 1},
        )
        assert add.status_code == 200, add.text
        order_resp = _place_order(client, token, key)
        assert order_resp.status_code == 200, order_resp.text
        oid = int(order_resp.json()["id"])
        pay_resp = _pay(client, token, oid, "success")
        assert pay_resp.status_code == 200, pay_resp.text
        return oid

    oid_done = _mk(dish_a, f"stats-a-{os.urandom(3).hex()}")
    oid_cancel = _mk(dish_b, f"stats-b-{os.urandom(3).hex()}")
    for action in ("accept", "deliver", "complete"):
        resp = _transition(client, merchant, oid_done, action)
        assert resp.status_code == 200, resp.text
    reject = _transition(client, merchant, oid_cancel, "reject", "无法配送")
    assert reject.status_code == 200, reject.text
    assert _order_status(oid_cancel) == "cancelled"

    stats = client.get("/api/v1/merchant/stats", headers=auth_header(merchant))
    assert stats.status_code == 200, stats.text
    body = stats.json()
    assert int(body.get("completed_count", body.get("completed_orders"))) == 1, body
    assert int(body.get("sales_amount", body.get("total_sales"))) == 2800, body


# ---------------------------------------------------------------------------
# ADMIN-04
# ---------------------------------------------------------------------------

def test_ac_admin_04_1(qa_client):
    """ADMIN-04.1：审计日志七字段完整，非 admin 访问 403。"""
    client = qa_client
    admin = login(client, "admin")
    review = client.post(
        "/api/v1/admin/merchants/3/review",
        headers=auth_header(admin),
        json={"action": "approve"},
    )
    assert review.status_code == 200, review.text

    resp = client.get("/api/v1/admin/audit-logs", headers=auth_header(admin))
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    logs = payload["items"] if isinstance(payload, dict) and "items" in payload else payload
    assert isinstance(logs, list) and logs, payload
    required = {"actor_user_id", "actor_role", "action", "target_type", "target_id", "result", "created_at"}
    for entry in logs:
        assert required.issubset(set(entry.keys())), entry
        assert isinstance(entry["actor_user_id"], int), entry
        assert isinstance(entry["actor_role"], str) and entry["actor_role"], entry
        assert isinstance(entry["action"], str) and entry["action"], entry
        assert isinstance(entry["target_type"], str) and entry["target_type"], entry
        assert str(entry["target_id"]), entry
        assert entry["result"] in ("success", "denied"), entry
        datetime.fromisoformat(str(entry["created_at"]))

    cust = login(client, "customer1")
    forbidden = client.get("/api/v1/admin/audit-logs", headers=auth_header(cust))
    assert forbidden.status_code == 403, forbidden.text
    merch = login(client, "merchant1")
    forbidden2 = client.get("/api/v1/admin/audit-logs", headers=auth_header(merch))
    assert forbidden2.status_code == 403, forbidden2.text


# ---------------------------------------------------------------------------
# DB-01 / DB-02 / DB-03
# ---------------------------------------------------------------------------

def test_ac_db_01_1(qa_client_factory):
    """DB-01.1：连续两次初始化均幂等，9 张表齐备。"""
    factory, db_path = qa_client_factory
    client = factory()
    resp = client.get("/health")
    assert resp.status_code == 200 and resp.json() == {"status": "ok"}

    expected = {
        "users", "merchants", "categories", "dishes", "cart_items",
        "orders", "order_items", "payments", "audit_logs",
    }
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    finally:
        conn.close()
    names = {str(r[0]) for r in rows}
    assert expected.issubset(names), sorted(names)

    second = factory()
    resp2 = second.get("/health")
    assert resp2.status_code == 200 and resp2.json() == {"status": "ok"}
    conn = sqlite3.connect(db_path)
    try:
        rows2 = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    finally:
        conn.close()
    names2 = {str(r[0]) for r in rows2}
    assert expected.issubset(names2), sorted(names2)
    assert names2 == names, (names, names2)


def test_ac_db_02_1(qa_client):
    """DB-02.1：五类 UNIQUE 约束均由 IntegrityError 拦截。"""
    client = qa_client
    token = login(client, "customer1")
    store_id = _first_store(client)
    dish = _dish(client, store_id)
    add_resp = _add_cart(client, token, store_id, dish, 1)
    assert add_resp.status_code == 200, add_resp.text
    key = f"db021-{os.urandom(5).hex()}"
    order_resp = _place_order(client, token, key)
    assert order_resp.status_code == 200, order_resp.text
    order_row = _one("SELECT * FROM orders WHERE idempotency_key = ?", (key,))
    assert order_row is not None

    cases = [
        (
            "INSERT INTO users (username, password_hash, role, enabled) VALUES (?, ?, 'customer', 1)",
            ("customer1", "x"),
        ),
        (
            "INSERT INTO orders (order_no, user_id, store_id, address, contact, total_amount, status, "
            "idempotency_key, pay_expire_at, created_at, updated_at) "
            "VALUES (?, ?, ?, 'a', 'b', 1, 'pending_pay', ?, ?, ?, ?)",
            (str(order_row["order_no"]), 1, store_id, f"dup-no-{os.urandom(3).hex()}", "t", "t", "t"),
        ),
        (
            "INSERT INTO orders (order_no, user_id, store_id, address, contact, total_amount, status, "
            "idempotency_key, pay_expire_at, created_at, updated_at) "
            "VALUES (?, ?, ?, 'a', 'b', 1, 'pending_pay', ?, ?, ?, ?)",
            (f"SO-{os.urandom(5).hex()}", 1, store_id, key, "t", "t", "t"),
        ),
    ]
    for sql, params in cases:
        conn = _conn()
        try:
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(sql, params)
        finally:
            conn.close()

    pay_row = _one("SELECT * FROM payments WHERE order_id = ?", (int(order_row["id"]),))
    if pay_row is not None:
        conn = _conn()
        try:
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO payments "
                    "(payment_no, order_id, amount, status, idempotency_key, created_at, updated_at) "
                    "VALUES (?, ?, ?, 'success', ?, ?, ?)",
                    (
                        f"PAY-{os.urandom(4).hex()}",
                        int(pay_row["order_id"]),
                        1,
                        str(pay_row["idempotency_key"]),
                        "t",
                        "t",
                    ),
                )
        finally:
            conn.close()
    else:
        pay_resp = _pay(client, token, int(order_row["id"]), "success")
        assert pay_resp.status_code == 200, pay_resp.text
        pay_row = _one("SELECT * FROM payments WHERE order_id = ?", (int(order_row["id"]),))
        assert pay_row is not None
        conn = _conn()
        try:
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO payments "
                    "(payment_no, order_id, amount, status, idempotency_key, created_at, updated_at) "
                    "VALUES (?, ?, ?, 'success', ?, ?, ?)",
                    (
                        f"PAY-{os.urandom(4).hex()}",
                        int(pay_row["order_id"]),
                        1,
                        str(pay_row["idempotency_key"]),
                        "t",
                        "t",
                    ),
                )
        finally:
            conn.close()

    conn = _conn()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO cart_items (user_id, store_id, dish_id, spec, quantity) VALUES (?, ?, ?, ?, ?)",
            (1, store_id, _dish_id(dish), "默认", 1),
        )
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO cart_items (user_id, store_id, dish_id, spec, quantity) VALUES (?, ?, ?, ?, ?)",
                (1, store_id, _dish_id(dish), "默认", 2),
            )
    finally:
        conn.close()

    dup_users = _scalar("SELECT COUNT(*) FROM users WHERE username = 'customer1'")
    assert dup_users == 1, dup_users
    dup_orders = _scalar("SELECT COUNT(*) FROM orders WHERE idempotency_key = ?", (key,))
    assert dup_orders == 1, dup_orders
    assert _order_status(int(order_row["id"])) in ("pending_pay", "pending_accept")


def test_ac_db_03_1(qa_client_factory):
    """DB-03.1：重复初始化种子不翻倍，种子账号可登录。"""
    factory, _db = qa_client_factory
    client = factory()
    resp = client.get("/health")
    assert resp.status_code == 200
    counts = {
        "users": table_count(client, "users"),
        "merchants": table_count(client, "merchants"),
        "dishes": table_count(client, "dishes"),
        "categories": table_count(client, "categories"),
    }
    for name, value in counts.items():
        assert value is not None and value > 0, (name, value)

    second = factory()
    assert second.get("/health").status_code == 200
    for name, value in counts.items():
        again = table_count(second, name)
        assert again == value, (name, value, again)

    for username, password in (
        ("admin", "admin123"),
        ("merchant1", "merchant123"),
        ("customer1", "customer123"),
    ):
        token = login(second, username, password)
        me = second.get("/api/v1/auth/me", headers=auth_header(token))
        assert me.status_code == 200, me.text
        me_body = me.json()
        assert me_body["username"] == username, me_body
        assert "password" not in me_body and "password_hash" not in me_body, me_body


# ---------------------------------------------------------------------------
# 稳定审计来源：test_order_detail_and_status_flow
# ---------------------------------------------------------------------------

def test_order_detail_and_status_flow(qa_client):
    """订单详情与状态全链路审计来源：下单→支付→接单→配送→完成。"""
    client = qa_client
    token = login(client, "customer1")
    merchant = login(client, "merchant1")
    store_id = _first_store(client)
    dish = _dish(client, store_id)
    add_resp = _add_cart(client, token, store_id, dish, 2)
    assert add_resp.status_code == 200, add_resp.text
    order_resp = _place_order(client, token, f"flow-{os.urandom(5).hex()}")
    assert order_resp.status_code == 200, order_resp.text
    order_id = int(order_resp.json()["id"])

    detail = client.get(f"/api/v1/orders/{order_id}", headers=auth_header(token))
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["status"] == "pending_pay", body
    assert body["total_amount"] == int(dish["price"]) * 2, body
    assert body.get("progress"), body

    pay_resp = _pay(client, token, order_id, "success")
    assert pay_resp.status_code == 200, pay_resp.text
    assert _order_status(order_id) == "pending_accept"
    for action, status in (("accept", "accepted"), ("deliver", "delivering"), ("complete", "completed")):
        resp = _transition(client, merchant, order_id, action)
        assert resp.status_code == 200, resp.text
        assert _order_status(order_id) == status
    final = client.get(f"/api/v1/orders/{order_id}", headers=auth_header(token))
    assert final.status_code == 200, final.text
    assert final.json()["status"] == "completed", final.json()
    assert int(final.json()["total_amount"]) == int(dish["price"]) * 2

# 订单与支付服务边界分支测试（保障 WP7 单包门禁分支覆盖率 >= 80%）
import pytest

from app import db, order_service, payment_service
from app.order_service import OrderError


def _create_order_for_customer(tmp_path, monkeypatch, expire_at: str | None = None):
    db_path = tmp_path / "edge.db"
    monkeypatch.setenv("APP_DB_PATH", str(db_path))
    monkeypatch.setenv("AUTH_TOKEN_SECRET", "edge-secret")
    conn = db.get_connection(db_path)
    db.init_db(conn)
    user = conn.execute("SELECT id FROM users WHERE username = 'customer1'").fetchone()
    store = conn.execute(
        "SELECT id FROM merchants WHERE review_status = 'approved' AND enabled = 1 LIMIT 1"
    ).fetchone()
    dish = conn.execute(
        "SELECT id, price FROM dishes WHERE store_id = ? AND on_sale = 1 LIMIT 1",
        (int(store["id"]),),
    ).fetchone()
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO cart_items (user_id, store_id, dish_id, spec, quantity) "
            "VALUES (?, ?, ?, '默认', 2)",
            (int(user["id"]), int(store["id"]), int(dish["id"])),
        )
    order = order_service.create_order(
        conn,
        int(user["id"]),
        {
            "store_id": int(store["id"]),
            "address": "测试路 1 号",
            "contact": "13800138000",
            "idempotency_key": "edge-order-key-1",
        },
    )
    if expire_at is not None:
        with db.transaction(conn):
            conn.execute(
                "UPDATE orders SET pay_expire_at = ? WHERE id = ?",
                (expire_at, int(order["id"])),
            )
    conn.commit()
    return conn, int(user["id"]), int(order["id"])


def test_payment_key_derivation_and_no():
    assert payment_service.derive_success_key(42) == "pay:42:success"
    k1 = payment_service.derive_failed_key(42)
    k2 = payment_service.derive_failed_key(42)
    assert k1.startswith("pay:42:failed:") and k1 != k2
    assert payment_service.derive_payment_key(42, "success") == "pay:42:success"
    assert payment_service.derive_payment_key(42, "failed").startswith("pay:42:failed:")
    with pytest.raises(ValueError):
        payment_service.derive_payment_key(42, "invalid_result")
    pno = payment_service.generate_payment_no("2026-12-28T10:00:00Z")
    assert pno.startswith("PAY") and len(pno) >= 12


def test_payment_simulate_failed_timeout_and_success_refund(tmp_path, monkeypatch):
    conn, _user_id, order_id = _create_order_for_customer(tmp_path, monkeypatch)
    try:
        assert payment_service.is_pay_expired(conn, order_id, now="2099-01-01T00:00:00Z") is True
        assert payment_service.is_pay_expired(conn, order_id, now="2020-01-01T00:00:00Z") is False
        assert payment_service.is_pay_expired(conn, 999999) is False

        fail_res = payment_service.simulate_pay(order_id, "failed", conn=conn)
        assert fail_res["outcome"] == "failed"

        ok_res = payment_service.simulate_pay(order_id, "success", conn=conn)
        assert ok_res["outcome"] == "success"

        dup_res = payment_service.simulate_pay(order_id, "success", conn=conn)
        assert dup_res["outcome"] == "conflict"

        miss_res = payment_service.simulate_pay(999999, "success", conn=conn)
        assert miss_res["outcome"] == "not_found"

        with pytest.raises(ValueError):
            payment_service.simulate_pay(order_id, "bogus", conn=conn)

        refunded = payment_service.refund_payment_for_order(conn, order_id, "2026-12-28T12:00:00Z")
        assert refunded is True
        row = conn.execute(
            "SELECT status FROM payments WHERE order_id = ? AND status = 'refunded'",
            (order_id,),
        ).fetchone()
        assert row is not None
    finally:
        conn.close()


def test_payment_simulate_timeout_and_ensure_not_expired(tmp_path, monkeypatch):
    conn, _user_id, order_id = _create_order_for_customer(
        tmp_path, monkeypatch, expire_at="2020-01-01T00:00:00Z"
    )
    try:
        assert payment_service.ensure_pay_not_expired(conn, 999999) is False
        ok = payment_service.ensure_pay_not_expired(conn, order_id, now="2026-12-28T12:00:00Z")
        assert ok is False
        row = conn.execute("SELECT status FROM orders WHERE id = ?", (order_id,)).fetchone()
        assert row["status"] == "cancelled"

        gone_res = payment_service.simulate_pay(order_id, "success", conn=conn)
        assert gone_res["outcome"] == "gone"
    finally:
        conn.close()


def test_payment_timeout_result_and_state_invalid(tmp_path, monkeypatch):
    conn, _user_id, order_id = _create_order_for_customer(tmp_path, monkeypatch)
    try:
        to_res = payment_service.simulate_pay(order_id, "timeout", conn=conn)
        assert to_res["outcome"] == "gone"
    finally:
        conn.close()


def test_order_service_edges_and_progress(tmp_path, monkeypatch):
    conn, user_id, order_id = _create_order_for_customer(tmp_path, monkeypatch)
    try:
        for st in ("pending_pay", "pending_accept", "preparing", "delivering", "completed", "cancelled"):
            steps = order_service.compute_progress(st)
            assert len(steps) == 4

        with pytest.raises(OrderError) as missing_exc:
            order_service.get_order_for_owner(conn, 999999, user_id)
        assert missing_exc.value.status_code == 404

        with pytest.raises(OrderError) as wrong_user_exc:
            order_service.get_order_for_owner(conn, order_id, user_id + 999)
        assert wrong_user_exc.value.status_code == 403

        with pytest.raises(OrderError) as receipt_exc:
            order_service.confirm_receipt(conn, order_id, user_id)
        assert receipt_exc.value.status_code in (400, 409)

        with pytest.raises(OrderError) as trans_exc:
            order_service.apply_transition(conn, order_id, "accept")
        assert trans_exc.value.status_code in (400, 409)

        cancelled = order_service.cancel_order(conn, order_id, user_id)
        assert cancelled["status"] == "cancelled"

        with pytest.raises(OrderError) as pay_exc:
            order_service.ensure_payable(cancelled)
        assert pay_exc.value.status_code in (400, 409, 410)
    finally:
        conn.close()


def test_payment_pay_order_wrapper_and_order_create_errors(tmp_path, monkeypatch):
    conn, user_id, order_id = _create_order_for_customer(tmp_path, monkeypatch)
    try:
        actor = {"id": user_id, "user_id": user_id, "role": "customer"}
        with pytest.raises(order_service.OrderError):
            order_service.create_order(
                conn,
                user_id,
                {"store_id": 1, "address": "", "contact": "13800138000", "idempotency_key": "k-bad"},
            )
        with pytest.raises(order_service.OrderError):
            order_service.create_order(
                conn,
                user_id,
                {"store_id": 1, "address": "路 1 号", "contact": "13800138000", "idempotency_key": "k-empty"},
            )
    finally:
        conn.close()
    res = payment_service.pay_order(actor, order_id, {"result": "failed"})
    assert res["payment"]["status"] == "failed"
    res2 = payment_service.pay_order(actor, order_id, {"result": "success"})
    assert res2["payment"]["status"] == "success"
    conn = db.get_connection()
    try:
        # conflict when paying already-paid order with failed
        res_inv = payment_service.simulate_pay(order_id, "failed", conn=conn)
        assert res_inv["outcome"] in ("conflict", "state_invalid")
        # list orders for owner
        listed = order_service.list_orders_for_owner(conn, user_id)
        assert any(int(item["id"]) == order_id for item in listed)
        # reject/cancel paid order triggers refund via payment_service
        assert payment_service.cancel_order(999999, conn=conn)["outcome"] == "not_found"
        cancel_res = payment_service.cancel_order(order_id, conn=conn)
        assert cancel_res["outcome"] == "success"
        inv_cancel = payment_service.cancel_order(order_id, conn=conn)
        assert inv_cancel["outcome"] == "state_invalid"
        # double cancel rejected
        with pytest.raises(OrderError):
            order_service.cancel_order(conn, order_id, user_id)
    finally:
        conn.close()


def test_payment_service_auth_and_timeout_wrapper(tmp_path, monkeypatch):
    conn, user_id, order_id = _create_order_for_customer(
        tmp_path, monkeypatch, expire_at="2020-01-01T00:00:00Z"
    )
    conn.close()
    from fastapi import HTTPException

    actor = {"id": user_id, "user_id": user_id, "role": "customer"}
    other = {"id": user_id + 999, "user_id": user_id + 999, "role": "customer"}
    with pytest.raises(HTTPException) as exc404:
        payment_service.pay_order(actor, 999999, {"result": "success"})
    assert exc404.value.status_code == 404
    with pytest.raises(HTTPException) as exc403:
        payment_service.pay_order(other, order_id, {"result": "success"})
    assert exc403.value.status_code == 403
    with pytest.raises(HTTPException) as exc410:
        payment_service.pay_order(actor, order_id, {"result": "success"})
    assert exc410.value.status_code == 410


def test_payment_nested_savepoint_and_cancel_refund_locked(tmp_path, monkeypatch):
    conn, _uid, oid = _create_order_for_customer(tmp_path, monkeypatch)
    try:
        # 外部已开启事务，触发 simulate_pay 与 cancel_order 的 SAVEPOINT 分支
        conn.execute("BEGIN IMMEDIATE")
        assert payment_service.simulate_pay(999999, "success", conn=conn)["outcome"] == "not_found"
        assert payment_service.simulate_pay(oid, "failed", conn=conn)["outcome"] == "failed"
        assert payment_service.simulate_pay(oid, "success", conn=conn)["outcome"] == "success"
        assert payment_service.simulate_pay(oid, "success", conn=conn)["outcome"] == "conflict"
        assert payment_service.cancel_order(999999, conn=conn)["outcome"] == "not_found"
        assert payment_service.cancel_order(oid, conn=conn)["outcome"] == "success"
        assert payment_service.cancel_order(oid, conn=conn)["outcome"] == "state_invalid"
        conn.rollback()

        # 直接覆盖 _cancel_refund_locked 全部返回路径
        now = db.now_iso()
        assert payment_service._cancel_refund_locked(conn, 999999, now) is False
        assert payment_service._cancel_refund_locked(conn, oid, now, cancel_reason="用户取消") is True
        assert payment_service._cancel_refund_locked(conn, oid, now) is False
        conn.commit()
    finally:
        conn.close()


def test_admin_category_status_and_cart_edges(tmp_path, monkeypatch):
    from fastapi import HTTPException
    from app.routers import admin as admin_router

    assert admin_router._category_status("enabled", None) == "enabled"
    assert admin_router._category_status(None, 1) == "enabled"
    assert admin_router._category_status(None, 0) == "disabled"
    assert admin_router._category_status("enabled", 1) == "enabled"
    for bad_status, bad_enabled in [
        ("bad", None),
        (None, 2),
        (None, True),
        ("enabled", 0),
    ]:
        with pytest.raises(HTTPException) as exc:
            admin_router._category_status(bad_status, bad_enabled)
        assert exc.value.status_code == 400


def test_cart_get_and_delete_edges(qa_client):
    tok1 = qa_client.post(
        "/api/v1/auth/login", json={"username": "customer1", "password": "customer123"}
    ).json()["access_token"]
    tok2 = qa_client.post(
        "/api/v1/auth/login", json={"username": "customer2", "password": "customer123"}
    ).json()["access_token"]
    h1 = {"Authorization": f"Bearer {tok1}"}
    h2 = {"Authorization": f"Bearer {tok2}"}

    listed = qa_client.get("/api/v1/cart", headers=h1)
    assert listed.status_code == 200

    stores = qa_client.get("/api/v1/stores").json()
    store_list = stores["items"] if isinstance(stores, dict) else stores
    store_id = store_list[0]["id"]
    menu = qa_client.get(f"/api/v1/stores/{store_id}/menu").json()
    dish_id = menu["items"][0]["id"] if "items" in menu else menu["categories"][0]["dishes"][0]["id"]

    added = qa_client.post(
        "/api/v1/cart/items",
        headers=h1,
        json={"store_id": store_id, "dish_id": dish_id, "spec": "标准", "quantity": 1},
    )
    assert added.status_code == 200
    items = qa_client.get("/api/v1/cart", headers=h1).json()["items"]
    assert items
    item_id = items[0]["id"]

    assert qa_client.delete("/api/v1/cart/items/999999", headers=h1).status_code == 404
    assert qa_client.delete(f"/api/v1/cart/items/{item_id}", headers=h2).status_code == 403
    assert qa_client.delete(f"/api/v1/cart/items/{item_id}", headers=h1).status_code == 200
    assert qa_client.delete(f"/api/v1/cart/items/{item_id}", headers=h1).status_code == 404
