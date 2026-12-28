"""鉴权与后台隔离独立验收用例（AUTH-01 ~ AUTH-05、MERCH/ADMIN 关联断言）。

全部通过 FastAPI TestClient 黑盒调用 HTTP 接口，不依赖业务内部函数；
数据库状态通过 sqlite3 直读 APP_DB_PATH 做写后复核（与 tests/conftest.py 一致）。
"""

from __future__ import annotations

import os
import sqlite3
import uuid

from conftest import auth_header, login, seed_login, table_count


def _db_path() -> str:
    path = os.environ.get("APP_DB_PATH")
    assert path, "APP_DB_PATH 未注入"
    return path


def _query(sql: str, args: tuple = ()):
    conn = sqlite3.connect(_db_path())
    try:
        conn.row_factory = sqlite3.Row
        cur = conn.execute(sql, args)
        rows = cur.fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _merchant_id_of(username: str) -> int:
    rows = _query(
        "SELECT m.id AS mid FROM merchants m JOIN users u ON u.id = m.user_id WHERE u.username = ?",
        (username,),
    )
    assert rows, f"种子商家 {username} 不存在"
    return int(rows[0]["mid"])


def _store_id_of(username: str) -> int:
    return _merchant_id_of(username)


def _first_dish(store_id: int, on_sale: int = 1) -> dict:
    rows = _query(
        "SELECT id, name, price FROM dishes WHERE store_id = ? AND on_sale = ? ORDER BY id",
        (store_id, on_sale),
    )
    assert rows, f"store {store_id} 无 on_sale={on_sale} 菜品"
    return rows[0]


def _unique_username(prefix: str) -> str:
    return prefix + uuid.uuid4().hex[:12]


def _create_customer_order(client, token: str, store_id: int, dish_id: int) -> dict:
    """为指定顾客创建一笔 pending_pay 订单，返回订单详情。"""
    add = client.post(
        "/api/v1/cart/items",
        headers=auth_header(token),
        json={"dish_id": dish_id, "quantity": 1, "spec": "standard"},
    )
    assert add.status_code == 200, add.text
    order = client.post(
        "/api/v1/orders",
        headers=auth_header(token),
        json={
            "address": "QA 验收路 1 号",
            "contact": "13800000000",
            "idempotency_key": "qa-" + uuid.uuid4().hex,
        },
    )
    assert order.status_code == 200, order.text
    body = order.json()
    assert body["status"] == "pending_pay"
    assert body["store_id"] == store_id
    return body


def test_ac_auth_01_1(qa_client):
    """AUTH-01.1 注册默认 customer，PBKDF2+随机盐哈希落库，响应不泄露哈希。"""
    import base64
    import re

    username = _unique_username("qa_user_")
    password = "QaPassw0rd!"
    before = table_count(qa_client, "users")

    resp = qa_client.post(
        "/api/v1/auth/register",
        json={"username": username, "password": password},
    )
    assert resp.status_code == 200, resp.text
    assert before is not None and isinstance(before, int) and before >= 0, "users 表不可读或数据库未初始化"
    body = resp.json()
    assert body["username"] == username
    assert body["role"] == "customer"
    assert isinstance(body["id"], int) and not isinstance(body["id"], bool) and body["id"] > 0
    assert password not in resp.text
    assert "password_hash" not in body
    assert "password" not in body
    assert "salt" not in body

    assert table_count(qa_client, "users") == before + 1
    rows = _query(
        "SELECT id, username, password_hash, salt, role, enabled, created_at, updated_at "
        "FROM users WHERE username = ?",
        (username,),
    )
    assert len(rows) == 1
    record = rows[0]
    assert record["id"] == body["id"]
    assert record["username"] == username
    assert record["role"] == "customer"
    assert record["enabled"] == 1
    assert isinstance(record["created_at"], str) and bool(record["created_at"].strip())
    assert isinstance(record["updated_at"], str) and bool(record["updated_at"].strip())
    stored_hash = record["password_hash"]
    salt = record["salt"]
    assert isinstance(stored_hash, str) and isinstance(salt, str)
    assert stored_hash != password
    assert salt != password and salt != stored_hash

    def _is_valid_digest_bytes(token: str) -> bool:
        if re.fullmatch(r"[0-9a-fA-F]{64}", token):
            return True
        if not re.fullmatch(r"[A-Za-z0-9+/=_-]+", token):
            return False
        try:
            padded = token + "=" * ((4 - len(token) % 4) % 4)
            normalized = padded.replace("-", "+").replace("_", "/")
            return len(base64.b64decode(normalized, validate=True)) == 32
        except ValueError:
            return False

    def _is_valid_salt_encoding(token: str) -> bool:
        if re.fullmatch(r"[0-9a-fA-F]+", token) and len(token) >= 32 and len(token) % 2 == 0:
            return True
        if not re.fullmatch(r"[A-Za-z0-9+/=_-]+", token):
            return False
        try:
            padded = token + "=" * ((4 - len(token) % 4) % 4)
            normalized = padded.replace("-", "+").replace("_", "/")
            return len(base64.b64decode(normalized, validate=True)) >= 16
        except ValueError:
            return False

    if "$" in stored_hash or ":" in stored_hash:
        parts = [p for p in re.split(r"[:$]", stored_hash) if p]
        assert len(parts) >= 4, f"PBKDF2 哈希段数不足: {stored_hash}"
        algo_tag = "".join(parts[:-3]).lower()
        assert "pbkdf2" in algo_tag and "sha256" in algo_tag, f"缺少 PBKDF2-HMAC-SHA256 标识: {stored_hash}"
        iterations_text = parts[-3]
        assert iterations_text.isdigit() and int(iterations_text) >= 10000, f"迭代次数非法: {stored_hash}"
        embedded_salt = parts[-2]
        digest_part = parts[-1]
        assert len(embedded_salt) >= 16, f"内嵌随机盐长度不足: {stored_hash}"
        assert _is_valid_digest_bytes(digest_part), f"SHA-256 派生摘要格式非法: {stored_hash}"
    else:
        assert _is_valid_digest_bytes(stored_hash), f"password_hash 不是合法的 32 字节 SHA-256 摘要: {stored_hash}"
        assert _is_valid_salt_encoding(salt), f"salt 不是合法的至少 16 字节随机盐编码: {salt}"

    assert _is_valid_salt_encoding(salt), f"salt 不是合法的至少 16 字节随机盐编码: {salt}"

    username2 = _unique_username("qa_user_")
    resp2 = qa_client.post(
        "/api/v1/auth/register",
        json={"username": username2, "password": password},
    )
    assert stored_hash not in resp.text
    assert salt not in resp.text
    assert resp2.status_code == 200, resp2.text
    body2 = resp2.json()
    assert body2["username"] == username2
    assert body2["role"] == "customer"
    assert isinstance(body2["id"], int) and not isinstance(body2["id"], bool) and body2["id"] > 0
    assert body2["id"] != body["id"]
    assert "password_hash" not in body2
    assert "password" not in body2
    assert "salt" not in body2
    assert password not in resp2.text
    rows2 = _query(
        "SELECT id, username, role, password_hash, salt FROM users WHERE username = ?",
        (username2,),
    )
    assert len(rows2) == 1
    assert rows2[0]["id"] == body2["id"]
    assert rows2[0]["username"] == username2
    assert rows2[0]["role"] == "customer"
    assert isinstance(rows2[0]["password_hash"], str) and bool(rows2[0]["password_hash"].strip())
    assert isinstance(rows2[0]["salt"], str) and bool(rows2[0]["salt"].strip())
    assert rows2[0]["password_hash"] != password
    assert rows2[0]["salt"] != password and rows2[0]["salt"] != rows2[0]["password_hash"]
    assert rows2[0]["password_hash"] not in resp2.text
    assert rows2[0]["salt"] not in resp2.text
    assert _is_valid_salt_encoding(rows2[0]["salt"]), "第二次注册的盐必须编码至少 16 字节"
    assert rows2[0]["salt"] != salt, "相同密码注册两次必须使用不同随机盐"
    assert rows2[0]["password_hash"] != stored_hash, "相同密码使用随机盐后哈希必须不同"
    assert table_count(qa_client, "users") == before + 2
    assert len(salt) >= 8
    assert password not in stored_hash
    assert password not in salt
    assert bool(stored_hash.strip()) and bool(salt.strip())

    wrong_login = qa_client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": "WrongPassword!"},
    )
    assert wrong_login.status_code == 401, wrong_login.text
    assert not wrong_login.json().get("access_token")

    correct_login = qa_client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password},
    )
    assert correct_login.status_code == 200, correct_login.text
    token = correct_login.json().get("access_token")
    assert isinstance(token, str) and token.strip()
    me = qa_client.get("/api/v1/auth/me", headers=auth_header(token))
    assert me.status_code == 200, me.text
    assert me.json()["id"] == body["id"]
    assert me.json()["username"] == username
    assert me.json()["role"] == "customer"


def test_ac_auth_01_2(qa_client):
    """AUTH-01.2 重复用户名注册返回 409，users 记录数严格为 1。"""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    username = _unique_username("qa_dup_")
    password = "QaPassw0rd!"
    before_count = table_count(qa_client, "users")
    assert before_count is not None and isinstance(before_count, int) and before_count >= 0
    assert _query("SELECT COUNT(*) AS c FROM users WHERE username = ?", (username,))[0]["c"] == 0

    first = qa_client.post(
        "/api/v1/auth/register",
        json={"username": username, "password": password},
    )
    assert first.status_code == 200, first.text
    first_body = first.json()
    assert first_body["username"] == username
    assert first_body.get("role") == "customer"
    assert isinstance(first_body.get("id"), int) and not isinstance(first_body["id"], bool)
    assert first_body["id"] > 0
    assert "password" not in first_body
    assert "password_hash" not in first_body
    assert "salt" not in first_body
    assert password not in first.text

    after_first_count = table_count(qa_client, "users")
    assert after_first_count is not None
    assert after_first_count == before_count + 1
    before_rows = _query(
        "SELECT password_hash, salt FROM users WHERE username = ?",
        (username,),
    )
    assert len(before_rows) == 1
    assert before_rows[0]["password_hash"] != password
    assert bool(before_rows[0]["salt"])
    assert password not in before_rows[0]["password_hash"]

    second = qa_client.post(
        "/api/v1/auth/register",
        json={"username": username, "password": password},
    )
    assert second.status_code == 409, second.text
    detail = second.json()
    assert isinstance(detail, dict)
    assert "detail" in detail or "code" in detail
    assert bool(detail.get("detail") or detail.get("code"))
    assert "password" not in detail
    assert "password_hash" not in detail
    assert "salt" not in detail
    assert password not in second.text
    assert before_rows[0]["password_hash"] not in second.text
    assert before_rows[0]["salt"] not in second.text
    after_second_count = table_count(qa_client, "users")
    assert after_second_count == after_first_count

    other_password = "AnotherPass1!"
    third = qa_client.post(
        "/api/v1/auth/register",
        json={"username": username, "password": other_password},
    )
    assert third.status_code == 409, third.text
    third_detail = third.json()
    assert isinstance(third_detail, dict)
    assert "detail" in third_detail or "code" in third_detail
    assert bool(third_detail.get("detail") or third_detail.get("code"))
    assert "password" not in third_detail
    assert "password_hash" not in third_detail
    assert "salt" not in third_detail
    assert other_password not in third.text
    assert before_rows[0]["password_hash"] not in third.text
    assert before_rows[0]["salt"] not in third.text
    assert table_count(qa_client, "users") == after_first_count

    rows = _query(
        "SELECT id, username, role, enabled, password_hash, salt FROM users WHERE username = ?",
        (username,),
    )
    assert len(rows) == 1
    assert rows[0]["id"] == first_body["id"]
    assert rows[0]["username"] == username
    assert rows[0]["role"] == "customer"
    assert rows[0]["enabled"] == 1
    assert rows[0]["password_hash"] == before_rows[0]["password_hash"]
    assert rows[0]["salt"] == before_rows[0]["salt"]
    assert _query("SELECT COUNT(*) AS c FROM users WHERE username = ?", (username,))[0]["c"] == 1

    concurrent_username = _unique_username("qa_race_")
    barrier = Barrier(2, timeout=10)

    def register_concurrently():
        barrier.wait()
        return qa_client.post(
            "/api/v1/auth/register",
            json={"username": concurrent_username, "password": password},
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(register_concurrently) for _ in range(2)]
        responses = [future.result(timeout=30) for future in futures]

    assert sorted(response.status_code for response in responses) == [200, 409]
    concurrent_rows = _query(
        "SELECT COUNT(*) AS c FROM users WHERE username = ?",
        (concurrent_username,),
    )
    assert concurrent_rows[0]["c"] == 1
    successful = next(response for response in responses if response.status_code == 200)
    successful_body = successful.json()
    assert successful_body["username"] == concurrent_username
    assert successful_body["role"] == "customer"
    assert isinstance(successful_body["id"], int) and not isinstance(successful_body["id"], bool)
    assert successful_body["id"] > 0
    race_records = _query(
        "SELECT id, username, role FROM users WHERE username = ?",
        (concurrent_username,),
    )
    assert len(race_records) == 1
    assert race_records[0]["id"] == successful_body["id"]
    assert race_records[0]["username"] == concurrent_username
    assert race_records[0]["role"] == "customer"


