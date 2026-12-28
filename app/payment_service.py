"""受控模拟支付服务（WP4 · 账本安全红线）。

职责边界（repo_layout）：
    * 受控模拟支付（result = success / failed / timeout）
    * payments.idempotency_key 服务端派生（success 固定键，failed 带随机 nonce）
    * 同事务退款（仅 UPDATE payments.status='refunded'，不新增行）
    * 410 GONE 判定（支付超时或此前已因超时取消）

本模块不直接处理 HTTP 鉴权（401/403/404 由 app/routers/orders.py 判定）；
调用方必须在调用任何写库函数前完成 401→404→403 归属判定，
本模块的函数按「已确认订单归属」设计。

安全红线：
    * 全部 SQL 使用参数化占位符
    * 仅通过 app/db.py 提供的连接对象操作数据库
    * 金额一律整型「分」
    * success 支付行唯一（幂等键 pay:{order_id}:success）
"""

from __future__ import annotations

import secrets
import sqlite3
from datetime import datetime
from typing import Any

from app.db import get_connection, now_iso

PAYMENT_SUCCESS = "success"
PAYMENT_FAILED = "failed"
PAYMENT_REFUNDED = "refunded"
PAYMENT_STATUSES: tuple[str, ...] = (PAYMENT_SUCCESS, PAYMENT_FAILED, PAYMENT_REFUNDED)

RESULT_SUCCESS = "success"
RESULT_FAILED = "failed"
RESULT_TIMEOUT = "timeout"
RESULT_VALUES: tuple[str, ...] = (RESULT_SUCCESS, RESULT_FAILED, RESULT_TIMEOUT)

ORDER_PENDING_PAY = "pending_pay"
ORDER_PENDING_ACCEPT = "pending_accept"
ORDER_CANCELLED = "cancelled"
ORDER_PAID_STATUSES: tuple[str, ...] = (ORDER_PENDING_ACCEPT, "accepted", "delivering", "completed")

TIMEOUT_CANCEL_REASON = "支付超时自动取消"
STATE_INVALID_CODE = "STATE_INVALID"
CONFLICT_CODE = "CONFLICT"
GONE_CODE = "PAY_EXPIRED"


def derive_success_key(order_id: int) -> str:
    """派生成功支付幂等键（固定值，重复回调据此命中 409）。"""
    return f"pay:{order_id}:success"


def derive_failed_key(order_id: int) -> str:
    """派生失败支付幂等键（带随机 nonce，允许失败后重试）。"""
    return f"pay:{order_id}:failed:{secrets.token_hex(6)}"


def derive_payment_key(order_id: int, result: str) -> str:
    """按支付结果派生 payments.idempotency_key。

    :param order_id: 订单主键
    :param result: success / failed / timeout
    :raises ValueError: result 不在白名单内
    """
    if result == RESULT_SUCCESS:
        return derive_success_key(order_id)
    if result in (RESULT_FAILED, RESULT_TIMEOUT):
        return derive_failed_key(order_id)
    raise ValueError("未知支付结果: " + str(result))


def generate_payment_no(now: str | None = None) -> str:
    """生成支付单号：PAY + UTC 时间戳 + 6 位随机。"""
    stamp_source = now or now_iso()
    try:
        parsed = datetime.fromisoformat(stamp_source)
    except ValueError:
        parsed = datetime.now()
    return "PAY" + parsed.strftime("%Y%m%d%H%M%S") + secrets.token_hex(3).upper()


def _payment_exists(conn: sqlite3.Connection, idempotency_key: str) -> bool:
    """检查支付幂等键是否已存在。"""
    row = conn.execute(
        "SELECT id FROM payments WHERE idempotency_key = ?",
        (idempotency_key,),
    ).fetchone()
    return row is not None


