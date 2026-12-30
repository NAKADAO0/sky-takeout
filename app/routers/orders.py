"""订单路由（WP4 · M1 顾客工作区）。

职责边界：
    - 下单、订单列表/详情、受控模拟支付、取消、确认收货。
    - 严格 401→404→403 判定顺序，403 之前禁止任何超时写库。
    - 业务逻辑全部委托 app/order_service.py 与 app/payment_service.py。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Request
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

from app.auth import get_current_actor

class OrderRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request):
            try:
                return await handler(request)
            except _order_service().OrderError as exc:
                return JSONResponse(status_code=exc.status_code, content={"code": exc.code, "detail": exc.message})
            except HTTPException as exc:
                if isinstance(exc.detail, dict) and "code" in exc.detail:
                    return JSONResponse(status_code=exc.status_code, content=exc.detail, headers=exc.headers)
                raise

        return handle


router = APIRouter(prefix="/orders", tags=["orders"], route_class=OrderRoute)


# 模块级延迟导入：保证基座可在缺少业务模块时启动。
def _order_service() -> Any:
    import app.order_service as order_service

    return order_service


def _payment_service() -> Any:
    import app.payment_service as payment_service

    return payment_service


def _audit_service() -> Any:
    import app.audit as audit

    return audit


def _db_module() -> Any:
    import app.db as db

    return db


def _forbidden(actor: dict[str, Any], action: str, target_id: str) -> None:
    """403 统一处理：写拒绝审计并抛出 HTTPException。"""
    try:
        _audit_service().record_audit(
            actor_user_id=actor.get("user_id", 0),
            actor_role=actor.get("role", "unknown"),
            action=action,
            target_type="order",
            target_id=target_id,
            result="denied",
        )
    except Exception:  # noqa: BLE001 - 审计失败不掩盖业务异常
        pass
    raise HTTPException(status_code=403, detail={"code": "FORBIDDEN", "detail": "无权限"})


def _load_order(order_id: int, actor: dict[str, Any], action: str) -> dict[str, Any]:
    """读取订单：401→404→403 严格顺序，403 前禁止任何写库。"""
    row = None
    if 0 < order_id < (1 << 63):
        conn = _db_module().get_connection()
        try:
            row = conn.execute(
                "SELECT id, user_id, store_id, status FROM orders WHERE id = ?",
                (order_id,),
            ).fetchone()
        finally:
            conn.close()
    if row is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "detail": "订单不存在"})
    if row["user_id"] != actor.get("user_id"):
        _forbidden(actor, action, str(order_id))
    return dict(row)


@router.post("")
def create_order(
    request: Request,
    actor: dict[str, Any] = Depends(get_current_actor),
    payload: dict[str, Any] = Body(default={}),
):
    """显式催单独立处理，其余请求沿用原下单校验和事务。"""
    service = _order_service()
    remind = payload.get("action") == "remind"
    conn = _db_module().get_connection()
    try:
        with _db_module().transaction(conn):
            if remind:
                return service.remind_order(
                    conn, payload.get("order_id"), actor["user_id"], actor["role"]
                )
            return service.create_order(conn, actor["user_id"], payload)
    except service.OrderError as exc:
        if remind and exc.status_code == 403:
            # 业务事务已回滚，独立记录拒绝审计。
            _forbidden(actor, "order.remind", str(payload["order_id"]))
        raise
    finally:
        conn.close()


@router.get("")
def list_orders(actor: dict[str, Any] = Depends(get_current_actor)):
    """订单列表：仅本人订单，触发惰性超时取消并返回四节点进度。"""
    conn = _db_module().get_connection()
    try:
        with _db_module().transaction(conn):
            return {"items": _order_service().list_orders_for_owner(conn, actor["user_id"])}
    finally:
        conn.close()


@router.get("/{order_id}")
def get_order(
    actor: dict[str, Any] = Depends(get_current_actor),
    order_id: int = Path(..., ge=1),
):
    """订单详情：本人读取触发惰性超时，他人 403 且写审计。"""
    _load_order(order_id, actor, action="order.read")
    conn = _db_module().get_connection()
    try:
        with _db_module().transaction(conn):
            return _order_service().get_order_for_owner(conn, order_id, actor["user_id"])
    finally:
        conn.close()


@router.post("/{order_id}/pay")
def pay_order(
    actor: dict[str, Any] = Depends(get_current_actor),
    order_id: int = Path(..., ge=1),
    payload: dict[str, Any] = Body(default={}),
):
    """受控模拟支付：401→404→403，之后才允许惰性超时写库与支付账本写入。"""
    _load_order(order_id, actor, action="order.pay")
    return _payment_service().pay_order(actor=actor, order_id=order_id, payload=payload)


@router.post("/{order_id}/cancel")
def cancel_order(
    actor: dict[str, Any] = Depends(get_current_actor),
    order_id: int = Path(..., ge=1),
):
    """取消订单：委托支付服务唯一取消实现，同事务处理退款。"""
    _load_order(order_id, actor, action="order.cancel")
    result = _payment_service().cancel_order(order_id)
    outcome = result.get("outcome")
    if outcome != "success":
        status_code, code = {
            "not_found": (404, "NOT_FOUND"),
            "state_invalid": (400, "STATE_INVALID"),
            "conflict": (409, "CONFLICT"),
        }.get(outcome, (500, "INTERNAL_ERROR"))
        raise HTTPException(
            status_code=status_code,
            detail={"code": code, "detail": result.get("detail", "取消失败")},
        )
    return result


@router.post("/{order_id}/confirm-receipt")
def confirm_receipt(
    actor: dict[str, Any] = Depends(get_current_actor),
    order_id: int = Path(..., ge=1),
):
    """确认收货：仅 delivering 可流转 completed，乐观锁 rowcount==0 返回 409。"""
    _load_order(order_id, actor, action="order.confirm_receipt")
    conn = _db_module().get_connection()
    try:
        with _db_module().transaction(conn):
            return _order_service().confirm_receipt(conn, order_id, actor["user_id"])
    finally:
        conn.close()
