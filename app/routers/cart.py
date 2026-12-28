"""购物车加购路由（WP3）。

POST /api/v1/cart/items：鉴权后按 1~99 数量、单店隔离与四元组 (user_id, store_id, dish_id, spec)
累加规则写入 cart_items。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from app.auth import get_current_actor
from app.db import get_connection, now_iso, transaction

router = APIRouter(tags=["cart"])

MIN_QUANTITY = 1
MAX_QUANTITY = 99
DEFAULT_SPEC = "standard"


def _validation_error(detail: str) -> None:
    raise HTTPException(status_code=400, detail={"code": "VALIDATION_ERROR", "detail": detail})


def _conflict_error(detail: str) -> None:
    raise HTTPException(status_code=409, detail={"code": "CONFLICT", "detail": detail})


def _load_dish(conn: sqlite3.Connection, dish_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT id, store_id, name, on_sale FROM dishes WHERE id = ?",
        (dish_id,),
    ).fetchone()
    return dict(row) if row is not None else None


def _load_store(conn: sqlite3.Connection, store_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT id, enabled, business_status, review_status FROM merchants WHERE id = ?",
        (store_id,),
    ).fetchone()
    return dict(row) if row is not None else None


def _load_quad_item(
    conn: sqlite3.Connection, user_id: int, store_id: int, dish_id: int, spec: str
) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT id, user_id, store_id, dish_id, spec, quantity FROM cart_items "
        "WHERE user_id = ? AND store_id = ? AND dish_id = ? AND spec = ?",
        (user_id, store_id, dish_id, spec),
    ).fetchone()
    return dict(row) if row is not None else None


def _existing_store_id(conn: sqlite3.Connection, user_id: int) -> int | None:
    row = conn.execute(
        "SELECT store_id FROM cart_items WHERE user_id = ? LIMIT 1",
        (user_id,),
    ).fetchone()
    return int(row["store_id"]) if row is not None else None


@router.post("/cart/items", status_code=200)
async def add_cart_item(request: Request, actor: dict[str, Any] = Depends(get_current_actor)) -> Any:
    """加购：校验请求、菜品和店铺后按四元组累加。"""
    try:
        payload = await request.json()
    except (ValueError, UnicodeDecodeError):
        return _validation_error("请求体必须为有效 JSON")
    if not isinstance(payload, dict):
        return _validation_error("请求体必须为对象")
    dish_id = payload.get("dish_id")
    quantity = payload.get("quantity")
    requested_store_id = payload.get("store_id")
    spec = payload.get("spec", DEFAULT_SPEC)
    if type(dish_id) is not int or dish_id <= 0:
        return _validation_error("菜品参数非法")
    if type(quantity) is not int or not MIN_QUANTITY <= quantity <= MAX_QUANTITY:
        return _validation_error("数量必须在 1~99 之间")
    if requested_store_id is not None and (type(requested_store_id) is not int or requested_store_id <= 0):
        return _validation_error("店铺参数非法")
    if not isinstance(spec, str) or not spec.strip() or len(spec) > 64:
        return _validation_error("规格参数非法")
    spec = spec.strip()
    user_id = int(actor["actor_user_id"])
    conn = get_connection()
    try:
        with transaction(conn):
            dish = _load_dish(conn, dish_id)
            if dish is None:
                return _validation_error("菜品不存在")
            if int(dish["on_sale"]) != 1:
                return _validation_error("菜品已下架")

            store_id = int(dish["store_id"])
            if requested_store_id is not None and requested_store_id != store_id:
                return _validation_error("菜品不属于指定店铺")
            store = _load_store(conn, store_id)
            if store is None:
                return _validation_error("店铺不存在")
            if store["review_status"] != "approved":
                return _validation_error("店铺尚未通过审核")
            if int(store["enabled"]) != 1:
                return _validation_error("店铺已停用")
            if store["business_status"] != "open":
                return _validation_error("店铺当前未营业")

            other_store = _existing_store_id(conn, user_id)
            if other_store is not None and int(other_store) != store_id:
                return _conflict_error("购物车仅支持单店订单，请先清空其他店铺条目")

            item = _load_quad_item(conn, user_id, store_id, dish_id, spec)
            if item is None:
                cursor = conn.execute(
                    "INSERT INTO cart_items (user_id, store_id, dish_id, spec, quantity, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (user_id, store_id, dish_id, spec, quantity, now_iso()),
                )
                return {
                    "id": int(cursor.lastrowid),
                    "user_id": user_id,
                    "store_id": store_id,
                    "dish_id": dish_id,
                    "spec": spec,
                    "quantity": quantity,
                }

            new_quantity = int(item["quantity"]) + quantity
            if new_quantity > MAX_QUANTITY:
                return _validation_error("单菜品最多 99 份")
            conn.execute(
                "UPDATE cart_items SET quantity = ? WHERE id = ?",
                (new_quantity, int(item["id"])),
            )
            return {
                "id": int(item["id"]),
                "user_id": user_id,
                "store_id": store_id,
                "dish_id": dish_id,
                "spec": spec,
                "quantity": new_quantity,
            }
    except sqlite3.IntegrityError as exc:
        return _conflict_error(f"购物车写入冲突: {exc}")
    finally:
        conn.close()
