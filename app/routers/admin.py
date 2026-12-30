"""管理端路由：商家审核/启停、分类维护、平台统计与审计查询。

仅允许 admin 角色访问，全部写操作与越权拒绝均落 audit_logs。
"""

from __future__ import annotations

import logging
import re
import sqlite3
import time
from contextlib import contextmanager
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app import audit as _audit
from app import db as _db
from app import auth as _auth

router = APIRouter(prefix="/admin", tags=["admin"])

VALID_ACTIONS = ("approve", "reject")
VALID_CATEGORY_STATUS = ("enabled", "disabled")
_MERCHANT_PATH_RE = re.compile(r"/merchants/(\d+)")


def _admin_target_id(request: Request) -> str:
    match = _MERCHANT_PATH_RE.search(request.url.path)
    return match.group(1) if match else request.url.path


_admin_dependency = _auth.require_role(
    "admin",
    action="auth.access",
    target_type="merchant",
    target_resolver=_admin_target_id,
)


class ReviewPayload(BaseModel):
    action: str = Field(...)
    reject_reason: str | None = Field(default=None)


class MerchantCreatePayload(BaseModel):
    store_name: str = Field(...)
    description: str | None = Field(default=None)
    username: str = Field(...)
    password: str = Field(...)
    business_status: str = Field(default="open")
    review_status: str = Field(default="approved")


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
        expected = VALID_CATEGORY_STATUS[1 - enabled]
        if status is not None and status != expected:
            raise HTTPException(status_code=400, detail="VALIDATION_ERROR")
        return expected
    return status if status is not None else default


def _conn():
    return _db.get_connection()


@contextmanager
def _transaction():
    conn = _conn()
    try:
        with _db.transaction(conn):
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
    _audit.write_audit_log(
        actor["actor_user_id"],
        actor["actor_role"],
        action,
        target_type,
        target_id,
        result,
        conn=conn,
    )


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