def _success_payment_row(conn: sqlite3.Connection, order_id: int) -> sqlite3.Row | None:
    """读取该订单已存在的 success 支付行（唯一）。"""
    return conn.execute(
        "SELECT * FROM payments WHERE order_id = ? AND status = ? ORDER BY id ASC",
        (order_id, PAYMENT_SUCCESS),
    ).fetchone()


def _load_order(conn: sqlite3.Connection, order_id: int) -> sqlite3.Row | None:
    """读取订单行。"""
    return conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()


def _is_expired(order: sqlite3.Row | dict[str, Any], now: str) -> bool:
    """复用订单服务的支付超时判断。"""
    from app.order_service import _is_expired as order_is_expired

    return order_is_expired(str(order["pay_expire_at"]), datetime.fromisoformat(now))


def _cancel_timeout_locked(
    conn: sqlite3.Connection,
    order_id: int,
    now: str,
) -> bool:
    """同事务惰性取消超时订单（仅改 orders，不写 payments）。

    :return: 是否发生状态变更（rowcount == 1）
    """
    cursor = conn.execute(
        "UPDATE orders SET status = ?, cancel_reason = ?, updated_at = ? "
        "WHERE id = ? AND status = ?",
        (ORDER_CANCELLED, TIMEOUT_CANCEL_REASON, now, order_id, ORDER_PENDING_PAY),
    )
    return cursor.rowcount == 1


def _cancel_refund_locked(conn: sqlite3.Connection, order_id: int, now: str, cancel_reason: str = "用户取消") -> bool:
    """同事务取消订单并将已成功支付置 refunded（退款不新增行）。

    :return: 订单状态是否成功变更
    """
    order = _load_order(conn, order_id)
    if order is None:
        return False
    status = str(order["status"])
    if status not in (ORDER_PENDING_PAY, ORDER_PENDING_ACCEPT):
        return False
    cursor = conn.execute(
        "UPDATE orders SET status = ?, cancel_reason = ?, updated_at = ? "
        "WHERE id = ? AND status = ?",
        (ORDER_CANCELLED, cancel_reason, now, order_id, status),
    )
    if cursor.rowcount == 0:
        return False
    refund_payment_for_order(conn, order_id, now)
    return True


def is_pay_expired(conn: sqlite3.Connection, order_id: int, now: str | None = None) -> bool:
    """判定订单是否已超时（仅读，不写库）。"""
    current = now or now_iso()
    order = _load_order(conn, order_id)
    if order is None:
        return False
    return _is_expired(order, current)


def ensure_pay_not_expired(
    conn: sqlite3.Connection,
    order_id: int,
    now: str | None = None,
) -> bool:
    """惰性超时检查：若超时则同事务取消订单。

    本函数仅在鉴权（401→404→403）完成后调用。

    :return: True 表示未超时可继续；False 表示已超时并已取消（或已因超时取消）
    """
    current = now or now_iso()
    order = _load_order(conn, order_id)
    if order is None:
        return False
    status = str(order["status"])
    if status == ORDER_CANCELLED:
        return False
    if status != ORDER_PENDING_PAY:
        return True
    if not _is_expired(order, current):
        return True
    _cancel_timeout_locked(conn, order_id, current)
    return False


def refund_payment_for_order(
    conn: sqlite3.Connection,
    order_id: int,
    now: str | None = None,
) -> bool:
    """同事务退款：将该订单 success 支付行置 refunded（不新增行）。

    :return: 是否更新到至少一条支付记录
    """
    current = now or now_iso()
    cursor = conn.execute(
        "UPDATE payments SET status = ?, updated_at = ? WHERE order_id = ? AND status = ?",
        (PAYMENT_REFUNDED, current, order_id, PAYMENT_SUCCESS),
    )
    return cursor.rowcount > 0


