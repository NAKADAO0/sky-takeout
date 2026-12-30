"""订单核心服务（WP4）：下单校验与快照冻结、状态机白名单、乐观锁更新、惰性超时取消、四节点进度。

金额一律整型「分」，时间统一 ISO-8601 字符串；所有 SQL 使用参数化占位符；
数据库连接统一经 app.db.get_connection() / transaction() 获取，禁止本模块直接 sqlite3.connect。
"""

from __future__ import annotations

import secrets
from datetime import datetime, timezone
from typing import Any

PAY_TIMEOUT_CANCEL_REASON = "支付超时自动取消"
PAY_WINDOW_MINUTES = 15
STATUS_PENDING_PAY = "pending_pay"
STATUS_PENDING_ACCEPT = "pending_accept"
STATUS_ACCEPTED = "accepted"
STATUS_DELIVERING = "delivering"
STATUS_COMPLETED = "completed"
STATUS_CANCELLED = "cancelled"
VALID_STATUSES: tuple[str, ...] = (
    STATUS_PENDING_PAY,
    STATUS_PENDING_ACCEPT,
    STATUS_ACCEPTED,
    STATUS_DELIVERING,
    STATUS_COMPLETED,
    STATUS_CANCELLED,
)
TERMINAL_STATUSES: tuple[str, ...] = (STATUS_COMPLETED, STATUS_CANCELLED)
PROGRESS_NODES: tuple[str, ...] = ("已下单", "已支付", "已接单/配送中", "已完成")


class OrderError(Exception):
    """业务异常，携带 HTTP 状态码、错误码与中文提示。"""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def _db_module() -> Any:
    from app import db as db_module

    return db_module


def now_iso() -> str:
    """统一复用数据层的 ISO-8601 时间戳出口。"""
    return _db_module().now_iso()


def pay_expire_at_from(created_at: str) -> str:
    """复用数据层的支付截止时间计算。"""
    return _db_module().pay_expire_at_from(created_at)


def _is_expired(pay_expire_at: str, now: datetime | None = None) -> bool:
    current = now or datetime.now(timezone.utc)
    expire = datetime.fromisoformat(pay_expire_at)
    if current.tzinfo is None:
        current = current.replace(tzinfo=expire.tzinfo or timezone.utc)
    if expire.tzinfo is None:
        expire = expire.replace(tzinfo=current.tzinfo)
    return current > expire


def generate_order_no() -> str:
    """SO + UTC 时间戳 + 6 位随机十六进制；由调用方负责唯一性重试。"""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    return "SO" + stamp + secrets.token_hex(3).upper()


def state_error(message: str = "订单状态不允许该操作") -> OrderError:
    return OrderError(400, "STATE_INVALID", message)


def not_found() -> OrderError:
    return OrderError(404, "NOT_FOUND", "订单不存在")


def forbidden() -> OrderError:
    return OrderError(403, "FORBIDDEN", "无权操作该订单")


def conflict(message: str = "并发冲突，请刷新后重试") -> OrderError:
    return OrderError(409, "CONFLICT", message)


def validation_error(message: str) -> OrderError:
    return OrderError(400, "VALIDATION_ERROR", message)


def _fetch_order(conn: Any, order_id: int) -> dict[str, Any] | None:
    cursor = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,))
    row = cursor.fetchone()
    return dict(row) if row is not None else None


def _fetch_order_items(conn: Any, order_id: int) -> list[dict[str, Any]]:
    cursor = conn.execute(
        "SELECT * FROM order_items WHERE order_id = ? ORDER BY id",
        (order_id,),
    )
    return [dict(row) for row in cursor.fetchall()]


def compute_progress(status: str) -> list[dict[str, Any]]:
    """四节点进度：已下单、已支付、已接单/配送中、已完成。"""
    ranks = {
        STATUS_PENDING_PAY: 0,
        STATUS_PENDING_ACCEPT: 1,
        STATUS_ACCEPTED: 2,
        STATUS_DELIVERING: 2,
        STATUS_COMPLETED: 3,
        STATUS_CANCELLED: 0,
    }
    rank = ranks.get(status, -1)
    return [
        {"key": f"node_{index + 1}", "label": label, "reached": index <= rank}
        for index, label in enumerate(PROGRESS_NODES)
    ]