def test_ac_auth_02_1(qa_client):
    """AUTH-02.1 登录签发可用 Token，当前用户信息完整且不泄露凭证。"""
    resp = qa_client.post(
        "/api/v1/auth/login",
        json={"username": "merchant1", "password": "merchant123"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert isinstance(body.get("access_token"), str) and body["access_token"]
    assert body["access_token"].strip() == body["access_token"]
    assert isinstance(body.get("token_type"), str) and body["token_type"].lower() == "bearer"
    assert body["token_type"] == "bearer"
    flat = str(body)
    assert "salt" not in body
    assert "salt" not in flat
    assert "password" not in body
    assert "password_hash" not in body
    assert "password_hash" not in flat
    assert "password" not in flat

    user = body.get("user")
    assert isinstance(user, dict)
    assert isinstance(user.get("id"), int) and user["id"] > 0
    assert not isinstance(user["id"], bool)
    assert user["username"] == "merchant1"
    assert user["role"] == "merchant"
    assert isinstance(user.get("merchant_id"), int) and user["merchant_id"] > 0
    assert not isinstance(user["merchant_id"], bool)
    assert "password" not in user
    assert "password_hash" not in user
    assert "salt" not in user

    me = qa_client.get("/api/v1/auth/me", headers=auth_header(body["access_token"]))
    assert me.status_code == 200, me.text
    me_body = me.json()
    assert me_body.get("id") == user["id"]
    assert me_body["username"] == "merchant1"
    assert me_body["role"] == "merchant"
    assert me_body["merchant_id"] == user["merchant_id"]
    assert me_body["merchant_id"] == _merchant_id_of("merchant1")
    assert user["merchant_id"] == _merchant_id_of("merchant1")
    assert not isinstance(me_body["id"], bool)
    assert not isinstance(me_body["merchant_id"], bool)
    assert "password" not in me_body
    assert "password_hash" not in me_body
    assert "salt" not in me_body
    me_flat = str(me_body)
    assert "password" not in me_flat
    assert "password_hash" not in me_flat
    assert "salt" not in me_flat
    for text in (flat, me_flat):
        assert "password" not in text.lower()
        assert "password_hash" not in text.lower()
        assert "salt" not in text.lower()
    assert "application/json" == resp.headers.get("content-type", "").split(";")[0].strip().lower()
    assert "application/json" == me.headers.get("content-type", "").split(";")[0].strip().lower()

    rows = _query("SELECT id, role FROM users WHERE username = ?", ("merchant1",))
    assert len(rows) == 1
    assert user["id"] == int(rows[0]["id"])
    assert user["role"] == rows[0]["role"]
    assert me_body["id"] == int(rows[0]["id"])
    assert me_body["role"] == rows[0]["role"]
    m_rows = _query("SELECT id FROM merchants WHERE user_id = ?", (int(rows[0]["id"]),))
    assert len(m_rows) == 1
    assert int(m_rows[0]["id"]) == user["merchant_id"]
    assert int(m_rows[0]["id"]) == me_body["merchant_id"]

    customer_resp = qa_client.post(
        "/api/v1/auth/login",
        json={"username": "customer1", "password": "customer123"},
    )
    assert customer_resp.status_code == 200, customer_resp.text
    customer_body = customer_resp.json()
    assert customer_body["token_type"] == "bearer"
    customer_token = customer_body["access_token"]
    assert isinstance(customer_token, str) and customer_token.strip() == customer_token and customer_token
    customer = customer_body["user"]
    assert isinstance(customer["id"], int) and not isinstance(customer["id"], bool) and customer["id"] > 0
    assert customer["username"] == "customer1"
    assert customer["role"] == "customer"
    assert customer["merchant_id"] is None
    customer_me = qa_client.get("/api/v1/auth/me", headers=auth_header(customer_token))
    assert customer_me.status_code == 200, customer_me.text
    customer_me_body = customer_me.json()
    assert customer_me_body["id"] == customer["id"]
    assert customer_me_body["username"] == customer["username"]
    assert customer_me_body["role"] == customer["role"]
    assert customer_me_body["merchant_id"] is None
    for payload in (customer_body, customer, customer_me_body):
        assert "password" not in str(payload).lower()
        assert "password_hash" not in str(payload).lower()
        assert "salt" not in str(payload).lower()

    customer_rows = _query("SELECT id, role FROM users WHERE username = ?", ("customer1",))
    assert len(customer_rows) == 1
    assert customer["id"] == customer_rows[0]["id"]
    assert customer["role"] == customer_rows[0]["role"]
    customer_merchants = _query("SELECT id FROM merchants WHERE user_id = ?", (customer["id"],))
    assert len(customer_merchants) == 0

    credential_rows = _query(
        "SELECT username, password_hash, salt FROM users WHERE username IN (?, ?)",
        ("merchant1", "customer1"),
    )
    assert len(credential_rows) == 2
    for record in credential_rows:
        assert isinstance(record["password_hash"], str) and record["password_hash"]
        assert isinstance(record["salt"], str) and record["salt"]
        for response in (resp, me, customer_resp, customer_me):
            assert record["password_hash"] not in response.text
            assert record["salt"] not in response.text
    for response in (resp, me, customer_resp, customer_me):
        assert "merchant123" not in response.text
        assert "customer123" not in response.text


def test_ac_auth_02_2(qa_client):
    """AUTH-02.2 同账号连续错误密码达阈值后返回 429 且含限流提示。"""
    username = _unique_username("qa_rl_")
    password = "QaPassw0rd!"
    reg = qa_client.post(
        "/api/v1/auth/register",
        json={"username": username, "password": password},
    )
    assert reg.status_code == 200, reg.text
    reg_body = reg.json()
    assert isinstance(reg_body, dict)
    assert isinstance(reg_body.get("id"), int) and not isinstance(reg_body.get("id"), bool) and reg_body["id"] > 0
    assert reg_body.get("username") == username
    assert reg_body.get("role") == "customer"
    assert "password" not in reg_body
    assert "password_hash" not in reg_body
    assert "salt" not in reg_body

    seen = []
    for attempt in range(8):
        bad = qa_client.post(
            "/api/v1/auth/login",
            json={"username": username, "password": "Wrong-" + str(attempt)},
        )
        seen.append(bad)
        if bad.status_code == 429:
            break

    assert len(seen) <= 6, "默认阈值为 5 次，超过阈值后应立即限流"
    assert len(seen) >= 5, "默认阈值为 5 次，不应过早限流"
    for resp in seen[:4]:
        assert resp.status_code == 401, resp.text

    limited = [r for r in seen if r.status_code == 429]
    assert limited, "连续错误密码后未触发 429 限流：" + str(
        [(r.status_code, r.text) for r in seen]
    )
    before_limited = [r for r in seen if r.status_code != 429]
    assert before_limited, "限流前应先返回 401 UNAUTHORIZED"
    for resp in before_limited:
        assert resp.status_code == 401, resp.text
        err_body = resp.json()
        assert not err_body.get("access_token")
        assert "password_hash" not in str(err_body)
        assert "salt" not in str(err_body)
    body = limited[0].json()
    detail = body.get("detail", "")
    assert isinstance(detail, str) and detail
    assert any(word in detail for word in ("限流", "频繁", "尝试", "429", "太多", "次数"))
    assert not body.get("access_token")
    assert "token_type" not in body
    assert "user" not in body
    assert "password_hash" not in str(body)
    assert "salt" not in str(body)
    assert bool(detail.strip())

    still_blocked = qa_client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": "Wrong-again"},
    )
    assert still_blocked.status_code == 429, still_blocked.text
    blocked_body = still_blocked.json()
    blocked_detail = blocked_body.get("detail", "")
    assert isinstance(blocked_detail, str) and blocked_detail
    assert any(word in blocked_detail for word in ("限流", "频繁", "尝试", "429", "太多", "次数"))
    assert not blocked_body.get("access_token")
    assert "password_hash" not in str(blocked_body)
    assert "salt" not in str(blocked_body)

    correct_blocked = qa_client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password},
    )
    assert correct_blocked.status_code == 429, correct_blocked.text
    correct_body = correct_blocked.json()
    correct_detail = correct_body.get("detail", "")
    assert isinstance(correct_detail, str) and correct_detail
    assert any(word in correct_detail for word in ("限流", "频繁", "尝试", "429", "太多", "次数"))
    assert not correct_body.get("access_token")
    assert "token_type" not in correct_body
    assert "user" not in correct_body
    assert "password_hash" not in str(correct_body)
    assert "salt" not in str(correct_body)

    other_username = _unique_username("qa_rl_other_")
    other_reg = qa_client.post(
        "/api/v1/auth/register",
        json={"username": other_username, "password": password},
    )
    assert other_reg.status_code == 200, other_reg.text
    other_login = qa_client.post(
        "/api/v1/auth/login",
        json={"username": other_username, "password": password},
    )
    assert other_login.status_code == 200, other_login.text
    other_body = other_login.json()
    assert isinstance(other_body.get("access_token"), str) and other_body["access_token"]
    assert other_body["user"]["username"] == other_username


def test_ac_auth_02_3(qa_client):
    """AUTH-02.3 禁用账号或停用商家使用正确密码登录时拒绝签发 Token。"""
    import sqlite3

    tokens = seed_login(qa_client)
    admin_token = tokens["admin"][0]
    merchant_state = _query(
        "SELECT u.enabled AS user_enabled, m.enabled AS merchant_enabled "
        "FROM users u JOIN merchants m ON m.user_id = u.id WHERE u.username = ?",
        ("merchant1",),
    )
    assert len(merchant_state) == 1
    assert merchant_state[0]["user_enabled"] == 1
    assert merchant_state[0]["merchant_enabled"] == 1

    username = _unique_username("qa_dis_")
    password = "QaPassw0rd!"
    reg = qa_client.post(
        "/api/v1/auth/register",
        json={"username": username, "password": password},
    )
    assert reg.status_code == 200, reg.text
    reg_body = reg.json()
    assert reg_body.get("role") == "customer"
    user_id = int(reg_body["id"])

    pre_login = qa_client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password},
    )
    assert pre_login.status_code == 200, pre_login.text
    assert isinstance(pre_login.json().get("access_token"), str) and pre_login.json()["access_token"]

    conn = sqlite3.connect(_db_path())
    try:
        conn.execute("UPDATE users SET enabled = 0 WHERE id = ?", (user_id,))
        conn.commit()
    finally:
        conn.close()
    assert _query("SELECT enabled FROM users WHERE id = ?", (user_id,))[0]["enabled"] == 0

    blocked = qa_client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password},
    )
    assert blocked.status_code == 403, blocked.text
    blocked_body = blocked.json()
    assert isinstance(blocked_body, dict)
    assert "access_token" not in blocked_body
    assert "token_type" not in blocked_body
    assert not blocked_body.get("access_token")
    assert "user" not in blocked_body
    assert "password_hash" not in str(blocked_body)
    assert "salt" not in str(blocked_body)
    assert isinstance(blocked_body.get("detail"), str) and bool(blocked_body["detail"])
    assert bool(blocked_body["detail"].strip())
    assert "password" not in str(blocked_body)

    mid1 = _merchant_id_of("merchant1")
    assert _query("SELECT enabled FROM merchants WHERE id = ?", (mid1,))[0]["enabled"] == 1
    toggle = qa_client.post(
        f"/api/v1/admin/merchants/{mid1}/toggle",
        headers=auth_header(admin_token),
    )
    assert toggle.status_code == 200, toggle.text
    toggle_body = toggle.json()
    assert toggle_body.get("id") == mid1
    assert toggle_body.get("enabled") == 0
    assert _query("SELECT enabled FROM merchants WHERE id = ?", (mid1,))[0]["enabled"] == 0

    m_blocked = qa_client.post(
        "/api/v1/auth/login",
        json={"username": "merchant1", "password": "merchant123"},
    )
    assert m_blocked.status_code == 403, m_blocked.text
    m_body = m_blocked.json()
    assert isinstance(m_body, dict)
    assert "access_token" not in m_body
    assert "token_type" not in m_body
    assert not m_body.get("access_token")
    assert "user" not in m_body
    assert "password_hash" not in str(m_body)
    assert "salt" not in str(m_body)
    assert isinstance(m_body.get("detail"), str) and bool(m_body["detail"])
    assert bool(m_body["detail"].strip())
    assert "password" not in str(m_body)
    m_user_id = int(tokens["merchant1"][1]["id"])
    assert _query("SELECT enabled FROM users WHERE id = ?", (m_user_id,))[0]["enabled"] == 1

    restore = qa_client.post(
        f"/api/v1/admin/merchants/{mid1}/toggle",
        headers=auth_header(admin_token),
    )
    assert restore.status_code == 200, restore.text
    assert restore.json().get("enabled") == 1
    assert _query("SELECT enabled FROM merchants WHERE id = ?", (mid1,))[0]["enabled"] == 1
    restored_login = qa_client.post(
        "/api/v1/auth/login",
        json={"username": "merchant1", "password": "merchant123"},
    )
    assert restored_login.status_code == 200, restored_login.text
    restored_body = restored_login.json()
    assert isinstance(restored_body.get("access_token"), str) and restored_body["access_token"]
    assert restored_body["user"]["id"] == m_user_id


