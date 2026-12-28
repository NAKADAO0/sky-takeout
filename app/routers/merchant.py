"""商家工作区路由（WP2）。

职责：
    1. 商家店铺读写与营业/打烊切换（MERCH-01，本店隔离）
    2. 菜品 CRUD 与 on_sale 上下架（MERCH-02，跨店 403 并写拒绝审计）
    3. 订单看板（MERCH-05，仅本店）
    4. 订单状态机流转与拒单（MERCH-03/MERCH-04，乐观锁 + 同事务退款）
    5. 商家统计（MERCH-05，仅 completed）

鉴权约定：
    - 通过 app.routers.auth.get_identity 解析 Token（401）；
    - 通过 app.auth.require_merchant 实时查库校验 role/停用/审核状态（403，AUTH-05）；
    - 所有业务数据查询均以本店 merchant_id 过滤，跨店访问返回 403 并写 audit_logs。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field

from app import auth as _auth
from app import audit as _audit
from app import db as _db
from app.routers.auth import get_identity as _get_identity

class MerchantRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request):
            try:
                return await handler(request)
            except HTTPException as exc:
                detail = exc.detail
                if isinstance(detail, dict) and "code" in detail and "detail" in detail:
                    content = {"code": str(detail["code"]), "detail": str(detail["detail"])}
                else:
                    content = {"code": str(detail), "detail": str(detail)}
                return JSONResponse(status_code=exc.status_code, content=content, headers=exc.headers)

        return handle


router = APIRouter(tags=["merchant"], route_class=MerchantRoute)

ALLOWED_ACTIONS: tuple[str, ...] = ("accept", "reject", "deliver", "complete")
ACTION_TARGET_STATUS: dict[str, str] = {
    "accept": "pending_accept",
    "reject": "pending_accept",
    "deliver": "accepted",
    "complete": "delivering",
}
ACTION_NEXT_STATUS: dict[str, str] = {
    "accept": "accepted",
    "reject": "cancelled",
    "deliver": "delivering",
    "complete": "completed",
}
BUSINESS_STATUSES: tuple[str, ...] = ("open", "closed")
PAYMENT_SUCCESS: str = "success"
PAYMENT_REFUNDED: str = "refunded"


def _conn() -> sqlite3.Connection:
    """唯一数据库出口：始终经 app.db.get_connection() 获取连接。"""
    return _db.get_connection()


def _merchant_actor(request: Request) -> dict[str, Any]:
    """鉴权后返回商家 actor 上下文（含实时校验的 merchant_id）。"""
    return _auth.require_merchant(request)


def _write_audit(
    actor: dict[str, Any],
    action: str,
    target_type: str,
    target_id: str,
    result: str,
) -> None:
    """写入审计日志（拒绝/成功均落库）。"""
    _audit.write_audit_log(
        actor.get("actor_user_id", actor.get("user_id", 0)),
        actor.get("actor_role", actor.get("role", "merchant")),
        action,
        target_type,
        target_id,
        result,
    )


def _error(status_code: int, code: str, message: str) -> HTTPException:
    """统一中文错误包装（契约字段 code/detail）。"""
    return HTTPException(status_code=status_code, detail={"code": code, "detail": message})


def _require_positive_int(value: Any, field: str) -> int:
    """校验并返回正整数主键。"""
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise _error(400, "VALIDATION_ERROR", f"{field} 必须为整数") from exc
    if parsed <= 0:
        raise _error(400, "VALIDATION_ERROR", f"{field} 必须为正整数")
    return parsed


def _row_to_store(row: sqlite3.Row) -> dict[str, Any]:
    """店铺行转换为响应体。"""
    return {
        "id": row["id"],
        "store_name": row["store_name"],
        "description": row["description"],
        "review_status": row["review_status"],
        "reject_reason": row["reject_reason"],
        "enabled": row["enabled"],
        "business_status": row["business_status"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _row_to_dish(row: sqlite3.Row) -> dict[str, Any]:
    """菜品行转换为响应体。"""
    return {
        "id": row["id"],
        "store_id": row["store_id"],
        "category_id": row["category_id"],
        "name": row["name"],
        "price": row["price"],
        "description": row["description"],
        "spec": row["spec"],
        "on_sale": row["on_sale"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _row_to_order(row: sqlite3.Row) -> dict[str, Any]:
    """订单行转换为响应体（金额保持整型分）。"""
    return {
        "id": row["id"],
        "order_no": row["order_no"],
        "user_id": row["user_id"],
        "store_id": row["store_id"],
        "address": row["address"],
        "contact": row["contact"],
        "total_amount": row["total_amount"],
        "status": row["status"],
        "cancel_reason": row["cancel_reason"],
        "pay_expire_at": row["pay_expire_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


# ---------------------------------------------------------------------------
# 请求体
# ---------------------------------------------------------------------------

class StorePatchPayload(BaseModel):
    """商家店铺资料更新载荷（全部可选）。"""

    store_name: str | None = Field(default=None)
    description: str | None = Field(default=None)
    business_status: str | None = Field(default=None)


class DishCreatePayload(BaseModel):
    """新增菜品载荷。"""

    name: str
    price: int
    category_id: int | None = None
    description: str = ""
    spec: str = "standard"
    on_sale: int = 1


class DishPatchPayload(BaseModel):
    """菜品更新载荷（全部可选）。"""

    name: str | None = Field(default=None)
    price: int | None = Field(default=None)
    category_id: int | None = Field(default=None)
    description: str | None = Field(default=None)
    spec: str | None = Field(default=None)
    on_sale: int | None = Field(default=None)


class TransitionPayload(BaseModel):
    """订单流转载荷。"""

    action: str
    reason: str | None = Field(default=None)


# ---------------------------------------------------------------------------
# 商家店铺
# ---------------------------------------------------------------------------

@router.get("/merchant/store")
def get_store(request: Request) -> dict[str, Any]:
    """读取本店资料（MERCH-01）。"""
    actor = _merchant_actor(request)
    merchant_id = int(actor["merchant_id"])
    conn = _conn()
    row = conn.execute("SELECT * FROM merchants WHERE id = ?", (merchant_id,)).fetchone()
    if row is None:
        raise _error(404, "NOT_FOUND", "店铺不存在")
    return _row_to_store(row)


@router.patch("/merchant/store")
def patch_store(payload: StorePatchPayload, request: Request) -> dict[str, Any]:
    """更新本店资料与营业状态（MERCH-01）。"""
    actor = _merchant_actor(request)
    merchant_id = int(actor["merchant_id"])

    fields: list[str] = []
    params: list[Any] = []
    if payload.store_name is not None:
        name = payload.store_name.strip()
        if not name:
            raise _error(400, "VALIDATION_ERROR", "店铺名称不能为空")
        fields.append("store_name = ?")
        params.append(name)
    if payload.description is not None:
        fields.append("description = ?")
        params.append(payload.description)
    if payload.business_status is not None:
        if payload.business_status not in BUSINESS_STATUSES:
            raise _error(400, "VALIDATION_ERROR", "营业状态仅支持 open 或 closed")
        fields.append("business_status = ?")
        params.append(payload.business_status)
    if not fields:
        raise _error(400, "VALIDATION_ERROR", "未提供任何可更新字段")

    now = _db.now_iso()
    fields.append("updated_at = ?")
    params.append(now)
    params.append(merchant_id)

    conn = _conn()
    sql = "UPDATE merchants SET " + ", ".join(fields) + " WHERE id = ?"
    with _db.transaction(conn) as tx:
        cursor = tx.execute(sql, tuple(params))
        if cursor.rowcount == 0:
            raise _error(404, "NOT_FOUND", "店铺不存在")
        row = tx.execute("SELECT * FROM merchants WHERE id = ?", (merchant_id,)).fetchone()
    _write_audit(actor, "merchant.store.update", "merchant", str(merchant_id), "success")
    return _row_to_store(row)


# ---------------------------------------------------------------------------
# 菜品 CRUD
# ---------------------------------------------------------------------------

@router.get("/merchant/dishes")
def list_dishes(request: Request) -> dict[str, Any]:
    """列出本店全部菜品（含已下架，MERCH-02）。"""
    actor = _merchant_actor(request)
    merchant_id = int(actor["merchant_id"])
    conn = _conn()
    rows = conn.execute(
        "SELECT * FROM dishes WHERE store_id = ? ORDER BY id",
        (merchant_id,),
    ).fetchall()
    return {"items": [_row_to_dish(row) for row in rows]}


@router.post("/merchant/dishes")
def create_dish(payload: DishCreatePayload, request: Request) -> dict[str, Any]:
    """新增本店菜品（MERCH-02）。"""
    actor = _merchant_actor(request)
    merchant_id = int(actor["merchant_id"])

    name = payload.name.strip()
    if not name:
        raise _error(400, "VALIDATION_ERROR", "菜品名称不能为空")
    price = _require_positive_int(payload.price, "price")
    category_id = (
        _require_positive_int(payload.category_id, "category_id")
        if payload.category_id is not None else None
    )
    spec = payload.spec.strip() or "standard"
    if payload.on_sale not in (0, 1):
        raise _error(400, "VALIDATION_ERROR", "on_sale 仅支持 0 或 1")

    conn = _conn()
    now = _db.now_iso()
    with _db.transaction(conn) as tx:
        if category_id is None:
            category = tx.execute(
                "SELECT id FROM categories WHERE status = 'enabled' AND enabled = 1 ORDER BY sort, id LIMIT 1"
            ).fetchone()
            if category is None:
                raise _error(400, "VALIDATION_ERROR", "没有可用分类")
            category_id = int(category["id"])
        else:
            category = tx.execute("SELECT id FROM categories WHERE id = ?", (category_id,)).fetchone()
            if category is None:
                raise _error(404, "NOT_FOUND", "分类不存在")
        cursor = tx.execute(
            """INSERT INTO dishes
               (store_id, category_id, name, price, description, spec, on_sale, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                merchant_id,
                category_id,
                name,
                price,
                payload.description,
                spec,
                payload.on_sale,
                now,
                now,
            ),
        )
        row = tx.execute("SELECT * FROM dishes WHERE id = ?", (cursor.lastrowid,)).fetchone()
    _write_audit(actor, "merchant.dish.create", "dish", str(row["id"]), "success")
    return _row_to_dish(row)