def serialize_order(conn: Any, order: dict[str, Any], items: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    resolved_items = _fetch_order_items(conn, int(order["id"])) if items is None else items
    return {
        "id": int(order["id"]),
        "order_no": order["order_no"],
        "user_id": int(order["user_id"]),
        "store_id": int(order["store_id"]),
        "address": order["address"],
        "contact": order["contact"],
        "total_amount": int(order["total_amount"]),
        "status": order["status"],
        "idempotency_key": order["idempotency_key"],
        "cancel_reason": order["cancel_reason"],
        "pay_expire_at": order["pay_expire_at"],
        "created_at": order["created_at"],
        "updated_at": order["updated_at"],
        "progress": compute_progress(str(order["status"])),
        "items": [
            {
                "dish_id": int(item["dish_id"]),
                "dish_name": item["dish_name"],
                "price": int(item["price"]),
                "unit_price_snapshot": int(item["unit_price_snapshot"]),
                "spec": item["spec"],
                "quantity": int(item["quantity"]),
            }
            for item in resolved_items
        ],
    }


def _validate_order_input(address: str, contact: str, idempotency_key: str) -> None:
    if address is None or not str(address).strip():
        raise validation_error("配送地址不能为空")
    if contact is None or not str(contact).strip():
        raise validation_error("联系方式不能为空")
    if idempotency_key is None or not str(idempotency_key).strip():
        raise validation_error("幂等键不能为空")


def _load_cart_for_store(conn: Any, user_id: int, store_id: int) -> list[dict[str, Any]]:
    cursor = conn.execute(
        "SELECT c.id, c.dish_id, c.quantity, c.spec, d.name, d.price, d.on_sale, d.store_id, "
        "m.enabled AS store_enabled, m.business_status, "
        "(cat.status = 'enabled' AND cat.enabled = 1) AS category_active "
        "FROM cart_items c JOIN dishes d ON d.id = c.dish_id "
        "LEFT JOIN categories cat ON cat.id = d.category_id "
        "JOIN merchants m ON m.id = d.store_id WHERE c.user_id = ? AND c.store_id = ? ORDER BY c.id",
        (user_id, store_id),
    )
    return [dict(row) for row in cursor.fetchall()]


def _insert_order(conn: Any, user_id: int, payload: dict[str, Any], now: str) -> tuple[int, str]:
    store_id = int(payload["store_id"])
    address = str(payload["address"]).strip()
    contact = str(payload["contact"]).strip()
    idempotency_key = str(payload["idempotency_key"]).strip()
    cart_rows = _load_cart_for_store(conn, user_id, store_id)
    if not cart_rows:
        raise validation_error("购物车为空")
    for row in cart_rows:
        if int(row["store_id"]) != store_id:
            raise validation_error("购物车菜品不属于该店铺")
        if int(row["on_sale"]) != 1:
            raise validation_error("存在已下架菜品")
        if not row["category_active"]:
            raise validation_error("菜品所属分类已停用")
        if int(row["store_enabled"]) != 1:
            raise validation_error("店铺已停用")
        if row["business_status"] != "open":
            raise validation_error("店铺已打烊")
        if int(row["quantity"]) < 1:
            raise validation_error("菜品数量非法")
    duplicate = conn.execute(
        "SELECT id, order_no FROM orders WHERE idempotency_key = ?",
        (idempotency_key,),
    ).fetchone()
    if duplicate is not None:
        raise conflict("幂等键重复提交")
    total_amount = sum(int(row["price"]) * int(row["quantity"]) for row in cart_rows)
    order_no = ""
    for _ in range(3):
        candidate = generate_order_no()
        exists = conn.execute("SELECT id FROM orders WHERE order_no = ?", (candidate,)).fetchone()
        if exists is None:
            order_no = candidate
            break
    if not order_no:
        raise OrderError(500, "INTERNAL_ERROR", "订单号生成失败")
    pay_expire_at = pay_expire_at_from(now)
    cursor = conn.execute(
        "INSERT INTO orders (order_no, user_id, store_id, address, contact, total_amount, status, "
        "idempotency_key, cancel_reason, pay_expire_at, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            order_no,
            user_id,
            store_id,
            address,
            contact,
            total_amount,
            STATUS_PENDING_PAY,
            idempotency_key,
            None,
            pay_expire_at,
            now,
            now,
        ),
    )
    order_id = int(cursor.lastrowid or 0)
    for row in cart_rows:
        conn.execute(
            "INSERT INTO order_items "
            "(order_id, dish_id, dish_name, price, unit_price_snapshot, spec, quantity, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                order_id,
                int(row["dish_id"]),
                row["name"],
                int(row["price"]),
                int(row["price"]),
                row["spec"],
                int(row["quantity"]),
                now,
            ),
        )
    conn.execute("DELETE FROM cart_items WHERE user_id = ? AND store_id = ?", (user_id, store_id))
    return order_id, order_no