def _is_sqlite_lock(exc: sqlite3.OperationalError) -> bool:
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        return (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    return str(exc).strip().lower().partition(":")[0] in (
        "database is locked", "database is busy",
        "database table is locked", "database schema is locked",
    )


def _audit_merchant_create_failure(admin: dict[str, Any], target_id: str) -> None:
    for delay in (0.05, 0.1, None):
        # 获取连接或开启事务失败时尚未写入，提交阶段异常则禁止重试。
        uncommitted = True
        try:
            with _transaction() as conn:
                uncommitted = False
                try:
                    _write_audit(admin, "merchant.create", "merchant", target_id, "failed", conn=conn)
                except sqlite3.OperationalError:
                    uncommitted = conn.in_transaction
                    raise
            return
        except sqlite3.OperationalError as exc:
            if delay is None or not uncommitted or not _is_sqlite_lock(exc):
                raise
            time.sleep(delay)


@router.post("/merchants")
def create_merchant(
    payload: MerchantCreatePayload,
    request: Request,
    admin: dict[str, Any] = Depends(_admin_dependency),
) -> dict[str, Any]:
    username = ""
    try:
        username = payload.username.strip()
        store_name = payload.store_name.strip()
        description = (payload.description or "").strip()
        password = payload.password
        business_status = payload.business_status
        review_status = payload.review_status
        if (
            not store_name
            or not username
            or len(password) < 6
            or business_status not in ("open", "closed")
            or review_status not in ("approved", "pending")
        ):
            raise HTTPException(status_code=400, detail="VALIDATION_ERROR")

        password_hash, salt = _db.hash_password(password)
        now = _db.now_iso()
        with _transaction() as conn:
            duplicate = conn.execute(
                "SELECT id FROM users WHERE username = ?", (username,)
            ).fetchone()
            if duplicate is not None:
                raise HTTPException(status_code=409, detail="CONFLICT")
            try:
                user_cursor = conn.execute(
                    "INSERT INTO users (username, password_hash, salt, role, enabled, created_at, updated_at) "
                    "VALUES (?, ?, ?, 'merchant', 1, ?, ?)",
                    (username, password_hash, salt, now, now),
                )
                user_id = int(user_cursor.lastrowid)
                merchant_cursor = conn.execute(
                    "INSERT INTO merchants (user_id, store_name, description, review_status, reject_reason, "
                    "enabled, business_status, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, NULL, 1, ?, ?, ?)",
                    (user_id, store_name, description, review_status, business_status, now, now),
                )
                merchant_id = int(merchant_cursor.lastrowid)
            except sqlite3.IntegrityError as exc:
                raise HTTPException(status_code=409, detail="CONFLICT") from exc
            row = conn.execute(
                "SELECT * FROM merchants WHERE id = ?", (merchant_id,)
            ).fetchone()
            merchant = {**_row_to_merchant(row), "username": username}
            _write_audit(admin, "merchant.create", "merchant", str(merchant_id), "success", conn=conn)
    except Exception:
        # 业务事务退出后独立写入失败审计，保留原始业务异常。
        try:
            _audit_merchant_create_failure(admin, username or "new")
        except Exception as exc:
            logging.getLogger(__name__).error(
                "merchant.create 失败审计写入异常 (%s)", type(exc).__name__
            )
        raise
    return merchant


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

    with _transaction() as conn:
        row = conn.execute("SELECT * FROM merchants WHERE id = ?", (merchant_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="NOT_FOUND")
        now = _db.now_iso()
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
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    with _transaction() as conn:
        row = conn.execute("SELECT enabled FROM merchants WHERE id = ?", (merchant_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="NOT_FOUND")
        if payload is not None and "target_enabled" in payload:
            new_enabled = payload["target_enabled"]
            if type(new_enabled) is not int or new_enabled not in (0, 1):
                raise HTTPException(status_code=400, detail="VALIDATION_ERROR")
            if new_enabled == row["enabled"]:
                return {"id": merchant_id, "enabled": new_enabled}
        else:
            new_enabled = 0 if row["enabled"] == 1 else 1
        conn.execute(
            "UPDATE merchants SET enabled = ?, updated_at = ? WHERE id = ?",
            (new_enabled, _db.now_iso(), merchant_id),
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

    with _transaction() as conn:
        exists = conn.execute("SELECT id FROM categories WHERE name = ?", (name,)).fetchone()
        if exists is not None:
            raise HTTPException(status_code=400, detail="VALIDATION_ERROR")
        now = _db.now_iso()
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
    name = payload.name
    if name is not None and not name.strip():
        raise HTTPException(status_code=400, detail="VALIDATION_ERROR")
    sort_value = payload.sort
    status = _category_status(payload.status, payload.enabled)
    if name is None and sort_value is None and status is None:
        raise HTTPException(status_code=400, detail="VALIDATION_ERROR")

    with _transaction() as conn:
        row = conn.execute("SELECT * FROM categories WHERE id = ?", (category_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="NOT_FOUND")
        duplicate = conn.execute(
            "SELECT id FROM categories WHERE name = ? AND id != ?", (name, category_id)
        ).fetchone()
        if duplicate is not None:
            raise HTTPException(status_code=400, detail="VALIDATION_ERROR")
        effective_status = row["status"] if status is None else status
        conn.execute(
            "UPDATE categories SET name = COALESCE(?, name), sort = COALESCE(?, sort), "
            "status = ?, enabled = ?, updated_at = ? WHERE id = ?",
            (
                name,
                sort_value,
                effective_status,
                int(effective_status == "enabled"),
                _db.now_iso(),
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
        # 平台指标与店铺排行使用同一读取快照，避免并发完成订单时统计不一致。
        conn.execute("BEGIN")
        stats = conn.execute(
            """SELECT (SELECT COUNT(*) FROM users) AS user_count,
                      (SELECT COUNT(*) FROM merchants) AS merchant_count,
                      (SELECT COUNT(*) FROM merchants WHERE review_status = 'pending') AS pending_merchant_count,
                      (SELECT COUNT(*) FROM categories) AS category_count,
                      (SELECT COUNT(*) FROM dishes) AS dish_count,
                      COUNT(*) AS order_count,
                      COUNT(CASE WHEN status = 'completed' THEN 1 END) AS completed_order_count,
                      COALESCE(SUM(CASE WHEN status = 'completed' THEN total_amount END), 0)
                          AS completed_sales_amount,
                      (SELECT COUNT(*) FROM audit_logs) AS audit_log_count,
                      COUNT(CASE WHEN status = 'cancelled' THEN 1 END) AS cancelled_count,
                      COUNT(CASE WHEN status = 'pending_accept' THEN 1 END) AS pending_count
               FROM orders"""
        ).fetchone()
        ranking = conn.execute(
            """SELECT m.store_name, COUNT(*) AS completed_count,
                      SUM(o.total_amount) AS sales_amount
               FROM orders AS o
               JOIN merchants AS m ON m.id = o.store_id
               WHERE o.status = 'completed'
               GROUP BY m.id, m.store_name
               ORDER BY sales_amount DESC, completed_count DESC, m.id ASC"""
        ).fetchall()
        conn.commit()
    finally:
        conn.close()
    return {
        **dict(stats),
        "store_ranking": [dict(row) for row in ranking],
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