@router.patch("/merchant/dishes/{dish_id}")
def patch_dish(dish_id: int, payload: DishPatchPayload, request: Request) -> dict[str, Any]:
    """更新本店菜品（含 on_sale 上下架，MERCH-02）。"""
    actor = _merchant_actor(request)
    merchant_id = int(actor["merchant_id"])
    dish_pk = _require_positive_int(dish_id, "dish_id")

    fields: list[str] = []
    params: list[Any] = []
    if payload.name is not None:
        name = payload.name.strip()
        if not name:
            raise _error(400, "VALIDATION_ERROR", "菜品名称不能为空")
        fields.append("name = ?")
        params.append(name)
    if payload.price is not None:
        fields.append("price = ?")
        params.append(_require_positive_int(payload.price, "price"))
    if payload.category_id is not None:
        fields.append("category_id = ?")
        params.append(_require_positive_int(payload.category_id, "category_id"))
    if payload.description is not None:
        fields.append("description = ?")
        params.append(payload.description)
    if payload.spec is not None:
        fields.append("spec = ?")
        params.append(payload.spec.strip() or "standard")
    if payload.on_sale is not None:
        if payload.on_sale not in (0, 1):
            raise _error(400, "VALIDATION_ERROR", "on_sale 仅支持 0 或 1")
        fields.append("on_sale = ?")
        params.append(payload.on_sale)
    if not fields:
        raise _error(400, "VALIDATION_ERROR", "未提供任何可更新字段")

    now = _db.now_iso()
    fields.append("updated_at = ?")
    params.append(now)
    params.append(dish_pk)
    params.append(merchant_id)

    conn = _conn()
    sql = "UPDATE dishes SET " + ", ".join(fields) + " WHERE id = ? AND store_id = ?"
    with _db.transaction(conn) as tx:
        target = tx.execute("SELECT * FROM dishes WHERE id = ?", (dish_pk,)).fetchone()
        if target is None:
            raise _error(404, "NOT_FOUND", "菜品不存在")
        if int(target["store_id"]) != merchant_id:
            tx.rollback()
            _write_audit(actor, "merchant.dish.update", "dish", str(dish_pk), "denied")
            raise _error(403, "FORBIDDEN", "无权操作其他商家的菜品")
        if payload.category_id is not None:
            category = tx.execute("SELECT id FROM categories WHERE id = ?", (payload.category_id,)).fetchone()
            if category is None:
                raise _error(404, "NOT_FOUND", "分类不存在")
        cursor = tx.execute(sql, tuple(params))
        if cursor.rowcount == 0:
            raise _error(409, "CONFLICT", "菜品状态已被其他请求变更")
        row = tx.execute("SELECT * FROM dishes WHERE id = ?", (dish_pk,)).fetchone()
    _write_audit(actor, "merchant.dish.update", "dish", str(dish_pk), "success")
    return _row_to_dish(row)


