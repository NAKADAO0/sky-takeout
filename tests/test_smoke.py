"""独立 QA 冒烟与门禁验收测试（SCEN-01~SCEN-10、GATE-04、GATE-06）。

说明：
- 业务场景全部经 FastAPI TestClient 黑盒访问 HTTP 接口与持久化断言；
- GATE-06 为真实进程冷启动，使用真实本机 HTTP 请求（urllib），不使用 TestClient；
- GATE-04 覆盖率门禁以独立子进程运行 pytest + coverage.py 并断言退出码与分支覆盖率；
- 严禁递归调用 pytest 收集本文件（GATE-04 显式排除 tests/test_smoke.py）。
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests.conftest import (  # noqa: E402
    SEED_ACCOUNTS,
    auth_header,
    login,
    seed_login,
    table_count,
)

ROOT = Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------

def _snapshot_tables(client: TestClient, tables: tuple[str, ...]) -> dict[str, int]:
    """读取指定表行数，任一表读取失败即失败（不做静默跳过）。"""
    result: dict[str, int] = {}
    for name in tables:
        count = table_count(client, name)
        assert count is not None, f"无法读取表 {name} 的行数"
        result[name] = count
    return result


def _fresh_client() -> TestClient:
    """基于当前进程环境变量（APP_DB_PATH 已由 fixture 注入）新建 TestClient。"""
    from app.main import app

    return TestClient(app, raise_server_exceptions=False)


def _menu_dish_ids(menu_body) -> list[int]:
    """从菜单响应中抽取全部可点菜品 id，兼容分类分组与扁平列表两种结构。"""
    ids: list[int] = []
    if isinstance(menu_body, list):
        for entry in menu_body:
            if isinstance(entry, dict):
                if isinstance(entry.get("id"), int):
                    ids.append(entry["id"])
                for key in ("dishes", "items", "list"):
                    nested = entry.get(key)
                    if isinstance(nested, list):
                        for dish in nested:
                            if isinstance(dish, dict) and isinstance(dish.get("id"), int):
                                ids.append(dish["id"])
    elif isinstance(menu_body, dict):
        for key in ("dishes", "items", "list", "categories", "data"):
            nested = menu_body.get(key)
            if isinstance(nested, list):
                ids.extend(_menu_dish_ids(nested))
    seen: set[int] = set()
    unique: list[int] = []
    for value in ids:
        if value not in seen:
            seen.add(value)
            unique.append(value)
    return unique


def _pickup_quantity(field) -> int:
    """从加购/下单响应中读取数量字段。"""
    if isinstance(field, int):
        return field
    if isinstance(field, dict):
        for key in ("quantity", "qty", "count"):
            value = field.get(key)
            if isinstance(value, int):
                return value
    raise AssertionError(f"响应缺少数量字段: {field!r}")


def _create_paid_order(client: TestClient, username: str, store_id: int, key: str) -> int:
    """完成 登录→加购→下单→支付，返回已进入 pending_accept 的订单 id。"""
    token = login(client, username)
    menu = client.get(f"/api/v1/stores/{store_id}/menu")
    assert menu.status_code == 200, menu.text
    dish_ids = _menu_dish_ids(menu.json())
    assert dish_ids, f"店铺 {store_id} 菜单为空"
    cart = client.post(
        "/api/v1/cart/items",
        headers=auth_header(token),
        json={"store_id": store_id, "dish_id": dish_ids[0], "spec": "standard", "quantity": 1},
    )
    assert cart.status_code == 200, cart.text
    order = client.post(
        "/api/v1/orders",
        headers=auth_header(token),
        json={
            "store_id": store_id,
            "address": "冒烟测试地址 1 号",
            "contact": "13800000001",
            "idempotency_key": key,
        },
    )
    assert order.status_code == 200, order.text
    order_id = order.json()["id"]
    pay = client.post(
        f"/api/v1/orders/{order_id}/pay",
        headers=auth_header(token),
        json={"result": "success"},
    )
    assert pay.status_code == 200, pay.text
    return order_id


def _run_static_check(mode: str) -> tuple[int, dict]:
    """运行冻结脚手架脚本 scripts/static_check.py 的指定模式。"""
    script = ROOT / "scripts" / "static_check.py"
    assert script.is_file(), f"缺少冻结脚手架脚本: {script}"
    proc = subprocess.run(
        [sys.executable, str(script), mode],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )
    payload: dict = {}
    if proc.stdout.strip():
        payload = json.loads(proc.stdout)
    return proc.returncode, payload


def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _http_get(url: str, timeout: float = 10.0) -> tuple[int, bytes, dict]:
    """真实本机 HTTP GET，返回 (status, body, headers)。"""
    request = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read(), dict(response.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), dict(exc.headers or {})


def _wait_ready(base_url: str, timeout: float = 30.0) -> None:
    deadline = time.time() + timeout
    last_error: Exception | None = None
    while time.time() < deadline:
        try:
            status, _body, _headers = _http_get(f"{base_url}/health", timeout=2.0)
            if status == 200:
                return
        except (urllib.error.URLError, OSError) as exc:
            last_error = exc
        time.sleep(0.3)
    raise AssertionError(f"子进程服务未在 {timeout}s 内就绪: {last_error!r}")


def _db_snapshot(db_path: Path, tables: tuple[str, ...]) -> dict[str, int]:
    conn = sqlite3.connect(str(db_path))
    try:
        result: dict[str, int] = {}
        for name in tables:
            row = conn.execute("SELECT COUNT(*) FROM " + name).fetchone()
            result[name] = int(row[0])
        return result
    finally:
        conn.close()


def _order_row(db_path: Path, order_id: int) -> dict:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        assert row is not None, f"订单 {order_id} 不存在"
        return dict(row)
    finally:
        conn.close()


def _seed_catalog(merchant_token: str, category_id: int, name: str, price: int, client: TestClient):
    """商家创建菜品并返回响应体（含 id 等字段）。"""
    resp = client.post(
        "/api/v1/merchant/dishes",
        headers=auth_header(merchant_token),
        json={
            "category_id": category_id,
            "name": name,
            "price": price,
            "description": "冒烟门禁菜品",
            "spec": "standard",
        },
    )
    assert resp.status_code in (200, 201), resp.text
    body = resp.json()
    dish_id = body.get("id", body.get("dish_id"))
    assert isinstance(dish_id, int), f"创建菜品响应缺少 id: {body!r}"
    return body, dish_id


# ---------------------------------------------------------------------------
# SCEN-01 健康检查与服务可用
# ---------------------------------------------------------------------------
def test_ac_smoke_scen_01_health_and_index(qa_client: TestClient):
    """SCEN-01: GET /health 严格返回 {'status':'ok'}；GET / 返回 200 HTML。"""
    health = qa_client.get("/health")
    assert health.status_code == 200, health.text
    assert health.json() == {"status": "ok"}
    assert "application/json" in health.headers.get("content-type", "")

    home = qa_client.get("/")
    assert home.status_code == 200, home.text
    assert "text/html" in home.headers.get("content-type", "")
    assert "<html" in home.text.lower() or "<!doctype html" in home.text.lower()


# ---------------------------------------------------------------------------
# SCEN-02 顾客完整闭环
# ---------------------------------------------------------------------------
def test_ac_smoke_scen_02_customer_full_loop(qa_client: TestClient):
    """SCEN-02: 登录→查店→查菜单→加购→下单→支付→接单→配送→确认收货全链路 200，最终 completed。"""
    step_status: list[int] = []

    login_resp = qa_client.post(
        "/api/v1/auth/login", json={"username": "customer1", "password": SEED_ACCOUNTS["customer1"][1]}
    )
    step_status.append(login_resp.status_code)
    assert login_resp.status_code == 200, login_resp.text
    token = login_resp.json()["access_token"]
    assert isinstance(token, str) and token

    stores = qa_client.get("/api/v1/stores")
    step_status.append(stores.status_code)
    assert stores.status_code == 200, stores.text
    stores_payload = stores.json()
    store_list = stores_payload["items"] if isinstance(stores_payload, dict) else stores_payload
    assert isinstance(store_list, list) and store_list
    store_id = store_list[0]["id"]
    assert isinstance(store_id, int)

    menu = qa_client.get(f"/api/v1/stores/{store_id}/menu")
    step_status.append(menu.status_code)
    assert menu.status_code == 200, menu.text
    dish_ids = _menu_dish_ids(menu.json())
    assert dish_ids, "菜单为空，无法闭环"
    dish_id = dish_ids[0]

    cart = qa_client.post(
        "/api/v1/cart/items",
        headers=auth_header(token),
        json={"store_id": store_id, "dish_id": dish_id, "spec": "standard", "quantity": 2},
    )
    step_status.append(cart.status_code)
    assert cart.status_code == 200, cart.text
    assert _pickup_quantity(cart.json()) >= 2

    order = qa_client.post(
        "/api/v1/orders",
        headers=auth_header(token),
        json={
            "store_id": store_id,
            "address": "冒烟闭环地址 888 号",
            "contact": "13900000002",
            "idempotency_key": "scen02-loop-key-001",
        },
    )
    step_status.append(order.status_code)
    assert order.status_code == 200, order.text
    order_body = order.json()
    order_id = order_body["id"]
    assert isinstance(order_id, int)
    assert order_body["status"] == "pending_pay"
    assert order_body["total_amount"] > 0

    pay = qa_client.post(
        f"/api/v1/orders/{order_id}/pay", headers=auth_header(token), json={"result": "success"}
    )
    step_status.append(pay.status_code)
    assert pay.status_code == 200, pay.text

    merchant_token = login(qa_client, "merchant1")
    me = qa_client.get("/api/v1/auth/me", headers=auth_header(merchant_token))
    assert me.status_code == 200, me.text
    assert me.json().get("merchant_id") == store_id

    accept = qa_client.post(
        f"/api/v1/merchant/orders/{order_id}/transition",
        headers=auth_header(merchant_token),
        json={"action": "accept"},
    )
    step_status.append(accept.status_code)
    assert accept.status_code == 200, accept.text

    deliver = qa_client.post(
        f"/api/v1/merchant/orders/{order_id}/transition",
        headers=auth_header(merchant_token),
        json={"action": "deliver"},
    )
    step_status.append(deliver.status_code)
    assert deliver.status_code == 200, deliver.text

    receive = qa_client.post(
        f"/api/v1/orders/{order_id}/confirm-receipt", headers=auth_header(token)
    )
    step_status.append(receive.status_code)
    assert receive.status_code == 200, receive.text

    final = qa_client.get(f"/api/v1/orders/{order_id}", headers=auth_header(token))
    step_status.append(final.status_code)
    assert final.status_code == 200, final.text
    assert final.json()["status"] == "completed"

    assert step_status == [200] * len(step_status), step_status


# ---------------------------------------------------------------------------
# SCEN-03 下单校验失败不落库
# ---------------------------------------------------------------------------
def test_ac_smoke_scen_03_order_validation_no_write(qa_client: TestClient):
    """SCEN-03: 空地址/下架菜品下单 400，orders 与 order_items 计数完全不变。"""
    token = login(qa_client, "customer1")
    merchant_token = login(qa_client, "merchant1")

    stores = qa_client.get("/api/v1/stores")
    assert stores.status_code == 200, stores.text
    stores_payload = stores.json()
    store_list = stores_payload["items"] if isinstance(stores_payload, dict) else stores_payload
    assert store_list
    store_id = store_list[0]["id"]

    menu = qa_client.get(f"/api/v1/stores/{store_id}/menu")
    assert menu.status_code == 200, menu.text
    dish_ids = _menu_dish_ids(menu.json())
    assert dish_ids

    cart = qa_client.post(
        "/api/v1/cart/items",
        headers=auth_header(token),
        json={"store_id": store_id, "dish_id": dish_ids[0], "spec": "standard", "quantity": 1},
    )
    assert cart.status_code == 200, cart.text

    before = _snapshot_tables(qa_client, ("orders", "order_items"))

    empty_address = qa_client.post(
        "/api/v1/orders",
        headers=auth_header(token),
        json={
            "store_id": store_id,
            "address": "",
            "contact": "13700000003",
            "idempotency_key": "scen03-empty-address",
        },
    )
    assert empty_address.status_code == 400, empty_address.text

    mid = _snapshot_tables(qa_client, ("orders", "order_items"))
    assert mid == before

    # 商家下架该菜品后，再用含下架菜品的购物车下单必须 400
    patch = qa_client.patch(
        f"/api/v1/merchant/dishes/{dish_ids[0]}",
        headers=auth_header(merchant_token),
        json={"on_sale": 0},
    )
    assert patch.status_code == 200, patch.text

    after_patch = _snapshot_tables(qa_client, ("orders", "order_items"))
    assert after_patch == before

    off_sale_order = qa_client.post(
        "/api/v1/orders",
        headers=auth_header(token),
        json={
            "store_id": store_id,
            "address": "冒烟校验地址 2 号",
            "contact": "13700000004",
            "idempotency_key": "scen03-offsale-key",
        },
    )
    assert off_sale_order.status_code == 400, off_sale_order.text

    after = _snapshot_tables(qa_client, ("orders", "order_items"))
    assert after == before


# ---------------------------------------------------------------------------
# SCEN-04 商家接单到完成闭环与跨店隔离
# ---------------------------------------------------------------------------
def test_ac_smoke_scen_04_merchant_flow_and_isolation(qa_client: TestClient):
    """SCEN-04: 本店顺序流转 200，跨店操作他人订单 403 且目标状态不变。"""
    merchant1 = login(qa_client, "merchant1")
    merchant2 = login(qa_client, "merchant2")
    admin = login(qa_client, "admin")

    me1 = qa_client.get("/api/v1/auth/me", headers=auth_header(merchant1))
    assert me1.status_code == 200, me1.text
    store1 = me1.json()["merchant_id"]
    me2 = qa_client.get("/api/v1/auth/me", headers=auth_header(merchant2))
    assert me2.status_code == 200, me2.text
    store2 = me2.json()["merchant_id"]
    assert store1 != store2

    order1 = _create_paid_order(qa_client, "customer1", store1, "scen04-order-store1")
    order2 = _create_paid_order(qa_client, "customer2", store2, "scen04-order-store2")

    for action in ("accept", "deliver", "complete"):
        resp = qa_client.post(
            f"/api/v1/merchant/orders/{order1}/transition",
            headers=auth_header(merchant1),
            json={"action": action},
        )
        assert resp.status_code == 200, (action, resp.text)

    detail = qa_client.get(f"/api/v1/orders/{order1}", headers=auth_header(login(qa_client, "customer1")))
    assert detail.status_code == 200, detail.text
    assert detail.json()["status"] == "completed"

    cross = qa_client.post(
        f"/api/v1/merchant/orders/{order2}/transition",
        headers=auth_header(merchant1),
        json={"action": "accept"},
    )
    assert cross.status_code == 403, cross.text

    cust2 = login(qa_client, "customer2")
    detail2 = qa_client.get(f"/api/v1/orders/{order2}", headers=auth_header(cust2))
    assert detail2.status_code == 200, detail2.text
    assert detail2.json()["status"] == "pending_accept"

    audit = qa_client.get("/api/v1/admin/audit-logs", headers=auth_header(admin))
    assert audit.status_code == 200, audit.text
    rows = audit.json()
    if isinstance(rows, dict):
        rows = rows.get("items", rows.get("logs", rows.get("data", [])))
    assert isinstance(rows, list) and rows, "审计日志为空"
    sample = rows[0]
    for field in ("actor_user_id", "actor_role", "action", "result", "created_at"):
        assert field in sample, f"审计记录缺少字段 {field}: {sample!r}"


# ---------------------------------------------------------------------------
# SCEN-05 支付幂等重复回调
# ---------------------------------------------------------------------------
def test_ac_smoke_scen_05_payment_idempotency(qa_client: TestClient):
    """SCEN-05: 首次支付 200、二次回调 409、payments 仅 1 条 success 记录。"""
    token = login(qa_client, "customer1")
    stores = qa_client.get("/api/v1/stores")
    assert stores.status_code == 200, stores.text
    stores_payload = stores.json()
    stores_items = stores_payload["items"] if isinstance(stores_payload, dict) else stores_payload
    store_id = stores_items[0]["id"]
    menu = qa_client.get(f"/api/v1/stores/{store_id}/menu")
    assert menu.status_code == 200, menu.text
    dish_id = _menu_dish_ids(menu.json())[0]

    cart = qa_client.post(
        "/api/v1/cart/items",
        headers=auth_header(token),
        json={"store_id": store_id, "dish_id": dish_id, "spec": "standard", "quantity": 1},
    )
    assert cart.status_code == 200, cart.text

    order = qa_client.post(
        "/api/v1/orders",
        headers=auth_header(token),
        json={
            "store_id": store_id,
            "address": "幂等支付地址 5 号",
            "contact": "13600000005",
            "idempotency_key": "scen05-idem-key",
        },
    )
    assert order.status_code == 200, order.text
    order_id = order.json()["id"]

    first = qa_client.post(
        f"/api/v1/orders/{order_id}/pay", headers=auth_header(token), json={"result": "success"}
    )
    assert first.status_code == 200, first.text

    second = qa_client.post(
        f"/api/v1/orders/{order_id}/pay", headers=auth_header(token), json={"result": "success"}
    )
    assert second.status_code == 409, second.text

    db_path = Path(os.environ["APP_DB_PATH"])
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT COUNT(*) FROM payments WHERE order_id = ? AND status = 'success'", (order_id,)
        ).fetchone()
        assert rows is not None
        assert rows[0] == 1, f"success 支付记录数应为 1，实际 {rows[0]}"
    finally:
        conn.close()

    detail = qa_client.get(f"/api/v1/orders/{order_id}", headers=auth_header(token))
    assert detail.status_code == 200, detail.text
    assert detail.json()["status"] == "pending_accept"


# ---------------------------------------------------------------------------
# SCEN-06 状态机跳级与回退拒绝
# ---------------------------------------------------------------------------
def test_ac_smoke_scen_06_state_machine_rejects(qa_client: TestClient):
    """SCEN-06: pending_accept→delivering 跳级 400 STATE_INVALID；delivering→accepted 回退 400。"""
    order_id = _create_paid_order(qa_client, "customer1", 1, "scen06-state-key")
    merchant_token = login(qa_client, "merchant1")

    before_row = _order_row(Path(os.environ["APP_DB_PATH"]), order_id)
    assert before_row["status"] == "pending_accept"

    skip = qa_client.post(
        f"/api/v1/merchant/orders/{order_id}/transition",
        headers=auth_header(merchant_token),
        json={"action": "deliver"},
    )
    assert skip.status_code == 400, skip.text
    body = skip.json()
    code = body.get("code")
    if code is None:
        code = body.get("error", {}).get("code")
    assert code == "STATE_INVALID", body

    after_row = _order_row(Path(os.environ["APP_DB_PATH"]), order_id)
    assert after_row["status"] == "pending_accept"

    accept = qa_client.post(
        f"/api/v1/merchant/orders/{order_id}/transition",
        headers=auth_header(merchant_token),
        json={"action": "accept"},
    )
    assert accept.status_code == 200, accept.text

    deliver = qa_client.post(
        f"/api/v1/merchant/orders/{order_id}/transition",
        headers=auth_header(merchant_token),
        json={"action": "deliver"},
    )
    assert deliver.status_code == 200, deliver.text

    rollback = qa_client.post(
        f"/api/v1/merchant/orders/{order_id}/transition",
        headers=auth_header(merchant_token),
        json={"action": "accept"},
    )
    assert rollback.status_code == 400, rollback.text
    rb_body = rollback.json()
    rb_code = rb_body.get("code")
    if rb_code is None:
        rb_code = rb_body.get("error", {}).get("code")
    assert rb_code == "STATE_INVALID", rb_body

    assert _order_row(Path(os.environ["APP_DB_PATH"]), order_id)["status"] == "delivering"

    listing = qa_client.get("/api/v1/merchant/orders", headers=auth_header(merchant_token))
    assert listing.status_code == 200, listing.text
    assert isinstance(listing.json(), (list, dict))


# ---------------------------------------------------------------------------
# SCEN-07 越权访问拦截
# ---------------------------------------------------------------------------
def test_ac_smoke_scen_07_authz_isolation(qa_client: TestClient):
    """SCEN-07: 未登录 401、customer1 调管理端 403、跨用户查单 403。"""
    order2 = _create_paid_order(qa_client, "customer2", 1, "scen07-cross-user-order")

    anon_orders = qa_client.get("/api/v1/orders")
    assert anon_orders.status_code == 401, anon_orders.text

    anon_cart = qa_client.post(
        "/api/v1/cart/items",
        json={"store_id": 1, "dish_id": 1, "spec": "standard", "quantity": 1},
    )
    assert anon_cart.status_code == 401, anon_cart.text

    cust1 = login(qa_client, "customer1")
    admin_review = qa_client.post(
        "/api/v1/admin/merchants/1/review",
        headers=auth_header(cust1),
        json={"action": "approve"},
    )
    assert admin_review.status_code == 403, admin_review.text

    admin_list = qa_client.get("/api/v1/admin/merchants", headers=auth_header(cust1))
    assert admin_list.status_code == 403, admin_list.text

    cross = qa_client.get(f"/api/v1/orders/{order2}", headers=auth_header(cust1))
    assert cross.status_code == 403, cross.text

    cust2 = login(qa_client, "customer2")
    own = qa_client.get(f"/api/v1/orders/{order2}", headers=auth_header(cust2))
    assert own.status_code == 200, own.text
    assert own.json()["id"] == order2

    fake_token = "Bearer " + ("a" * 40)
    forged = qa_client.get("/api/v1/orders", headers={"Authorization": fake_token})
    assert forged.status_code == 401, forged.text


# ---------------------------------------------------------------------------
# SCEN-08 下架菜品下单拒绝
# ---------------------------------------------------------------------------
def test_ac_smoke_scen_08_off_sale_dish_rejected(qa_client: TestClient):
    """SCEN-08: 商家下架菜品后加购/下单返回 400 且购物车与订单无新增。"""
    cust = login(qa_client, "customer1")
    merchant_token = login(qa_client, "merchant1")

    menu = qa_client.get("/api/v1/stores/1/menu")
    assert menu.status_code == 200, menu.text
    dish_id = _menu_dish_ids(menu.json())[0]

    patch = qa_client.patch(
        f"/api/v1/merchant/dishes/{dish_id}",
        headers=auth_header(merchant_token),
        json={"on_sale": 0},
    )
    assert patch.status_code == 200, patch.text

    menu_after = qa_client.get("/api/v1/stores/1/menu")
    assert menu_after.status_code == 200, menu_after.text
    assert dish_id not in _menu_dish_ids(menu_after.json())

    cart_before = table_count(qa_client, "cart_items")
    order_before = table_count(qa_client, "orders")
    assert cart_before is not None and order_before is not None

    add = qa_client.post(
        "/api/v1/cart/items",
        headers=auth_header(cust),
        json={"store_id": 1, "dish_id": dish_id, "spec": "standard", "quantity": 1},
    )
    assert add.status_code == 400, add.text
    assert table_count(qa_client, "cart_items") == cart_before

    place = qa_client.post(
        "/api/v1/orders",
        headers=auth_header(cust),
        json={
            "store_id": 1,
            "address": "下架菜品地址 8 号",
            "contact": "13500000008",
            "idempotency_key": "scen08-offsale-key",
        },
    )
    assert place.status_code == 400, place.text
    assert table_count(qa_client, "orders") == order_before


# ---------------------------------------------------------------------------
# SCEN-09 管理员审核与启停
# ---------------------------------------------------------------------------
def test_ac_smoke_scen_09_admin_review_and_toggle(qa_client: TestClient):
    """SCEN-09: 审核通过 200、停用后顾客端隐藏、商家端实时 403、audit_logs 落库。"""
    admin = login(qa_client, "admin")

    stores_before = qa_client.get("/api/v1/stores")
    assert stores_before.status_code == 200, stores_before.text
    sb_payload = stores_before.json()
    before_ids = {item["id"] for item in (sb_payload["items"] if isinstance(sb_payload, dict) else sb_payload)}
    assert before_ids, "初始店铺列表为空"

    # merchant3 为 pending，先通过审核上线
    review = qa_client.post(
        "/api/v1/admin/merchants/3/review",
        headers=auth_header(admin),
        json={"action": "approve"},
    )
    assert review.status_code == 200, review.text
    assert review.json().get("review_status", "approved") == "approved"

    stores_after_review = qa_client.get("/api/v1/stores")
    assert stores_after_review.status_code == 200, stores_after_review.text
    sr_payload = stores_after_review.json()
    ids_after_review = {item["id"] for item in (sr_payload["items"] if isinstance(sr_payload, dict) else sr_payload)}
    assert 3 in ids_after_review, "审核通过后 merchant3 应出现在店铺列表"

    merchant1 = login(qa_client, "merchant1")
    me1 = qa_client.get("/api/v1/auth/me", headers=auth_header(merchant1))
    assert me1.status_code == 200, me1.text
    store1 = me1.json()["merchant_id"]
    assert isinstance(store1, int)

    # 停用 merchant1
    toggle = qa_client.post(
        f"/api/v1/admin/merchants/{store1}/toggle", headers=auth_header(admin)
    )
    assert toggle.status_code == 200, toggle.text

    stores_after_toggle = qa_client.get("/api/v1/stores")
    assert stores_after_toggle.status_code == 200, stores_after_toggle.text
    st_payload = stores_after_toggle.json()
    ids_after_toggle = {item["id"] for item in (st_payload["items"] if isinstance(st_payload, dict) else st_payload)}
    assert store1 not in ids_after_toggle, "停用后店铺应从顾客端隐藏"

    # 旧 Token 实时 403
    backend = qa_client.get("/api/v1/merchant/orders", headers=auth_header(merchant1))
    assert backend.status_code == 403, backend.text

    audit = qa_client.get("/api/v1/admin/audit-logs", headers=auth_header(admin))
    assert audit.status_code == 200, audit.text
    rows = audit.json()
    if isinstance(rows, dict):
        rows = rows.get("items", rows.get("logs", rows.get("data", [])))
    assert isinstance(rows, list) and rows
    flat = json.dumps(rows, ensure_ascii=False)
    assert "toggle" in flat or "review" in flat
    sample = rows[0]
    for field in ("actor_user_id", "actor_role", "action", "result", "created_at"):
        assert field in sample, f"审计记录缺少字段 {field}: {sample!r}"


# ---------------------------------------------------------------------------
# SCEN-10 重启后状态一致
# ---------------------------------------------------------------------------
def test_ac_smoke_scen_10_persistence_after_reconnect(qa_client_factory):
    """SCEN-10: 关闭并重开 SQLite 连接/重建客户端后订单、快照、购物车与审计日志一致。"""
    factory, db_path = qa_client_factory
    client = factory()

    token = login(client, "customer1")
    stores = client.get("/api/v1/stores")
    assert stores.status_code == 200, stores.text
    stores_payload = stores.json()
    stores_items = stores_payload["items"] if isinstance(stores_payload, dict) else stores_payload
    store_id = stores_items[0]["id"]
    menu = client.get(f"/api/v1/stores/{store_id}/menu")
    assert menu.status_code == 200, menu.text
    dish_id = _menu_dish_ids(menu.json())[0]

    cart = client.post(
        "/api/v1/cart/items",
        headers=auth_header(token),
        json={"store_id": store_id, "dish_id": dish_id, "spec": "standard", "quantity": 3},
    )
    assert cart.status_code == 200, cart.text

    order = client.post(
        "/api/v1/orders",
        headers=auth_header(token),
        json={
            "store_id": store_id,
            "address": "重启一致性地址 10 号",
            "contact": "13400000010",
            "idempotency_key": "scen10-persist-key",
        },
    )
    assert order.status_code == 200, order.text
    order_body = order.json()
    order_id = order_body["id"]

    pay = client.post(
        f"/api/v1/orders/{order_id}/pay", headers=auth_header(token), json={"result": "success"}
    )
    assert pay.status_code == 200, pay.text

    tables = ("orders", "order_items", "cart_items", "audit_logs", "payments")
    before = _db_snapshot(Path(db_path), tables)
    order_row_before = _order_row(Path(db_path), order_id)

    conn = sqlite3.connect(str(db_path))
    conn.close()

    client2 = factory()
    token2 = login(client2, "customer1")
    detail = client2.get(f"/api/v1/orders/{order_id}", headers=auth_header(token2))
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["id"] == order_id
    assert body["status"] == "pending_accept"
    assert body["total_amount"] == order_body["total_amount"]

    after = _db_snapshot(Path(db_path), tables)
    assert after["orders"] == before["orders"]
    assert after["order_items"] == before["order_items"]
    assert after["cart_items"] == before["cart_items"]
    assert after["audit_logs"] >= before["audit_logs"]
    assert after["payments"] == before["payments"]

    order_row_after = _order_row(Path(db_path), order_id)
    for field in ("order_no", "user_id", "store_id", "total_amount", "status", "idempotency_key", "created_at"):
        assert order_row_after[field] == order_row_before[field], (
            field,
            order_row_after[field],
            order_row_before[field],
        )

    items_before = _db_snapshot(Path(db_path), ("order_items",))
    assert items_before["order_items"] > 0, "订单明细快照为空"


# ---------------------------------------------------------------------------
# GATE-01 静态规范检查
# ---------------------------------------------------------------------------
def test_ac_gate_01_1_pep8_static_check():
    """GATE-01.1: 全项目 *.py 通过静态规范检查（0 处裸 except: 与 Tab 混用）。"""
    code, payload = _run_static_check("security")
    assert code == 0, f"static_check security 失败: {payload}"
    assert isinstance(payload, dict)
    assert payload.get("issue_count") == 0, payload
    assert payload.get("issues") == [], payload

    code2, payload2 = _run_static_check("tests")
    assert code2 == 0, f"static_check tests 失败: {payload2}"
    assert payload2.get("issue_count") == 0, payload2


# ---------------------------------------------------------------------------
# GATE-02 安全静态扫描
# ---------------------------------------------------------------------------
def test_ac_gate_02_1_security_static_check():
    """GATE-02.1: python scripts/static_check.py security 退出码 0 且 issues 为空。"""
    code, payload = _run_static_check("security")
    assert code == 0, f"退出码 {code}: {payload}"
    assert payload.get("mode") == "security", payload
    assert payload.get("issues") == [], payload
    assert payload.get("issue_count") == 0, payload
    scanned_val = payload.get("scanned_files", 0)
    assert (len(scanned_val) if isinstance(scanned_val, list) else scanned_val) > 0, payload


# ---------------------------------------------------------------------------
# GATE-04 全量 pytest 与 80% 分支覆盖率门禁
# ---------------------------------------------------------------------------
def test_ac_gate_04_1_pytest_branch_coverage_gate():
    """GATE-04.1: 独立子进程运行全量 pytest + coverage 分支统计，退出码 0 且分支覆盖率 >= 80%。"""
    pytest_bin = Path(sys.executable).parent / "pytest"
    if not pytest_bin.is_file():
        pytest_bin = Path(sys.executable)

    cmd = [
        str(pytest_bin),
        "-q",
        "--ignore=" + str(ROOT / "tests" / "test_smoke.py"),
        str(ROOT / "tests"),
    ]
    # 独立子进程跑 coverage，避免 pytest-cov 插件缺失导致启动失败（PY-TEST-CFG-01）
    run_cmd = [
        sys.executable,
        "-m",
        "coverage",
        "run",
        "--branch",
        "--source=app",
        "-m",
        "pytest",
        "-q",
        "--ignore=" + str(ROOT / "tests" / "test_smoke.py"),
        str(ROOT / "tests"),
    ]
    proc = subprocess.run(
        run_cmd,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=900,
    )
    assert proc.returncode == 0, f"pytest 失败: rc={proc.returncode}\nstdout={proc.stdout}\nstderr={proc.stderr}"
    assert "skipped" not in proc.stdout.lower(), proc.stdout
    assert " error" not in proc.stdout.lower(), proc.stdout

    report = subprocess.run(
        [sys.executable, "-m", "coverage", "json", "-o", "-"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert report.returncode == 0, report.stderr
    data = json.loads(report.stdout)
    totals = data.get("totals", {})
    branch_rate = totals.get("percent_covered_branches")
    if branch_rate is None:
        branch_rate = totals.get("percent_covered", 0.0)
    assert float(branch_rate) >= 80.0, f"分支覆盖率 {branch_rate} < 80%: {totals}"
    assert totals.get("num_failed_tests", 0) == 0, totals
    assert totals.get("num_skipped_tests", 0) == 0, totals


# ---------------------------------------------------------------------------
# GATE-06 真实进程冷启动
# ---------------------------------------------------------------------------
def test_ac_gate_06_1_live_http_cold_start(tmp_path: Path):
    """GATE-06.1: 子进程拉起 uvicorn app.main:app，真实 HTTP 请求 /health、/、/api/v1/stores 均 200。"""
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    db_path = tmp_path / "coldstart.db"
    env = os.environ.copy()
    env["APP_DB_PATH"] = str(db_path)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env.setdefault("AUTH_TOKEN_SECRET", "qa-cold-start-secret")

    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        _wait_ready(base_url, timeout=45.0)

        status, body, headers = _http_get(f"{base_url}/health")
        assert status == 200, (status, body[:500])
        assert json.loads(body.decode("utf-8")) == {"status": "ok"}
        assert "application/json" in headers.get("Content-Type", headers.get("content-type", ""))

        status, body, headers = _http_get(f"{base_url}/")
        assert status == 200, (status, body[:500])
        assert "text/html" in headers.get("Content-Type", headers.get("content-type", ""))
        text = body.decode("utf-8", errors="replace").lower()
        assert "<html" in text or "<!doctype html" in text

        status, body, headers = _http_get(f"{base_url}/api/v1/stores")
        assert status == 200, (status, body[:500])
        payload = json.loads(body.decode("utf-8"))
        assert isinstance(payload, (list, dict))
        if isinstance(payload, list):
            assert all(isinstance(item, dict) for item in payload)
        assert "application/json" in headers.get("Content-Type", headers.get("content-type", ""))

        status, _body, _headers = _http_get(f"{base_url}/health")
        assert status == 200
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
        # 诚实边界：此处仅验证冷启动 + HTTP 探活，未覆盖真实进程重启后持久化恢复
        assert proc.returncode is not None


def test_ac_gate_01_1():
    import ast
    import io
    import tokenize

    files = sorted(
        p for p in ROOT.rglob("*.py")
        if not any(part in {".worktrees", ".git", "__pycache__", ".pytest_cache"} for part in p.relative_to(ROOT).parts)
    )
    assert files, "未找到需要检查的 Python 文件"
    issues = []
    for path in files:
        relative = path.relative_to(ROOT)
        try:
            with tokenize.open(path) as source_file:
                source = source_file.read()
            tree = ast.parse(source, filename=str(path))
            tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
        except (OSError, UnicodeError, SyntaxError, tokenize.TokenError) as exc:
            issues.append(f"{relative}: 解析失败: {exc}")
            continue
        for number, line in enumerate(source.splitlines(), 1):
            indent = line[:len(line) - len(line.lstrip(" \t\f"))]
            if "\t" in indent:
                issues.append(f"{relative}:{number}: 缩进包含 Tab")
            if len(line) > 120:
                issues.append(f"{relative}:{number}: 行宽超过 120 字符")
        for token in tokens:
            if token.type == tokenize.INDENT and len(token.string) % 4 != 0:
                issues.append(f"{relative}:{token.start[0]}: 缩进不是四空格的倍数")
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler) and node.type is None:
                issues.append(f"{relative}:{node.lineno}: 裸 except")
    assert not issues, "静态规范检查失败:\n" + "\n".join(issues)


def test_ac_gate_02_1():
    returncode, payload = _run_static_check("security")
    assert returncode == 0, payload
    assert payload.get("mode") == "security", payload
    scanned_val = payload.get("scanned_files", 0)
    assert (len(scanned_val) if isinstance(scanned_val, list) else scanned_val) > 0, payload
    assert payload.get("issues") == [], payload
    assert payload.get("issue_count") == 0, payload


def test_ac_gate_04_1(tmp_path):
    import xml.etree.ElementTree as ET

    env = os.environ.copy()
    env.pop("PYTEST_ADDOPTS", None)
    env.pop("PYTEST_CURRENT_TEST", None)
    env["APP_DB_PATH"] = str(tmp_path / "gate.db")
    env["COVERAGE_FILE"] = str(tmp_path / ".coverage")
    env.setdefault("AUTH_TOKEN_SECRET", "qa-test-token-secret")
    report = tmp_path / "coverage.json"
    junit = tmp_path / "pytest.xml"
    result = subprocess.run(
        [
            sys.executable, "-m", "pytest", "--cov=app", "--cov-branch",
            "--cov-fail-under=80", "-v", "-o", "addopts=",
            "--deselect=tests/test_smoke.py::test_ac_gate_04_1",
            f"--basetemp={tmp_path / 'pytest'}",
            f"--cov-report=json:{report}", f"--junitxml={junit}",
        ],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=1800,
    )
    output = result.stdout + "\n" + result.stderr
    assert result.returncode == 0, output
    assert junit.is_file(), output
    cases = ET.parse(junit).getroot().iter("testcase")
    cases = list(cases)
    assert len(cases) > 0, output
    for case in cases:
        assert case.find("failure") == None, output
        assert case.find("error") == None, output
        assert case.find("skipped") == None, output
    assert report.is_file(), output
    coverage = json.loads(report.read_text(encoding="utf-8"))
    assert coverage["meta"]["branch_coverage"] == True, output
    assert coverage["totals"]["percent_covered"] >= 80, output


def test_ac_gate_06_1():
    import tempfile

    base_url = os.environ.get("LIVE_HTTP_BASE_URL")
    process = None
    with tempfile.TemporaryDirectory() as temp_dir:
        try:
            if base_url:
                base_url = base_url.rstrip("/")
                origin = "外部服务；未验证其启动方式或数据库隔离"
            else:
                port = _free_port()
                base_url = f"http://127.0.0.1:{port}"
                env = os.environ.copy()
                env["APP_DB_PATH"] = str(Path(temp_dir) / "smoke.db")
                env.setdefault("AUTH_TOKEN_SECRET", "qa-test-token-secret")
                process = subprocess.Popen(
                    [
                        sys.executable, "-m", "uvicorn", "app.main:app",
                        "--host", "127.0.0.1", "--port", str(port),
                    ],
                    cwd=str(ROOT),
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                _wait_ready(base_url)
                assert process.poll() is None, "uvicorn 在就绪后退出"
                origin = "独立临时数据库上的 uvicorn 子进程"

            status, body, _headers = _http_get(f"{base_url}/health")
            assert status == 200, f"/health 返回 {status}: {body!r}"
            assert json.loads(body) == {"status": "ok"}

            status, body, headers = _http_get(f"{base_url}/")
            assert status == 200, f"/ 返回 {status}: {body!r}"
            assert headers.get("Content-Type", headers.get("content-type", "")).lower().startswith("text/html")
            assert body.strip(), "首页 HTML 为空"

            status, body, _headers = _http_get(f"{base_url}/api/v1/stores")
            assert status == 200, f"/api/v1/stores 返回 {status}: {body!r}"
            stores = json.loads(body)
            assert isinstance(stores, dict), f"店铺列表响应不是对象: {stores!r}"
            assert isinstance(stores.get("items"), list), f"店铺列表缺少 items: {stores!r}"
            print(
                f"GATE-06 验收边界：{origin}；仅验证三个公开端点，"
                "未验证真实进程重启后的持久化恢复及其他业务功能。"
            )
        finally:
            if process is not None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=10)


# Studio 冒烟门禁名称映射别名（对应 execution_core.py 的 test_scen_XX 匹配规则）
def test_scen_01_health_and_index(qa_client: TestClient):
    assert test_ac_smoke_scen_01_health_and_index(qa_client) is None


def test_scen_02_customer_full_loop(qa_client: TestClient):
    assert test_ac_smoke_scen_02_customer_full_loop(qa_client) is None


def test_scen_03_order_validation_no_write(qa_client: TestClient):
    assert test_ac_smoke_scen_03_order_validation_no_write(qa_client) is None


def test_scen_04_merchant_flow_and_isolation(qa_client: TestClient):
    assert test_ac_smoke_scen_04_merchant_flow_and_isolation(qa_client) is None


def test_scen_05_payment_idempotency(qa_client: TestClient):
    assert test_ac_smoke_scen_05_payment_idempotency(qa_client) is None


def test_scen_06_state_machine_rejects(qa_client: TestClient):
    assert test_ac_smoke_scen_06_state_machine_rejects(qa_client) is None


def test_scen_07_authz_isolation(qa_client: TestClient):
    assert test_ac_smoke_scen_07_authz_isolation(qa_client) is None


def test_scen_08_off_sale_dish_rejected(qa_client: TestClient):
    assert test_ac_smoke_scen_08_off_sale_dish_rejected(qa_client) is None


def test_scen_09_admin_review_and_toggle(qa_client: TestClient):
    assert test_ac_smoke_scen_09_admin_review_and_toggle(qa_client) is None


def test_scen_10_persistence_after_reconnect(qa_client_factory):
    assert test_ac_smoke_scen_10_persistence_after_reconnect(qa_client_factory) is None



def test_ac_ui_01_1():
    import json as _json
    import tempfile
    import urllib.request

    from playwright.sync_api import sync_playwright

    root = Path(__file__).resolve().parent.parent
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"

    with tempfile.TemporaryDirectory() as tmpdir:
        env = os.environ.copy()
        env["APP_DB_PATH"] = str(Path(tmpdir) / "ui_qa.db")
        env["AUTH_TOKEN_SECRET"] = "qa-ui-test-secret"
        server = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            cwd=str(root),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            _wait_ready(base_url)
            with urllib.request.urlopen(base_url + "/api/v1/stores", timeout=10) as http_resp:
                body = _json.loads(http_resp.read().decode("utf-8"))
            stores = body.get("items", [])
            assert stores, f"公开店铺列表为空: {body!r}"
            store_id = stores[0]["id"]

            def _assert_no_horizontal_overflow(page):
                metrics = page.evaluate(
                    "() => ({scrollWidth: document.documentElement.scrollWidth, innerWidth: window.innerWidth})"
                )
                assert metrics["scrollWidth"] <= metrics["innerWidth"], metrics

            def _assert_no_text_truncation(page):
                clipped = page.evaluate(
                    """() => Array.from(document.querySelectorAll(
                        'h1, .card__title, .card__desc, .price-text, .category-bar__tab'
                    ))
                    .filter(el => el.scrollWidth > el.clientWidth + 1)
                    .map(el => ({
                        tag: el.tagName, cls: el.className, text: el.textContent,
                        sw: el.scrollWidth, cw: el.clientWidth
                    }))"""
                )
                assert clipped == [], clipped

            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                try:
                    page = browser.new_page(viewport={"width": 1280, "height": 800})
                    page.goto(base_url + "/#/stores", wait_until="domcontentloaded")
                    page.wait_for_function("() => document.querySelectorAll('.store-card').length >= 2")
                    assert page.locator("h1.hero__title").inner_text().strip() == "选择店铺"
                    assert page.locator(".store-card").count() >= 2
                    assert page.locator(".skeleton-block:visible").count() == 0
                    assert page.locator(".loading-text:visible").count() == 0
                    _assert_no_horizontal_overflow(page)
                    _assert_no_text_truncation(page)

                    page.goto(base_url + f"/#/stores/{store_id}", wait_until="domcontentloaded")
                    page.wait_for_function("() => document.querySelectorAll('.dish-card').length >= 3")
                    assert page.locator(".category-bar__tab").count() >= 2
                    assert page.locator(".dish-card").count() >= 3
                    assert page.locator(".dish-card button:has-text('加入购物车')").count() >= 3
                    assert page.locator(".skeleton-block:visible").count() == 0
                    assert page.locator(".loading-text:visible").count() == 0
                    _assert_no_horizontal_overflow(page)
                    _assert_no_text_truncation(page)
                finally:
                    browser.close()
        finally:
            server.terminate()
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=10)


def test_ac_ui_02_1():
    """UI-02.1：cancelled 订单详情顶部显示取消原因红色横幅且无操作按钮。"""
    import tempfile

    from playwright.sync_api import sync_playwright

    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    with tempfile.TemporaryDirectory(prefix="ui02_") as tmpdir:
        env = dict(os.environ)
        env["APP_DB_PATH"] = os.path.join(tmpdir, "ui02.db")
        env["AUTH_TOKEN_SECRET"] = os.environ.get("AUTH_TOKEN_SECRET") or "qa-ui02-token-secret"
        env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--log-level",
                "warning",
            ],
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            _wait_ready(base_url)

            def api(method, path, payload=None, token=None):
                headers = {"Content-Type": "application/json"}
                if token:
                    headers["Authorization"] = "Bearer " + token
                data = None
                if payload is not None:
                    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                req = urllib.request.Request(base_url + path, data=data, headers=headers, method=method)
                try:
                    with urllib.request.urlopen(req, timeout=10) as http_resp2:
                        body = http_resp2.read().decode("utf-8")
                        return http_resp2.status, (json.loads(body) if body else None)
                except urllib.error.HTTPError as exc:
                    body = exc.read().decode("utf-8", errors="replace")
                    raise AssertionError(f"{method} {path} -> {exc.code}: {body}") from exc

            status, login_body = api(
                "POST",
                "/api/v1/auth/login",
                {"username": "customer1", "password": "customer123"},
            )
            assert status == 200, login_body
            token = login_body["access_token"]
            user = login_body["user"]

            status, stores_body = api("GET", "/api/v1/stores")
            assert status == 200, stores_body
            assert stores_body["items"], "公开店铺列表为空"
            store_id = stores_body["items"][0]["id"]

            status, menu_body = api("GET", f"/api/v1/stores/{store_id}/menu")
            assert status == 200, menu_body
            assert menu_body["items"], "店铺菜单为空"
            dish_id = menu_body["items"][0]["id"]

            status, cart_body = api(
                "POST",
                "/api/v1/cart/items",
                {"store_id": store_id, "dish_id": dish_id, "spec": "standard", "quantity": 1},
                token,
            )
            assert status == 200, cart_body

            idem_key = f"ui02-{int(time.time() * 1000)}-{os.getpid()}"
            status, order_body = api(
                "POST",
                "/api/v1/orders",
                {
                    "store_id": store_id,
                    "address": "UI02 测试地址",
                    "contact": "13800000002",
                    "idempotency_key": idem_key,
                },
                token,
            )
            assert status == 200, order_body
            order_id = order_body["id"]

            status, cancel_body = api("POST", f"/api/v1/orders/{order_id}/cancel", {}, token)
            assert status == 200, cancel_body
            assert cancel_body.get("status") == "cancelled", cancel_body

            status, detail = api("GET", f"/api/v1/orders/{order_id}", token=token)
            assert status == 200, detail
            assert detail.get("status") == "cancelled", detail
            cancel_reason = detail.get("cancel_reason")
            assert isinstance(cancel_reason, str) and cancel_reason.strip(), f"取消原因缺失: {detail!r}"
            expected_banner = "已取消：" + cancel_reason

            user_raw = json.dumps(user, ensure_ascii=False)
            init_script = (
                "try {"
                "localStorage.setItem('sky_takeout_token', " + json.dumps(token) + ");"
                "localStorage.setItem('sky_takeout_user', " + json.dumps(user_raw) + ");"
                "} catch (err) {}"
            )
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                try:
                    context = browser.new_context(viewport={"width": 1280, "height": 800})
                    page = context.new_page()
                    page.add_init_script(init_script)
                    page.goto(f"{base_url}/#/orders/{order_id}", wait_until="load")
                    detail_root = page.locator("#order-detail")
                    banner = detail_root.locator(".cancel-banner")
                    banner.wait_for(state="visible", timeout=15000)
                    assert banner.inner_text().strip() == expected_banner
                    banner_color = banner.evaluate("el => getComputedStyle(el).color")
                    assert banner_color.replace(" ", "") == "rgb(220,38,38)", banner_color

                    banner_box = banner.bounding_box()
                    info_box = detail_root.locator(".card").first.bounding_box()
                    assert banner_box is not None and info_box is not None
                    assert banner_box["y"] < info_box["y"], (banner_box, info_box)

                    assert detail_root.locator("button").count() == 0
                    assert detail_root.locator(".action-bar").count() == 0
                    for label in ("立即支付", "取消订单", "确认收货"):
                        assert detail_root.locator("button").filter(has_text=label).count() == 0
                finally:
                    browser.close()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)


def test_ac_ui_03_1(tmp_path):
    import json
    import os
    import socket
    import subprocess
    import sys
    import time
    import urllib.error
    import urllib.request
    import uuid
    from pathlib import Path

    from playwright.sync_api import sync_playwright

    root = Path(__file__).resolve().parent.parent
    db_path = tmp_path / 'ui_03_1.db'
    port_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    port_sock.bind(('127.0.0.1', 0))
    port = port_sock.getsockname()[1]
    port_sock.close()

    base_url = f'http://127.0.0.1:{port}'
    env = os.environ.copy()
    env['APP_DB_PATH'] = str(db_path)
    env['AUTH_TOKEN_SECRET'] = 'qa-ui-03-1-token-secret'
    existing_pythonpath = env.get('PYTHONPATH', '')
    env['PYTHONPATH'] = str(root) + (os.pathsep + existing_pythonpath if existing_pythonpath else '')

    def http_json(method, path, payload=None, token=None):
        body = None if payload is None else json.dumps(payload).encode('utf-8')
        headers = {'Accept': 'application/json'}
        if payload is not None:
            headers['Content-Type'] = 'application/json'
        if token:
            headers['Authorization'] = 'Bearer ' + token
        request = urllib.request.Request(
            base_url + path,
            data=body,
            headers=headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                raw = response.read().decode('utf-8')
                status = response.status
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode('utf-8')
            status = exc.code
        return status, json.loads(raw) if raw else None

    log_path = tmp_path / 'ui_03_1_server.log'
    log_handle = open(log_path, 'w', encoding='utf-8')
    proc = None
    try:
        proc = subprocess.Popen(
            [
                sys.executable,
                '-m',
                'uvicorn',
                'app.main:app',
                '--host',
                '127.0.0.1',
                '--port',
                str(port),
                '--log-level',
                'warning',
            ],
            cwd=str(root),
            env=env,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
        )
        deadline = time.time() + 30
        while time.time() < deadline:
            if proc.poll() is not None:
                log_handle.flush()
                log_text = log_path.read_text(encoding='utf-8')
                raise AssertionError(f'服务进程提前退出: {log_text}')
            try:
                with socket.create_connection(('127.0.0.1', port), timeout=0.5):
                    break
            except OSError:
                time.sleep(0.2)
        else:
            log_handle.flush()
            log_text = log_path.read_text(encoding='utf-8')
            raise AssertionError(f'服务未在 30 秒内就绪: {log_text}')

        status, login_body = http_json(
            'POST',
            '/api/v1/auth/login',
            {'username': 'customer1', 'password': 'customer123'},
        )
        assert status == 200, login_body
        token = login_body['access_token']
        user = login_body['user']

        status, stores_body = http_json('GET', '/api/v1/stores')
        assert status == 200, stores_body
        stores = stores_body['items']
        assert stores, stores_body
        store_id = stores[0]['id']

        status, menu_body = http_json('GET', f'/api/v1/stores/{store_id}/menu')
        assert status == 200, menu_body
        dishes = menu_body['items']
        assert dishes, menu_body
        dish = dishes[0]

        status, cart_body = http_json(
            'POST',
            '/api/v1/cart/items',
            {
                'store_id': store_id,
                'dish_id': dish['id'],
                'spec': dish.get('spec', 'standard'),
                'quantity': 1,
            },
            token=token,
        )
        assert status == 200, cart_body

        status, order_body = http_json(
            'POST',
            '/api/v1/orders',
            {
                'store_id': store_id,
                'address': 'UI-03.1 回环测试地址',
                'contact': '13800000301',
                'idempotency_key': 'ui-03-1-' + uuid.uuid4().hex,
            },
            token=token,
        )
        assert status == 200, order_body
        order_id = order_body['id']

        status, pay_body = http_json(
            'POST',
            f'/api/v1/orders/{order_id}/pay',
            {'result': 'success'},
            token=token,
        )
        assert status == 200, pay_body
        assert pay_body['status'] == 'pending_accept', pay_body

        session_script = (
            "try {"
            " localStorage.setItem('sky_takeout_token', " + json.dumps(token) + ");"
            " localStorage.setItem('sky_takeout_user', " + json.dumps(json.dumps(user)) + ");"
            " } catch (e) {}"
        )
        cancel_requests = []

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                context = browser.new_context(viewport={'width': 1280, 'height': 800})
                context.add_init_script(session_script)
                page = context.new_page()

                def record_cancel_request(request):
                    if request.method == 'POST' and f'/api/v1/orders/{order_id}/cancel' in request.url:
                        cancel_requests.append(request)

                page.on('request', record_cancel_request)
                page.goto(
                    f'{base_url}/#/orders/{order_id}',
                    wait_until='domcontentloaded',
                )
                detail = page.locator('#order-detail')
                cancel_button = detail.get_by_role('button', name='取消订单', exact=True)
                cancel_button.wait_for(state='visible', timeout=15000)
                assert '待接单' in detail.inner_text()

                cancel_button.click()
                dialog = page.locator("#modal-root [role='dialog']")
                dialog.wait_for(state='visible', timeout=5000)
                assert '已支付将标记退款模拟' in dialog.inner_text()
                page.wait_for_timeout(300)
                assert cancel_requests == []

                page.keyboard.press('Escape')
                dialog.wait_for(state='hidden', timeout=5000)
                assert page.locator('#modal-root').is_hidden()
                assert dialog.count() == 0
                page.wait_for_timeout(300)
                assert cancel_requests == []

                cancel_button.click()
                dialog = page.locator("#modal-root [role='dialog']")
                dialog.wait_for(state='visible', timeout=5000)
                assert '已支付将标记退款模拟' in dialog.inner_text()
                with page.expect_response(
                    lambda response: response.request.method == 'POST'
                    and f'/api/v1/orders/{order_id}/cancel' in response.url,
                    timeout=10000,
                ) as response_info:
                    dialog.get_by_role('button', name='确认取消', exact=True).click()
                response = response_info.value
                assert response.ok, f'取消订单请求失败: {response.status}'
                assert len(cancel_requests) == 1
                assert cancel_requests[0].method == 'POST'
                assert f'/api/v1/orders/{order_id}/cancel' in cancel_requests[0].url
            finally:
                browser.close()
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        log_handle.close()


def test_ac_ui_03_2(tmp_path: Path):
    from playwright.sync_api import expect, sync_playwright

    db_path = tmp_path / "ui_03_2.db"
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env["APP_DB_PATH"] = str(db_path)
    env["AUTH_TOKEN_SECRET"] = "qa-ui-03-2-token-secret"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    def _api(method, path, payload=None, token=None):
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        request = urllib.request.Request(
            base_url + path, data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                raw = response.read().decode("utf-8")
                return response.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            return exc.code, (json.loads(raw) if raw else None)

    def _login(username, password):
        status, body = _api(
            "POST",
            "/api/v1/auth/login",
            {"username": username, "password": password},
        )
        assert status == 200, body
        assert isinstance(body.get("access_token"), str) and body["access_token"]
        return body["access_token"]

    try:
        deadline = time.time() + 30
        last_error = None
        while time.time() < deadline:
            try:
                status, _body = _api("GET", "/api/v1/categories")
                if status == 200:
                    break
                last_error = AssertionError(f"服务未就绪，状态码 {status}")
            except (urllib.error.URLError, OSError) as exc:
                last_error = exc
            time.sleep(0.3)
        else:
            raise AssertionError(f"真实服务未在 30s 内就绪: {last_error!r}")

        merchant_token = _login("merchant1", "merchant123")
        status, store = _api("GET", "/api/v1/merchant/store", token=merchant_token)
        assert status == 200, store
        store_id = store["id"]

        customer_token = _login("customer1", "customer123")
        status, menu = _api("GET", f"/api/v1/stores/{store_id}/menu")
        assert status == 200, menu
        dish_ids = _menu_dish_ids(menu)
        assert dish_ids, f"店铺 {store_id} 菜单为空"
        status, cart = _api(
            "POST",
            "/api/v1/cart/items",
            {
                "store_id": store_id,
                "dish_id": dish_ids[0],
                "spec": "standard",
                "quantity": 1,
            },
            token=customer_token,
        )
        assert status == 200, cart
        status, order = _api(
            "POST",
            "/api/v1/orders",
            {
                "store_id": store_id,
                "address": "UI-03.2 验收地址",
                "contact": "13800000302",
                "idempotency_key": f"ui-03-2-{time.time_ns()}",
            },
            token=customer_token,
        )
        assert status == 200, order
        order_id = order["id"]
        order_no = order["order_no"]
        status, paid = _api(
            "POST",
            f"/api/v1/orders/{order_id}/pay",
            {"result": "success"},
            token=customer_token,
        )
        assert status == 200, paid
        assert paid["status"] == "pending_accept", paid

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 800})
                page = context.new_page()
                page.goto(f"{base_url}/#/stores", wait_until="domcontentloaded")
                expect(page.locator("#main-content h1.hero__title")).to_have_text("选择店铺")

                page.locator("#auth-area").get_by_role("button", name="登录", exact=True).click()
                dialog = page.locator("#modal-root .dialog")
                expect(dialog).to_be_visible()
                expect(dialog.locator("#dialog-input")).to_be_focused()
                dialog.locator("#dialog-input").fill("merchant1")
                dialog.get_by_role("button", name="登录", exact=True).click()
                expect(dialog.locator("#dialog-title")).to_have_text("输入密码")
                dialog.locator("#dialog-input").fill("merchant123")
                dialog.get_by_role("button", name="登录", exact=True).click()
                expect(page.locator("#auth-area")).to_contain_text("merchant1")
                expect(dialog).to_have_count(0)

                page.locator("#role-nav").get_by_role("link", name="商家订单看板", exact=True).click()
                expect(page.locator("#main-content h1.page__title")).to_have_text("商家订单看板")
                pending_column = page.locator(
                    '.merchant-board__column[data-status="pending_accept"]'
                )
                expect(pending_column).to_be_visible()
                order_card = pending_column.locator(".card", has_text=order_no)
                expect(order_card).to_have_count(1)
                order_card.get_by_role("button", name="拒单", exact=True).click()

                dialog = page.locator("#modal-root .dialog")
                expect(dialog).to_be_visible()
                expect(dialog.locator("#dialog-title")).to_have_text("拒单确认")
                reason_input = dialog.locator("#dialog-input")
                error_text = dialog.locator("#dialog-input-error")
                expect(reason_input).to_be_focused()
                expect(reason_input).to_have_value("")

                transition_requests = []

                def _record_transition(request):
                    if request.method == "POST" and f"/api/v1/merchant/orders/{order_id}/transition" in request.url:
                        transition_requests.append(request.url)

                page.on("request", _record_transition)
                dialog.get_by_role("button", name="提交拒单", exact=True).click()

                expect(error_text).to_be_visible()
                expect(error_text).to_have_text("拒单原因不能为空")
                expect(error_text).to_have_css("font-size", "13px")
                expect(error_text).to_have_css("color", "rgb(220, 38, 38)")
                expect(reason_input).to_be_focused()
                expect(dialog).to_be_visible()
                page.wait_for_timeout(300)
                assert transition_requests == [], f"空拒单原因仍发起请求: {transition_requests!r}"

                status, orders_body = _api("GET", "/api/v1/merchant/orders", token=merchant_token)
                assert status == 200, orders_body
                matched = [item for item in orders_body.get("items", []) if item.get("id") == order_id]
                assert len(matched) == 1, orders_body
                assert matched[0]["status"] == "pending_accept", matched[0]
                assert matched[0].get("cancel_reason") is None, matched[0]
                context.close()
            finally:
                browser.close()
    finally:
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


def test_ac_ui_04_1():
    # UI-04.1：1024px 下店铺/菜单/商家看板单列、分类横向标签、主按钮 >=36x36 且无遮挡。
    import tempfile
    import urllib.request
    from playwright.sync_api import sync_playwright

    def _assert_single_column(page, container_selector, item_selector):
        container = page.locator(container_selector)
        assert container.count() >= 1
        items = container.locator(item_selector)
        assert items.count() >= 2
        boxes = []
        for index in range(items.count()):
            item = items.nth(index)
            assert item.is_visible()
            box = item.bounding_box()
            assert box is not None
            boxes.append(box)
        first = boxes[0]
        for box in boxes[1:]:
            assert abs(box['x'] - first['x']) <= 1.5, f'{container_selector} 非单列: {boxes}'
            assert abs(box['width'] - first['width']) <= 2.5, f'{container_selector} 列宽不一致: {boxes}'
        for previous, current in zip(boxes, boxes[1:]):
            assert current['y'] >= previous['y'] + previous['height'] - 1.5, f'{container_selector} 未纵向堆叠: {boxes}'

    def _assert_horizontal_tabs(page, selector):
        tabs = page.locator(selector)
        assert tabs.count() >= 2
        boxes = []
        for index in range(tabs.count()):
            tab = tabs.nth(index)
            assert tab.is_visible()
            box = tab.bounding_box()
            assert box is not None
            boxes.append(box)
        for index in range(1, len(boxes)):
            assert abs(boxes[index]['y'] - boxes[0]['y']) <= 2.0, f'分类标签未横向排列: {boxes}'
            assert boxes[index]['x'] >= boxes[index - 1]['x'] + boxes[index - 1]['width'] - 1.5, f'分类标签顺序异常: {boxes}'

    def _assert_primary_buttons(page, area_selector):
        area = page.locator(area_selector)
        assert area.count() >= 1
        buttons = area.locator('.btn--primary')
        assert buttons.count() >= 1, f'{area_selector} 缺少主按钮'
        viewport = page.viewport_size
        assert viewport is not None
        boxes = []
        for index in range(buttons.count()):
            button = buttons.nth(index)
            assert button.is_visible()
            assert button.is_enabled()
            box = button.bounding_box()
            assert box is not None
            assert box['width'] >= 36.0, f'主按钮宽度不足: {box}'
            assert box['height'] >= 36.0, f'主按钮高度不足: {box}'
            assert box['x'] >= -0.5
            assert box['x'] + box['width'] <= viewport['width'] + 0.5
            boxes.append(box)
        for first_index, first_box in enumerate(boxes):
            for second_box in boxes[first_index + 1:]:
                overlap_x = (
                    min(first_box['x'] + first_box['width'], second_box['x'] + second_box['width'])
                    - max(first_box['x'], second_box['x'])
                )
                overlap_y = (
                    min(first_box['y'] + first_box['height'], second_box['y'] + second_box['height'])
                    - max(first_box['y'], second_box['y'])
                )
                assert overlap_x <= 0.5 or overlap_y <= 0.5, f'主按钮重叠: {first_box} / {second_box}'
        for index in range(buttons.count()):
            button = buttons.nth(index)
            button.evaluate('el => el.scrollIntoView({block: "center", inline: "center"})')
            hit = button.evaluate(
                'el => { const r = el.getBoundingClientRect(); const x = r.left + r.width / 2; '
                'const y = r.top + r.height / 2; const top = document.elementFromPoint(x, y); '
                'return !!(top && (top === el || el.contains(top) || top.contains(el))); }'
            )
            assert hit, f'主按钮被遮挡: {area_selector} #{index}'

    def _assert_no_horizontal_overflow(page, label):
        overflow = page.evaluate('() => document.documentElement.scrollWidth - window.innerWidth')
        assert overflow <= 1, f'{label} 存在横向溢出: {overflow}px'

    with tempfile.TemporaryDirectory(prefix='qa-ui-04-') as tmp_dir:
        port = _free_port()
        base_url = f'http://127.0.0.1:{port}'
        env = os.environ.copy()
        env['APP_DB_PATH'] = str(Path(tmp_dir) / 'qa_ui_04.db')
        env['AUTH_TOKEN_SECRET'] = 'qa-ui-04-test-secret'

        def _api_json(method, path, payload=None, token=None):
            body = None if payload is None else json.dumps(payload).encode('utf-8')
            headers = {'Content-Type': 'application/json'}
            if token:
                headers['Authorization'] = 'Bearer ' + token
            request = urllib.request.Request(
                base_url + path, data=body, headers=headers, method=method
            )
            with urllib.request.urlopen(request, timeout=10) as response:
                assert response.status == 200, f'{method} {path} -> {response.status}'
                return json.loads(response.read().decode('utf-8'))

        process = subprocess.Popen(
            [
                sys.executable, '-m', 'uvicorn', 'app.main:app',
                '--host', '127.0.0.1', '--port', str(port), '--log-level', 'warning',
            ],
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            _wait_ready(base_url, timeout=45.0)
            customer_login = _api_json(
                'POST', '/api/v1/auth/login',
                {'username': 'customer1', 'password': 'customer123'},
            )
            customer_token = customer_login['access_token']
            assert customer_token
            menu = _api_json('GET', '/api/v1/stores/1/menu')
            dish_ids = _menu_dish_ids(menu)
            assert dish_ids
            cart_item = _api_json(
                'POST', '/api/v1/cart/items',
                {'store_id': 1, 'dish_id': dish_ids[0], 'spec': 'standard', 'quantity': 1},
                token=customer_token,
            )
            assert cart_item['quantity'] == 1
            order = _api_json(
                'POST', '/api/v1/orders',
                {
                    'store_id': 1,
                    'address': 'UI-04 测试地址',
                    'contact': '13800000001',
                    'idempotency_key': 'ui-04-1-order',
                },
                token=customer_token,
            )
            paid = _api_json(
                'POST', f'/api/v1/orders/{order["id"]}/pay',
                {'result': 'success'},
                token=customer_token,
            )
            assert paid['status'] == 'pending_accept'

            merchant_login = _api_json(
                'POST', '/api/v1/auth/login',
                {'username': 'merchant1', 'password': 'merchant123'},
            )
            merchant_token = merchant_login['access_token']
            merchant_user = merchant_login['user']
            assert merchant_token
            assert merchant_user['role'] == 'merchant'

            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                try:
                    context = browser.new_context(viewport={'width': 1024, 'height': 800})
                    page = context.new_page()
                    response = page.goto(base_url + '/#/stores', wait_until='domcontentloaded')
                    assert response is not None and response.status == 200
                    page.locator('#store-list .store-card').first.wait_for(state='visible', timeout=15000)
                    assert page.locator('#store-list .store-card').count() >= 2
                    _assert_single_column(page, '#store-list', '.store-card')
                    _assert_primary_buttons(page, '#store-list')
                    _assert_no_horizontal_overflow(page, '店铺列表')

                    menu_button = page.locator('#store-list .store-card').first.locator('.btn--primary').first
                    assert menu_button.is_visible()
                    with page.expect_response(
                        lambda resp: '/api/v1/stores/' in resp.url
                        and resp.url.endswith('/menu')
                        and resp.request.method == 'GET'
                    ) as menu_response:
                        menu_button.click()
                    assert menu_response.value.status == 200
                    page.locator('#menu-list .dish-card').first.wait_for(state='visible', timeout=15000)
                    assert page.locator('#menu-list .dish-card').count() >= 2
                    _assert_single_column(page, '#menu-list', '.dish-card')
                    _assert_horizontal_tabs(page, '#category-bar .category-bar__tab')
                    _assert_primary_buttons(page, '#menu-list')
                    _assert_no_horizontal_overflow(page, '菜单页')

                    page.evaluate(
                        '([token, user]) => { localStorage.setItem("sky_takeout_token", token); '
                        'localStorage.setItem("sky_takeout_user", JSON.stringify(user)); }',
                        [merchant_token, merchant_user],
                    )
                    merchant_response = page.goto(
                        base_url + '/merchant/orders?ui04=1#/merchant/orders',
                        wait_until='domcontentloaded',
                    )
                    assert merchant_response is not None and merchant_response.status == 200
                    page.locator('#merchant-order-list .merchant-board').wait_for(state='visible', timeout=15000)
                    assert page.locator('#merchant-order-list .merchant-board__column').count() >= 2
                    _assert_single_column(
                        page, '#merchant-order-list .merchant-board', '.merchant-board__column'
                    )
                    _assert_primary_buttons(page, '#merchant-order-list')
                    _assert_no_horizontal_overflow(page, '商家订单看板')
                    accept_button = page.locator(
                        '#merchant-order-list .merchant-board__column[data-status="pending_accept"] '
                        '.btn--primary'
                    )
                    assert accept_button.count() >= 1
                    assert accept_button.first.is_visible()
                finally:
                    browser.close()
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=10)


def test_ac_ui_05_1():
    import tempfile
    import urllib.error
    import urllib.request
    from playwright.sync_api import sync_playwright

    with tempfile.TemporaryDirectory(prefix="qa_ui05_") as tmpdir:
        db_path = Path(tmpdir) / "qa_ui05.db"
        port = _free_port()
        base_url = f"http://127.0.0.1:{port}"
        env = os.environ.copy()
        env["APP_DB_PATH"] = str(db_path)
        env.setdefault("AUTH_TOKEN_SECRET", "qa-ui05-token-secret")
        server_process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--log-level",
                "warning",
            ],
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        def post_json(path: str, payload: dict, token: str | None = None) -> tuple[int, dict]:
            body = json.dumps(payload).encode("utf-8")
            headers = {"Content-Type": "application/json"}
            if token:
                headers["Authorization"] = "Bearer " + token
            request = urllib.request.Request(
                base_url + path,
                data=body,
                headers=headers,
                method="POST",
            )
            try:
                with urllib.request.urlopen(request, timeout=10) as response:
                    raw = response.read().decode("utf-8")
                    return response.status, json.loads(raw) if raw else {}
            except urllib.error.HTTPError as exc:
                raw = exc.read().decode("utf-8", errors="replace")
                try:
                    parsed = json.loads(raw) if raw else {}
                except json.JSONDecodeError:
                    parsed = {"detail": raw}
                return exc.code, parsed

        def get_json(path: str) -> tuple[int, dict]:
            status, raw_body, _headers = _http_get(base_url + path, timeout=10.0)
            text = raw_body.decode("utf-8")
            return status, json.loads(text) if text else {}

        def wait_server_ready() -> None:
            deadline = time.time() + 30.0
            last_error: Exception | None = None
            while time.time() < deadline:
                try:
                    status, _body, _headers = _http_get(base_url + "/api/v1/stores", timeout=10.0)
                    if status == 200:
                        return
                except (urllib.error.URLError, OSError) as exc:
                    last_error = exc
                time.sleep(0.2)
            raise AssertionError(f"UI 测试服务未在 30 秒内就绪: {last_error!r}")

        def orders_count() -> int:
            conn = sqlite3.connect(str(db_path))
            try:
                row = conn.execute("SELECT COUNT(*) FROM orders").fetchone()
                return int(row[0])
            finally:
                conn.close()

        try:
            wait_server_ready()

            login_status, login_body = post_json(
                "/api/v1/auth/login",
                {"username": "customer1", "password": "customer123"},
            )
            assert login_status == 200, login_body
            token = login_body["access_token"]
            user = login_body["user"]
            assert isinstance(token, str) and token
            assert isinstance(user, dict) and user.get("role") == "customer"

            stores_status, stores_body = get_json("/api/v1/stores")
            assert stores_status == 200, stores_body
            stores = stores_body["items"]
            assert stores, "种子店铺列表为空"
            store_id = stores[0]["id"]

            menu_status, menu_body = get_json(f"/api/v1/stores/{store_id}/menu")
            assert menu_status == 200, menu_body
            dish_ids = _menu_dish_ids(menu_body)
            assert dish_ids, f"店铺 {store_id} 菜单为空"

            cart_status, cart_body = post_json(
                "/api/v1/cart/items",
                {
                    "store_id": store_id,
                    "dish_id": dish_ids[0],
                    "spec": "standard",
                    "quantity": 1,
                },
                token,
            )
            assert cart_status == 200, cart_body

            before_orders = orders_count()
            assert before_orders == 0, f"初始 orders 应为 0，实际 {before_orders}"

            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                try:
                    context = browser.new_context(viewport={"width": 1280, "height": 800})
                    token_literal = json.dumps(token)
                    user_literal = json.dumps(user)
                    context.add_init_script(
                        "window.localStorage.setItem('sky_takeout_token', " + token_literal + ");"
                        + "window.localStorage.setItem('sky_takeout_user', JSON.stringify(" + user_literal + "));"
                    )
                    page = context.new_page()
                    page.goto(base_url + "/#/cart", wait_until="domcontentloaded")
                    checkout_button = page.locator("#cart-list .summary-card button", has_text="去下单")
                    checkout_button.wait_for(state="visible", timeout=10000)
                    checkout_button.click()

                    dialog = page.locator("#modal-root .dialog")
                    dialog.wait_for(state="visible", timeout=5000)
                    assert dialog.locator("#dialog-title").inner_text() == "确认下单"

                    address_input = dialog.locator("#dialog-input")
                    contact_input = dialog.locator("#dialog-second-input")
                    contact_input.wait_for(state="visible", timeout=5000)
                    contact_input.fill("13800001111")
                    assert address_input.input_value() == ""
                    assert contact_input.input_value() == "13800001111"

                    confirm_button = dialog.locator(".dialog__actions .btn--primary", has_text="提交订单")
                    confirm_button.click()

                    address_error = dialog.locator("#dialog-input-error")
                    address_error.wait_for(state="visible", timeout=5000)
                    assert address_error.inner_text() == "配送地址不能为空"
                    error_style = address_error.evaluate(
                        "el => ({color: getComputedStyle(el).color, fontSize: getComputedStyle(el).fontSize})"
                    )
                    assert error_style["color"] == "rgb(220, 38, 38)"
                    assert error_style["fontSize"] == "13px"

                    input_box = address_input.bounding_box()
                    error_box = address_error.bounding_box()
                    assert input_box is not None and error_box is not None
                    assert error_box["y"] >= input_box["y"] + input_box["height"] - 1

                    page.wait_for_function(
                        "document.activeElement && document.activeElement.id === 'dialog-input'",
                        timeout=5000,
                    )
                    assert page.evaluate("document.activeElement && document.activeElement.id") == "dialog-input"
                    assert contact_input.input_value() == "13800001111"
                    assert address_input.input_value() == ""
                    assert dialog.is_visible()
                finally:
                    browser.close()

            after_ui_orders = orders_count()
            assert after_ui_orders == before_orders, "空地址提交后 orders 计数必须不变"

            api_status, api_body = post_json(
                "/api/v1/orders",
                {
                    "store_id": store_id,
                    "address": "",
                    "contact": "13800001111",
                    "idempotency_key": "ui-05-1-empty-address",
                },
                token,
            )
            assert api_status == 400, api_body
            assert api_body.get("code") == "VALIDATION_ERROR"
            assert orders_count() == before_orders, "空地址后端 400 后 orders 计数必须不变"
        finally:
            server_process.terminate()
            try:
                server_process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server_process.kill()
                server_process.wait(timeout=5)