def create_order(conn: Any, user_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    """下单：原子校验、快照冻结、清空该店购物车，失败零落库。"""
    _validate_order_input(payload.get("address"), payload.get("contact"), payload.get("idempotency_key"))
    key = str(payload["idempotency_key"]).strip()
    duplicate = conn.execute(
        "SELECT id FROM orders WHERE idempotency_key = ?", (key,)
    ).fetchone()
    if duplicate is not None:
        raise conflict("幂等键重复提交")
    stores = conn.execute(
        "SELECT DISTINCT store_id FROM cart_items WHERE user_id = ?", (user_id,)
    ).fetchall()
    if not stores:
        raise validation_error("购物车为空")
    if len(stores) != 1:
        raise validation_error("购物车包含多个店铺")
    store_id = int(stores[0][0])
    if payload.get("store_id") is not None:
        try:
            supplied = payload["store_id"]
            if isinstance(supplied, bool) or int(supplied) != store_id:
                raise ValueError("invalid store_id")
        except (TypeError, ValueError, OverflowError):
            raise validation_error("店铺参数非法")
    normalized = dict(payload)
    normalized["store_id"] = store_id
    now = now_iso()
    order_id, _ = _insert_order(conn, user_id, normalized, now)
    order = _fetch_order(conn, order_id)
    if order is None:
        raise not_found()
    return serialize_order(conn, order)


def lazy_cancel_if_expired(conn: Any, order: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """惰性超时取消：仅对本人 pending_pay 且已过期订单置 cancelled。"""
    current = dict(order)
    if current.get("status") != STATUS_PENDING_PAY:
        return current
    if not _is_expired(str(current["pay_expire_at"]), now):
        return current
    conn.execute(
        "UPDATE orders SET status = ?, cancel_reason = ?, updated_at = ? "
        "WHERE id = ? AND status = ?",
        (STATUS_CANCELLED, PAY_TIMEOUT_CANCEL_REASON, now_iso(), int(current["id"]), STATUS_PENDING_PAY),
    )
    refreshed = _fetch_order(conn, int(current["id"]))
    return refreshed if refreshed is not None else current


def get_order_for_owner(conn: Any, order_id: int, user_id: int) -> dict[str, Any]:
    """读取本人订单详情并触发惰性超时取消；他人订单 403。"""
    order = _fetch_order(conn, order_id)
    if order is None:
        raise not_found()
    if int(order["user_id"]) != int(user_id):
        raise forbidden()
    updated = lazy_cancel_if_expired(conn, order)
    return serialize_order(conn, updated)


def list_orders_for_owner(conn: Any, user_id: int) -> list[dict[str, Any]]:
    cursor = conn.execute("SELECT * FROM orders WHERE user_id = ? ORDER BY id DESC", (user_id,))
    results: list[dict[str, Any]] = []
    for row in cursor.fetchall():
        updated = lazy_cancel_if_expired(conn, dict(row))
        results.append(serialize_order(conn, updated))
    return results


def remind_order(conn: Any, order_id: object, user_id: int, role: str) -> dict[str, Any]:
    """在调用方的立即事务内核验支付和催单间隔，成功仅写入审计。"""
    from app.audit import write_audit_log

    if type(order_id) is not int or not 0 < order_id < (1 << 63):
        raise validation_error("订单编号必须为有效正整数")
    order = _fetch_order(conn, order_id)
    if order is None:
        raise not_found()
    if int(order["user_id"]) != user_id or role != "customer":
        raise forbidden()
    if order["status"] not in (STATUS_PENDING_ACCEPT, STATUS_ACCEPTED, STATUS_DELIVERING):
        raise state_error("仅已支付且未完成的订单可催单")
    paid = conn.execute(
        "SELECT 1 FROM payments WHERE order_id = ? AND user_id = ? "
        "AND status = 'success' AND amount = ? LIMIT 1",
        (order_id, user_id, order["total_amount"]),
    ).fetchone()
    if paid is None:
        raise state_error("订单没有有效的成功支付记录")
    target_id = str(order_id)
    recent = conn.execute(
        "SELECT 1 FROM audit_logs WHERE actor_user_id = ? AND action = 'order.remind' "
        "AND target_type = 'order' AND target_id = ? AND result = 'success' "
        "AND datetime(created_at) > datetime(?, '-1 minute') LIMIT 1",
        (user_id, target_id, now_iso()),
    ).fetchone()
    if recent is not None:
        raise OrderError(429, "RATE_LIMITED", "一分钟内已催过该订单，请稍后再试")
    write_audit_log(user_id, role, "order.remind", "order", target_id, "success", conn=conn)
    return {"id": order_id, "order_id": order_id, "status": order["status"], "reminded": True}


def ensure_payable(order: dict[str, Any], now: datetime | None = None) -> None:
    """支付前的状态与超时判定（410 判定），不执行写库。"""
    status = str(order["status"])
    if status == STATUS_CANCELLED:
        if order.get("cancel_reason") == PAY_TIMEOUT_CANCEL_REASON:
            raise OrderError(410, "PAY_EXPIRED", "支付超时订单已取消")
        raise state_error("订单已取消")
    if status != STATUS_PENDING_PAY:
        raise state_error("订单当前状态不允许支付")
    if _is_expired(str(order["pay_expire_at"]), now):
        raise OrderError(410, "PAY_EXPIRED", "支付超时，订单将自动取消")


def confirm_receipt(conn: Any, order_id: int, user_id: int) -> dict[str, Any]:
    """确认收货：仅 delivering 可流转 completed，乐观锁防并发覆盖。"""
    order = _fetch_order(conn, order_id)
    if order is None:
        raise not_found()
    if int(order["user_id"]) != int(user_id):
        raise forbidden()
    if str(order["status"]) != STATUS_DELIVERING:
        raise state_error("仅配送中的订单可确认收货")
    cursor = conn.execute(
        "UPDATE orders SET status = ?, updated_at = ? WHERE id = ? AND status = ?",
        (STATUS_COMPLETED, now_iso(), order_id, STATUS_DELIVERING),
    )
    if cursor.rowcount == 0:
        raise conflict()
    updated = _fetch_order(conn, order_id)
    if updated is None:
        raise not_found()
    return serialize_order(conn, updated)


def cancel_order(
    conn: Any,
    order_id: int,
    user_id: int,
    *,
    cancel_reason: str = "顾客取消",
) -> dict[str, Any]:
    """顾客取消订单：pending_pay / pending_accept 允许，已支付同事务退款。"""
    order = _fetch_order(conn, order_id)
    if order is None:
        raise not_found()
    if int(order["user_id"]) != int(user_id):
        raise forbidden()
    status = str(order["status"])
    if status not in (STATUS_PENDING_PAY, STATUS_PENDING_ACCEPT):
        raise state_error()
    cursor = conn.execute(
        "UPDATE orders SET status = ?, cancel_reason = ?, updated_at = ? WHERE id = ? AND status = ?",
        (STATUS_CANCELLED, cancel_reason, now_iso(), order_id, status),
    )
    if cursor.rowcount == 0:
        raise conflict()
    payment_status: str | None = None
    if status == STATUS_PENDING_ACCEPT:
        from app.payment_service import refund_payment_for_order

        refund_payment_for_order(conn, order_id, now_iso())
        payment_status = "refunded"
    updated = _fetch_order(conn, order_id)
    if updated is None:
        raise not_found()
    payload = serialize_order(conn, updated)
    payload["payment_status"] = payment_status
    return payload


def apply_transition(conn: Any, order_id: int, action: str, reason: str | None = None) -> dict[str, Any]:
    """商家状态机白名单流转 + 乐观锁 + 拒单同事务退款。"""
    transitions: dict[str, tuple[str, str]] = {
        "accept": (STATUS_PENDING_ACCEPT, STATUS_ACCEPTED),
        "reject": (STATUS_PENDING_ACCEPT, STATUS_CANCELLED),
        "deliver": (STATUS_ACCEPTED, STATUS_DELIVERING),
        "complete": (STATUS_DELIVERING, STATUS_COMPLETED),
    }
    if action not in transitions:
        raise state_error("不支持的流转动作")
    if action == "reject":
        if reason is None or not str(reason).strip():
            raise validation_error("拒单原因不能为空")
    expected, target = transitions[action]
    order = _fetch_order(conn, order_id)
    if order is None:
        raise not_found()
    if str(order["status"]) != expected:
        raise state_error()
    cancel_reason = reason if action == "reject" else order.get("cancel_reason")
    cursor = conn.execute(
        "UPDATE orders SET status = ?, cancel_reason = ?, updated_at = ? WHERE id = ? AND status = ?",
        (target, cancel_reason, now_iso(), order_id, expected),
    )
    if cursor.rowcount == 0:
        raise conflict()
    if action == "reject":
        from app.payment_service import refund_payment_for_order

        refund_payment_for_order(conn, order_id, now_iso())
    updated = _fetch_order(conn, order_id)
    if updated is None:
        raise not_found()
    return serialize_order(conn, updated)