@router.delete("/merchant/dishes/{dish_id}")
def delete_dish(dish_id: int, request: Request) -> dict[str, Any]:
    """删除本店菜品（MERCH-02，本店隔离）。"""
    actor = _merchant_actor(request)
    merchant_id = int(actor["merchant_id"])
    dish_pk = _require_positive_int(dish_id, "dish_id")

    conn = _conn()
    with _db.transaction(conn) as tx:
        target = tx.execute("SELECT * FROM dishes WHERE id = ?", (dish_pk,)).fetchone()
        if target is None:
            raise _error(404, "NOT_FOUND", "菜品不存在")
        if int(target["store_id"]) != merchant_id:
            tx.rollback()
            _write_audit(actor, "merchant.dish.delete", "dish", str(dish_pk), "denied")
            raise _error(403, "FORBIDDEN", "无权操作其他商家的菜品")
        cursor = tx.execute("DELETE FROM dishes WHERE id = ? AND store_id = ?", (dish_pk, merchant_id))
        if cursor.rowcount == 0:
            raise _error(409, "CONFLICT", "菜品状态已被其他请求变更")
    _write_audit(actor, "merchant.dish.delete", "dish", str(dish_pk), "success")
    return {"id": dish_pk, "deleted": True}


# ---------------------------------------------------------------------------
# 订单看板与状态机
# ---------------------------------------------------------------------------