def test_ac_auth_03_1(qa_client):
    """AUTH-03.1 未认证或 Token 被篡改时拒绝访问，且错误体不泄露业务数据。"""
    protected = [
        ("GET", "/api/v1/auth/me", None),
        ("GET", "/api/v1/orders", None),
        ("POST", "/api/v1/cart/items", {"dish_id": 1, "quantity": 1, "spec": "standard"}),
        ("GET", "/api/v1/merchant/orders", None),
        ("GET", "/api/v1/admin/merchants", None),
    ]

    def check_rejected(headers, description):
        for method, path, payload in protected:
            response = qa_client.request(method, path, json=payload, headers=headers)
            assert response.status_code == 401, (
                f"{method} {path} {description}应返回 401: {response.text}"
            )
            body = response.json()
            assert isinstance(body, dict)
            assert bool(body.get("detail") or body.get("code"))
            assert "user" not in body and "user_id" not in body
            text = str(body)
            assert "order_no" not in text
            assert "total_amount" not in text
            assert "password_hash" not in text
            assert "access_token" not in text
            assert "items" not in text
            assert "salt" not in text

    check_rejected({}, "未鉴权")
    check_rejected(auth_header("invalid.forged.token"), "伪造 Token ")

    good_token = login(qa_client, "customer1")
    valid_me = qa_client.get("/api/v1/auth/me", headers=auth_header(good_token))
    assert valid_me.status_code == 200, valid_me.text
    assert valid_me.json().get("username") == "customer1"

    tampered = good_token[:-4] + ("AAAA" if not good_token.endswith("AAAA") else "BBBB")
    assert tampered != good_token
    check_rejected(auth_header(tampered), "篡改 Token ")
    check_rejected({"Authorization": "Bearer "}, "空 Bearer Token ")
    check_rejected({"Authorization": "Basic invalid"}, "非法鉴权头 ")


def test_ac_auth_04_1(qa_client):
    """AUTH-04.1 顾客越权访问管理端/他人订单返回 403 并写入拒绝审计。"""
    tokens = seed_login(qa_client)
    c1_token = tokens["customer1"][0]
    c2_token = tokens["customer2"][0]
    admin_token = tokens["admin"][0]
    c1_id = int(tokens["customer1"][1]["id"])
    c2_id = int(tokens["customer2"][1]["id"])

    store2 = _store_id_of("merchant2")
    dish2 = _first_dish(store2)
    order2 = _create_customer_order(qa_client, c2_token, store2, int(dish2["id"]))
    order2_id = int(order2["id"])
    owner_before = _query("SELECT user_id FROM orders WHERE id = ?", (order2_id,))
    assert len(owner_before) == 1
    assert owner_before[0]["user_id"] == c2_id
    assert c1_id != c2_id

    before_admin_audit = table_count(qa_client, "audit_logs")
    assert before_admin_audit is not None
    before_admin_ids = {r["id"] for r in _query("SELECT id FROM audit_logs")}
    mid1 = 1
    before_review = _query(
        "SELECT review_status FROM merchants WHERE id = ?", (mid1,)
    )[0]["review_status"]
    admin_hit = qa_client.post(
        f"/api/v1/admin/merchants/{mid1}/review",
        headers=auth_header(c1_token),
        json={"action": "approve"},
    )
    assert admin_hit.status_code == 403, admin_hit.text
    assert isinstance(admin_hit.json(), dict)
    assert bool(admin_hit.json().get("detail") or admin_hit.json().get("code"))
    assert "review_status" not in str(admin_hit.json())

    after_admin_audit = table_count(qa_client, "audit_logs")
    assert after_admin_audit is not None
    assert after_admin_audit >= before_admin_audit + 1, "管理端越权未新增 audit_logs"
    admin_rows = _query(
        "SELECT id, actor_user_id, actor_role, action, target_type, target_id, result "
        "FROM audit_logs"
    )
    new_admin_rows = [r for r in admin_rows if r["id"] not in before_admin_ids]
    assert len(new_admin_rows) == 1, "管理端越权应新增恰好一条审计记录"
    admin_row = new_admin_rows[0]
    assert admin_row["actor_user_id"] == c1_id
    assert admin_row["actor_role"] == "customer"
    assert isinstance(admin_row["action"], str) and admin_row["action"].strip()
    assert admin_row["target_type"] == "merchant"
    assert str(admin_row["target_id"]) == str(mid1)
    assert str(admin_row["result"]).lower() == "denied"
    before_order_ids = {r["id"] for r in admin_rows}
    after_review = _query(
        "SELECT review_status FROM merchants WHERE id = ?", (mid1,)
    )[0]["review_status"]
    assert after_review == before_review, "越权请求不得修改商家审核状态"

    order_hit = qa_client.get(
        f"/api/v1/orders/{order2_id}", headers=auth_header(c1_token)
    )
    assert order_hit.status_code == 403, order_hit.text
    assert isinstance(order_hit.json(), dict)
    assert bool(order_hit.json().get("detail") or order_hit.json().get("code"))
    assert order2["order_no"] not in str(order_hit.json())
    assert order2["status"] not in str(order_hit.json())
    assert "items" not in str(order_hit.json())

    after_order_audit = table_count(qa_client, "audit_logs")
    assert after_order_audit is not None
    assert after_order_audit >= after_admin_audit + 1, "订单越权未新增 audit_logs"
    order_rows = _query(
        "SELECT id, actor_user_id, actor_role, action, target_type, target_id, result "
        "FROM audit_logs"
    )
    new_order_rows = [r for r in order_rows if r["id"] not in before_order_ids]
    assert len(new_order_rows) == 1, "订单越权应新增恰好一条审计记录"
    order_row = new_order_rows[0]
    assert order_row["actor_user_id"] == c1_id
    assert order_row["actor_role"] == "customer"
    assert isinstance(order_row["action"], str) and order_row["action"].strip()
    assert order_row["target_type"] == "order"
    assert str(order_row["target_id"]) == str(order2_id)
    assert str(order_row["result"]).lower() == "denied"

    logs = qa_client.get("/api/v1/admin/audit-logs", headers=auth_header(admin_token))
    assert logs.status_code == 200, logs.text
    payload = logs.json()
    records = payload.get("items") if isinstance(payload, dict) else payload
    assert isinstance(records, list) and records
    required_fields = (
        "actor_user_id", "actor_role", "action", "target_type", "target_id", "result", "created_at",
    )
    missing_fields = [f for f in required_fields if f not in records[0]]
    assert not missing_fields, f"审计记录缺少字段 {missing_fields}"
    denied = [
        r for r in records if str(r.get("result", "")).lower() in ("denied", "forbidden")
    ]
    assert denied, "越权 403 未写入拒绝审计"
    c1_denied = [
        r for r in denied
        if int(r.get("actor_user_id", -1)) == c1_id
        and str(r.get("actor_role")) == "customer"
        and bool(str(r.get("action", "")).strip())
        and bool(str(r.get("target_type", "")).strip())
        and bool(str(r.get("created_at", "")).strip())
    ]
    assert len(c1_denied) >= 2, f"两次越权应各写入一条拒绝审计，实际 {len(c1_denied)}"
    assert any(str(r.get("target_id")) == str(mid1) for r in c1_denied), "缺少管理端越权拒绝审计"
    assert any(str(r.get("target_id")) == str(order2_id) for r in c1_denied), "缺少他人订单越权拒绝审计"
    for expected in (admin_row, order_row):
        assert any(
            r.get("actor_user_id") == expected["actor_user_id"]
            and r.get("actor_role") == expected["actor_role"]
            and r.get("action") == expected["action"]
            and r.get("target_type") == expected["target_type"]
            and str(r.get("target_id")) == str(expected["target_id"])
            and str(r.get("result", "")).lower() == str(expected["result"]).lower()
            for r in records
        ), f"审计接口缺少对应的拒绝记录: {expected}"

    db_denied = _query(
        "SELECT actor_user_id, actor_role, action, target_type, target_id, result, created_at "
        "FROM audit_logs WHERE actor_user_id = ? AND LOWER(result) IN ('denied', 'forbidden')",
        (c1_id,),
    )
    assert len(db_denied) >= 2, f"数据库 audit_logs 应持久化至少 2 条拒绝记录，实际 {len(db_denied)}"
    assert any(
        str(r["target_type"]) == "merchant" and str(r["target_id"]) == str(mid1)
        for r in db_denied
    ), "DB 管理端越权审计 target_type 应为 merchant"
    assert any(
        str(r["target_type"]) == "order" and str(r["target_id"]) == str(order2_id)
        for r in db_denied
    ), "DB 他人订单越权审计 target_type 应为 order"
    assert all(
        str(r["actor_role"]) == "customer"
        and bool(str(r["action"]).strip())
        and bool(str(r["created_at"]).strip())
        for r in db_denied
    ), "DB 拒绝审计记录缺少 actor_role、action 或 created_at"

    unchanged = _query("SELECT status, total_amount FROM orders WHERE id = ?", (order2_id,))[0]
    assert unchanged["status"] == order2["status"]
    assert unchanged["total_amount"] == order2["total_amount"]
    owner_after = _query("SELECT user_id FROM orders WHERE id = ?", (order2_id,))
    assert owner_after == owner_before


