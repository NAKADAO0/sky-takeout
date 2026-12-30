"""购物车加购路由（WP3）。

POST /api/v1/cart/items：鉴权后按 1~99 数量、单店隔离与四元组 (user_id, store_id, dish_id, spec)
写入 cart_items。默认累加，replace=true 精确调整已有数量，if_absent=true 仅允许新增条目。
POST 所有操作跨店均返回 409，action=install 支持空车安装和同店保留式安装。
仅 DELETE /cart/items/{item_id}?switch=1 在明确确认、本人完整快照匹配且目标校验通过后原子切店。
"""

from __future__ import annotations

import sqlite3
from typing import Any, NoReturn

from fastapi import APIRouter, Depends, HTTPException, Request

from app.audit import write_audit_log
from app.auth import get_current_actor
from app.db import get_connection, now_iso, transaction

router = APIRouter(tags=["cart"])

MIN_QUANTITY = 1
MAX_QUANTITY = 99
DEFAULT_SPEC = "standard"
_INSTALL_FIELDS = {"store_id", "dish_id", "dish_name", "spec", "quantity", "price"}
_INSERT_ITEM_SQL = (
    "INSERT INTO cart_items (user_id, store_id, dish_id, spec, quantity, created_at) "
    "VALUES (?, ?, ?, ?, ?, ?)"
)


def _sqlite_integer(value: object) -> bool:
    """在参数绑定前检查 SQLite 有符号 64 位整数范围，排除布尔值。"""
    return type(value) is int and -(1 << 63) <= value < (1 << 63)


def _item_not_found() -> HTTPException:
    return HTTPException(status_code=404, detail={"code": "NOT_FOUND", "detail": "购物车条目不存在"})


def _validation_error(detail: str) -> NoReturn:
    raise HTTPException(status_code=400, detail={"code": "VALIDATION_ERROR", "detail": detail})


def _conflict_error(detail: str) -> NoReturn:
    raise HTTPException(status_code=409, detail={"code": "CONFLICT", "detail": detail})


def _positive_integer(value: Any) -> bool:
    return _sqlite_integer(value) and value > 0


def _valid_text(value: object) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        return False
    return True


def _validate_item(item: dict[str, Any]) -> None:
    """普通加购与整车安装共用的字段校验，在进入写事务前执行。"""
    if not _positive_integer(item.get("dish_id")):
        _validation_error("菜品参数非法")
    quantity = item.get("quantity")
    if type(quantity) is not int or not MIN_QUANTITY <= quantity <= MAX_QUANTITY:
        _validation_error("数量必须在 1~99 之间")
    store_id = item.get("store_id")
    if store_id is not None and not _positive_integer(store_id):
        _validation_error("店铺参数非法")
    spec = item.get("spec", DEFAULT_SPEC)
    if not _valid_text(spec) or len(spec) > 64:
        _validation_error("规格参数非法")


def _normalized_spec(item: dict[str, Any]) -> str:
    """统一规范化已通过 _validate_item 校验的写入规格，保留原始快照。"""
    return item.get("spec", DEFAULT_SPEC).strip()


async def _read_cart_payload(request: Request) -> dict[str, Any]:
    try:
        payload = await request.json()
    except (ValueError, UnicodeDecodeError, RecursionError):
        _validation_error("请求体必须为有效 JSON")
    if not isinstance(payload, dict):
        _validation_error("请求体必须为对象")
    for flag in ("replace", "if_absent"):
        if type(payload.get(flag, False)) is not bool:
            _validation_error(f"{flag} 必须为布尔值")
    if payload.get("replace") and payload.get("if_absent"):
        _validation_error("replace 和 if_absent 不能同时为 true")
    return payload