@router.get("/merchant/orders")
def list_orders(request: Request, status: str | None = None) -> dict[str, Any]:
    """本店订单看板（MERCH-05），可按状态过滤。"""
    actor = _merchant_actor(request)
    merchant_id = int(actor["merchant_id"])
    conn = _conn()
    if status is None or not status.strip():
        rows = conn.execute(
            "SELECT * FROM orders WHERE store_id = ? ORDER BY id DESC",
            (merchant_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM orders WHERE store_id = ? AND status = ? ORDER BY id DESC",
            (merchant_id, status.strip()),
        ).fetchall()
    return {"items": [_row_to_order(row) for row in rows]}


@router.post("/merchant/orders/{order_id}/transition")
def transition_order(order_id: int, payload: TransitionPayload, request: Request) -> dict[str, Any]:
    """订单状态机流转与拒单（MERCH-03/MERCH-04）。

    白名单：pending_accept→accepted / cancelled(拒单)、accepted→delivering、
    delivering→completed；其余跳级、回退与终态再流转在触库前拒绝。
    """
    actor = _merchant_actor(request)
    merchant_id = int(actor["merchant_id"])
    order_pk = _require_positive_int(order_id, "order_id")
    action = (payload.action or "").strip().lower()
    if action not in ALLOWED_ACTIONS:
        raise _error(400, "VALIDATION_ERROR", "action 仅支持 accept、reject、deliver、complete")

    reason: str | None = None
    if action == "reject":
        reason = (payload.reason or "").strip()
        if not reason:
            raise _error(400, "VALIDATION_ERROR", "拒单必须填写原因")

    expected_status = ACTION_TARGET_STATUS[action]
    next_status = ACTION_NEXT_STATUS[action]
    now = _db.now_iso()

    conn = _conn()
    with _db.transaction(conn) as tx:
        order = tx.execute("SELECT * FROM orders WHERE id = ?", (order_pk,)).fetchone()
        if order is None:
            raise _error(404, "NOT_FOUND", "订单不存在")
        if int(order["store_id"]) != merchant_id:
            tx.rollback()
            _write_audit(actor, "merchant.order.transition", "order", str(order_pk), "denied")
            raise _error(403, "FORBIDDEN", "无权操作其他商家的订单")
        current_status = str(order["status"])
        if current_status != expected_status:
            raise _error(
                400,
                "STATE_INVALID",
                f"当前状态 {current_status} 不允许执行 {action}",
            )

        if action == "reject":
            cursor = tx.execute(
                """UPDATE orders SET status = ?, cancel_reason = ?, updated_at = ?
                   WHERE id = ? AND status = ?""",
                (next_status, reason, now, order_pk, expected_status),
            )
        else:
            cursor = tx.execute(
                """UPDATE orders SET status = ?, updated_at = ?
                   WHERE id = ? AND status = ?""",
                (next_status, now, order_pk, expected_status),
            )
        if cursor.rowcount == 0:
            raise _error(409, "CONFLICT", "订单状态已被其他请求变更")

        if action == "reject":
            tx.execute(
                """UPDATE payments SET status = ?, updated_at = ?
                   WHERE order_id = ? AND status = ?""",
                (PAYMENT_REFUNDED, now, order_pk, PAYMENT_SUCCESS),
            )

        updated = tx.execute("SELECT * FROM orders WHERE id = ?", (order_pk,)).fetchone()
        from app.order_service import serialize_order

        result = serialize_order(tx, dict(updated))

    _write_audit(actor, "merchant.order.transition", "order", str(order_pk), "success")
    return result


# ---------------------------------------------------------------------------
# 商家统计
# ---------------------------------------------------------------------------

@router.get("/merchant/stats")
def get_stats(request: Request) -> dict[str, Any]:
    """商家统计（MERCH-05）：仅统计本店 completed 订单。"""
    actor = _merchant_actor(request)
    merchant_id = int(actor["merchant_id"])
    conn = _conn()
    row = conn.execute(
        """SELECT COUNT(*) AS completed_count, COALESCE(SUM(total_amount), 0) AS sales_amount
           FROM orders WHERE store_id = ? AND status = ?""",
        (merchant_id, "completed"),
    ).fetchone()
    return {
        "completed_count": int(row["completed_count"]),
        "sales_amount": int(row["sales_amount"]),
    }
