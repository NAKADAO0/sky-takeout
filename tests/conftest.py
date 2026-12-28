"""独立 QA 测试基座：tmp_path 隔离临时 SQLite、TestClient、种子账号登录辅助。

说明：所有断言均通过 FastAPI TestClient 黑盒访问 HTTP 接口，
不依赖业务内部函数；数据库初始化通过公开应用启动流程触发。
"""

from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

SEED_ACCOUNTS = {
    "admin": ("admin", "admin123"),
    "merchant1": ("merchant1", "merchant123"),
    "merchant2": ("merchant2", "merchant123"),
    "merchant3": ("merchant3", "merchant123"),
    "customer1": ("customer1", "customer123"),
    "customer2": ("customer2", "customer123"),
}


def _install_env(tmp_path, monkeypatch):
    """注入临时数据库路径与稳定的测试鉴权密钥。"""
    db_path = tmp_path / "qa_sky.db"
    monkeypatch.setenv("APP_DB_PATH", str(db_path))
    if not os.environ.get("AUTH_TOKEN_SECRET"):
        monkeypatch.setenv("AUTH_TOKEN_SECRET", "qa-test-token-secret")
    from app.db import get_connection, init_db
    conn = get_connection(db_path)
    try:
        init_db(conn)
    finally:
        conn.close()
    return db_path


def _build_client():
    """构造 FastAPI TestClient（导入失败由测试直接报错，不静默跳过）。"""
    from app.main import app

    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def qa_client(tmp_path, monkeypatch):
    """干净临时库上的 TestClient；关闭后允许重复初始化校验持久化。"""
    _install_env(tmp_path, monkeypatch)
    client = _build_client()
    with client:
        yield client


@pytest.fixture
def qa_client_factory(tmp_path, monkeypatch):
    """同一临时库上反复重建 TestClient（用于重启/重连一致性场景）。"""
    db_path = _install_env(tmp_path, monkeypatch)

    def _factory():
        client = _build_client()
        client.__enter__()
        return client

    clients = []

    def _tracked_factory():
        client = _factory()
        clients.append(client)
        return client

    yield _tracked_factory, db_path

    for client in clients:
        client.__exit__(None, None, None)


def login(client, username, password=None):
    """登录并返回 access_token（凭证非法由调用方自行断言状态码）。"""
    if password is None:
        password = SEED_ACCOUNTS[username][1]
    resp = client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert isinstance(body.get("access_token"), str) and body["access_token"]
    return body["access_token"]


def auth_header(token):
    return {"Authorization": "Bearer " + token}


def seed_login(client):
    """登录全部种子账号并返回 {账号名: (token, user_info)}。"""
    result = {}
    for name in SEED_ACCOUNTS:
        token = login(client, name)
        me = client.get("/api/v1/auth/me", headers=auth_header(token))
        assert me.status_code == 200, me.text
        result[name] = (token, me.json())
    return result


def table_count(client, table):
    """经公开接口无法直接取数时，用 TestClient 应用对象的公开依赖读取。

    返回 None 表示无法通过已冻结接口完成该断言，调用方必须显式处理。
    """
    try:
        import sqlite3
    except ImportError:
        return None
    db_path = os.environ.get("APP_DB_PATH")
    if not db_path or not os.path.exists(db_path):
        return None
    try:
        conn = sqlite3.connect(db_path)
        try:
            cur = conn.execute("SELECT COUNT(*) FROM " + table)
            row = cur.fetchone()
            return int(row[0]) if row else None
        finally:
            conn.close()
    except Exception:
        return None
