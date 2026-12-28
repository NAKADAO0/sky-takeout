"""苍穹外卖 Web 系统 - 应用基座（WP1 契约文件，下游泳道禁止修改）。

挂载顺序严格按 ARCH-02：
    1. /api/v1 业务 APIRouter（延迟导入，单模块缺失不影响基座启动）
    2. GET /health 探活路由
    3. /static 静态资源（check_dir=False）
    4. GET /{full_path:path} SPA 回退（response_model=None）
"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

API_PREFIX = "/api/v1"
BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"

# 契约固定注册点：业务模块仅可在此追加自身 router，且不得改动本文件。
API_ROUTERS: tuple[str, ...] = (
    "app.routers.auth:router",
    "app.routers.stores:router",
    "app.routers.cart:router",
    "app.routers.orders:router",
    "app.routers.merchant:router",
    "app.routers.admin:router",
)


app = FastAPI(
    title="苍穹外卖 Web 系统",
    version="1.0.0",
    docs_url="/docs",
    openapi_url="/openapi.json",
    redoc_url="/redoc",
    default_response_class=JSONResponse,
)


def _load_api_routers() -> None:
    """延迟导入并挂载业务 APIRouter，单个模块缺失不影响基座启动。"""
    for target in API_ROUTERS:
        module_path, attr = target.split(":", 1)
        try:
            module = __import__(module_path, fromlist=[attr])
            router = getattr(module, attr)
        except (ImportError, AttributeError):
            continue
        app.include_router(router, prefix=API_PREFIX)


_load_api_routers()


@app.get("/health", include_in_schema=False)
def health() -> dict:
    """探活路由，严格返回 {"status": "ok"}，并在首次访问时幂等初始化数据库。"""
    try:
        from app.db import get_connection, init_db
    except ImportError:
        return {"status": "ok"}
    conn = get_connection()
    try:
        init_db(conn)
    finally:
        conn.close()
    return {"status": "ok"}


# static/ 目录可能尚不存在（干净工作区），按 ARCH-02.1 以 check_dir=False 挂载，避免启动异常。
app.mount("/static", StaticFiles(directory=str(STATIC_DIR), check_dir=False), name="static")


EXCLUDED_PREFIXES: tuple[str, ...] = ("/api/", "/static/", "/docs", "/openapi", "/health", "/redoc")


def _is_excluded(full_path: str) -> bool:
    target = "/" + full_path.lstrip("/")
    for prefix in EXCLUDED_PREFIXES:
        if target == prefix.rstrip("/") or target.startswith(prefix):
            return True
    return False


@app.get("/{full_path:path}", response_model=None, include_in_schema=False)
def spa_fallback(full_path: str):
    """SPA 单页回退：命中排除前缀返回 404 JSON；无 index.html 时返回 404 JSON。"""
    if _is_excluded(full_path):
        return JSONResponse(status_code=404, content={"detail": "Not Found"})
    index_file = STATIC_DIR / "index.html"
    if not index_file.is_file():
        return JSONResponse(status_code=404, content={"detail": "index.html not found"})
    return FileResponse(str(index_file), media_type="text/html")