def _validate_install(payload: dict[str, Any]) -> None:
    if payload.get("action") != "install":
        _validation_error("整车安装必须指定 action=install")
    if payload.get("replace") or payload.get("if_absent"):
        _validation_error("install 不能与 replace 或 if_absent 同时使用")
    expected = payload.get("expected")
    items = payload.get("items")
    if not isinstance(expected, list) or not isinstance(items, list) or not items:
        _validation_error("expected 必须为数组，items 必须为非空数组")
    if type(payload.get("confirm_switch")) is not bool:
        _validation_error("confirm_switch 必须为布尔值")
    for rows, fields in ((expected, _INSTALL_FIELDS | {"id"}), (items, _INSTALL_FIELDS)):
        for item in rows:
            if not isinstance(item, dict) or item.keys() != fields:
                _validation_error("购物车条目字段不完整或包含非法字段")
            _validate_item(item)
            if item["store_id"] is None or not _valid_text(item["dish_name"]):
                _validation_error("店铺或菜名参数非法")
            if not _positive_integer(item["price"]):
                _validation_error("菜品价格必须为正整数分")
            if "id" in item and not _positive_integer(item["id"]):
                _validation_error("购物车条目编号非法")
    _validate_item(payload)
    primary_fields = ("dish_id", "spec", "quantity", "store_id")
    if any(payload.get(field) != items[0][field] for field in primary_fields):
        _validation_error("顶层主项必须与目标购物车第一项一致")
    if len({item["store_id"] for item in items}) != 1:
        _validation_error("目标购物车只能包含一家店铺")


def _load_dishes(
    conn: sqlite3.Connection, *, dish_id: int | None = None, store_id: int | None = None
) -> dict[int, sqlite3.Row]:
    """普通加购按菜号查询，整车安装一次读取目标店菜品、分类及营业状态。"""
    rows = conn.execute(
        "SELECT d.id, d.store_id, d.name, d.price, d.spec, d.on_sale, "
        "c.name AS category_name, (c.status = 'enabled' AND c.enabled = 1) AS category_active, "
        "m.id AS merchant_id, m.enabled, m.review_status, m.business_status "
        "FROM dishes d LEFT JOIN categories c ON c.id = d.category_id "
        "LEFT JOIN merchants m ON m.id = d.store_id "
        "WHERE d.id = ? OR d.store_id = ?",
        (dish_id, store_id),
    )
    return {int(row["id"]): row for row in rows}


def _available_dish(
    dishes: dict[int, sqlite3.Row], item: dict[str, Any], cart_store_id: int | None = None
) -> sqlite3.Row:
    dish = dishes.get(item["dish_id"])
    if dish is None:
        _validation_error("菜品不存在")
    store_id = int(dish["store_id"])
    if item.get("store_id") is not None and item["store_id"] != store_id:
        _validation_error("菜品不属于指定店铺")
    if cart_store_id is not None and cart_store_id != store_id:
        _conflict_error("购物车仅支持单店订单，请先清空其他店铺条目")
    if int(dish["on_sale"]) != 1:
        _validation_error("菜品已下架")
    if not dish["category_active"]:
        _validation_error("菜品所属分类已停用")
    if dish["merchant_id"] is None:
        _validation_error("店铺不存在")
    if dish["review_status"] != "approved":
        _validation_error("店铺尚未通过审核")
    if int(dish["enabled"]) != 1:
        _validation_error("店铺已停用")
    if dish["business_status"] != "open":
        _validation_error("店铺当前未营业")
    return dish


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


def _cart_items(conn: sqlite3.Connection, user_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT c.id, c.store_id, c.dish_id, d.name AS dish_name, "
        "c.spec, c.quantity, d.price FROM cart_items c "
        "JOIN dishes d ON d.id = c.dish_id "
        "WHERE c.user_id = ? ORDER BY c.id",
        (user_id,),
    )
    return [dict(row) for row in rows]


@router.get("/cart")
def get_cart(actor: dict[str, Any] = Depends(get_current_actor)) -> dict[str, Any]:
    """读取当前用户的购物车，菜品价格以分为单位。"""
    conn = get_connection()
    try:
        return {"items": _cart_items(conn, int(actor["actor_user_id"]))}
    finally:
        conn.close()


