"""商家工作区路由（WP2）。

职责：
    1. 商家店铺读写与营业/打烊切换（MERCH-01，本店隔离）
    2. 菜品 CRUD 与 on_sale 上下架（MERCH-02，跨店 403 并写拒绝审计）
    3. 订单看板（MERCH-05，仅本店）
    4. 订单状态机流转与拒单（MERCH-03/MERCH-04，乐观锁 + 同事务退款）
    5. 商家统计（MERCH-05，仅 completed）

鉴权约定：
    - 通过 app.routers.auth.get_identity 解析 Token（401）；
    - 通过 app.auth.require_merchant 实时查库校验商家角色及账号、店铺启用状态（403，AUTH-05），审核状态影响顾客侧可见性；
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
BUSINESS_STATUSES: tuple[str, ...] = ("open", "closed")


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
    *,
    conn: sqlite3.Connection | None = None,
) -> None:
    """成功审计与业务共用事务，拒绝审计在回滚后独立写入。"""
    _audit.write_audit_log(
        actor["actor_user_id"],
        actor["actor_role"],
        action,
        target_type,
        target_id,
        result,
        conn=conn,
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
    conn = _conn()
    try:
        row = conn.execute(
            "SELECT * FROM merchants WHERE id = ?", (int(actor["merchant_id"]),)
        ).fetchone()
        if row is None:
            raise _error(404, "NOT_FOUND", "店铺不存在")
        return _row_to_store(row)
    finally:
        conn.close()


@router.patch("/merchant/store")
def patch_store(payload: StorePatchPayload, request: Request) -> dict[str, Any]:
    """更新本店资料与营业状态（MERCH-01）。"""
    actor = _merchant_actor(request)
    merchant_id = int(actor["merchant_id"])
    name = payload.store_name.strip() if payload.store_name is not None else None
    if payload.store_name is not None and not name:
        raise _error(400, "VALIDATION_ERROR", "店铺名称不能为空")
    updates: dict[str, Any] = {"store_name": name} if name is not None else {}
    if payload.description is not None:
        updates["description"] = payload.description
    if payload.business_status is not None and payload.business_status not in BUSINESS_STATUSES:
        raise _error(400, "VALIDATION_ERROR", "营业状态仅支持 open 或 closed")
    if payload.business_status is not None:
        updates["business_status"] = payload.business_status
    if not updates:
        raise _error(400, "VALIDATION_ERROR", "未提供任何可更新字段")

    now = _db.now_iso()
    conn = _conn()
    try:
        with _db.transaction(conn) as tx:
            cursor = tx.execute(
                """UPDATE merchants SET store_name = COALESCE(?, store_name),
                   description = COALESCE(?, description),
                   business_status = COALESCE(?, business_status), updated_at = ?
                   WHERE id = ?""",
                (
                    updates.get("store_name"),
                    updates.get("description"),
                    updates.get("business_status"),
                    now,
                    merchant_id,
                ),
            )
            if cursor.rowcount == 0:
                raise _error(404, "NOT_FOUND", "店铺不存在")
            row = tx.execute("SELECT * FROM merchants WHERE id = ?", (merchant_id,)).fetchone()
            store = _row_to_store(row)
            _write_audit(actor, "merchant.store.update", "merchant", str(merchant_id), "success", conn=tx)
        return store
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 菜品 CRUD
# ---------------------------------------------------------------------------

@router.get("/merchant/dishes")
def list_dishes(request: Request) -> dict[str, Any]:
    """列出本店全部菜品（含已下架，MERCH-02）。"""
    actor = _merchant_actor(request)
    merchant_id = int(actor["merchant_id"])
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT * FROM dishes WHERE store_id = ? ORDER BY id",
            (merchant_id,),
        ).fetchall()
        return {"items": [_row_to_dish(row) for row in rows]}
    finally:
        conn.close()


@router.post("/merchant/dishes")
def create_dish(payload: DishCreatePayload, request: Request) -> dict[str, Any]:
    """新增本店菜品（MERCH-02）。"""
    conn = None
    try:
        actor = _merchant_actor(request)
        merchant_id = int(actor["merchant_id"])

        name = payload.name.strip()
        if not name:
            raise _error(400, "VALIDATION_ERROR", "菜品名称不能为空")
        price = _require_positive_int(payload.price, "price")
        category_id = (
            _require_positive_int(payload.category_id, "category_id")
            if payload.category_id is not None
            else None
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
                category = tx.execute(
                    "SELECT id FROM categories WHERE id = ?", (category_id,)
                ).fetchone()
                if category is None:
                    raise _error(404, "NOT_FOUND", "分类不存在")
            cursor = tx.execute(
                """INSERT INTO dishes
                   (store_id, category_id, name, price, description, spec, on_sale, created_at, updated_at)
                   SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?
                   WHERE NOT EXISTS (
                       SELECT 1 FROM dishes WHERE store_id = ? AND name = ? AND spec = ?
                   )""",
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
                    merchant_id,
                    name,
                    spec,
                ),
            )
            if cursor.rowcount == 0:
                raise _error(409, "CONFLICT", "本店已存在同名同规格的菜品")
            row = tx.execute(
                "SELECT * FROM dishes WHERE id = ?", (cursor.lastrowid,)
            ).fetchone()
            dish = _row_to_dish(row)
            _write_audit(actor, "merchant.dish.create", "dish", str(dish["id"]), "success", conn=tx)
        return dish
    except sqlite3.OperationalError as exc:
        message = str(exc).lower()
        if "locked" in message or "busy" in message:
            raise _error(409, "CONFLICT", "菜品写入冲突，请稍后重试") from exc
        raise
    finally:
        if conn is not None:
            conn.close()


@router.patch("/merchant/dishes/{dish_id}")
def patch_dish(dish_id: int, payload: DishPatchPayload, request: Request) -> dict[str, Any]:
    """更新本店菜品（含 on_sale 上下架，MERCH-02）。"""
    actor = _merchant_actor(request)
    merchant_id = int(actor["merchant_id"])
    dish_pk = _require_positive_int(dish_id, "dish_id")
    name = payload.name.strip() if payload.name is not None else None
    if payload.name is not None and not name:
        raise _error(400, "VALIDATION_ERROR", "菜品名称不能为空")
    price = _require_positive_int(payload.price, "price") if payload.price is not None else None
    category_id = (
        _require_positive_int(payload.category_id, "category_id")
        if payload.category_id is not None
        else None
    )
    updates: dict[str, Any] = {}
    if name is not None:
        updates["name"] = name
    if price is not None:
        updates["price"] = price
    if category_id is not None:
        updates["category_id"] = category_id
    if payload.description is not None:
        updates["description"] = payload.description
    if payload.spec is not None:
        updates["spec"] = payload.spec.strip() or "standard"
    if payload.on_sale is not None and payload.on_sale not in (0, 1):
        raise _error(400, "VALIDATION_ERROR", "on_sale 仅支持 0 或 1")
    if payload.on_sale is not None:
        updates["on_sale"] = payload.on_sale
    if not updates:
        raise _error(400, "VALIDATION_ERROR", "未提供任何可更新字段")

    now = _db.now_iso()
    conn = _conn()
    denied = False
    try:
        with _db.transaction(conn) as tx:
            target = tx.execute("SELECT * FROM dishes WHERE id = ?", (dish_pk,)).fetchone()
            if target is None:
                raise _error(404, "NOT_FOUND", "菜品不存在")
            if int(target["store_id"]) != merchant_id:
                denied = True
                raise _error(403, "FORBIDDEN", "无权操作其他商家的菜品")
            if category_id is not None:
                category = tx.execute(
                    "SELECT id FROM categories WHERE id = ?", (category_id,)
                ).fetchone()
                if category is None:
                    raise _error(404, "NOT_FOUND", "分类不存在")
            effective_name = updates.get("name", target["name"])
            effective_spec = updates.get("spec", target["spec"])
            if (effective_name, effective_spec) != (target["name"], target["spec"]):
                duplicate = tx.execute(
                    "SELECT 1 FROM dishes WHERE store_id = ? AND name = ? AND spec = ? AND id != ? LIMIT 1",
                    (merchant_id, effective_name, effective_spec, dish_pk),
                ).fetchone()
                if duplicate is not None:
                    raise _error(409, "CONFLICT", "本店已存在同名同规格的菜品")
            cursor = tx.execute(
                """UPDATE dishes SET name = COALESCE(?, name), price = COALESCE(?, price),
                   category_id = COALESCE(?, category_id), description = COALESCE(?, description),
                   spec = COALESCE(?, spec), on_sale = COALESCE(?, on_sale), updated_at = ?
                   WHERE id = ? AND store_id = ?""",
                (
                    updates.get("name"),
                    updates.get("price"),
                    updates.get("category_id"),
                    updates.get("description"),
                    updates.get("spec"),
                    updates.get("on_sale"),
                    now,
                    dish_pk,
                    merchant_id,
                ),
            )
            if cursor.rowcount == 0:
                raise _error(409, "CONFLICT", "菜品状态已被其他请求变更")
            row = tx.execute("SELECT * FROM dishes WHERE id = ?", (dish_pk,)).fetchone()
            dish = _row_to_dish(row)
            _write_audit(actor, "merchant.dish.update", "dish", str(dish_pk), "success", conn=tx)
        return dish
    except HTTPException:
        if denied:
            _write_audit(actor, "merchant.dish.update", "dish", str(dish_pk), "denied")
        raise
    finally:
        conn.close()


@router.delete("/merchant/dishes/{dish_id}")
def delete_dish(dish_id: int, request: Request) -> dict[str, Any]:
    """删除本店菜品（MERCH-02，本店隔离）。"""
    actor = _merchant_actor(request)
    merchant_id = int(actor["merchant_id"])
    dish_pk = _require_positive_int(dish_id, "dish_id")

    conn = _conn()
    denied = False
    try:
        with _db.transaction(conn) as tx:
            target = tx.execute("SELECT * FROM dishes WHERE id = ?", (dish_pk,)).fetchone()
            if target is None:
                raise _error(404, "NOT_FOUND", "菜品不存在")
            if int(target["store_id"]) != merchant_id:
                denied = True
                raise _error(403, "FORBIDDEN", "无权操作其他商家的菜品")
            referenced = tx.execute(
                """SELECT 1 WHERE EXISTS (SELECT 1 FROM cart_items WHERE dish_id = ?)
                   OR EXISTS (SELECT 1 FROM order_items WHERE dish_id = ?)""",
                (dish_pk, dish_pk),
            ).fetchone()
            if referenced is not None:
                raise _error(409, "CONFLICT", "该菜品已被购物车或历史订单引用，请改为下架")
            cursor = tx.execute(
                "DELETE FROM dishes WHERE id = ? AND store_id = ?", (dish_pk, merchant_id)
            )
            if cursor.rowcount == 0:
                raise _error(409, "CONFLICT", "菜品状态已被其他请求变更")
            _write_audit(actor, "merchant.dish.delete", "dish", str(dish_pk), "success", conn=tx)
        return {"id": dish_pk, "deleted": True}
    except HTTPException:
        if denied:
            _write_audit(actor, "merchant.dish.delete", "dish", str(dish_pk), "denied")
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 订单看板与状态机
# ---------------------------------------------------------------------------

@router.get("/merchant/orders")
def list_orders(request: Request, status: str | None = None) -> dict[str, Any]:
    """本店订单看板（MERCH-05），可按状态过滤。"""
    actor = _merchant_actor(request)
    merchant_id = int(actor["merchant_id"])
    status_value = (status or "").strip() or None
    conn = _conn()
    try:
        rows = conn.execute(
            """SELECT o.*, r.target_id IS NOT NULL AS reminded,
                      i.id AS item_id, i.dish_name, i.spec, i.quantity, i.unit_price_snapshot
               FROM orders AS o
               LEFT JOIN (
                   SELECT DISTINCT target_id, actor_user_id
                   FROM audit_logs
                   WHERE action = 'order.remind' AND target_type = 'order' AND result = 'success'
               ) AS r ON r.target_id = CAST(o.id AS TEXT) AND r.actor_user_id = o.user_id
               LEFT JOIN order_items AS i ON i.order_id = o.id
               WHERE o.store_id = ? AND (? IS NULL OR o.status = ?)
               ORDER BY o.id DESC, i.id ASC""",
            (merchant_id, status_value, status_value),
        )
        orders: dict[int, dict[str, Any]] = {}
        for row in rows:
            order_id = int(row["id"])
            if order_id not in orders:
                orders[order_id] = {
                    **_row_to_order(row),
                    "items": [],
                    "reminded": bool(row["reminded"]),
                }
            if row["item_id"] is not None:
                orders[order_id]["items"].append({
                    "dish_name": row["dish_name"],
                    "spec": row["spec"],
                    "quantity": int(row["quantity"]),
                    "unit_price_snapshot": int(row["unit_price_snapshot"]),
                })
        return {"items": list(orders.values())}
    finally:
        conn.close()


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
        reason = payload.reason
        if not reason or not reason.strip():
            raise _error(400, "VALIDATION_ERROR", "拒单必须填写原因")

    from app.order_service import OrderError, apply_transition

    conn = _conn()
    denied = False
    try:
        with _db.transaction(conn) as tx:
            order = tx.execute("SELECT * FROM orders WHERE id = ?", (order_pk,)).fetchone()
            if order is None:
                raise _error(404, "NOT_FOUND", "订单不存在")
            if int(order["store_id"]) != merchant_id:
                denied = True
                raise _error(403, "FORBIDDEN", "无权操作其他商家的订单")
            try:
                result = apply_transition(tx, order_pk, action, reason)
            except OrderError as exc:
                if exc.code == "STATE_INVALID":
                    message = f"当前状态 {order['status']} 不允许执行 {action}"
                elif exc.code == "CONFLICT":
                    message = "订单状态已被其他请求变更"
                else:
                    message = exc.message
                raise _error(exc.status_code, exc.code, message) from exc
            _write_audit(actor, "merchant.order.transition", "order", str(order_pk), "success", conn=tx)
        return result
    except HTTPException:
        if denied:
            _write_audit(actor, "merchant.order.transition", "order", str(order_pk), "denied")
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 商家统计
# ---------------------------------------------------------------------------

@router.get("/merchant/stats")
def get_stats(request: Request) -> dict[str, Any]:
    """商家统计（MERCH-05）：仅统计本店 completed 订单。"""
    actor = _merchant_actor(request)
    merchant_id = int(actor["merchant_id"])
    conn = _conn()
    try:
        row = conn.execute(
            """SELECT COUNT(*) AS completed_count, COALESCE(SUM(total_amount), 0) AS sales_amount
               FROM orders WHERE store_id = ? AND status = ?""",
            (merchant_id, "completed"),
        ).fetchone()
        return {
            "completed_count": int(row["completed_count"]),
            "sales_amount": int(row["sales_amount"]),
        }
    finally:
        conn.close()