def simulate_pay(
    order_id: int,
    result: str,
    *,
    conn: sqlite3.Connection | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """执行受控模拟支付（鉴权完成后调用）。

    返回结构：
        {"outcome": "success"|"failed"|"conflict"|"state_invalid"|"gone"|"not_found",
         "status": 订单当前状态, "payment": 支付记录或 None, "detail": 描述}

    语义：
        * result='success'：写 payments（唯一幂等键）并置 pending_accept，返回 outcome='success'
        * result='failed'：写 failed 行，订单保持 pending_pay，返回 outcome='failed'
        * result='timeout'：按超时路径惰性取消，返回 outcome='gone'
        * 超时或此前已因超时取消：返回 outcome='gone'，payments 无新增 success
        * 重复成功回调：返回 outcome='conflict'，success 记录仅 1 条
        * 订单非 pending_pay：返回 outcome='state_invalid'
    """
    if result not in RESULT_VALUES:
        raise ValueError("未知支付结果: " + str(result))

    current = now or now_iso()
    external = conn is not None
    connection = conn if conn is not None else get_connection()
    savepoint = "wp4_pay" if external else None
    tx_active = False
    try:
        if savepoint is not None:
            connection.execute("SAVEPOINT wp4_pay")
        else:
            connection.execute("BEGIN IMMEDIATE")
        tx_active = True

        def _commit_op() -> None:
            nonlocal tx_active
            if not tx_active:
                return
            if savepoint is not None:
                connection.execute("RELEASE SAVEPOINT wp4_pay")
            else:
                connection.commit()
            tx_active = False

        def _rollback_op() -> None:
            nonlocal tx_active
            if not tx_active:
                return
            if savepoint is not None:
                connection.execute("ROLLBACK TO SAVEPOINT wp4_pay")
                connection.execute("RELEASE SAVEPOINT wp4_pay")
            else:
                connection.rollback()
            tx_active = False

        order = _load_order(connection, order_id)
        if order is None:
            _rollback_op()
            return {"outcome": "not_found", "status": None, "payment": None, "detail": "订单不存在"}

        status = str(order["status"])
        amount = int(order["total_amount"])

        # 410 GONE：已因超时取消
        if status == ORDER_CANCELLED:
            reason = order["cancel_reason"]
            if reason == TIMEOUT_CANCEL_REASON:
                _rollback_op()
                return {
                    "outcome": "gone",
                    "status": status,
                    "payment": None,
                    "detail": TIMEOUT_CANCEL_REASON,
                }
            _rollback_op()
            return {
                "outcome": "state_invalid",
                "status": status,
                "payment": None,
                "detail": "订单已取消",
            }

        # 410 GONE：支付超时（含 result='timeout' 显式触发）
        if status == ORDER_PENDING_PAY and (result == RESULT_TIMEOUT or _is_expired(order, current)):
            if not _cancel_timeout_locked(connection, order_id, current):
                _rollback_op()
                refreshed = _load_order(connection, order_id)
                return {
                    "outcome": "conflict",
                    "status": str(refreshed["status"]) if refreshed is not None else status,
                    "payment": None,
                    "detail": CONFLICT_CODE,
                }
            _commit_op()
            refreshed = _load_order(connection, order_id)
            return {
                "outcome": "gone",
                "status": str(refreshed["status"]) if refreshed is not None else ORDER_CANCELLED,
                "payment": None,
                "detail": TIMEOUT_CANCEL_REASON,
            }

        # 重复成功回调：409 CONFLICT
        success_row = _success_payment_row(connection, order_id)
        if success_row is not None:
            _rollback_op()
            return {
                "outcome": "conflict",
                "status": status,
                "payment": dict(success_row),
                "detail": "支付已成功，请勿重复回调",
            }

        # 状态机：仅 pending_pay 可发起支付
        if status != ORDER_PENDING_PAY:
            _rollback_op()
            return {
                "outcome": "state_invalid",
                "status": status,
                "payment": None,
                "detail": STATE_INVALID_CODE,
            }

        if result == RESULT_FAILED:
            key = derive_failed_key(order_id)
            connection.execute(
                "INSERT INTO payments "
                "(order_id, user_id, amount, payment_no, idempotency_key, result, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    order_id, int(order["user_id"]), amount, generate_payment_no(current), key,
                    RESULT_FAILED, PAYMENT_FAILED, current, current,
                ),
            )
            _commit_op()
            row = connection.execute(
                "SELECT * FROM payments WHERE idempotency_key = ?",
                (key,),
            ).fetchone()
            return {
                "outcome": "failed",
                "status": ORDER_PENDING_PAY,
                "payment": dict(row) if row is not None else None,
                "detail": "支付失败，可重新支付",
            }

        # result == RESULT_SUCCESS：幂等键固定，IntegrityError 兜底 409
        key = derive_success_key(order_id)
        try:
            connection.execute(
                "INSERT INTO payments "
                "(order_id, user_id, amount, payment_no, idempotency_key, result, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    order_id, int(order["user_id"]), amount, generate_payment_no(current), key,
                    RESULT_SUCCESS, PAYMENT_SUCCESS, current, current,
                ),
            )
        except sqlite3.IntegrityError:
            _rollback_op()
            existing = connection.execute(
                "SELECT * FROM payments WHERE idempotency_key = ?",
                (key,),
            ).fetchone()
            if existing is None:
                raise
            return {
                "outcome": "conflict",
                "status": status,
                "payment": dict(existing) if existing is not None else None,
                "detail": "支付已成功，请勿重复回调",
            }

        cursor = connection.execute(
            "UPDATE orders SET status = ?, updated_at = ? WHERE id = ? AND status = ?",
            (ORDER_PENDING_ACCEPT, current, order_id, ORDER_PENDING_PAY),
        )
        if cursor.rowcount == 0:
            _rollback_op()
            return {
                "outcome": "conflict",
                "status": status,
                "payment": None,
                "detail": CONFLICT_CODE,
            }
        _commit_op()
        row = connection.execute(
            "SELECT * FROM payments WHERE idempotency_key = ?",
            (key,),
        ).fetchone()
        return {
            "outcome": "success",
            "status": ORDER_PENDING_ACCEPT,
            "payment": dict(row) if row is not None else None,
            "detail": "支付成功",
        }
    except BaseException:
        if tx_active:
            try:
                if savepoint is not None:
                    connection.execute("ROLLBACK TO SAVEPOINT wp4_pay")
                    connection.execute("RELEASE SAVEPOINT wp4_pay")
                else:
                    connection.rollback()
            except sqlite3.Error:
                pass
            tx_active = False
        raise
    finally:
        if not external:
            connection.close()


