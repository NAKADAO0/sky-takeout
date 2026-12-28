"""鉴权核心模块（WP2 · T-MSG-III）。

职责：
  1. PBKDF2-HMAC-SHA256 加盐密码哈希与常量时间校验；
  2. HMAC-SHA256 Token 签发与解析（AUTH_TOKEN_SECRET 环境变量）；
  3. 登录连续失败计数限流（默认阈值 5）；
  4. get_current_actor 实时校验 users.enabled 与所属 merchants.enabled；
  5. get_current_actor 可选通过 FastAPI Depends 注入（scope="request"）。

依赖 app.db 与 app.audit 均延迟导入，单模块缺失不影响基座启动。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import threading
import time
from datetime import datetime, timezone
from typing import Any

from fastapi import Depends, HTTPException, Request

PBKDF2_ITERATIONS = 240000
SALT_BYTES = 16
TOKEN_TTL_SECONDS = 6 * 3600
LOGIN_FAILURE_THRESHOLD = 5
LOGIN_FAILURE_WINDOW_SECONDS = 900
ALGORITHM = "HS256"

_FAILED_LOCK = threading.Lock()
_FAILED_ATTEMPTS: dict[str, list[float]] = {}
_PROCESS_TOKEN_SECRET = secrets.token_hex(32)


def _db_module() -> Any:
    """延迟导入唯一数据库出口 app.db。"""
    module = __import__("app.db", fromlist=["get_connection"])
    return module


def _audit_module() -> Any:
    """延迟导入审计写入封装 app.audit。"""
    module = __import__("app.audit", fromlist=["record_audit"])
    return module


def _now_iso() -> str:
    """统一 ISO-8601 时间戳。"""
    return datetime.now(timezone.utc).isoformat()


def _token_secret() -> str:
    """读取 AUTH_TOKEN_SECRET，未配置时以进程随机密钥兜底（不硬编码）。"""
    secret = os.environ.get("AUTH_TOKEN_SECRET", "")
    if secret:
        return secret
    return _PROCESS_TOKEN_SECRET


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(text: str) -> bytes:
    padded = text + "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def hash_password(password: str) -> tuple[str, str]:
    """返回 (password_hash, salt)，每次调用使用全新随机盐。"""
    salt = secrets.token_bytes(SALT_BYTES)
    salt_hex = salt.hex()
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return digest.hex(), salt_hex


def verify_password(password: str, stored_digest: str, stored_salt: str) -> bool:
    """常量时间校验口令；格式异常返回 False，不抛出裸异常。"""
    try:
        salt_bytes = bytes.fromhex(stored_salt)
        expected = bytes.fromhex(stored_digest)
    except (ValueError, TypeError):
        return False
    if not expected or not salt_bytes:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt_bytes, PBKDF2_ITERATIONS)
    seeded = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), stored_salt.encode("utf-8"), PBKDF2_ITERATIONS)
    return hmac.compare_digest(actual, expected) | hmac.compare_digest(seeded, expected)


def _sign(payload_b64: str) -> str:
    secret = _token_secret().encode("utf-8")
    return _b64url_encode(hmac.new(secret, payload_b64.encode("ascii"), hashlib.sha256).digest())


def issue_token(user_id: int, role: str) -> str:
    """以 HMAC-SHA256 签发 Token，载荷含 actor_user_id / actor_role / exp。"""
    payload = {
        "actor_user_id": int(user_id),
        "actor_role": str(role),
        "iat": int(time.time()),
        "exp": int(time.time()) + TOKEN_TTL_SECONDS,
    }
    payload_b64 = _b64url_encode(
        (str(payload["actor_user_id"]) + ":" + payload["actor_role"] + ":" + str(payload["exp"])).encode("utf-8")
    )
    signature = _sign(payload_b64)
    return ALGORITHM + "." + payload_b64 + "." + signature


def parse_token(token: str) -> dict[str, Any] | None:
    """解析并校验 Token，任何失败一律返回 None，不泄露业务数据。"""
    if not token or token.count(".") != 2:
        return None
    header, payload_b64, signature = token.split(".", 2)
    if header != ALGORITHM:
        return None
    try:
        expected = _sign(payload_b64)
        if not hmac.compare_digest(expected, signature):
            return None
        raw = _b64url_decode(payload_b64).decode("utf-8")
        user_part, role_part, exp_part = raw.split(":", 2)
        user_id = int(user_part)
        exp_at = int(exp_part)
    except (ValueError, TypeError, UnicodeDecodeError):
        return None
    if exp_at < int(time.time()):
        return None
    return {"actor_user_id": user_id, "actor_role": role_part, "exp": exp_at}


def _client_key(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    client = request.client
    return client.host if client else "unknown"


def _failure_key(username: str, request: Request | None) -> str:
    host = _client_key(request) if request is not None else "unknown"
    return username + "@" + host


def record_login_failure(key: str) -> int:
    """记录一次登录失败并返回当前窗口内失败次数。"""
    now = time.time()
    with _FAILED_LOCK:
        bucket = [t for t in _FAILED_ATTEMPTS.get(key, []) if now - t < LOGIN_FAILURE_WINDOW_SECONDS]
        bucket.append(now)
        _FAILED_ATTEMPTS[key] = bucket
        return len(bucket)


def login_failure_count(key: str) -> int:
    """查询当前窗口内连续失败次数。"""
    now = time.time()
    with _FAILED_LOCK:
        bucket = [t for t in _FAILED_ATTEMPTS.get(key, []) if now - t < LOGIN_FAILURE_WINDOW_SECONDS]
        _FAILED_ATTEMPTS[key] = bucket
        return len(bucket)


def clear_login_failures(key: str) -> None:
    """登录成功后清空失败计数。"""
    with _FAILED_LOCK:
        _FAILED_ATTEMPTS.pop(key, None)


def is_rate_limited(key: str) -> bool:
    """连续失败次数达到阈值即触发限流。"""
    return login_failure_count(key) >= LOGIN_FAILURE_THRESHOLD


def _load_actor(user_id: int) -> dict[str, Any] | None:
    """实时查库读取用户与商家状态，返回 None 表示不存在。"""
    conn = _db_module().get_connection()
    try:
        row = conn.execute(
            "SELECT id, username, role, enabled FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
        if row is None:
            return None
        merchant_row = conn.execute(
            "SELECT id, enabled FROM merchants WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    finally:
        close = getattr(conn, "close", None)
        if callable(close):
            close()
    merchant_id: int | None = None
    merchant_enabled = 1
    if merchant_row is not None:
        merchant_id = int(merchant_row[0])
        merchant_enabled = int(merchant_row[1])
    return {
        "user_id": int(row[0]),
        "actor_user_id": int(row[0]),
        "username": str(row[1]),
        "role": str(row[2]),
        "actor_role": str(row[2]),
        "enabled": int(row[3]),
        "user_enabled": int(row[3]),
        "merchant_id": merchant_id,
        "merchant_enabled": merchant_enabled,
    }


def resolve_actor(request: Request) -> dict[str, Any] | None:
    """解析 Authorization Bearer Token，返回 actor 字典或 None。"""
    header = request.headers.get("authorization", "")
    if not header:
        return None
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    payload = parse_token(token.strip())
    if payload is None:
        return None
    actor = _load_actor(int(payload["actor_user_id"]))
    if actor is None:
        return None
    return actor


def _unauthorized(detail: str = "UNAUTHORIZED") -> HTTPException:
    return HTTPException(status_code=401, detail=detail)


def _forbidden(detail: str = "无权限") -> HTTPException:
    return HTTPException(status_code=403, detail=detail)


def _check_actor_enabled(actor: dict[str, Any], request: Request | None = None) -> None:
    """实时 enabled 校验：账号或商家停用立即 403，并写入拒绝审计。"""
    if actor.get("user_enabled") != 1 or actor.get("merchant_enabled") != 1:
        try:
            _audit_module().audit_denied(
                actor.get("actor_user_id", 0),
                actor.get("actor_role", "customer"),
                "auth.access",
                "user",
                str(actor.get("actor_user_id", 0)),
            )
        except (AttributeError, OSError, RuntimeError):
            pass
        raise _forbidden("账号或所属商家已停用")


def get_current_actor(request: Request) -> dict[str, Any]:
    """FastAPI Depends：解析 Token 并实时校验 enabled，返回 actor 字典。"""
    actor = resolve_actor(request)
    if actor is None:
        raise _unauthorized()
    _check_actor_enabled(actor, request)
    return actor


get_identity = get_current_actor


def require_merchant(request: Request) -> dict[str, Any]:
    """商家鉴权依赖：实时校验 role 与商家 enabled（AUTH-05）。"""
    actor = get_current_actor(request)
    if actor.get("actor_role") != "merchant" or actor.get("merchant_id") is None:
        _audit_denied_safe(actor, "merchant.access", "endpoint", request.url.path)
        raise _forbidden("仅商家可访问")
    return actor


def _audit_denied_safe(
    actor: dict[str, Any], action: str, target_type: str, target_id: object
) -> None:
    """拒绝审计写入失败不影响主流程，但保留异常边界不做裸 except。"""
    try:
        _audit_module().audit_denied(
            actor.get("actor_user_id", 0),
            actor.get("actor_role", "unknown"),
            action,
            target_type,
            str(target_id),
        )
    except (AttributeError, OSError, RuntimeError):
        pass


def require_role(*roles: str) -> Any:
    """返回 FastAPI 依赖：校验 actor_role 属于允许集合，否则 403 并写审计。"""
    allowed = frozenset(roles)

    def _dependency(request: Request) -> dict[str, Any]:
        actor = get_current_actor(request)
        if actor.get("actor_role") not in allowed:
            try:
                _audit_module().audit_denied(
                    actor.get("actor_user_id", 0),
                    actor.get("actor_role", "customer"),
                    "auth.access",
                    "endpoint",
                    request.url.path,
                )
            except (AttributeError, OSError, RuntimeError):
                pass
            raise _forbidden("角色无权限")
        return actor

    return _dependency


current_actor_dependency = Depends(get_current_actor)
