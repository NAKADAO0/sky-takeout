"""鉴权路由：注册、登录、当前用户信息（AUTH-01/02/03）。

哈希、Token 签发解析、登录失败限流与 enabled 校验统一复用 app.auth，
事务与时间戳复用 app.db，删除本模块内的重复实现（PY-IMPL-01）。
"""

from __future__ import annotations

from typing import Any

from app import auth as _auth_core
from app import db as _db

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

router = APIRouter(tags=["auth"])

MIN_PASSWORD_LEN = 6
MAX_PASSWORD_LEN = 32
MAX_USERNAME_LEN = 64
LOGIN_FAIL_LIMIT = _auth_core.LOGIN_FAILURE_THRESHOLD
LOGIN_FAIL_WINDOW_SECONDS = _auth_core.LOGIN_FAILURE_WINDOW_SECONDS
TOKEN_TTL_SECONDS = _auth_core.TOKEN_TTL_SECONDS
PBKDF2_ITERATIONS = _auth_core.PBKDF2_ITERATIONS
ALGORITHM = _auth_core.ALGORITHM


def _db_module():
    from app import db

    return db


def _audit_module():
    from app import audit

    return audit


def _conn() -> Any:
    return _db_module().get_connection()


hash_password = _auth_core.hash_password
verify_password = _auth_core.verify_password
issue_token = _auth_core.issue_token
parse_token = _auth_core.parse_token


def resolve_identity(request: Request) -> dict[str, Any] | None:
    auth_header = request.headers.get("authorization")
    if not auth_header:
        return None
    scheme, _, token = auth_header.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    data = parse_token(token)
    if data is None:
        return None
    payload = _auth_core.parse_token(token)
    conn = _conn()
    try:
        user = conn.execute(
            "SELECT id, username, role, enabled FROM users WHERE id = ?",
            (payload["actor_user_id"],),
        ).fetchone()
    finally:
        conn.close()
    if user is None or user["enabled"] != 1:
        return None
    identity: dict[str, Any] = {
        "user_id": user["id"],
        "username": user["username"],
        "role": user["role"],
        "enabled": user["enabled"],
        "merchant_id": None,
    }
    if user["role"] == "merchant":
        conn = _conn()
        try:
            merchant = conn.execute(
                "SELECT id, enabled FROM merchants WHERE user_id = ?", (user["id"],)
            ).fetchone()
        finally:
            conn.close()
        if merchant is not None:
            identity["merchant_id"] = merchant["id"]
    return identity


def get_identity(request: Request) -> dict[str, Any]:
    identity = resolve_identity(request)
    if identity is None:
        raise HTTPException(status_code=401, detail="UNAUTHORIZED")
    return identity


def _merchant_state(user_id: int) -> tuple[int | None, int]:
    conn = _conn()
    try:
        row = conn.execute("SELECT id, enabled FROM merchants WHERE user_id = ?", (user_id,)).fetchone()
    finally:
        conn.close()
    if row is None:
        return None, 1
    return row["id"], row["enabled"]


def _user_public(user_row: Any, merchant_id: int | None) -> dict[str, Any]:
    return {
        "id": user_row["id"],
        "username": user_row["username"],
        "role": user_row["role"],
        "merchant_id": merchant_id,
    }


_record_login_failure = _auth_core.record_login_failure
_login_failure_count = _auth_core.login_failure_count
_clear_login_failures = _auth_core.clear_login_failures


class RegisterPayload(BaseModel):
    username: str
    password: str


class LoginPayload(BaseModel):
    username: str
    password: str


@router.post("/auth/register")
def register(payload: RegisterPayload) -> dict[str, Any]:
    username = payload.username.strip()
    password = payload.password
    if not username or len(username) > MAX_USERNAME_LEN:
        raise HTTPException(status_code=400, detail="VALIDATION_ERROR")
    if not isinstance(password, str) or len(password) < MIN_PASSWORD_LEN or len(password) > MAX_PASSWORD_LEN:
        raise HTTPException(status_code=400, detail="VALIDATION_ERROR")
    conn = _conn()
    try:
        existing = conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
        if existing is not None:
            raise HTTPException(status_code=409, detail="CONFLICT")
        digest, salt = _auth_core.hash_password(password)
        now_iso = _db.now_iso()
        try:
            cursor = conn.execute(
                "INSERT INTO users (username, password_hash, salt, role, enabled, created_at, updated_at)"
                " VALUES (?, ?, ?, 'customer', 1, ?, ?)",
                (username, digest, salt, now_iso, now_iso),
            )
        except Exception:
            conn.rollback()
            raise
        conn.commit()
        return {"id": cursor.lastrowid, "username": username, "role": "customer"}
    finally:
        conn.close()


@router.post("/auth/login")
def login(payload: LoginPayload, request: Request) -> dict[str, Any]:
    username = payload.username.strip()
    password = payload.password
    if not username or not password:
        raise HTTPException(status_code=400, detail="VALIDATION_ERROR")
    failure_key = _auth_core._failure_key(username, request)
    if _login_failure_count(failure_key) >= LOGIN_FAIL_LIMIT:
        raise HTTPException(status_code=429, detail="TOO_MANY_REQUESTS")
    conn = _conn()
    try:
        user = conn.execute(
            "SELECT id, username, password_hash, salt, role, enabled FROM users WHERE username = ?", (username,)
        ).fetchone()
    finally:
        conn.close()
    if user is None or not _auth_core.verify_password(password, user["password_hash"], user["salt"]):
        _record_login_failure(failure_key)
        raise HTTPException(status_code=401, detail="UNAUTHORIZED")
    if user["enabled"] != 1:
        raise HTTPException(status_code=403, detail="FORBIDDEN")
    merchant_id: int | None = None
    if user["role"] == "merchant":
        merchant_id, merchant_enabled = _merchant_state(user["id"])
        if merchant_id is not None and merchant_enabled != 1:
            raise HTTPException(status_code=403, detail="FORBIDDEN")
    _clear_login_failures(failure_key)
    token = _auth_core.issue_token(user["id"], user["role"])
    return {
        "access_token": token,
        "token_type": "bearer",
        "user": _user_public(user, merchant_id),
    }


@router.get("/auth/me")
def me(request: Request) -> dict[str, Any]:
    identity = get_identity(request)
    if identity["role"] == "merchant" and identity["merchant_id"] is not None:
        _, merchant_enabled = _merchant_state(identity["user_id"])
        if merchant_enabled != 1:
            raise HTTPException(status_code=403, detail="FORBIDDEN")
    return {
        "id": identity["user_id"],
        "username": identity["username"],
        "role": identity["role"],
        "merchant_id": identity["merchant_id"],
    }
