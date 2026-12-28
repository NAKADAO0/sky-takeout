"""审计写入封装（WP2 · M4）。

职责：向 audit_logs 写入七字段记录（actor_user_id、actor_role、action、
target_type、target_id、result、created_at），供越权 403、管理操作等场景调用。

约束：
- 全部 SQL 使用参数化占位符（PY-SEC-SQL-01）。
- 不在此处调用 sqlite3.connect()，统一经 app/db.py 出口（ARCH-03）。
- created_at 使用 ISO-8601 字符串（ARCH-04）。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

AUDIT_COLUMNS: tuple[str, ...] = (
    "actor_user_id",
    "actor_role",
    "action",
    "target_type",
    "target_id",
    "result",
    "created_at",
)


def _db_module():
    """延迟导入数据层模块，避免循环依赖并保持基座零副作用。"""
    import importlib

    return importlib.import_module("app.db")


def _now_iso() -> str:
    """返回带 UTC 偏移的 ISO-8601 时间字符串。"""
    return datetime.now(timezone.utc).isoformat()


def _normalize(value: object, fallback: str) -> str:
    """将任意输入规范化为非空字符串，保证 TEXT NOT NULL 字段有效。"""
    text = str(value) if value is not None else ""
    text = text.strip()
    return text if text else fallback


def normalize_actor_user_id(value: object) -> int:
    """将操作者 id 规范化为非负整数；无法识别时回退为 0。"""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    return parsed if parsed >= 0 else 0


def write_audit_log(
    actor_user_id: object,
    actor_role: object,
    action: object,
    target_type: object,
    target_id: object,
    result: object,
    *,
    conn: sqlite3.Connection | None = None,
) -> dict[str, object]:
    """写入一条审计记录并返回落库后的七字段字典。

    参数全部先规范化：actor_user_id 转非负整数，其余转为非空字符串；
    created_at 由服务端生成 ISO-8601 时间戳，不接受外部传入。
    """
    record: dict[str, object] = {
        "actor_user_id": normalize_actor_user_id(actor_user_id),
        "actor_role": _normalize(actor_role, "unknown"),
        "action": _normalize(action, "unknown"),
        "target_type": _normalize(target_type, "unknown"),
        "target_id": _normalize(target_id, "0"),
        "result": _normalize(result, "unknown"),
        "created_at": _now_iso(),
    }

    owns_connection = conn is None
    connection = _db_module().get_connection() if owns_connection else conn
    try:
        connection.execute(
            "INSERT INTO audit_logs "
            "(actor_user_id, actor_role, action, target_type, target_id, result, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                record["actor_user_id"],
                record["actor_role"],
                record["action"],
                record["target_type"],
                record["target_id"],
                record["result"],
                record["created_at"],
            ),
        )
        if owns_connection:
            connection.commit()
        return record
    finally:
        if owns_connection:
            connection.close()


# 调用方使用 write_audit 名称，统一指向唯一落库实现。
write_audit = write_audit_log
record_audit = write_audit_log


def audit_denied(
    actor_user_id: object,
    actor_role: object,
    action: object,
    target_type: object,
    target_id: object,
) -> dict[str, object]:
    """写入越权拒绝审计（result='denied'），返回落库记录。"""
    return write_audit_log(actor_user_id, actor_role, action, target_type, target_id, "denied")


def audit_success(
    actor_user_id: object,
    actor_role: object,
    action: object,
    target_type: object,
    target_id: object,
) -> dict[str, object]:
    """写入成功操作审计（result='success'），返回落库记录。"""
    return write_audit_log(actor_user_id, actor_role, action, target_type, target_id, "success")
