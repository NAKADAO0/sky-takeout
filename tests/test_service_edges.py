"""订单与支付服务真实边界分支单元测试（补强分支覆盖率 >= 80%）。"""

from __future__ import annotations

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
