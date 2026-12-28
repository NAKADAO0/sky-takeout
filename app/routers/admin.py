"""管理端路由：商家审核/启停、分类维护、平台统计与审计查询。

仅允许 admin 角色访问，全部写操作与越权拒绝均落 audit_logs。
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

router = APIRouter(prefix="/admin", tags=["admin"])

VALID_ACTIONS = ("approve", "reject")
VALID_CATEGORY_STATUS = ("enabled", "disabled")


def _get_identity(request: Request) -> dict[str, Any]:
    from app.auth import get_current_actor

    return get_current_actor(request)


def _require_admin(request: Request) -> dict[str, Any]:
    identity = _get_identity(request)
    if identity.get("actor_role") != "admin":
        target_id = request.url.path
        marker = "/merchants/"
        if marker in target_id:
            tail = target_id.split(marker, 1)[1]
            digits = ""
            for ch in tail:
                if ch.isdigit():
                    digits += ch
                else:
                    break
            if digits:
                target_id = digits
        _write_audit(identity, "auth.access", "merchant", target_id, "denied")
        raise HTTPException(status_code=403, detail={"code": "FORBIDDEN", "detail": "FORBIDDEN"})
    return identity


# 业务依赖延迟导入，避免循环导入并保持基座可独立启动。
def _db_module():
    from app import db

    return db


def _audit_module():
    from app import audit

    return audit


def _admin_dependency(request: Request) -> dict[str, Any]:
    return _require_admin(request)


class ReviewPayload(BaseModel):
    action: str = Field(...)
    reject_reason: str | None = Field(default=None)


class CategoryPayload(BaseModel):
    name: str | None = Field(default=None)
    sort: int | None = Field(default=None)
    status: str | None = Field(default=None)
    enabled: Any = Field(default=None)


class CategoryCreatePayload(BaseModel):
    name: str = Field(...)
    sort: int = Field(default=0)
    status: str | None = Field(default=None)
    enabled: Any = Field(default=None)


def _category_status(status: str | None, enabled: Any, default: str | None = None) -> str | None:
    if status is not None and status not in VALID_CATEGORY_STATUS:
        raise HTTPException(status_code=400, detail="VALIDATION_ERROR")
    if enabled is not None:
        if type(enabled) is not int or enabled not in (0, 1):
            raise HTTPException(status_code=400, detail="VALIDATION_ERROR")
        enabled_status = "enabled" if enabled == 1 else "disabled"
        if status is not None and status != enabled_status:
            raise HTTPException(status_code=400, detail="VALIDATION_ERROR")
        return enabled_status
    return status if status is not None else default


def _conn():
    return _db_module().get_connection()


@contextmanager
def _transaction():
    conn = _conn()
    try:
        with _db_module().transaction(conn):
            yield conn
    finally:
        conn.close()


def _row_to_merchant(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "user_id": row["user_id"],
        "store_name": row["store_name"],
        "description": row["description"],
        "review_status": row["review_status"],
        "reject_reason": row["reject_reason"],
        "enabled": row["enabled"],
        "business_status": row["business_status"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _row_to_category(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "name": row["name"],
        "sort": row["sort"],
        "status": row["status"],
        "enabled": int(row["enabled"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _write_audit(
    actor: dict[str, Any], action: str, target_type: str, target_id: str, result: str,
    *, conn: sqlite3.Connection | None = None,
) -> None:
    writer = _audit_module().write_audit
    kwargs = {
        "actor_user_id": actor["actor_user_id"],
        "actor_role": actor["actor_role"],
        "action": action,
        "target_type": target_type,
        "target_id": target_id,
        "result": result,
    }
    if conn is not None:
        kwargs["conn"] = conn
    writer(**kwargs)


@router.get("/merchants")
def list_merchants(
    request: Request,
    admin: dict[str, Any] = Depends(_admin_dependency),
) -> dict[str, Any]:
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT * FROM merchants ORDER BY id ASC"
        ).fetchall()  # 参数化绑定：本查询无动态拼接
    finally:
        conn.close()
    return {"items": [_row_to_merchant(row) for row in rows]}


@router.post("/merchants/{merchant_id}/review")
def review_merchant(
    merchant_id: int,
    payload: ReviewPayload,
    request: Request,
    admin: dict[str, Any] = Depends(_admin_dependency),
) -> dict[str, Any]:
    action = payload.action
    if action not in VALID_ACTIONS:
        raise HTTPException(status_code=400, detail="VALIDATION_ERROR")
    reject_reason = payload.reject_reason
    if action == "reject" and (reject_reason is None or not reject_reason.strip()):
        raise HTTPException(status_code=400, detail="VALIDATION_ERROR")

    db_mod = _db_module()
    with _transaction() as conn:
        row = conn.execute("SELECT * FROM merchants WHERE id = ?", (merchant_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="NOT_FOUND")
        now = db_mod.now_iso()
        if action == "approve":
            conn.execute(
                "UPDATE merchants SET review_status = 'approved', reject_reason = NULL, "
                "updated_at = ? WHERE id = ?",
                (now, merchant_id),
            )
            new_status = "approved"
            new_reason = None
        else:
            conn.execute(
                "UPDATE merchants SET review_status = 'rejected', reject_reason = ?, "
                "updated_at = ? WHERE id = ?",
                (reject_reason, now, merchant_id),
            )
            new_status = "rejected"
            new_reason = reject_reason
        _write_audit(admin, "merchant.review", "merchant", str(merchant_id), "success", conn=conn)
    return {"id": merchant_id, "review_status": new_status, "reject_reason": new_reason}


@router.post("/merchants/{merchant_id}/toggle")
def toggle_merchant(
    merchant_id: int,
    request: Request,
    admin: dict[str, Any] = Depends(_admin_dependency),
) -> dict[str, Any]:
    db_mod = _db_module()
    with _transaction() as conn:
        row = conn.execute("SELECT enabled FROM merchants WHERE id = ?", (merchant_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="NOT_FOUND")
        new_enabled = 0 if row["enabled"] == 1 else 1
        conn.execute(
            "UPDATE merchants SET enabled = ?, updated_at = ? WHERE id = ?",
            (new_enabled, db_mod.now_iso(), merchant_id),
        )
        _write_audit(admin, "merchant.toggle", "merchant", str(merchant_id), "success", conn=conn)
    return {"id": merchant_id, "enabled": new_enabled}


@router.get("/categories")
def admin_list_categories(
    request: Request,
    admin: dict[str, Any] = Depends(_admin_dependency),
) -> dict[str, Any]:
    conn = _conn()
    try:
        rows = conn.execute("SELECT * FROM categories ORDER BY sort ASC, id ASC").fetchall()
    finally:
        conn.close()
    return {"items": [_row_to_category(row) for row in rows]}


@router.post("/categories")
def create_category(
    payload: CategoryCreatePayload,
    request: Request,
    admin: dict[str, Any] = Depends(_admin_dependency),
) -> dict[str, Any]:
    name = payload.name
    if not isinstance(name, str) or not name.strip():
        raise HTTPException(status_code=400, detail="VALIDATION_ERROR")
    status = _category_status(payload.status, payload.enabled, default="enabled")
    sort_value = payload.sort
    if not isinstance(sort_value, int):
        raise HTTPException(status_code=400, detail="VALIDATION_ERROR")

    db_mod = _db_module()
    with _transaction() as conn:
        exists = conn.execute("SELECT id FROM categories WHERE name = ?", (name,)).fetchone()
        if exists is not None:
            raise HTTPException(status_code=400, detail="VALIDATION_ERROR")
        now = db_mod.now_iso()
        cursor = conn.execute(
            "INSERT INTO categories (name, sort, status, enabled, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (name, sort_value, status, int(status == "enabled"), now, now),
        )
        category_id = cursor.lastrowid
        _write_audit(admin, "category.create", "category", str(category_id), "success", conn=conn)
    return {"id": category_id, "name": name, "sort": sort_value, "status": status, "enabled": int(status == "enabled")}


@router.patch("/categories/{category_id}")
def patch_category(
    category_id: int,
    payload: CategoryPayload,
    request: Request,
    admin: dict[str, Any] = Depends(_admin_dependency),
) -> dict[str, Any]:
    updates: list[str] = []
    params: list[Any] = []
    name = payload.name
    if name is not None:
        if not name.strip():
            raise HTTPException(status_code=400, detail="VALIDATION_ERROR")
        updates.append("name = ?")
        params.append(name)
    sort_value = payload.sort
    if sort_value is not None:
        if not isinstance(sort_value, int):
            raise HTTPException(status_code=400, detail="VALIDATION_ERROR")
        updates.append("sort = ?")
        params.append(sort_value)
    status = _category_status(payload.status, payload.enabled)
    if status is not None:
        updates.append("status = ?")
        params.append(status)
    if not updates:
        raise HTTPException(status_code=400, detail="VALIDATION_ERROR")

    db_mod = _db_module()
    with _transaction() as conn:
        row = conn.execute("SELECT * FROM categories WHERE id = ?", (category_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="NOT_FOUND")
        if name is not None:
            dup = conn.execute(
                "SELECT id FROM categories WHERE name = ? AND id != ?", (name, category_id)
            ).fetchone()
            if dup is not None:
                raise HTTPException(status_code=400, detail="VALIDATION_ERROR")
        effective_status = status if status is not None else row["status"]
        conn.execute(
            "UPDATE categories SET name = ?, sort = ?, status = ?, enabled = ?, updated_at = ? WHERE id = ?",
            (
                name if name is not None else row["name"],
                sort_value if sort_value is not None else row["sort"],
                effective_status,
                int(effective_status == "enabled"),
                db_mod.now_iso(),
                category_id,
            ),
        )
        refreshed = conn.execute("SELECT * FROM categories WHERE id = ?", (category_id,)).fetchone()
        _write_audit(admin, "category.update", "category", str(category_id), "success", conn=conn)
    return _row_to_category(refreshed)


@router.get("/stats")
def admin_stats(
    request: Request,
    admin: dict[str, Any] = Depends(_admin_dependency),
) -> dict[str, Any]:
    conn = _conn()
    try:
        user_count = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]
        merchant_count = conn.execute("SELECT COUNT(*) AS c FROM merchants").fetchone()["c"]
        pending_count = conn.execute(
            "SELECT COUNT(*) AS c FROM merchants WHERE review_status = 'pending'"
        ).fetchone()["c"]
        category_count = conn.execute("SELECT COUNT(*) AS c FROM categories").fetchone()["c"]
        dish_count = conn.execute("SELECT COUNT(*) AS c FROM dishes").fetchone()["c"]
        order_count = conn.execute("SELECT COUNT(*) AS c FROM orders").fetchone()["c"]
        completed_row = conn.execute(
            "SELECT COUNT(*) AS c, COALESCE(SUM(total_amount), 0) AS s FROM orders WHERE status = 'completed'"
        ).fetchone()
        audit_count = conn.execute("SELECT COUNT(*) AS c FROM audit_logs").fetchone()["c"]
    finally:
        conn.close()
    return {
        "user_count": user_count,
        "merchant_count": merchant_count,
        "pending_merchant_count": pending_count,
        "category_count": category_count,
        "dish_count": dish_count,
        "order_count": order_count,
        "completed_order_count": completed_row["c"],
        "completed_sales_amount": completed_row["s"],
        "audit_log_count": audit_count,
    }


@router.get("/audit-logs")
def admin_audit_logs(
    request: Request,
    admin: dict[str, Any] = Depends(_admin_dependency),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
) -> dict[str, Any]:
    offset = (page - 1) * page_size
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT * FROM audit_logs ORDER BY id DESC LIMIT ? OFFSET ?", (page_size, offset)
        ).fetchall()
        total = conn.execute("SELECT COUNT(*) AS c FROM audit_logs").fetchone()["c"]
    finally:
        conn.close()
    items = [
        {
            "actor_user_id": row["actor_user_id"],
            "actor_role": row["actor_role"],
            "action": row["action"],
            "target_type": row["target_type"],
            "target_id": row["target_id"],
            "result": row["result"],
            "created_at": row["created_at"],
        }
        for row in rows
    ]
    return {"items": items, "total": total, "page": page, "page_size": page_size}