@router.delete("/cart/items/{item_id}")
async def delete_cart_item(
    item_id: int, request: Request, actor: dict[str, Any] = Depends(get_current_actor)
) -> dict[str, Any]:
    """按归属删除单项，显式 switch=1 时核验完整快照并原子切店。"""
    switches = request.query_params.getlist("switch")
    if switches and switches != ["1"]:
        _validation_error("switch 只能指定一次且值必须为 1")
    payload: dict[str, Any] = {}
    if switches or await request.body():
        payload = await _read_cart_payload(request)
    if switches:
        _validate_install(payload)
        if payload["confirm_switch"] is not True or not payload["expected"]:
            _validation_error("切换店铺须明确确认并提供非空的原购物车快照")
        if payload["expected"][0]["id"] != item_id:
            _conflict_error("切换条目与原购物车快照首项不符")
    else:
        intent = {"switch", "confirm_switch", "expected", "items"}
        if (
            payload.get("action") == "install"
            or "install" in request.query_params.getlist("action")
            or intent.intersection(request.query_params)
            or (intent | _INSTALL_FIELDS).intersection(payload)
        ):
            _validation_error("整车切换必须指定 switch=1")
    if not _sqlite_integer(item_id):
        raise _item_not_found()
    user_id = int(actor["actor_user_id"])
    actor_role = str(actor.get("actor_role") or actor.get("role") or "unknown")
    denied = False
    not_found = False
    conn = get_connection()
    try:
        with transaction(conn):
            row = conn.execute(
                "SELECT id, user_id FROM cart_items WHERE id = ?",
                (item_id,),
            ).fetchone()
            if row is None:
                if switches:
                    _conflict_error("购物车已变更，请刷新后重新确认")
                not_found = True
            elif int(row["user_id"]) != user_id:
                write_audit_log(
                    user_id,
                    actor_role,
                    "cart.delete",
                    "cart_item",
                    str(item_id),
                    "denied",
                    conn=conn,
                )
                denied = True
            elif switches:
                installed = _install_cart(
                    conn, user_id, payload, switch_item_id=int(row["id"])
                )
                return {"id": item_id, "deleted": True, "installed": installed}
            else:
                cursor = conn.execute(
                    "DELETE FROM cart_items WHERE id = ? AND user_id = ?",
                    (item_id, user_id),
                )
                if cursor.rowcount == 0:
                    not_found = True
        if not_found:
            raise _item_not_found()
        if denied:
            raise HTTPException(status_code=403, detail={"code": "FORBIDDEN", "detail": "无权删除他人购物车条目"})
        return {"id": item_id, "deleted": True}
    except sqlite3.IntegrityError:
        if not switches:
            raise
        _conflict_error("购物车写入冲突，请刷新后重试")
    finally:
        conn.close()