def pay_order(actor: dict[str, Any], order_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    """检查归属后执行模拟支付，并转换业务错误。"""
    from fastapi import HTTPException

    conn = get_connection()
    try:
        order = _load_order(conn, order_id)
        if order is None:
            raise HTTPException(404, detail={"code": "NOT_FOUND", "detail": "订单不存在"})
        if int(order["user_id"]) != actor.get("user_id"):
            raise HTTPException(403, detail={"code": "FORBIDDEN", "detail": "无权操作该订单"})
        result = payload.get("result")
        if result not in RESULT_VALUES:
            raise HTTPException(400, detail={"code": "VALIDATION_ERROR", "detail": "支付结果非法"})
        conn.execute("BEGIN IMMEDIATE")
        try:
            response = simulate_pay(order_id, result, conn=conn)
            if response["outcome"] in ("success", "failed", "gone"):
                conn.commit()
            else:
                conn.rollback()
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
            raise
    finally:
        conn.close()
    errors = {
        "not_found": (404, "NOT_FOUND"),
        "state_invalid": (400, "STATE_INVALID"),
        "conflict": (409, "CONFLICT"),
        "gone": (410, "PAY_EXPIRED"),
    }
    if response["outcome"] in errors:
        status, code = errors[response["outcome"]]
        raise HTTPException(status, detail={"code": code, "detail": response["detail"]})
    payment = response["payment"]
    return {
        "id": order_id,
        "status": response["status"],
        "payment": {
            "payment_no": payment["payment_no"],
            "status": payment["status"],
            "amount": int(payment["amount"]),
        },
    }


def cancel_order(
    order_id: int,
    *,
    conn: sqlite3.Connection | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """顾客取消订单（鉴权完成后调用）：同事务退款。

    返回结构：
        {"outcome": "success"|"state_invalid"|"conflict"|"not_found",
         "status": 订单当前状态, "payment_status": 支付状态或 None, "detail": 描述}
    """
    current = now or now_iso()
    external = conn is not None
    connection = conn if conn is not None else get_connection()
    savepoint = "wp4_cancel" if external else None
    tx_active = False
    try:
        if savepoint is not None:
            connection.execute("SAVEPOINT wp4_cancel")
        else:
            connection.execute("BEGIN IMMEDIATE")
        tx_active = True

        def _commit_op() -> None:
            nonlocal tx_active
            if not tx_active:
                return
            if savepoint is not None:
                connection.execute("RELEASE SAVEPOINT wp4_cancel")
            else:
                connection.commit()
            tx_active = False

        def _rollback_op() -> None:
            nonlocal tx_active
            if not tx_active:
                return
            if savepoint is not None:
                connection.execute("ROLLBACK TO SAVEPOINT wp4_cancel")
                connection.execute("RELEASE SAVEPOINT wp4_cancel")
            else:
                connection.rollback()
            tx_active = False

        order = _load_order(connection, order_id)
        if order is None:
            _rollback_op()
            return {
                "outcome": "not_found",
                "status": None,
                "payment_status": None,
                "detail": "订单不存在",
            }
        status = str(order["status"])
        if status not in (ORDER_PENDING_PAY, ORDER_PENDING_ACCEPT):
            _rollback_op()
            return {
                "outcome": "state_invalid",
                "status": status,
                "payment_status": None,
                "detail": STATE_INVALID_CODE,
            }

        cursor = connection.execute(
            "UPDATE orders SET status = ?, cancel_reason = ?, updated_at = ? "
            "WHERE id = ? AND status = ?",
            (ORDER_CANCELLED, "用户取消", current, order_id, status),
        )
        if cursor.rowcount == 0:
            _rollback_op()
            refreshed = _load_order(connection, order_id)
            return {
                "outcome": "conflict",
                "status": str(refreshed["status"]) if refreshed is not None else status,
                "payment_status": None,
                "detail": CONFLICT_CODE,
            }
        refund_payment_for_order(connection, order_id, current)
        _commit_op()
        refreshed = _load_order(connection, order_id)
        pay_row = connection.execute(
            "SELECT status FROM payments WHERE order_id = ? ORDER BY id DESC",
            (order_id,),
        ).fetchone()
        return {
            "outcome": "success",
            "status": str(refreshed["status"]) if refreshed is not None else ORDER_CANCELLED,
            "payment_status": str(pay_row["status"]) if pay_row is not None else None,
            "detail": "订单已取消",
        }
    except BaseException:
        if tx_active:
            try:
                if savepoint is not None:
                    connection.execute("ROLLBACK TO SAVEPOINT wp4_cancel")
                    connection.execute("RELEASE SAVEPOINT wp4_cancel")
                else:
                    connection.rollback()
            except sqlite3.Error:
                pass
            tx_active = False
        raise
    finally:
        if not external:
            connection.close()


def list_payments(
    order_id: int,
    *,
    conn: sqlite3.Connection | None = None,
) -> list[dict[str, Any]]:
    """读取订单全部支付流水（账本审计用）。"""
    external = conn is not None
    connection = conn if conn is not None else get_connection()
    try:
        rows = connection.execute(
            "SELECT * FROM payments WHERE order_id = ? ORDER BY id ASC",
            (order_id,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        if not external:
            connection.close()