def test_ac_auth_04_2(qa_client):
    """AUTH-04.2 商家越权操作其他商家订单/菜品返回 403 且目标数据不变。"""
    tokens = seed_login(qa_client)
    m1_token, m1_user = tokens["merchant1"]
    m1_user_id = int(m1_user["id"])
    c2_token = tokens["customer2"][0]

    store2 = _store_id_of("merchant2")
    assert _store_id_of("merchant1") != store2
    dish2 = _first_dish(store2)
    dish2_id = int(dish2["id"])
    order2 = _create_customer_order(qa_client, c2_token, store2, dish2_id)
    order2_id = int(order2["id"])
    payment = qa_client.post(
        f"/api/v1/orders/{order2_id}/pay",
        headers=auth_header(c2_token),
        json={"result": "success"},
    )
    assert payment.status_code == 200, payment.text
    assert payment.json()["status"] == "pending_accept"
    order_owner = _query("SELECT store_id FROM orders WHERE id = ?", (order2_id,))
    dish_owner = _query("SELECT store_id FROM dishes WHERE id = ?", (dish2_id,))
    assert len(order_owner) == 1 and order_owner[0]["store_id"] == store2
    assert len(dish_owner) == 1 and dish_owner[0]["store_id"] == store2
    before_order = _query(
        "SELECT status, total_amount, cancel_reason, updated_at FROM orders WHERE id = ?",
        (order2_id,),
    )[0]
    assert before_order["status"] == "pending_accept"
    before_dish = _query(
        "SELECT name, price, on_sale, description, spec, category_id, updated_at "
        "FROM dishes WHERE id = ?",
        (dish2_id,),
    )[0]
    before_max_log_id = int(
        _query("SELECT COALESCE(MAX(id), 0) AS max_id FROM audit_logs")[0]["max_id"]
    )

    cross_order = qa_client.post(
        f"/api/v1/merchant/orders/{order2_id}/transition",
        headers=auth_header(m1_token),
        json={"action": "accept"},
    )
    assert cross_order.status_code == 403, cross_order.text
    cross_order_body = cross_order.json()
    assert isinstance(cross_order_body, dict)
    assert bool(cross_order_body.get("detail") or cross_order_body.get("code"))
    assert "order_no" not in cross_order_body
    assert "total_amount" not in cross_order_body

    cross_dish = qa_client.patch(
        f"/api/v1/merchant/dishes/{dish2_id}",
        headers=auth_header(m1_token),
        json={"on_sale": 0, "price": 1},
    )
    assert cross_dish.status_code == 403, cross_dish.text
    cross_dish_body = cross_dish.json()
    assert isinstance(cross_dish_body, dict)
    assert bool(cross_dish_body.get("detail") or cross_dish_body.get("code"))
    assert "price" not in cross_dish_body
    assert "name" not in cross_dish_body

    patch_logs = _query(
        "SELECT id FROM audit_logs WHERE id > ? AND actor_user_id = ? "
        "AND actor_role = ? AND target_type = ? AND target_id = ? AND result = ?",
        (before_max_log_id, m1_user_id, "merchant", "dish", str(dish2_id), "denied"),
    )
    assert patch_logs, "越权 PATCH 菜品须写入 denied 审计"
    before_delete_log_id = int(
        _query("SELECT COALESCE(MAX(id), 0) AS max_id FROM audit_logs")[0]["max_id"]
    )

    cross_dish_del = qa_client.delete(
        f"/api/v1/merchant/dishes/{dish2_id}",
        headers=auth_header(m1_token),
    )
    assert cross_dish_del.status_code == 403, cross_dish_del.text
    cross_dish_del_body = cross_dish_del.json()
    assert isinstance(cross_dish_del_body, dict)
    assert bool(cross_dish_del_body.get("detail") or cross_dish_del_body.get("code"))
    assert "price" not in cross_dish_del_body
    assert "name" not in cross_dish_del_body

    delete_logs = _query(
        "SELECT id FROM audit_logs WHERE id > ? AND actor_user_id = ? "
        "AND actor_role = ? AND target_type = ? AND target_id = ? AND result = ?",
        (before_delete_log_id, m1_user_id, "merchant", "dish", str(dish2_id), "denied"),
    )
    assert delete_logs, "越权 DELETE 菜品须写入独立的 denied 审计"
    order_logs = _query(
        "SELECT id FROM audit_logs WHERE id > ? AND actor_user_id = ? "
        "AND actor_role = ? AND target_type = ? AND target_id = ? AND result = ?",
        (before_max_log_id, m1_user_id, "merchant", "order", str(order2_id), "denied"),
    )
    assert order_logs, "越权操作订单须写入 denied 审计"

    after_order_rows = _query(
        "SELECT status, total_amount, cancel_reason, updated_at FROM orders WHERE id = ?",
        (order2_id,),
    )
    assert len(after_order_rows) == 1, "越权操作不得删除或丢失目标订单"
    after_order = after_order_rows[0]
    after_dish_rows = _query(
        "SELECT name, price, on_sale, description, spec, category_id, updated_at "
        "FROM dishes WHERE id = ?",
        (dish2_id,),
    )
    assert len(after_dish_rows) == 1, "越权操作不得删除目标菜品"
    after_dish = after_dish_rows[0]
    assert after_order == before_order
    assert after_dish == before_dish

    audit_logs = _query(
        "SELECT target_type, target_id, result FROM audit_logs "
        "WHERE id > ? AND actor_user_id = ? AND actor_role = ?",
        (before_max_log_id, m1_user_id, "merchant"),
    )
    assert any(
        row["target_type"] == "order"
        and row["target_id"] == str(order2_id)
        and row["result"] == "denied"
        for row in audit_logs
    ), "越权操作订单须写入 denied 审计"
    assert sum(
        row["target_type"] == "dish"
        and row["target_id"] == str(dish2_id)
        and row["result"] == "denied"
        for row in audit_logs
    ) >= 2, "越权 PATCH 和 DELETE 菜品均须写入 denied 审计"

    logs = _query(
        "SELECT actor_user_id, actor_role, action, target_type, target_id, result "
        "FROM audit_logs WHERE id > ? ORDER BY id",
        (before_max_log_id,),
    )
    denied = [r for r in logs if str(r["result"]).lower() in ("denied", "forbidden")]
    assert denied, "跨店越权 403 未写入 audit_logs"
    assert any(str(r["actor_role"]) == "merchant" for r in denied)
    assert any(
        int(r["actor_user_id"]) == m1_user_id
        and str(r["actor_role"]) == "merchant"
        and str(r["target_type"]).strip().lower() == "order"
        and str(r["target_id"]) == str(order2_id)
        for r in denied
    ), "越权操作他人订单未写入对应 merchant1 的 audit_logs"
    dish_denied = [
        r
        for r in denied
        if int(r["actor_user_id"]) == m1_user_id
        and str(r["actor_role"]) == "merchant"
        and str(r["target_type"]).strip().lower() == "dish"
        and str(r["target_id"]) == str(dish2_id)
    ]
    assert dish_denied, "越权修改他人菜品未写入对应 merchant1 的 audit_logs"
    assert len(dish_denied) >= 2, "越权 PATCH 与 DELETE 他人菜品均须写入 audit_logs"
    assert all(
        str(r["action"]).strip() and str(r["target_type"]).strip()
        for r in denied
    ), "越权拒绝审计记录缺少 action 或 target_type"


def test_ac_auth_05_1(qa_client):
    """AUTH-05.1 管理员停用商家后，旧 Token 调用商家接口立即 403，无需重新登录。"""
    import sqlite3

    tokens = seed_login(qa_client)
    admin_token = tokens["admin"][0]
    m1_token = tokens["merchant1"][0]
    assert tokens["merchant1"][1]["username"] == "merchant1"
    assert tokens["merchant1"][1]["role"] == "merchant"

    before = qa_client.get("/api/v1/merchant/orders", headers=auth_header(m1_token))
    assert before.status_code == 200, before.text

    mid1 = _merchant_id_of("merchant1")
    assert tokens["merchant1"][1].get("merchant_id") == mid1, tokens["merchant1"][1]
    assert _query("SELECT enabled FROM merchants WHERE id = ?", (mid1,))[0]["enabled"] == 1

    toggle = qa_client.post(
        f"/api/v1/admin/merchants/{mid1}/toggle",
        headers=auth_header(admin_token),
    )
    assert toggle.status_code == 200, toggle.text
    toggle_body = toggle.json()
    assert toggle_body.get("id") == mid1, toggle_body
    assert isinstance(toggle_body.get("enabled"), int) and not isinstance(toggle_body.get("enabled"), bool)
    assert toggle_body.get("enabled") == 0, toggle_body
    assert _query("SELECT enabled FROM merchants WHERE id = ?", (mid1,))[0]["enabled"] == 0

    after = qa_client.get("/api/v1/merchant/orders", headers=auth_header(m1_token))
    assert after.status_code == 403, after.text
    other = qa_client.get("/api/v1/merchant/orders", headers=auth_header(tokens["merchant2"][0]))
    assert other.status_code == 200, other.text
    body = after.json()
    assert isinstance(body, dict), body
    assert "detail" in body or "code" in body
    assert "order_no" not in str(body)
    assert "items" not in body, body
    assert bool(body.get("detail") or body.get("code")), body

    me_after = qa_client.get("/api/v1/auth/me", headers=auth_header(m1_token))
    assert me_after.status_code == 403, me_after.text
    me_after_body = me_after.json()
    assert isinstance(me_after_body, dict), me_after_body
    assert bool(me_after_body.get("detail") or me_after_body.get("code")), me_after_body
    assert not me_after_body.get("merchant_id"), me_after_body

    logs = _query(
        "SELECT actor_user_id, actor_role, action, target_type, target_id, result FROM audit_logs ORDER BY id"
    )
    toggle_logs = [
        r
        for r in logs
        if ("toggle" in str(r["action"]).lower() or "enabled" in str(r["action"]).lower())
        and str(r["target_id"]) == str(mid1)
    ]
    assert toggle_logs, "商家启停操作未写入 audit_logs"
    last_log = toggle_logs[-1]
    assert last_log["actor_user_id"] == tokens["admin"][1]["id"], last_log
    assert last_log["actor_role"] == "admin", last_log
    assert last_log["result"] == "success", last_log
    assert isinstance(last_log["target_type"], str) and last_log["target_type"].strip(), last_log
    assert last_log["target_type"] == "merchant", last_log

    user_rows = _query("SELECT enabled FROM users WHERE id = ?", (tokens["merchant1"][1]["id"],))
    assert user_rows and user_rows[0]["enabled"] == 1, user_rows
    stats_after = qa_client.get("/api/v1/merchant/stats", headers=auth_header(m1_token))
    assert stats_after.status_code == 403, stats_after.text
    stats_body = stats_after.json()
    assert isinstance(stats_body, dict), stats_body
    assert "completed_count" not in stats_body and "sales_amount" not in stats_body, stats_body

    restore = qa_client.post(
        f"/api/v1/admin/merchants/{mid1}/toggle",
        headers=auth_header(admin_token),
    )
    assert restore.status_code == 200, restore.text
    restore_body = restore.json()
    assert restore_body.get("id") == mid1, restore_body
    assert type(restore_body.get("enabled")) == int, restore_body
    assert restore_body.get("enabled") == 1, restore_body
    assert _query("SELECT enabled FROM merchants WHERE id = ?", (mid1,))[0]["enabled"] == 1
    restored = qa_client.get("/api/v1/merchant/orders", headers=auth_header(m1_token))
    assert restored.status_code == 200, restored.text

    conn = sqlite3.connect(_db_path())
    try:
        with conn:
            updated = conn.execute("UPDATE merchants SET enabled = 0 WHERE id = ?", (mid1,))
            assert updated.rowcount == 1
    finally:
        conn.close()
    assert _query("SELECT enabled FROM merchants WHERE id = ?", (mid1,))[0]["enabled"] == 0
    db_disabled = qa_client.get("/api/v1/merchant/orders", headers=auth_header(m1_token))
    assert db_disabled.status_code == 403, db_disabled.text

    conn = sqlite3.connect(_db_path())
    try:
        with conn:
            updated = conn.execute("UPDATE merchants SET enabled = 1 WHERE id = ?", (mid1,))
            assert updated.rowcount == 1
    finally:
        conn.close()
    assert _query("SELECT enabled FROM merchants WHERE id = ?", (mid1,))[0]["enabled"] == 1
    db_restored = qa_client.get("/api/v1/merchant/orders", headers=auth_header(m1_token))
    assert db_restored.status_code == 200, db_restored.text


