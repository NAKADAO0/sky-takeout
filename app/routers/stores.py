"""公开浏览路由（WP3）：店铺列表/详情/菜单与全局分类。

路由命名空间：/api/v1/stores* 与 /api/v1/categories，均为公开接口（无需鉴权）。
过滤口径严格遵循 CUST-01 / CUST-02：
    * 店铺：review_status='approved' 且 enabled=1
    * 菜品：on_sale=1
    * 分类：enabled=1

数据访问统一走 app.db.get_connection()，全部 SQL 参数化占位符。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, HTTPException, Query

router = APIRouter(tags=["stores"])


def _db_module() -> Any:
    """延迟导入数据层，业务依赖不进入基座导入图。"""
    import app.db as db

    return db


def _fetch_stores(
    conn: sqlite3.Connection, keyword: str | None
) -> list[dict[str, Any]]:
    """查询已过审且启用的店铺，按名称过滤。"""
    if keyword:
        rows = conn.execute(
            "SELECT m.id, m.store_name, m.description, m.business_status, m.review_status, m.enabled "
            "FROM merchants m WHERE m.review_status = 'approved' AND m.enabled = 1 "
            "AND instr(m.store_name, ?) > 0 ORDER BY m.id",
            (keyword,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT id, store_name, description, business_status, review_status, enabled "
            "FROM merchants WHERE review_status = 'approved' AND enabled = 1 ORDER BY id",
            (),
        ).fetchall()
    return [dict(row) for row in rows]


def _fetch_store_detail(conn: sqlite3.Connection, store_id: int) -> dict[str, Any] | None:
    """查询单个可见店铺详情；不存在或不可见时返回 None。"""
    row = conn.execute(
        "SELECT id, store_name, description, business_status, review_status, enabled "
        "FROM merchants WHERE id = ? AND review_status = 'approved' AND enabled = 1",
        (store_id,),
    ).fetchone()
    return dict(row) if row is not None else None


def _fetch_menu(conn: sqlite3.Connection, store_id: int) -> list[dict[str, Any]]:
    """查询该店在售菜品，按分类及菜品排序。"""
    rows = conn.execute(
        "SELECT d.id, d.category_id, d.name, d.price, d.description, d.spec, "
        "c.name AS category_name "
        "FROM dishes d JOIN categories c ON c.id = d.category_id "
        "WHERE d.store_id = ? AND d.on_sale = 1 "
        "ORDER BY c.sort, c.id, d.id",
        (store_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def _fetch_categories(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """查询启用中的全局分类，按 sort 升序、id 升序。"""
    rows = conn.execute(
        "SELECT id, name, sort, status, enabled FROM categories "
        "WHERE enabled = 1 ORDER BY sort, id",
        (),
    ).fetchall()
    return [dict(row) for row in rows]


@router.get("/stores")
def list_stores(q: str | None = Query(default=None)) -> dict[str, Any]:
    """公开店铺列表：仅返回已审核且启用的店铺，支持名称搜索。"""
    db = _db_module()
    conn = db.get_connection()
    try:
        conn.row_factory = sqlite3.Row
        return {"items": _fetch_stores(conn, q.strip() if q else None)}
    finally:
        conn.close()


@router.get("/stores/{store_id}")
def get_store(store_id: int) -> dict[str, Any]:
    """公开店铺详情：返回 business_status（open/closed）。

    店铺不存在、未过审或已停用一律 404，不泄露被过滤实体存在性。
    """
    db = _db_module()
    conn = db.get_connection()
    try:
        conn.row_factory = sqlite3.Row
        store = _fetch_store_detail(conn, store_id)
    finally:
        conn.close()
    if store is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "detail": "店铺不存在"})
    return store


@router.get("/stores/{store_id}/menu")
def get_store_menu(store_id: int) -> dict[str, Any]:
    """店铺菜单：仅返回 on_sale=1 的菜品，价格为整型分。"""
    db = _db_module()
    conn = db.get_connection()
    try:
        conn.row_factory = sqlite3.Row
        store = _fetch_store_detail(conn, store_id)
        if store is None:
            raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "detail": "店铺不存在"})
        items = _fetch_menu(conn, store_id)
        groups: dict[int, dict[str, Any]] = {}
        for item in items:
            category_id = item["category_id"]
            if category_id not in groups:
                groups[category_id] = {
                    "category_id": category_id,
                    "category_name": item["category_name"],
                    "items": [],
                }
            groups[category_id]["items"].append(item)
        return {"items": items, "categories": list(groups.values())}
    finally:
        conn.close()


@router.get("/categories")
def list_categories() -> dict[str, Any]:
    """公开分类列表：仅返回 enabled=1 的全局分类（兼容返回 status 与 enabled）。"""
    db = _db_module()
    conn = db.get_connection()
    try:
        conn.row_factory = sqlite3.Row
        return {"items": _fetch_categories(conn)}
    finally:
        conn.close()