def _install_cart(
    conn: sqlite3.Connection, user_id: int, payload: dict[str, Any],
    *, switch_item_id: int | None = None,
) -> dict[str, Any]:
    """在立即事务内核对快照，仅显式切店删除入口可传入已核实归属的条目编号。"""
    current = _cart_items(conn, user_id)
    if current != sorted(payload["expected"], key=lambda row: row["id"]):
        _conflict_error("购物车已变更，请刷新后重新确认")
    if len({row["store_id"] for row in current}) > 1:
        _conflict_error("当前购物车包含多个店铺，请先核对")

    items = payload["items"]
    store_id = items[0]["store_id"]
    source_store_id = current[0]["store_id"] if current else None
    switching = source_store_id is not None and source_store_id != store_id
    # POST 不具备切店权限，请求体中的任何字段均不能代替删除入口的锚点。
    if switch_item_id is None:
        if switching:
            _conflict_error("购物车仅支持单店订单，请先清空其他店铺条目")
    elif (
        not switching or payload["confirm_switch"] is not True
        or not any(row["id"] == switch_item_id for row in current)
    ):
        _conflict_error("切换店铺需要有效的原购物车条目和不同的目标店铺")

    dishes = _load_dishes(conn, store_id=store_id)
    retained = {
        (row["dish_id"], row["spec"]): row["quantity"]
        for row in current if row["store_id"] == store_id
    }
    pending: dict[tuple[int, str], int] = {}
    for item in items:
        dish = _available_dish(dishes, item)
        if item["dish_name"] != dish["name"] or item["price"] != dish["price"]:
            _validation_error("菜名或价格已变更，请重新确认")
        dish_id = int(dish["id"])
        spec = item["spec"]
        if (dish_id, spec) not in retained:
            spec = _normalized_spec(item)
        key = (dish_id, spec)
        base = dish["spec"]
        # 普通加购省略 spec 时固定写入 standard，切店后仍允许恢复该默认值。
        # 完整基础规格直接允许，原车中的组合口味也须按当前分类复核。
        allow_legacy_single = " · " not in spec and (
            spec == DEFAULT_SPEC or base == DEFAULT_SPEC or key in retained
        )
        if spec != base and not allow_legacy_single:
            sweet = any(word in dish["category_name"] for word in ("饮品", "甜品", "茶饮"))
            flavors = ("少糖", "无糖", "少冰", "去冰") if sweet else ("少辣", "免辣", "少盐", "不要葱")
            if spec not in (base + " · " + flavor for flavor in flavors):
                _validation_error("菜品规格或口味不可用")
        if key in pending:
            _validation_error("目标购物车存在重复菜品规格")
        pending[key] = item["quantity"]

    # 移除同店保留项前，按请求顺序记录首项校验后的菜号和规格。
    primary_key = next(iter(pending))
    if switch_item_id is not None:
        # 已核实删除入口、本人完整快照及目标整车，替换失败由外层事务统一回滚。
        removed = conn.execute(
            "DELETE FROM cart_items WHERE user_id = ? AND store_id = ?",
            (user_id, source_store_id),
        )
        if removed.rowcount != len(current):
            _conflict_error("购物车已变更，请刷新后重新确认")
    else:
        # 同店目标必须完整保留原条目及数量，只写入新增部分。
        for key, quantity in retained.items():
            if pending.pop(key, None) != quantity:
                _conflict_error("同店恢复不能移除或覆盖已有购物车条目")
        if not pending:
            _conflict_error("购物车中已存在这些条目")

    created_at = now_iso()
    conn.executemany(
        _INSERT_ITEM_SQL,
        [
            (user_id, store_id, dish_id, spec, quantity, created_at)
            for (dish_id, spec), quantity in pending.items()
        ],
    )
    saved = _cart_items(conn, user_id)
    primary = next((
        row for row in saved
        if (row["dish_id"], row["spec"]) == primary_key
        and row["store_id"] == store_id and row["quantity"] == items[0]["quantity"]
    ), None)
    if len(saved) != len(items) or primary is None:
        _conflict_error("购物车写入不完整，请刷新后重试")
    return {
        "id": primary["id"],
        "store_id": primary["store_id"],
        "dish_id": primary["dish_id"],
        "spec": primary["spec"],
        "quantity": primary["quantity"],
        "items": saved,
    }


@router.post("/cart/items", status_code=200)
async def add_cart_item(request: Request, actor: dict[str, Any] = Depends(get_current_actor)) -> Any:
    """在立即事务内执行空车或同店安装、普通加购及数量调整，跨店统一拒绝。"""
    payload = await _read_cart_payload(request)
    replace = payload.get("replace", False)
    if_absent = payload.get("if_absent", False)
    install = payload.get("action") == "install"
    if install:
        _validate_install(payload)
    else:
        _validate_item(payload)

    user_id = int(actor["actor_user_id"])
    conn = get_connection()
    try:
        with transaction(conn):
            if install:
                return _install_cart(conn, user_id, payload)

            dish_id = payload["dish_id"]
            quantity = payload["quantity"]
            spec = _normalized_spec(payload)
            dishes = _load_dishes(conn, dish_id=dish_id)
            # 单项操作始终受原车店铺约束，confirm_switch 对这些操作无效。
            cart_store_id = _existing_store_id(conn, user_id)
            dish = _available_dish(dishes, payload, cart_store_id=cart_store_id)
            store_id = int(dish["store_id"])

            # 可售性校验通过后，在同一立即事务内检查四元组并写入。
            item = _load_quad_item(conn, user_id, store_id, dish_id, spec)
            if if_absent and item is not None:
                return _conflict_error("购物车中已存在该菜品规格")

            if item is None:
                if replace:
                    return _validation_error("购物车中不存在该菜品规格")
                cursor = conn.execute(
                    _INSERT_ITEM_SQL,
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

            new_quantity = quantity if replace else int(item["quantity"]) + quantity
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