def test_ac_merch_01_1(qa_client):
    """MERCH-01.1: 商家打烊后详情显示 closed，加购和下单均返回 400。"""
    import uuid as _uuid

    m1_token = login(qa_client, "merchant1")
    c1_token = login(qa_client, "customer1")
    store_id = _store_id_of("merchant1")
    dish = _first_dish(store_id, on_sale=1)
    m2_token = login(qa_client, "merchant2")
    store2_id = _store_id_of("merchant2")
    assert store_id != store2_id

    own_store = qa_client.get("/api/v1/merchant/store", headers=auth_header(m1_token))
    assert own_store.status_code == 200, own_store.text
    assert own_store.json()["id"] == store_id
    assert own_store.json()["business_status"] == "open"
    initial_rows = _query("SELECT business_status FROM merchants WHERE id = ?", (store_id,))
    assert len(initial_rows) == 1
    assert initial_rows[0]["business_status"] == "open"
    other_store = qa_client.get("/api/v1/merchant/store", headers=auth_header(m2_token))
    assert other_store.status_code == 200, other_store.text
    assert other_store.json()["id"] == store2_id
    other_before = _query("SELECT * FROM merchants WHERE id = ?", (store2_id,))
    assert len(other_before) == 1

    unauth_get = qa_client.get("/api/v1/merchant/store")
    assert unauth_get.status_code == 401, unauth_get.text
    unauth_patch = qa_client.patch("/api/v1/merchant/store", json={"business_status": "closed"})
    assert unauth_patch.status_code == 401, unauth_patch.text
    customer_get = qa_client.get("/api/v1/merchant/store", headers=auth_header(c1_token))
    assert customer_get.status_code == 403, customer_get.text
    customer_patch = qa_client.patch(
        "/api/v1/merchant/store",
        headers=auth_header(c1_token),
        json={"business_status": "closed"},
    )
    assert customer_patch.status_code == 403, customer_patch.text
    assert _query("SELECT * FROM merchants WHERE id = ?", (store2_id,)) == other_before

    pre_add = qa_client.post(
        "/api/v1/cart/items",
        headers=auth_header(c1_token),
        json={"dish_id": dish["id"], "quantity": 1, "spec": "standard"},
    )
    assert pre_add.status_code == 200, pre_add.text
    pre_add_body = pre_add.json()
    assert pre_add_body["store_id"] == store_id
    assert pre_add_body["dish_id"] == dish["id"]
    assert pre_add_body["quantity"] == 1
    assert pre_add_body["spec"] == "standard"

    patch_resp = qa_client.patch(
        "/api/v1/merchant/store",
        headers=auth_header(m1_token),
        json={"business_status": "closed"},
    )
    assert patch_resp.status_code == 200, patch_resp.text
    patch_body = patch_resp.json()
    assert patch_body["id"] == store_id
    assert patch_body["business_status"] == "closed"

    rows = _query("SELECT business_status FROM merchants WHERE id = ?", (store_id,))
    assert len(rows) == 1
    assert rows[0]["business_status"] == "closed"
    get_store = qa_client.get("/api/v1/merchant/store", headers=auth_header(m1_token))
    assert get_store.status_code == 200, get_store.text
    assert get_store.json()["id"] == store_id
    assert get_store.json()["business_status"] == "closed"
    detail = qa_client.get(f"/api/v1/stores/{store_id}")
    assert detail.status_code == 200, detail.text
    detail_body = detail.json()
    assert detail_body["id"] == store_id
    assert detail_body["business_status"] == "closed"

    before_cart = _query(
        "SELECT COUNT(*) AS cnt, COALESCE(SUM(quantity), 0) AS qty FROM cart_items WHERE store_id = ?",
        (store_id,),
    )
    assert before_cart[0]["cnt"] >= 1
    assert before_cart[0]["qty"] >= 1
    cart_snapshot = _query(
        "SELECT c.* FROM cart_items c JOIN users u ON u.id = c.user_id "
        "WHERE u.username = ? ORDER BY c.id",
        ("customer1",),
    )
    assert len(cart_snapshot) >= 1
    add_closed = qa_client.post(
        "/api/v1/cart/items",
        headers=auth_header(c1_token),
        json={"dish_id": dish["id"], "quantity": 1, "spec": "standard"},
    )
    assert add_closed.status_code == 400, add_closed.text
    add_closed_body = add_closed.json()
    assert isinstance(add_closed_body, dict) and bool(add_closed_body.get("detail") or add_closed_body.get("code"))
    after_add_cart = _query(
        "SELECT COUNT(*) AS cnt, COALESCE(SUM(quantity), 0) AS qty FROM cart_items WHERE store_id = ?",
        (store_id,),
    )
    assert after_add_cart[0]["cnt"] == before_cart[0]["cnt"]
    assert after_add_cart[0]["qty"] == before_cart[0]["qty"]
    after_add_snapshot = _query(
        "SELECT c.* FROM cart_items c JOIN users u ON u.id = c.user_id "
        "WHERE u.username = ? ORDER BY c.id",
        ("customer1",),
    )
    assert after_add_snapshot == cart_snapshot

    before_orders = _query("SELECT COUNT(*) AS cnt FROM orders WHERE store_id = ?", (store_id,))
    order_closed = qa_client.post(
        "/api/v1/orders",
        headers=auth_header(c1_token),
        json={
            "address": "QA 验收路 1 号",
            "contact": "13800000000",
            "idempotency_key": "qa-closed-" + _uuid.uuid4().hex,
        },
    )
    assert order_closed.status_code == 400, order_closed.text
    order_closed_body = order_closed.json()
    assert isinstance(order_closed_body, dict) and bool(
        order_closed_body.get("detail") or order_closed_body.get("code")
    )
    after_orders = _query("SELECT COUNT(*) AS cnt FROM orders WHERE store_id = ?", (store_id,))
    assert after_orders[0]["cnt"] == before_orders[0]["cnt"]
    after_order_cart = _query(
        "SELECT COUNT(*) AS cnt, COALESCE(SUM(quantity), 0) AS qty FROM cart_items WHERE store_id = ?",
        (store_id,),
    )
    assert after_order_cart[0]["cnt"] == before_cart[0]["cnt"]
    assert after_order_cart[0]["qty"] == before_cart[0]["qty"]
    final_cart = _query(
        "SELECT c.* FROM cart_items c JOIN users u ON u.id = c.user_id "
        "WHERE u.username = ? ORDER BY c.id",
        ("customer1",),
    )
    assert final_cart == cart_snapshot

    final_rows = _query("SELECT business_status FROM merchants WHERE id = ?", (store_id,))
    assert len(final_rows) == 1
    assert final_rows[0]["business_status"] == "closed"
    stores_resp = qa_client.get("/api/v1/stores")
    assert stores_resp.status_code == 200, stores_resp.text
    stores_body = stores_resp.json()
    stores_items = stores_body["items"] if isinstance(stores_body, dict) else stores_body
    matched_stores = [item for item in stores_items if item.get("id") == store_id]
    assert len(matched_stores) == 1
    assert matched_stores[0]["business_status"] == "closed"

    other_after = qa_client.get("/api/v1/merchant/store", headers=auth_header(m2_token))
    assert other_after.status_code == 200, other_after.text
    assert other_after.json()["id"] == store2_id
    assert other_after.json()["business_status"] == other_before[0]["business_status"]
    assert _query("SELECT * FROM merchants WHERE id = ?", (store2_id,)) == other_before

    reopened = qa_client.patch(
        "/api/v1/merchant/store",
        headers=auth_header(m1_token),
        json={"business_status": "open"},
    )
    assert reopened.status_code == 200, reopened.text
    assert reopened.json()["id"] == store_id
    assert reopened.json()["business_status"] == "open"
    reopened_store = qa_client.get("/api/v1/merchant/store", headers=auth_header(m1_token))
    assert reopened_store.status_code == 200, reopened_store.text
    assert reopened_store.json()["id"] == store_id
    assert reopened_store.json()["business_status"] == "open"
    reopened_detail = qa_client.get(f"/api/v1/stores/{store_id}")
    assert reopened_detail.status_code == 200, reopened_detail.text
    assert reopened_detail.json()["id"] == store_id
    assert reopened_detail.json()["business_status"] == "open"
    reopened_rows = _query("SELECT business_status FROM merchants WHERE id = ?", (store_id,))
    assert len(reopened_rows) == 1
    assert reopened_rows[0]["business_status"] == "open"
    assert _query("SELECT * FROM merchants WHERE id = ?", (store2_id,)) == other_before

    reopened_add = qa_client.post(
        "/api/v1/cart/items",
        headers=auth_header(c1_token),
        json={"dish_id": dish["id"], "quantity": 1, "spec": "standard"},
    )
    assert reopened_add.status_code == 200, reopened_add.text
    assert reopened_add.json()["store_id"] == store_id
    assert reopened_add.json()["dish_id"] == dish["id"]
    assert reopened_add.json()["spec"] == "standard"
    assert reopened_add.json()["quantity"] == 2
    reopened_cart = _query(
        "SELECT COUNT(*) AS cnt, COALESCE(SUM(quantity), 0) AS qty FROM cart_items WHERE store_id = ?",
        (store_id,),
    )
    assert reopened_cart[0]["cnt"] == before_cart[0]["cnt"]
    assert reopened_cart[0]["qty"] == before_cart[0]["qty"] + 1


def test_ac_merch_02_1(qa_client):
    """MERCH-02.1: 商家下架菜品后菜单立即过滤，且加购与下单均返回 400、orders 无新增。"""
    import uuid as _uuid

    merchant_token = login(qa_client, "merchant1")
    customer_token = login(qa_client, "customer1")
    store_id = _store_id_of("merchant1")
    dish = _first_dish(store_id, on_sale=1)
    dish_id = int(dish["id"])

    before_menu_resp = qa_client.get(f"/api/v1/stores/{store_id}/menu")
    assert before_menu_resp.status_code == 200, before_menu_resp.text
    before_menu_body = before_menu_resp.json()
    before_menu_items = (
        before_menu_body["items"]
        if isinstance(before_menu_body, dict) and "items" in before_menu_body
        else before_menu_body
    )
    assert isinstance(before_menu_items, list), before_menu_body
    assert any(int(item["id"]) == dish_id for item in before_menu_items)

    pre_add = qa_client.post(
        "/api/v1/cart/items",
        headers=auth_header(customer_token),
        json={"dish_id": dish_id, "quantity": 1, "spec": "standard"},
    )
    assert pre_add.status_code == 200, pre_add.text
    pre_add_body = pre_add.json()
    assert int(pre_add_body["dish_id"]) == dish_id
    assert int(pre_add_body["store_id"]) == store_id
    assert pre_add_body["spec"] == "standard"

    customer_cart = _query(
        "SELECT c.quantity FROM cart_items c JOIN users u ON u.id = c.user_id "
        "WHERE u.username = ? AND c.store_id = ? AND c.dish_id = ? AND c.spec = ?",
        ("customer1", store_id, dish_id, "standard"),
    )
    assert len(customer_cart) == 1
    assert int(customer_cart[0]["quantity"]) == int(pre_add_body["quantity"])
    assert int(customer_cart[0]["quantity"]) >= 1

    before_orders = table_count(qa_client, "orders")
    assert isinstance(before_orders, int), "无法读取 orders 表行数"
    before_order_items = table_count(qa_client, "order_items")
    assert isinstance(before_order_items, int), "无法读取 order_items 表行数"

    patch_resp = qa_client.patch(
        f"/api/v1/merchant/dishes/{dish_id}",
        headers=auth_header(merchant_token),
        json={"on_sale": 0},
    )
    assert patch_resp.status_code == 200, patch_resp.text
    patch_body = patch_resp.json()
    assert int(patch_body["id"]) == dish_id
    assert int(patch_body["on_sale"]) == 0

    rows = _query("SELECT on_sale FROM dishes WHERE id = ?", (dish_id,))
    assert len(rows) == 1
    assert int(rows[0]["on_sale"]) == 0

    menu_resp = qa_client.get(f"/api/v1/stores/{store_id}/menu")
    assert menu_resp.status_code == 200, menu_resp.text
    menu_body = menu_resp.json()
    menu_items = menu_body["items"] if isinstance(menu_body, dict) and "items" in menu_body else menu_body
    assert isinstance(menu_items, list), menu_body
    menu_ids = [int(item["id"]) for item in menu_items]
    assert dish_id not in menu_ids

    before_cart = _query(
        "SELECT COUNT(*) AS cnt, COALESCE(SUM(quantity), 0) AS qty FROM cart_items WHERE dish_id = ?",
        (dish_id,),
    )[0]
    cart_snapshot = _query(
        "SELECT c.* FROM cart_items c JOIN users u ON u.id = c.user_id "
        "WHERE u.username = ? ORDER BY c.id",
        ("customer1",),
    )
    assert len(cart_snapshot) >= 1
    add_resp = qa_client.post(
        "/api/v1/cart/items",
        headers=auth_header(customer_token),
        json={"dish_id": dish_id, "quantity": 1, "spec": "standard"},
    )
    assert add_resp.status_code == 400, add_resp.text
    add_body = add_resp.json()
    assert isinstance(add_body, dict) and bool(add_body.get("detail") or add_body.get("code"))
    after_add_cart = _query(
        "SELECT COUNT(*) AS cnt, COALESCE(SUM(quantity), 0) AS qty FROM cart_items WHERE dish_id = ?",
        (dish_id,),
    )[0]
    assert after_add_cart["cnt"] == before_cart["cnt"]
    assert after_add_cart["qty"] == before_cart["qty"]
    cart_before_order = _query(
        "SELECT c.quantity FROM cart_items c JOIN users u ON u.id = c.user_id "
        "WHERE u.username = ? AND c.store_id = ? AND c.dish_id = ? AND c.spec = ?",
        ("customer1", store_id, dish_id, "standard"),
    )
    assert len(cart_before_order) == 1
    assert int(cart_before_order[0]["quantity"]) == int(customer_cart[0]["quantity"])

    order_resp = qa_client.post(
        "/api/v1/orders",
        headers=auth_header(customer_token),
        json={
            "address": "QA 验收路 1 号",
            "contact": "13800000000",
            "idempotency_key": "qa-merch-02-1-" + _uuid.uuid4().hex,
        },
    )
    assert order_resp.status_code == 400, order_resp.text
    order_body = order_resp.json()
    assert isinstance(order_body, dict) and bool(order_body.get("detail") or order_body.get("code"))

    after_orders = table_count(qa_client, "orders")
    assert after_orders == before_orders
    order_rows = _query("SELECT COUNT(*) AS cnt FROM orders")
    assert int(order_rows[0]["cnt"]) == before_orders
    after_order_items = table_count(qa_client, "order_items")
    assert after_order_items == before_order_items
    after_order_cart = _query(
        "SELECT COUNT(*) AS cnt, COALESCE(SUM(quantity), 0) AS qty FROM cart_items WHERE dish_id = ?",
        (dish_id,),
    )[0]
    assert after_order_cart["cnt"] == before_cart["cnt"]
    assert after_order_cart["qty"] == before_cart["qty"]
    assert int(_query("SELECT on_sale FROM dishes WHERE id = ?", (dish_id,))[0]["on_sale"]) == 0
    final_cart = _query(
        "SELECT c.* FROM cart_items c JOIN users u ON u.id = c.user_id "
        "WHERE u.username = ? ORDER BY c.id",
        ("customer1",),
    )
    assert final_cart == cart_snapshot


def test_ac_merch_05_1(qa_client):
    """MERCH-05.1：统计仅包含本店已完成订单。"""
    import sqlite3
    import uuid as _uuid

    m_headers = auth_header(login(qa_client, "merchant1"))
    c_headers = auth_header(login(qa_client, "customer1"))
    store_id = _merchant_id_of("merchant1")

    before_resp = qa_client.get("/api/v1/merchant/stats", headers=m_headers)
    assert before_resp.status_code == 200, before_resp.text
    before = before_resp.json()
    assert type(before["completed_count"]) == int
    assert type(before["sales_amount"]) == int
    base_count = before["completed_count"]
    base_sales = before["sales_amount"]
    assert base_count >= 0
    assert base_sales >= 0
    baseline_rows = _query(
        "SELECT COUNT(*) AS cnt, COALESCE(SUM(total_amount), 0) AS amt "
        "FROM orders WHERE store_id = ? AND status = 'completed'",
        (store_id,),
    )
    assert len(baseline_rows) == 1
    assert base_count == int(baseline_rows[0]["cnt"])
    assert base_sales == int(baseline_rows[0]["amt"])

    cats_resp = qa_client.get("/api/v1/categories")
    assert cats_resp.status_code == 200, cats_resp.text
    cats_body = cats_resp.json()
    cats = cats_body["items"] if isinstance(cats_body, dict) else cats_body
    assert len(cats) >= 1, cats_body
    category_id = cats[0]["id"]

    dishes = []
    for name, price, description in (
        ("QA完成菜品-", 2800, "统计验收 completed 菜品"),
        ("QA取消菜品-", 5000, "统计验收 cancelled/pending_pay 菜品"),
    ):
        response = qa_client.post(
            "/api/v1/merchant/dishes",
            headers=m_headers,
            json={
                "name": name + _uuid.uuid4().hex[:8],
                "price": price,
                "category_id": category_id,
                "description": description,
                "spec": "standard",
                "on_sale": 1,
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["price"] == price
        assert response.json()["on_sale"] == 1
        dishes.append(response.json()["id"])

    orders = []
    for index, dish_id, amount in ((1, dishes[0], 2800), (2, dishes[1], 5000), (3, dishes[1], 5000)):
        added = qa_client.post(
            "/api/v1/cart/items",
            headers=c_headers,
            json={"dish_id": dish_id, "quantity": 1, "spec": "standard"},
        )
        assert added.status_code == 200, added.text
        order = qa_client.post(
            "/api/v1/orders",
            headers=c_headers,
            json={
                "address": f"QA 统计路 {index} 号",
                "contact": f"1380000000{index}",
                "idempotency_key": "qa-m05-" + _uuid.uuid4().hex,
            },
        )
        assert order.status_code == 200, order.text
        body = order.json()
        order_id = body["id"]
        orders.append(order_id)
        assert body["status"] == "pending_pay"
        assert body["total_amount"] == amount

        if index == 1:
            paid = qa_client.post(
                f"/api/v1/orders/{order_id}/pay", headers=c_headers, json={"result": "success"},
            )
            assert paid.status_code == 200, paid.text
            assert paid.json()["status"] == "pending_accept"
            for action, expected in (("accept", "accepted"), ("deliver", "delivering")):
                transition = qa_client.post(
                    f"/api/v1/merchant/orders/{order_id}/transition",
                    headers=m_headers,
                    json={"action": action},
                )
                assert transition.status_code == 200, transition.text
                assert transition.json()["status"] == expected
            done = qa_client.post(f"/api/v1/orders/{order_id}/confirm-receipt", headers=c_headers)
            assert done.status_code == 200, done.text
            assert done.json()["id"] == order_id
            assert done.json()["status"] == "completed"
        elif index == 2:
            pending_stats = qa_client.get("/api/v1/merchant/stats", headers=m_headers)
            assert pending_stats.status_code == 200, pending_stats.text
            assert pending_stats.json()["completed_count"] == base_count + 1
            assert pending_stats.json()["sales_amount"] == base_sales + 2800
            cancelled = qa_client.post(f"/api/v1/orders/{order_id}/cancel", headers=c_headers)
            assert cancelled.status_code == 200, cancelled.text
            assert cancelled.json()["id"] == order_id
            assert cancelled.json()["status"] == "cancelled"

    ord1_id, ord2_id, ord3_id = orders
    given_rows = _query(
        "SELECT id, store_id, status, total_amount FROM orders WHERE id IN (?, ?, ?) ORDER BY id",
        (ord1_id, ord2_id, ord3_id),
    )
    given_by_id = {row["id"]: row for row in given_rows}
    assert len(given_rows) == 3
    assert given_by_id[ord1_id] == {
        "id": ord1_id, "store_id": store_id, "status": "completed", "total_amount": 2800,
    }
    assert given_by_id[ord2_id] == {
        "id": ord2_id, "store_id": store_id, "status": "cancelled", "total_amount": 5000,
    }
    assert given_by_id[ord3_id] == {
        "id": ord3_id, "store_id": store_id, "status": "pending_pay", "total_amount": 5000,
    }

    after_resp = qa_client.get("/api/v1/merchant/stats", headers=m_headers)
    assert after_resp.status_code == 200, after_resp.text
    after = after_resp.json()
    assert type(after["completed_count"]) == int
    assert type(after["sales_amount"]) == int
    assert after["completed_count"] == base_count + 1
    assert after["sales_amount"] == base_sales + 2800
    rows = _query(
        "SELECT COUNT(*) AS cnt, COALESCE(SUM(total_amount), 0) AS amt "
        "FROM orders WHERE store_id = ? AND status = 'completed'",
        (store_id,),
    )
    assert len(rows) == 1
    assert int(rows[0]["cnt"]) == after["completed_count"]
    assert int(rows[0]["amt"]) == after["sales_amount"]
    excluded_rows = _query(
        "SELECT COUNT(*) AS cnt, COALESCE(SUM(total_amount), 0) AS amt "
        "FROM orders WHERE store_id = ? AND id IN (?, ?) AND status IN ('cancelled', 'pending_pay')",
        (store_id, ord2_id, ord3_id),
    )
    assert int(excluded_rows[0]["cnt"]) == 2
    assert int(excluded_rows[0]["amt"]) == 10000
    for order_id, status, amount in (
        (ord1_id, "completed", 2800), (ord2_id, "cancelled", 5000), (ord3_id, "pending_pay", 5000),
    ):
        assert _query("SELECT status FROM orders WHERE id = ?", (order_id,))[0]["status"] == status
        assert _query("SELECT total_amount FROM orders WHERE id = ?", (order_id,))[0]["total_amount"] == amount
        assert _query("SELECT store_id FROM orders WHERE id = ?", (order_id,))[0]["store_id"] == store_id

    other_store_id = _merchant_id_of("merchant2")
    assert other_store_id != store_id
    conn = sqlite3.connect(_db_path())
    try:
        cursor = conn.execute(
            "INSERT INTO orders (order_no, user_id, store_id, address, contact, total_amount, "
            "status, idempotency_key, cancel_reason, pay_expire_at, created_at, updated_at) "
            "SELECT ?, user_id, ?, address, contact, 7300, 'completed', ?, "
            "cancel_reason, pay_expire_at, created_at, updated_at FROM orders WHERE id = ?",
            ("qa-other-" + _uuid.uuid4().hex, other_store_id, "qa-other-" + _uuid.uuid4().hex, ord1_id),
        )
        assert cursor.rowcount == 1
        other_order_id = cursor.lastrowid
        conn.commit()
    finally:
        conn.close()
    other_order = _query(
        "SELECT store_id, status, total_amount FROM orders WHERE id = ?", (other_order_id,),
    )
    assert len(other_order) == 1
    assert other_order[0]["store_id"] == other_store_id
    assert other_order[0]["status"] == "completed"
    assert other_order[0]["total_amount"] == 7300
    isolated_resp = qa_client.get("/api/v1/merchant/stats", headers=m_headers)
    assert isolated_resp.status_code == 200, isolated_resp.text
    isolated = isolated_resp.json()
    assert isolated["completed_count"] == after["completed_count"]
    assert isolated["sales_amount"] == after["sales_amount"]

    other_token = login(qa_client, "merchant2")
    other_resp = qa_client.get("/api/v1/merchant/stats", headers=auth_header(other_token))
    assert other_resp.status_code == 200, other_resp.text
    other_stats = other_resp.json()
    assert type(other_stats["completed_count"]) == int
    assert type(other_stats["sales_amount"]) == int
    other_totals = _query(
        "SELECT COUNT(*) AS cnt, COALESCE(SUM(total_amount), 0) AS amt "
        "FROM orders WHERE store_id = ? AND status = 'completed'",
        (other_store_id,),
    )
    assert len(other_totals) == 1
    assert other_stats["completed_count"] == other_totals[0]["cnt"]
    assert other_stats["sales_amount"] == other_totals[0]["amt"]
    assert other_stats["completed_count"] >= 1
    assert other_stats["sales_amount"] >= 7300

    unauth_stats = qa_client.get("/api/v1/merchant/stats")
    assert unauth_stats.status_code == 401, unauth_stats.text
    assert bool(unauth_stats.json().get("detail") or unauth_stats.json().get("code"))
    cust_stats = qa_client.get("/api/v1/merchant/stats", headers=c_headers)
    assert cust_stats.status_code == 403, cust_stats.text
    cust_body = cust_stats.json()
    assert bool(cust_body.get("detail") or cust_body.get("code"))
    assert "completed_count" not in cust_body
    assert "sales_amount" not in cust_body


def test_ac_admin_01_1(qa_client):
    """ADMIN-01.1 管理员审核通过 pending 商家，顾客端立即可见且写入 audit_logs。"""
    admin_token = login(qa_client, "admin")
    admin_me = qa_client.get("/api/v1/auth/me", headers=auth_header(admin_token))
    assert admin_me.status_code == 200, admin_me.text
    admin_user_id = admin_me.json()["id"]

    merchant3_id = _merchant_id_of("merchant3")
    conn = sqlite3.connect(_db_path())
    try:
        with conn:
            updated = conn.execute(
                "UPDATE merchants SET review_status = ?, reject_reason = NULL, enabled = 1 WHERE id = ?",
                ("pending", merchant3_id),
            )
            assert updated.rowcount == 1
    finally:
        conn.close()
    before_rows = _query(
        "SELECT review_status FROM merchants WHERE id = ?",
        (merchant3_id,),
    )
    assert len(before_rows) == 1
    assert before_rows[0]["review_status"] == "pending"

    admin_list_resp = qa_client.get(
        "/api/v1/admin/merchants",
        headers=auth_header(admin_token),
    )
    assert admin_list_resp.status_code == 200, admin_list_resp.text
    admin_list_body = admin_list_resp.json()
    admin_items = (
        admin_list_body["items"]
        if isinstance(admin_list_body, dict)
        else admin_list_body
    )
    assert isinstance(admin_items, list)
    merchant_ids = [row["id"] for row in _query("SELECT id FROM merchants")]
    listed_ids = [item["id"] for item in admin_items]
    assert len(listed_ids) == len(set(listed_ids)), "管理员端商家列表不得重复"
    assert set(listed_ids) == set(merchant_ids), "管理员端应列出全部商家"
    admin_m3 = [m for m in admin_items if m.get("id") == merchant3_id]
    assert len(admin_m3) == 1, "管理员端商家列表应包含 merchant3"
    assert admin_m3[0]["review_status"] == "pending"

    before_stores_resp = qa_client.get("/api/v1/stores")
    assert before_stores_resp.status_code == 200, before_stores_resp.text
    before_body = before_stores_resp.json()
    before_items = before_body["items"] if isinstance(before_body, dict) else before_body
    before_matches = [s for s in before_items if s.get("id") == merchant3_id]
    assert len(before_matches) == 0, "审核前顾客端不应可见 merchant3"

    before_audit = table_count(qa_client, "audit_logs")
    assert isinstance(before_audit, int)
    audit_watermark = _query("SELECT COALESCE(MAX(id), 0) AS max_id FROM audit_logs")[0]["max_id"]

    review_resp = qa_client.post(
        f"/api/v1/admin/merchants/{merchant3_id}/review",
        headers=auth_header(admin_token),
        json={"action": "approve"},
    )
    assert review_resp.status_code == 200, review_resp.text
    review_body = review_resp.json()
    assert review_body["id"] == merchant3_id
    assert review_body["review_status"] == "approved"
    assert review_body.get("reject_reason") is None

    after_rows = _query(
        "SELECT review_status, reject_reason FROM merchants WHERE id = ?",
        (merchant3_id,),
    )
    assert len(after_rows) == 1
    assert after_rows[0]["review_status"] == "approved"
    assert after_rows[0]["reject_reason"] is None

    after_admin_list_resp = qa_client.get(
        "/api/v1/admin/merchants",
        headers=auth_header(admin_token),
    )
    assert after_admin_list_resp.status_code == 200, after_admin_list_resp.text
    after_admin_list_body = after_admin_list_resp.json()
    after_admin_items = (
        after_admin_list_body["items"]
        if isinstance(after_admin_list_body, dict)
        else after_admin_list_body
    )
    after_admin_m3 = [m for m in after_admin_items if m.get("id") == merchant3_id]
    assert len(after_admin_m3) == 1, "审核后管理员端商家列表应包含 merchant3"
    assert after_admin_m3[0]["review_status"] == "approved"

    after_stores_resp = qa_client.get("/api/v1/stores")
    assert after_stores_resp.status_code == 200, after_stores_resp.text
    after_body = after_stores_resp.json()
    after_items = after_body["items"] if isinstance(after_body, dict) else after_body
    after_matches = [s for s in after_items if s.get("id") == merchant3_id]
    assert len(after_matches) == 1, "审核通过后顾客端应立即可见 merchant3"

    detail_resp = qa_client.get(f"/api/v1/stores/{merchant3_id}")
    assert detail_resp.status_code == 200, detail_resp.text
    detail_body = detail_resp.json()
    assert detail_body["id"] == merchant3_id
    assert isinstance(detail_body.get("store_name"), str)
    assert len(detail_body["store_name"].strip()) > 0
    b_status = detail_body.get("business_status")
    assert b_status == "open" or b_status == "closed"
    assert after_matches[0].get("store_name") == detail_body["store_name"]
    assert after_matches[0].get("business_status") == b_status

    after_audit = table_count(qa_client, "audit_logs")
    assert isinstance(after_audit, int)
    assert after_audit > before_audit

    audit_rows = _query(
        "SELECT id, actor_user_id, actor_role, action, target_type, target_id, result, created_at "
        "FROM audit_logs WHERE target_type = ? AND target_id = ? ORDER BY id DESC",
        ("merchant", str(merchant3_id)),
    )
    assert len(audit_rows) >= 1
    latest = audit_rows[0]
    assert latest["id"] > audit_watermark, "审核应新增针对 merchant3 的审计日志"
    assert latest["actor_user_id"] == admin_user_id
    assert latest["actor_role"] == "admin"
    assert latest["target_type"] == "merchant"
    assert latest["target_id"] == str(merchant3_id)
    assert latest["result"] == "success"
    assert isinstance(latest["action"], str) and len(latest["action"].strip()) > 0
    assert isinstance(latest["created_at"], str) and len(latest["created_at"].strip()) > 0

    audit_api_resp = qa_client.get(
        "/api/v1/admin/audit-logs",
        headers=auth_header(admin_token),
    )
    assert audit_api_resp.status_code == 200, audit_api_resp.text
    audit_api_body = audit_api_resp.json()
    audit_api_items = (
        audit_api_body["items"]
        if isinstance(audit_api_body, dict)
        else audit_api_body
    )
    matched_logs = [
        item
        for item in audit_api_items
        if item.get("target_type") == "merchant"
        and str(item.get("target_id")) == str(merchant3_id)
        and item.get("actor_user_id") == admin_user_id
        and item.get("actor_role") == "admin"
        and item.get("result") == "success"
        and item.get("action") == latest["action"]
        and item.get("created_at") == latest["created_at"]
    ]
    assert len(matched_logs) >= 1, "GET /api/v1/admin/audit-logs 缺少 merchant3 审核通过日志"


def test_ac_admin_02_1(qa_client):
    """ADMIN-02.1 停用商家后立即隐藏店铺、拒绝旧令牌并记录审计。"""
    import os
    import sqlite3
    from conftest import auth_header, login

    def query(sql, args=()):
        db_path = os.environ.get("APP_DB_PATH")
        assert db_path and os.path.exists(db_path), "APP_DB_PATH 未注入或不存在"
        conn = sqlite3.connect(db_path)
        try:
            conn.row_factory = sqlite3.Row
            return [dict(row) for row in conn.execute(sql, args).fetchall()]
        finally:
            conn.close()

    db_path = os.environ.get("APP_DB_PATH")
    assert db_path and os.path.exists(db_path), "APP_DB_PATH 未注入或不存在"
    with sqlite3.connect(db_path) as conn:
        updated = conn.execute(
            "UPDATE merchants SET enabled = 1, review_status = 'approved' "
            "WHERE user_id = (SELECT id FROM users WHERE username = ?)",
            ("merchant1",),
        )
        assert updated.rowcount == 1

    admin_token = login(qa_client, "admin")
    admin_me = qa_client.get("/api/v1/auth/me", headers=auth_header(admin_token))
    assert admin_me.status_code == 200, admin_me.text
    admin_user_id = int(admin_me.json()["id"])
    merchant_token = login(qa_client, "merchant1")
    merchant_rows = query(
        "SELECT m.id AS mid FROM merchants m JOIN users u ON u.id = m.user_id WHERE u.username = ?",
        ("merchant1",),
    )
    assert merchant_rows, "种子商家 merchant1 不存在"
    merchant_id = int(merchant_rows[0]["mid"])

    before_rows = query("SELECT enabled, review_status FROM merchants WHERE id = ?", (merchant_id,))
    assert len(before_rows) == 1
    assert before_rows[0]["enabled"] == 1
    assert before_rows[0]["review_status"] == "approved"
    before_stores = qa_client.get("/api/v1/stores")
    assert before_stores.status_code == 200, before_stores.text
    before_body = before_stores.json()
    before_items = before_body.get("items") if isinstance(before_body, dict) else before_body
    assert isinstance(before_items, list)
    assert any(item["id"] == merchant_id for item in before_items)
    before_merchant = qa_client.get("/api/v1/merchant/store", headers=auth_header(merchant_token))
    assert before_merchant.status_code == 200, before_merchant.text
    assert before_merchant.json()["id"] == merchant_id

    before_audit = query(
        "SELECT id FROM audit_logs WHERE target_id = ? AND result = ?",
        (str(merchant_id), "success"),
    )
    before_audit_ids = {row["id"] for row in before_audit}
    toggle = qa_client.post(
        f"/api/v1/admin/merchants/{merchant_id}/toggle", headers=auth_header(admin_token)
    )
    assert toggle.status_code == 200, toggle.text
    toggle_body = toggle.json()
    assert toggle_body["id"] == merchant_id
    assert isinstance(toggle_body["enabled"], int) and not isinstance(toggle_body["enabled"], bool)
    assert toggle_body["enabled"] == 0

    toggle_audit = query(
        "SELECT id, actor_user_id, actor_role, action, target_type, target_id, result, created_at "
        "FROM audit_logs WHERE target_id = ? AND result = ?",
        (str(merchant_id), "success"),
    )
    assert any(
        row["id"] not in before_audit_ids
        and row["actor_user_id"] == admin_user_id
        and row["actor_role"] == "admin"
        and row["target_type"] == "merchant"
        and row["target_id"] == str(merchant_id)
        and row["result"] == "success"
        and isinstance(row["action"], str)
        and bool(row["action"].strip())
        and isinstance(row["created_at"], str)
        and bool(row["created_at"].strip())
        for row in toggle_audit
    )

    after_stores = qa_client.get("/api/v1/stores")
    assert after_stores.status_code == 200, after_stores.text
    after_body = after_stores.json()
    after_items = after_body.get("items") if isinstance(after_body, dict) else after_body
    assert isinstance(after_items, list)
    assert all(item["id"] != merchant_id for item in after_items)
    detail = qa_client.get(f"/api/v1/stores/{merchant_id}")
    assert detail.status_code == 404, detail.text

    merchant_store = qa_client.get("/api/v1/merchant/store", headers=auth_header(merchant_token))
    assert merchant_store.status_code == 403, merchant_store.text
    store_body = merchant_store.json()
    assert "detail" in store_body or "code" in store_body
    assert "store_name" not in store_body
    orders = qa_client.get("/api/v1/merchant/orders", headers=auth_header(merchant_token))
    assert orders.status_code == 403, orders.text
    orders_body = orders.json()
    assert "detail" in orders_body or "code" in orders_body
    assert "items" not in orders_body
    stats = qa_client.get("/api/v1/merchant/stats", headers=auth_header(merchant_token))
    assert stats.status_code == 403, stats.text
    stats_body = stats.json()
    assert "detail" in stats_body or "code" in stats_body
    assert "completed_count" not in stats_body
    assert "sales_amount" not in stats_body
    me = qa_client.get("/api/v1/auth/me", headers=auth_header(merchant_token))
    assert me.status_code == 403, me.text
    me_body = me.json()
    assert isinstance(me_body, dict)
    assert "detail" in me_body or "code" in me_body
    assert not me_body.get("merchant_id")

    after_rows = query("SELECT enabled FROM merchants WHERE id = ?", (merchant_id,))
    assert len(after_rows) == 1
    assert after_rows[0]["enabled"] == 0
    merchant_user_rows = query(
        "SELECT u.enabled FROM users u JOIN merchants m ON m.user_id = u.id WHERE m.id = ?",
        (merchant_id,),
    )
    assert len(merchant_user_rows) == 1
    assert merchant_user_rows[0]["enabled"] == 1
    after_audit = query(
        "SELECT id, actor_user_id, actor_role, action, target_type, target_id, result, created_at "
        "FROM audit_logs WHERE target_id = ? AND result = ?",
        (str(merchant_id), "success"),
    )
    assert len(after_audit) >= len(before_audit) + 1
    new_audit = [row for row in after_audit if row["id"] not in before_audit_ids]
    assert len(new_audit) >= 1
    assert any(
        int(row["actor_user_id"]) == admin_user_id
        and row["actor_role"] == "admin"
        and row["target_type"] == "merchant"
        and row["target_id"] == str(merchant_id)
        and row["result"] == "success"
        and bool(str(row["action"]).strip())
        and isinstance(row["created_at"], str)
        and bool(row["created_at"].strip())
        and any(key in str(row["action"]).lower() for key in ("toggle", "enabled", "merchant"))
        for row in new_audit
    )
    assert any(
        row["actor_role"] == "admin"
        and row["target_type"] == "merchant"
        and row["target_id"] == str(merchant_id)
        and row["result"] == "success"
        for row in after_audit
    )


def test_ac_admin_03_1(qa_client):
    """ADMIN-03.1 管理员新增并停用分类，管理端可见停用状态，公开端不再返回。"""
    token = login(qa_client, "admin")
    headers = auth_header(token)
    name = "qa-cat-" + uuid.uuid4().hex[:8]

    create_resp = qa_client.post(
        "/api/v1/admin/categories",
        headers=headers,
        json={"name": name, "sort": 99},
    )
    assert create_resp.status_code == 200, create_resp.text
    created = create_resp.json()
    cat_id = created["id"]
    assert isinstance(cat_id, int) and not isinstance(cat_id, bool) and cat_id > 0
    assert created["name"] == name
    assert created["status"] == "enabled"

    admin_before = qa_client.get("/api/v1/admin/categories", headers=headers)
    assert admin_before.status_code == 200, admin_before.text
    admin_before_body = admin_before.json()
    admin_before_items = (
        admin_before_body["items"] if isinstance(admin_before_body, dict) else admin_before_body
    )
    admin_before_matched = [item for item in admin_before_items if item["id"] == cat_id]
    assert len(admin_before_matched) == 1
    assert admin_before_matched[0]["name"] == name
    assert admin_before_matched[0]["sort"] == 99
    assert admin_before_matched[0]["status"] == "enabled"

    created_rows = _query(
        "SELECT id, name, sort, status, enabled FROM categories WHERE id = ?",
        (cat_id,),
    )
    assert len(created_rows) == 1
    assert created_rows[0]["id"] == cat_id
    assert created_rows[0]["name"] == name
    assert created_rows[0]["sort"] == 99
    assert created_rows[0]["status"] == "enabled"
    assert created_rows[0]["enabled"] == 1

    pub_before = qa_client.get("/api/v1/categories")
    assert pub_before.status_code == 200, pub_before.text
    pub_before_body = pub_before.json()
    assert isinstance(pub_before_body, dict) and isinstance(pub_before_body.get("items"), list)
    pub_before_items = pub_before_body["items"]
    pub_before_matched = [item for item in pub_before_items if item["id"] == cat_id]
    assert len(pub_before_matched) == 1
    assert pub_before_matched[0]["name"] == name
    assert pub_before_matched[0]["sort"] == 99

    patch_resp = qa_client.patch(
        f"/api/v1/admin/categories/{cat_id}",
        headers=headers,
        json={"status": "disabled"},
    )
    assert patch_resp.status_code == 200, patch_resp.text
    patched = patch_resp.json()
    assert patched["id"] == cat_id
    assert patched["name"] == name
    assert patched["status"] == "disabled"

    admin_list = qa_client.get("/api/v1/admin/categories", headers=headers)
    assert admin_list.status_code == 200, admin_list.text
    admin_body = admin_list.json()
    admin_items = admin_body["items"] if isinstance(admin_body, dict) else admin_body
    matched = [item for item in admin_items if item["id"] == cat_id]
    assert len(matched) == 1
    assert matched[0]["name"] == name
    assert matched[0]["sort"] == 99
    assert matched[0]["status"] == "disabled"

    pub_after = qa_client.get("/api/v1/categories")
    assert pub_after.status_code == 200, pub_after.text
    pub_after_body = pub_after.json()
    assert isinstance(pub_after_body, dict) and isinstance(pub_after_body.get("items"), list)
    pub_after_items = pub_after_body["items"]
    assert not any(item["id"] == cat_id for item in pub_after_items)
    assert not any(item.get("name") == name for item in pub_after_items)

    rows = _query(
        "SELECT id, name, sort, status, enabled, created_at, updated_at "
        "FROM categories WHERE id = ?",
        (cat_id,),
    )
    assert len(rows) == 1
    assert rows[0]["id"] == cat_id
    assert rows[0]["name"] == name
    assert rows[0]["sort"] == 99
    assert rows[0]["status"] == "disabled"
    assert rows[0]["enabled"] == 0
    assert isinstance(rows[0]["created_at"], str) and bool(rows[0]["created_at"].strip())
    assert isinstance(rows[0]["updated_at"], str) and bool(rows[0]["updated_at"].strip())
    assert _query("SELECT COUNT(*) AS cnt FROM categories WHERE name = ?", (name,))[0]["cnt"] == 1


def test_ac_admin_04_1(qa_client):
    from collections import Counter
    from datetime import datetime

    admin_token = login(qa_client, "admin")
    merchant1_token = login(qa_client, "merchant1")
    customer1_token = login(qa_client, "customer1")
    customer2_token = login(qa_client, "customer2")

    admin_me = qa_client.get("/api/v1/auth/me", headers=auth_header(admin_token))
    assert admin_me.status_code == 200, admin_me.text
    admin_user_id = int(admin_me.json()["id"])
    assert admin_me.json()["role"] == "admin", admin_me.text

    for token, role in ((merchant1_token, "merchant"), (customer1_token, "customer")):
        me = qa_client.get("/api/v1/auth/me", headers=auth_header(token))
        assert me.status_code == 200, me.text
        assert me.json()["role"] == role, me.text

    customer2_me = qa_client.get("/api/v1/auth/me", headers=auth_header(customer2_token))
    assert customer2_me.status_code == 200, customer2_me.text
    customer2_user_id = int(customer2_me.json()["id"])

    m1_id = _merchant_id_of("merchant1")
    dish = _first_dish(m1_id, on_sale=1)
    order = _create_customer_order(qa_client, customer1_token, m1_id, dish["id"])
    audit_watermark = _query("SELECT COALESCE(MAX(id), 0) AS max_id FROM audit_logs")[0]["max_id"]

    denied_order = qa_client.get(
        f"/api/v1/orders/{order['id']}", headers=auth_header(customer2_token)
    )
    assert denied_order.status_code == 403, denied_order.text

    toggled = qa_client.post(
        f"/api/v1/admin/merchants/{m1_id}/toggle", headers=auth_header(admin_token)
    )
    assert toggled.status_code == 200, toggled.text
    assert toggled.json().get("enabled") == 0, toggled.text
    restored = qa_client.post(
        f"/api/v1/admin/merchants/{m1_id}/toggle", headers=auth_header(admin_token)
    )
    assert restored.status_code == 200, restored.text
    assert restored.json().get("enabled") == 1, restored.text

    unauth_resp = qa_client.get("/api/v1/admin/audit-logs")
    assert unauth_resp.status_code == 401, unauth_resp.text
    unauth_body = unauth_resp.json()
    assert isinstance(unauth_body, dict), unauth_body
    assert bool(unauth_body.get("detail") or unauth_body.get("code")), unauth_body
    assert "items" not in unauth_body, unauth_body

    for non_admin_token in (customer1_token, merchant1_token):
        forbidden_resp = qa_client.get(
            "/api/v1/admin/audit-logs", headers=auth_header(non_admin_token)
        )
        assert forbidden_resp.status_code == 403, forbidden_resp.text
        forbidden_body = forbidden_resp.json()
        assert isinstance(forbidden_body, dict), forbidden_body
        assert bool(forbidden_body.get("detail") or forbidden_body.get("code")), forbidden_body
        assert "items" not in forbidden_body, forbidden_body

    audit_resp = qa_client.get("/api/v1/admin/audit-logs", headers=auth_header(admin_token))
    assert audit_resp.status_code == 200, audit_resp.text
    body = audit_resp.json()
    assert isinstance(body, dict), body
    assert isinstance(body.get("items"), list) and len(body["items"]) >= 1, body

    required_fields = (
        "actor_user_id", "actor_role", "action", "target_type", "target_id", "result", "created_at"
    )
    persisted = _query(
        "SELECT actor_user_id, actor_role, action, target_type, target_id, result, created_at "
        "FROM audit_logs"
    )
    assert len(persisted) >= 3, persisted

    items = []
    for page in range(1, len(persisted) + 2):
        paged_resp = qa_client.get(
            "/api/v1/admin/audit-logs",
            params={"page": page, "page_size": 1},
            headers=auth_header(admin_token),
        )
        assert paged_resp.status_code == 200, paged_resp.text
        paged_body = paged_resp.json()
        assert isinstance(paged_body, dict), paged_body
        paged_items = paged_body.get("items")
        assert isinstance(paged_items, list), paged_body
        if page == 1:
            assert len(paged_items) == 1, paged_resp.text
        assert len(paged_items) <= 1, paged_resp.text
        if not paged_items:
            break
        items.extend(paged_items)
    assert len(items) == len(persisted), (items, persisted)

    has_merchant_op = False
    has_denied_op = False
    has_denied_order_op = False
    merchant_op_count = 0
    for item in items:
        assert isinstance(item, dict), item
        missing = [field for field in required_fields if field not in item]
        assert len(missing) == 0, f"审计记录缺少字段 {missing}: {item}"
        actor_user_id = item["actor_user_id"]
        assert isinstance(actor_user_id, int) and not isinstance(actor_user_id, bool) and actor_user_id > 0, item
        assert isinstance(item["actor_role"], str) and len(item["actor_role"].strip()) > 0, item
        assert isinstance(item["action"], str) and len(item["action"].strip()) > 0, item
        assert isinstance(item["target_type"], str) and len(item["target_type"].strip()) > 0, item
        assert item["target_id"] is not None and len(str(item["target_id"]).strip()) > 0, item
        result_val = item["result"]
        assert result_val == "success" or result_val == "denied", item
        assert isinstance(item["created_at"], str) and len(item["created_at"].strip()) > 0, item
        if (
            str(item["target_id"]) == str(m1_id)
            and item["actor_user_id"] == admin_user_id
            and item["actor_role"] == "admin"
            and item["target_type"] == "merchant"
            and result_val == "success"
        ):
            has_merchant_op = True
            merchant_op_count += 1
        if result_val == "denied":
            has_denied_op = True
            if (
                str(item["target_id"]) == str(order["id"])
                and item["actor_role"] == "customer"
                and item["target_type"] == "order"
            ):
                has_denied_order_op = True
        datetime.fromisoformat(item["created_at"].replace("Z", "+00:00"))

    assert has_merchant_op and merchant_op_count >= 2, (
        f"未在审计日志中找到针对商家 {m1_id} 的两次管理员启停记录: {items}"
    )
    assert has_denied_op and has_denied_order_op, (
        f"未在审计日志中找到针对订单 {order['id']} 的越权 403 denied 记录: {items}"
    )
    assert any(
        int(item["actor_user_id"]) == admin_user_id
        and item["actor_role"] == "admin"
        and item["target_type"] == "merchant"
        and str(item["target_id"]) == str(m1_id)
        and item["result"] == "success"
        for item in items
    ), f"审计日志缺少 admin(id={admin_user_id}) 启停商家 {m1_id} 的记录: {items}"
    assert any(
        int(item["actor_user_id"]) == customer2_user_id
        and item["actor_role"] == "customer"
        and item["target_type"] == "order"
        and str(item["target_id"]) == str(order["id"])
        and item["result"] == "denied"
        for item in items
    ), f"审计日志缺少 customer2(id={customer2_user_id}) 越权订单 {order['id']} 的 denied 记录: {items}"

    def audit_key(row):
        return tuple(str(row[field]) if field == "target_id" else row[field] for field in required_fields)

    returned_counts = Counter(audit_key(item) for item in items)
    persisted_counts = Counter(audit_key(row) for row in persisted)
    for key, count in returned_counts.items():
        assert persisted_counts[key] >= count, f"返回的审计记录数量超过数据库记录: {key}"
    assert returned_counts == persisted_counts, (returned_counts, persisted_counts)
    for item in items:
        assert any(
            all(
                str(row[field]) == str(item[field]) if field == "target_id"
                else row[field] == item[field]
                for field in required_fields
            )
            for row in persisted
        ), f"返回的审计记录与数据库不一致: {item}"

    stats_unauth = qa_client.get("/api/v1/admin/stats")
    assert stats_unauth.status_code == 401, stats_unauth.text
    for non_admin_token in (customer1_token, merchant1_token):
        stats_forbidden = qa_client.get(
            "/api/v1/admin/stats", headers=auth_header(non_admin_token)
        )
        assert stats_forbidden.status_code == 403, stats_forbidden.text
    stats_ok = qa_client.get("/api/v1/admin/stats", headers=auth_header(admin_token))
    assert stats_ok.status_code == 200, stats_ok.text
    assert isinstance(stats_ok.json(), dict), stats_ok.text

    db_rows = _query("SELECT COUNT(*) AS cnt FROM audit_logs")
    assert len(db_rows) == 1 and int(db_rows[0]["cnt"]) >= 3, db_rows
    new_logs = _query(
        "SELECT actor_user_id, actor_role, action, target_type, target_id, result, created_at "
        "FROM audit_logs WHERE id > ?",
        (audit_watermark,),
    )
    merchant_logs = [
        row for row in new_logs
        if row["actor_user_id"] == admin_user_id
        and row["actor_role"] == "admin"
        and row["target_type"] == "merchant"
        and str(row["target_id"]) == str(m1_id)
        and row["result"] == "success"
    ]
    order_logs = [
        row for row in new_logs
        if row["actor_user_id"] == customer2_user_id
        and row["actor_role"] == "customer"
        and row["target_type"] == "order"
        and str(row["target_id"]) == str(order["id"])
        and row["result"] == "denied"
    ]
    assert len(merchant_logs) >= 2, new_logs
    assert order_logs, new_logs
    for row in merchant_logs + order_logs:
        assert isinstance(row["action"], str) and row["action"].strip(), row
        assert isinstance(row["created_at"], str) and row["created_at"].strip(), row

    for non_admin_token in (customer1_token, merchant1_token):
        for path in ("/api/v1/admin/stats", "/api/v1/admin/audit-logs"):
            response = qa_client.get(path, headers=auth_header(non_admin_token))
            assert response.status_code == 403, response.text
