from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest

from app import db, order_service as service


ORDERS = '/api/v1/orders'
MERCHANT = '/api/v1/merchant'
MAX_ID = 9223372036854775807
ADDRESS = '滨河路8号2栋\n希望送达 12:00-12:30\n备注 请放前台'
REMIND_STATE = '仅已支付且未完成的订单可催单'
REMIND_LIMIT = '一分钟内已催过该订单，请稍后再试'


def _ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def _http_error(response, status, code, message):
    assert response.status_code == status, response.text
    assert response.json() == {'code': code, 'detail': message}


def _service_error(status, code, message, operation, *args):
    with pytest.raises(service.OrderError) as caught:
        operation(*args)
    error = caught.value
    assert (error.status_code, error.code, error.message) == (status, code, message)


def _login(client, username='customer1', password='customer123'):
    credentials = {'username': username, 'password': password}
    body = _ok(client.post('/api/v1/auth/login', json=credentials))
    assert body['user']['username'] == username
    return body['user']['id'], {'Authorization': 'Bearer ' + body['access_token']}


def _business(conn):
    return {
        'orders': [dict(row) for row in conn.execute('SELECT * FROM orders ORDER BY id')],
        'items': [dict(row) for row in conn.execute('SELECT * FROM order_items ORDER BY id')],
        'payments': [dict(row) for row in conn.execute('SELECT * FROM payments ORDER BY id')],
        'cart': [dict(row) for row in conn.execute('SELECT * FROM cart_items ORDER BY id')],
    }


def _events(conn):
    return [dict(row) for row in conn.execute('SELECT * FROM audit_logs ORDER BY id')]


def _only_event(conn, previous, actor, role, action, order_id, result):
    events = _events(conn)
    assert len(events) == len(previous) + 1
    assert events[:-1] == previous
    event = events[-1]
    assert (event['actor_user_id'], event['actor_role']) == (actor, role)
    assert (event['action'], event['target_type']) == (action, 'order')
    assert (event['target_id'], event['result']) == (str(order_id), result)
    assert datetime.fromisoformat(event['created_at']).utcoffset() is not None


def _reject_post(client, conn, headers, payload, status, code, message):
    before = _business(conn)
    events = _events(conn)
    response = client.post(ORDERS, headers=headers, json=payload)
    _http_error(response, status, code, message)
    assert _business(conn) == before
    assert _events(conn) == events


def _dish(conn, name):
    row = conn.execute(
        'SELECT id, store_id, category_id, name, price FROM dishes WHERE name = ?', (name,)
    ).fetchone()
    assert row is not None
    return dict(row)


def _add(client, headers, dish, quantity=1, spec='standard'):
    payload = {'dish_id': dish['id'], 'quantity': quantity, 'spec': spec}
    item = _ok(client.post('/api/v1/cart/items', headers=headers, json=payload))
    assert (item['store_id'], item['dish_id']) == (dish['store_id'], dish['id'])
    assert (item['quantity'], item['spec']) == (quantity, spec)
    return item


def _checkout(key):
    return {'address': '  ' + ADDRESS + '  ', 'contact': ' 13800000000 ', 'idempotency_key': key}


def _place(client, headers, dish, key):
    _add(client, headers, dish)
    order = _ok(client.post(ORDERS, headers=headers, json=_checkout(key)))
    assert order['status'] == 'pending_pay'
    assert order['total_amount'] == dish['price']
    assert order['items'][0]['dish_id'] == dish['id']
    return order


def _pay(client, headers, order, result='success'):
    order_id = order['id']
    response = client.post(f'{ORDERS}/{order_id}/pay', headers=headers, json={'result': result})
    body = _ok(response)
    assert body['id'] == order_id
    assert body['status'] == ('pending_accept' if result == 'success' else 'pending_pay')
    assert body['payment']['status'] == result
    assert body['payment']['amount'] == order['total_amount']
    return body['payment']


def _reminder(order_id):
    return {'action': 'remind', 'order_id': order_id}


def _successful_reminder(client, conn, headers, owner, order_id, status, extra=None):
    before = _business(conn)
    events = _events(conn)
    payload = {**(extra or {}), **_reminder(order_id)}
    body = _ok(client.post(ORDERS, headers=headers, json=payload))
    assert body == {'id': order_id, 'order_id': order_id, 'status': status, 'reminded': True}
    assert body['reminded'] is True
    assert _business(conn) == before
    _only_event(conn, events, owner, 'customer', 'order.remind', order_id, 'success')


def _merchant_flags(client, headers):
    rows = _ok(client.get(MERCHANT + '/orders', headers=headers))['items']
    assert len({row['id'] for row in rows}) == len(rows)
    assert all(type(row['reminded']) is bool for row in rows)
    return {row['id']: row['reminded'] for row in rows}


def _set_availability(conn, statement, target_id, value):
    with db.transaction(conn):
        changed = conn.execute(statement, (value, target_id))
        assert changed.rowcount == 1


def test_remind_validation_and_denials_precede_lazy_expiry(qa_client_factory):
    factory, path = qa_client_factory
    client = factory()
    owner, mine = _login(client)
    other, theirs = _login(client, 'customer2')
    with closing(db.get_connection(path)) as conn:
        dish = _dish(conn, '宫保鸡丁')
        _add(client, mine, dish)
        payload = {**_checkout('expired-order'), 'store_id': dish['store_id']}
        with db.transaction(conn):
            expired_id, number = service._insert_order(conn, owner, payload, '2001-01-01T10:00:00+08:00')
        live = _place(client, mine, dish, 'owner-live')
        other_live = _place(client, theirs, dish, 'other-live')
        _add(client, mine, dish, 2, '少辣')
        before = _business(conn)
        events = _events(conn)
        assert before['orders'][0]['pay_expire_at'] == '2001-01-01T10:15:00+08:00'
        assert before['orders'][0]['status'] == 'pending_pay'

        _http_error(client.post(ORDERS, json=_reminder(MAX_ID)), 401, 'UNAUTHORIZED', 'UNAUTHORIZED')
        _http_error(client.get(f'{ORDERS}/{MAX_ID}'), 401, 'UNAUTHORIZED', 'UNAUTHORIZED')
        assert _business(conn) == before
        assert _events(conn) == events

        # 同一越界路径先验证未登录请求，再验证已登录请求，均不得产生业务或审计写入。
        oversized = f'{ORDERS}/{MAX_ID + 1}'
        _http_error(client.get(oversized), 401, 'UNAUTHORIZED', 'UNAUTHORIZED')
        assert _business(conn) == before
        assert _events(conn) == events
        _http_error(client.get(oversized, headers=theirs), 404, 'NOT_FOUND', '订单不存在')
        assert _business(conn) == before
        assert _events(conn) == events
        for suffix, body in (('pay', {'result': 'success'}), ('cancel', {}), ('confirm-receipt', {})):
            url = f'{oversized}/{suffix}'
            _http_error(client.post(url, json=body), 401, 'UNAUTHORIZED', 'UNAUTHORIZED')
            assert _business(conn) == before
            assert _events(conn) == events
            _http_error(client.post(url, headers=mine, json=body), 404, 'NOT_FOUND', '订单不存在')
            assert _business(conn) == before
            assert _events(conn) == events

        malformed = client.post(
            ORDERS, headers={**mine, 'Content-Type': 'application/json'}, content=b'\xff'
        )
        assert malformed.status_code == 400
        assert isinstance(malformed.json()['detail'], str) and malformed.json()['detail'].strip()
        bad = [{**_checkout('must-not-create'), 'action': 'remind'}]
        invalid_ids = (None, True, False, 0, -1, float(expired_id), str(expired_id), [], {}, MAX_ID + 1)
        bad.extend(_reminder(value) for value in invalid_ids)
        for body in bad:
            _reject_post(client, conn, mine, body, 400, 'VALIDATION_ERROR', '订单编号必须为有效正整数')
        _reject_post(client, conn, theirs, _reminder(MAX_ID), 404, 'NOT_FOUND', '订单不存在')
        response = client.get(f'{ORDERS}/{MAX_ID}', headers=theirs)
        _http_error(response, 404, 'NOT_FOUND', '订单不存在')
        _reject_post(client, conn, mine, _reminder(expired_id), 400, 'STATE_INVALID', REMIND_STATE)
        assert _events(conn) == events
        assert _business(conn) == before

        with db.transaction(conn):
            changes = conn.total_changes
            for operation in (service.get_order_for_owner, service.confirm_receipt, service.cancel_order):
                _service_error(404, 'NOT_FOUND', '订单不存在', operation, conn, MAX_ID, owner)
                _service_error(403, 'FORBIDDEN', '无权操作该订单', operation, conn, expired_id, other)
            assert conn.total_changes == changes

        prior = _events(conn)
        response = client.get(f'{ORDERS}/{expired_id}', headers=theirs)
        _http_error(response, 403, 'FORBIDDEN', '无权限')
        _only_event(conn, prior, other, 'customer', 'order.read', expired_id, 'denied')
        assert _business(conn) == before

        attempts = (
            (f'/{expired_id}/pay', 'order.pay', {'result': 'success'}),
            (f'/{expired_id}/cancel', 'order.cancel', None),
            (f'/{expired_id}/confirm-receipt', 'order.confirm_receipt', None),
            ('', 'order.remind', {**_reminder(expired_id), 'user_id': owner}),
        )
        for suffix, action, body in attempts:
            prior = _events(conn)
            response = client.post(ORDERS + suffix, headers=theirs, json=body)
            _http_error(response, 403, 'FORBIDDEN', '无权限')
            _only_event(conn, prior, other, 'customer', action, expired_id, 'denied')
            assert _business(conn) == before
        assert _ok(client.get(ORDERS, headers=theirs)) == {'items': [other_live]}
        assert _business(conn) == before

        history = _ok(client.get(ORDERS, headers=mine))['items']
        assert [row['id'] for row in history] == [live['id'], expired_id]
        assert history[0] == live
        expired = history[1]
        assert expired['order_no'] == number
        assert (expired['status'], expired['cancel_reason']) == ('cancelled', '支付超时自动取消')
        assert [node['reached'] for node in expired['progress']] == [True, False, False, False]
        _service_error(410, 'PAY_EXPIRED', '支付超时订单已取消', service.ensure_payable, expired)
        after = _business(conn)
        assert after['orders'][0]['status'] == 'cancelled'
        assert after['orders'][0]['cancel_reason'] == '支付超时自动取消'
        assert after['orders'][1:] == before['orders'][1:]
        for table in ('cart', 'items', 'payments'):
            assert after[table] == before[table]
        assert _ok(client.get(f'{ORDERS}/{expired_id}', headers=mine)) == expired
        expired_pay = client.post(f'{ORDERS}/{expired_id}/pay', headers=mine, json={'result': 'success'})
        _http_error(expired_pay, 410, 'PAY_EXPIRED', '支付超时自动取消')
        assert _business(conn) == after


def test_paid_reminders_are_persistent_limited_and_isolated_by_order(qa_client_factory):
    factory, path = qa_client_factory
    client = factory()
    owner, mine = _login(client)
    merchant_id, merchant = _login(client, 'merchant1', 'merchant123')
    _, foreign_merchant = _login(client, 'merchant2', 'merchant123')
    with closing(db.get_connection(path)) as conn:
        dish = _dish(conn, '麻婆豆腐')
        placed = [_place(client, mine, dish, key) for key in ('waiting', 'cooking', 'on-road')]
        for order in placed:
            _pay(client, mine, order)
        first, second, third = [order['id'] for order in placed]
        with db.transaction(conn):
            accepted = service.apply_transition(conn, second, 'accept')
            service.apply_transition(conn, third, 'accept')
            delivering = service.apply_transition(conn, third, 'deliver')
        assert accepted['status'] == 'accepted'
        assert delivering['status'] == 'delivering'
        assert [node['reached'] for node in accepted['progress']] == [True, True, True, False]
        assert delivering['progress'] == accepted['progress']
        _add(client, mine, dish, 3, '免辣')
        before = _business(conn)
        prior = _events(conn)
        denied = client.post(ORDERS, headers=merchant, json=_reminder(first))
        _http_error(denied, 403, 'FORBIDDEN', '无权限')
        _only_event(conn, prior, merchant_id, 'merchant', 'order.remind', first, 'denied')
        expected = {first: False, second: False, third: False}
        assert _merchant_flags(client, merchant) == expected
        assert _merchant_flags(client, foreign_merchant) == {}
        assert _business(conn) == before

        # 同一事务内第二次催单触发限频，外层回滚必须一并撤销首次成功审计。
        prior = _events(conn)
        with pytest.raises(service.OrderError) as caught:
            with db.transaction(conn):
                result = service.remind_order(conn, first, owner, 'customer')
                assert result == {'id': first, 'order_id': first, 'status': 'pending_accept', 'reminded': True}
                _only_event(conn, prior, owner, 'customer', 'order.remind', first, 'success')
                service.remind_order(conn, first, owner, 'customer')
        error = caught.value
        assert (error.status_code, error.code, error.message) == (429, 'RATE_LIMITED', REMIND_LIMIT)
        assert _events(conn) == prior
        assert _business(conn) == before
        assert _merchant_flags(client, merchant) == expected

        states = ((first, 'pending_accept'), (second, 'accepted'), (third, 'delivering'))
        for order_id, status in states:
            extra = _checkout('must-not-consume-cart') if order_id == first else None
            _successful_reminder(client, conn, mine, owner, order_id, status, extra)
            expected[order_id] = True
            assert _merchant_flags(client, merchant) == expected
        assert _business(conn) == before
        assert _merchant_flags(client, foreign_merchant) == {}
        successes = [
            event for event in _events(conn)
            if event['action'] == 'order.remind' and event['result'] == 'success'
        ]
        assert [event['target_id'] for event in successes] == [str(first), str(second), str(third)]

        reopened = factory()
        assert _merchant_flags(reopened, merchant) == expected
        for order_id, status in states:
            _reject_post(reopened, conn, mine, _reminder(order_id), 429, 'RATE_LIMITED', REMIND_LIMIT)
        with db.transaction(conn):
            moved = service.apply_transition(conn, second, 'deliver')
        assert moved['status'] == 'delivering'
        _reject_post(reopened, conn, mine, _reminder(second), 429, 'RATE_LIMITED', REMIND_LIMIT)

        # 仅调整隔离库中真实催单记录的时间，验证一分钟窗口结束后允许再次催单。
        previous = successes[-1]
        historical = datetime.fromisoformat(previous['created_at']) - timedelta(minutes=1)
        with db.transaction(conn):
            changed = conn.execute(
                'UPDATE audit_logs SET created_at = ? WHERE id = ? AND target_id = ?',
                (historical.isoformat(), previous['id'], str(third)),
            )
            assert changed.rowcount == 1
        _successful_reminder(reopened, conn, mine, owner, third, 'delivering')
        _reject_post(reopened, conn, mine, _reminder(third), 429, 'RATE_LIMITED', REMIND_LIMIT)
        _reject_post(reopened, conn, mine, _reminder(first), 429, 'RATE_LIMITED', REMIND_LIMIT)
        assert _merchant_flags(reopened, merchant) == expected

        receipt_url = f'{ORDERS}/{third}/confirm-receipt'
        completed = _ok(reopened.post(receipt_url, headers=mine))
        assert completed['status'] == 'completed'
        assert [node['reached'] for node in completed['progress']] == [True, True, True, True]
        _reject_post(reopened, conn, mine, _reminder(third), 400, 'STATE_INVALID', REMIND_STATE)
        recorded = _business(conn)
        _http_error(reopened.post(receipt_url, headers=mine), 400, 'STATE_INVALID', '仅配送中的订单可确认收货')
        assert _business(conn) == recorded

        cancel_url = f'{ORDERS}/{first}/cancel'
        cancelled = _ok(reopened.post(cancel_url, headers=mine))
        assert (cancelled['status'], cancelled['payment_status']) == ('cancelled', 'refunded')
        assert cancelled['cancel_reason'] == '顾客取消'
        _reject_post(reopened, conn, mine, _reminder(first), 400, 'STATE_INVALID', REMIND_STATE)
        recorded = _business(conn)
        _http_error(reopened.post(cancel_url, headers=mine), 400, 'STATE_INVALID', '订单状态不允许该操作')
        assert _business(conn) == recorded
        assert [row['status'] for row in recorded['payments']] == ['refunded', 'success', 'success']
        assert [row['status'] for row in recorded['orders']] == ['cancelled', 'delivering', 'completed']
        assert recorded['cart'] == before['cart']
        assert recorded['items'] == before['items']
        assert len(recorded['orders']) == 3


def test_remind_requires_matching_success_and_rejection_refunds_once(qa_client_factory):
    factory, path = qa_client_factory
    client = factory()
    owner, mine = _login(client)
    other, theirs = _login(client, 'customer2')
    with closing(db.get_connection(path)) as conn:
        dish = _dish(conn, '宫保鸡丁')
        control = _place(client, mine, dish, 'same-amount-control')
        _pay(client, mine, control)
        target = _place(client, mine, dish, 'ledger-target')
        order_id = target['id']
        _pay(client, mine, target, 'failed')
        _reject_post(client, conn, mine, _reminder(order_id), 400, 'STATE_INVALID', REMIND_STATE)
        successful = _pay(client, mine, target)
        amount = target['total_amount']
        before = _business(conn)
        prior = _events(conn)
        assert [row['status'] for row in before['payments']] == ['success', 'failed', 'success']
        denied = client.post(ORDERS, headers=theirs, json=_reminder(order_id))
        _http_error(denied, 403, 'FORBIDDEN', '无权限')
        _only_event(conn, prior, other, 'customer', 'order.remind', order_id, 'denied')
        assert _business(conn) == before
        events = _events(conn)
        duplicate = client.post(f'{ORDERS}/{order_id}/pay', headers=mine, json={'result': 'success'})
        _http_error(duplicate, 409, 'CONFLICT', '支付已成功，请勿重复回调')
        assert _business(conn) == before
        assert _events(conn) == events

        with db.transaction(conn):
            changes = conn.total_changes
            _service_error(
                403, 'FORBIDDEN', '无权操作该订单', service.remind_order, conn, order_id, owner, 'merchant'
            )
            _service_error(
                400, 'STATE_INVALID', '不支持的流转动作', service.apply_transition, conn, order_id, 'refund'
            )
            for reason in (None, '', '   ', '\t\n　'):
                _service_error(
                    400, 'VALIDATION_ERROR', '拒单原因不能为空', service.apply_transition,
                    conn, order_id, 'reject', reason,
                )
            _service_error(404, 'NOT_FOUND', '订单不存在', service.apply_transition, conn, MAX_ID, 'accept')
            _service_error(
                400, 'STATE_INVALID', '订单状态不允许该操作', service.apply_transition, conn, order_id, 'deliver'
            )
            assert conn.total_changes == changes
        assert _business(conn) == before
        assert _events(conn) == events

        # 每个异常账本场景均由真实事务回滚，其他订单的同额成功付款不能作为本单凭据。
        invalid_payments = (
            (other, amount, 'success'),
            (owner, amount - 1, 'success'),
            (owner, amount, 'refunded'),
        )
        for payer, paid_amount, payment_status in invalid_payments:
            with pytest.raises(service.OrderError) as caught:
                with db.transaction(conn):
                    changed = conn.execute(
                        'UPDATE payments SET user_id = ?, amount = ?, status = ? WHERE payment_no = ?',
                        (payer, paid_amount, payment_status, successful['payment_no']),
                    )
                    assert changed.rowcount == 1
                    changes = conn.total_changes
                    service.remind_order(conn, order_id, owner, 'customer')
            error = caught.value
            assert (error.status_code, error.code) == (400, 'STATE_INVALID')
            assert error.message == '订单没有有效的成功支付记录'
            assert conn.total_changes == changes
            assert _business(conn) == before
            assert _events(conn) == events

        # 拒单原因须保留首尾空格，拒单与退款必须服从调用方事务的回滚。
        raw_reason = '  食材售罄  '
        with pytest.raises(service.OrderError) as caught:
            with db.transaction(conn):
                rejected = service.apply_transition(conn, order_id, 'reject', raw_reason)
                assert rejected['status'] == 'cancelled'
                assert rejected['cancel_reason'] == raw_reason
                interim = _business(conn)
                assert interim['orders'][-1]['cancel_reason'] == raw_reason
                assert interim['payments'][-1]['status'] == 'refunded'
                assert interim['payments'][:2] == before['payments'][:2]
                service.apply_transition(conn, order_id, 'accept')
        assert (caught.value.status_code, caught.value.code) == (400, 'STATE_INVALID')
        assert _business(conn) == before
        assert _events(conn) == events

        with db.transaction(conn):
            rejected = service.apply_transition(conn, order_id, 'reject', raw_reason)
        assert rejected['id'] == order_id
        assert rejected['status'] == 'cancelled'
        assert rejected['cancel_reason'] == raw_reason
        # 事务提交后使用独立连接按订单编号核对原始原因及对应账本。
        with closing(db.get_connection(path)) as readback:
            persisted = readback.execute(
                'SELECT status, cancel_reason FROM orders WHERE id = ?', (order_id,)
            ).fetchone()
            assert persisted is not None
            assert persisted['status'] == 'cancelled'
            assert persisted['cancel_reason'] == raw_reason
            ledger = readback.execute(
                'SELECT payment_no, status, amount FROM payments WHERE order_id = ? ORDER BY id',
                (order_id,),
            ).fetchall()
            assert [tuple(row) for row in ledger] == [
                (before['payments'][1]['payment_no'], 'failed', amount),
                (successful['payment_no'], 'refunded', amount),
            ]
        detail = _ok(client.get(f'{ORDERS}/{order_id}', headers=mine))
        assert detail == rejected
        assert detail['cancel_reason'] == raw_reason
        _service_error(400, 'STATE_INVALID', '订单已取消', service.ensure_payable, rejected)
        _reject_post(client, conn, mine, _reminder(order_id), 400, 'STATE_INVALID', REMIND_STATE)
        after = _business(conn)
        assert after['orders'][0] == before['orders'][0]
        assert after['orders'][1]['cancel_reason'] == raw_reason
        assert after['items'] == before['items']
        assert after['payments'][:2] == before['payments'][:2]
        assert [row['status'] for row in after['payments']] == ['success', 'failed', 'refunded']
        refunded = after['payments'][-1]
        for field in ('id', 'order_id', 'user_id', 'payment_no', 'amount', 'idempotency_key', 'result'):
            assert refunded[field] == before['payments'][-1][field]
        with db.transaction(conn):
            _service_error(
                400, 'STATE_INVALID', '订单状态不允许该操作', service.apply_transition,
                conn, order_id, 'reject', '重复拒单',
            )
        assert _business(conn) == after
        assert _events(conn) == events


def test_checkout_revalidates_availability_and_freezes_the_original_cart(qa_client_factory):
    factory, path = qa_client_factory
    client = factory()
    owner, mine = _login(client)
    other, theirs = _login(client, 'customer2')
    _, merchant = _login(client, 'merchant1', 'merchant123')
    with closing(db.get_connection(path)) as conn:
        drink = _dish(conn, '酸梅汤')
        chicken = _dish(conn, '宫保鸡丁')
        store_id = chicken['store_id']
        dish_id = chicken['id']
        category_id = chicken['category_id']
        body = {**_checkout('  frozen-cart  '), 'store_id': store_id}
        _reject_post(client, conn, mine, body, 400, 'VALIDATION_ERROR', '购物车为空')
        _add(client, mine, drink, 3, 'standard · 少冰')
        _add(client, mine, chicken, 2, 'standard · 少辣')
        _add(client, theirs, chicken, 1, 'standard · 少辣')
        original = _business(conn)
        assert len(original['cart']) == 3
        required = (
            ('address', '配送地址不能为空'),
            ('contact', '联系方式不能为空'),
            ('idempotency_key', '幂等键不能为空'),
        )
        for field, message in required:
            missing = dict(body)
            missing.pop(field)
            for invalid in (missing, {**body, field: None}, {**body, field: '   '}):
                _reject_post(client, conn, mine, invalid, 400, 'VALIDATION_ERROR', message)
        for value in (True, False, 0, -1, store_id + 1, '无效', [], {}, MAX_ID + 1):
            invalid = {**body, 'store_id': value}
            _reject_post(client, conn, mine, invalid, 400, 'VALIDATION_ERROR', '店铺参数非法')

        # 在加购后改变隔离库中的可售条件，逐项验证结算复检与原车保护。
        changes = (
            ('UPDATE categories SET enabled = ? WHERE id = ?', category_id, 0, 1, '菜品所属分类已停用'),
            (
                'UPDATE categories SET status = ? WHERE id = ?', category_id,
                'disabled', 'enabled', '菜品所属分类已停用',
            ),
            ('UPDATE dishes SET on_sale = ? WHERE id = ?', dish_id, 0, 1, '存在已下架菜品'),
            ('UPDATE merchants SET enabled = ? WHERE id = ?', store_id, 0, 1, '店铺已停用'),
            (
                'UPDATE merchants SET business_status = ? WHERE id = ?', store_id,
                'closed', 'open', '店铺已打烊',
            ),
        )
        for statement, target_id, unavailable, available, message in changes:
            _set_availability(conn, statement, target_id, unavailable)
            _reject_post(client, conn, mine, body, 400, 'VALIDATION_ERROR', message)
            assert _business(conn) == original
            _set_availability(conn, statement, target_id, available)
        category = conn.execute(
            'SELECT status, enabled FROM categories WHERE id = ?', (category_id,)
        ).fetchone()
        assert tuple(category) == ('enabled', 1)

        order = _ok(client.post(ORDERS, headers=mine, json=body))
        assert (order['user_id'], order['store_id']) == (owner, store_id)
        assert (order['address'], order['contact']) == (ADDRESS, '13800000000')
        assert order['idempotency_key'] == 'frozen-cart'
        assert order['status'] == 'pending_pay' and order['cancel_reason'] is None
        assert type(order['total_amount']) is int and order['total_amount'] == 8000
        assert order['created_at'] == order['updated_at']
        created = datetime.fromisoformat(order['created_at'])
        assert datetime.fromisoformat(order['pay_expire_at']) - created == timedelta(minutes=15)
        assert [node['label'] for node in order['progress']] == ['已下单', '已支付', '已接单/配送中', '已完成']
        assert [node['reached'] for node in order['progress']] == [True, False, False, False]
        assert order['items'] == [
            {
                'dish_id': drink['id'], 'dish_name': '酸梅汤', 'price': 800,
                'unit_price_snapshot': 800, 'spec': 'standard · 少冰', 'quantity': 3,
            },
            {
                'dish_id': dish_id, 'dish_name': '宫保鸡丁', 'price': 2800,
                'unit_price_snapshot': 2800, 'spec': 'standard · 少辣', 'quantity': 2,
            },
        ]
        saved = _business(conn)
        assert saved['cart'] == [row for row in original['cart'] if row['user_id'] == other]
        assert len(saved['orders']) == 1 and len(saved['items']) == 2
        assert saved['payments'] == []
        for headers in (mine, theirs):
            _reject_post(client, conn, headers, _checkout('frozen-cart'), 409, 'CONFLICT', '幂等键重复提交')

        with db.transaction(conn):
            changed = conn.execute(
                'UPDATE dishes SET name = ?, price = ?, updated_at = ? WHERE id = ?',
                ('新版宫保鸡丁', 3999, db.now_iso(), dish_id),
            )
            assert changed.rowcount == 1
        edited = _dish(conn, '新版宫保鸡丁')
        assert (edited['id'], edited['price']) == (dish_id, 3999)
        reopened = factory()
        order_id = order['id']
        assert _ok(reopened.get(f'{ORDERS}/{order_id}', headers=mine)) == order
        assert _ok(reopened.get(ORDERS, headers=mine)) == {'items': [order]}
        assert _ok(reopened.get(ORDERS, headers=theirs)) == {'items': []}
        current_cart = _ok(reopened.get('/api/v1/cart', headers=theirs))['items']
        assert len(current_cart) == 1
        assert (current_cart[0]['dish_name'], current_cart[0]['price']) == ('新版宫保鸡丁', 3999)
        board = _ok(reopened.get(MERCHANT + '/orders', headers=merchant))['items']
        assert len(board) == 1 and board[0]['id'] == order_id
        assert (board[0]['address'], board[0]['contact']) == (ADDRESS, '13800000000')
        assert board[0]['items'] == [
            {'dish_name': '酸梅汤', 'spec': 'standard · 少冰', 'quantity': 3, 'unit_price_snapshot': 800},
            {'dish_name': '宫保鸡丁', 'spec': 'standard · 少辣', 'quantity': 2, 'unit_price_snapshot': 2800},
        ]
        assert _business(conn) == saved


def test_checkout_rejects_inconsistent_cart_and_duplicate_at_insert(qa_client_factory):
    factory, path = qa_client_factory
    client = factory()
    owner, mine = _login(client)
    with closing(db.get_connection(path)) as conn:
        chicken = _dish(conn, '宫保鸡丁')
        drink = _dish(conn, '酸梅汤')
        foreign = _dish(conn, '白切鸡')
        existing = _place(client, mine, chicken, 'already-used')
        _add(client, mine, chicken)
        line = _add(client, mine, drink)
        store_id = chicken['store_id']
        payload = {**_checkout('retry-cart'), 'store_id': store_id}
        before = _business(conn)
        events = _events(conn)
        with db.transaction(conn):
            changes = conn.total_changes
            empty = {**payload, 'store_id': foreign['store_id']}
            duplicate = {**payload, 'idempotency_key': '  already-used  '}
            _service_error(
                400, 'VALIDATION_ERROR', '购物车为空', service._insert_order, conn, owner, empty, db.now_iso()
            )
            _service_error(
                409, 'CONFLICT', '幂等键重复提交', service._insert_order, conn, owner, duplicate, db.now_iso()
            )
            assert conn.total_changes == changes
        assert _business(conn) == before

        inconsistencies = (
            (foreign['store_id'], foreign['id'], 1, '购物车包含多个店铺'),
            (store_id, foreign['id'], 1, '购物车菜品不属于该店铺'),
            (store_id, drink['id'], 0, '菜品数量非法'),
            (store_id, drink['id'], -1, '菜品数量非法'),
        )
        for cart_store, dish_id, quantity, message in inconsistencies:
            with pytest.raises(service.OrderError) as caught:
                with db.transaction(conn):
                    changed = conn.execute(
                        'UPDATE cart_items SET store_id = ?, dish_id = ?, quantity = ? WHERE id = ?',
                        (cart_store, dish_id, quantity, line['id']),
                    )
                    assert changed.rowcount == 1
                    changes = conn.total_changes
                    service.create_order(conn, owner, payload)
            error = caught.value
            assert (error.status_code, error.code, error.message) == (400, 'VALIDATION_ERROR', message)
            assert conn.total_changes == changes
            assert _business(conn) == before
            assert _events(conn) == events

        with db.transaction(conn):
            created = service.create_order(conn, owner, payload)
        assert created['id'] != existing['id']
        assert created['order_no'] != existing['order_no']
        assert created['total_amount'] == 3600
        assert [item['dish_id'] for item in created['items']] == [chicken['id'], drink['id']]
        assert _business(conn)['cart'] == []
        with db.transaction(conn):
            cancelled = service.cancel_order(conn, created['id'], owner, cancel_reason='更改配送地址')
        assert cancelled['cancel_reason'] == '更改配送地址'
        assert cancelled['payment_status'] is None
        assert cancelled['status'] == 'cancelled'
        after = _business(conn)
        assert after['orders'][0] == before['orders'][0]
        assert after['payments'] == []
        assert after['orders'][1]['cancel_reason'] == '更改配送地址'
        assert after['orders'][1]['status'] == 'cancelled'
        _reject_post(client, conn, mine, _reminder(created['id']), 400, 'STATE_INVALID', REMIND_STATE)
        assert _events(conn) == events


def test_payment_deadline_and_stale_timeout_preserve_successful_payment(qa_client_factory):
    factory, path = qa_client_factory
    client = factory()
    _, mine = _login(client)
    with closing(db.get_connection(path)) as conn:
        order = _place(client, mine, _dish(conn, '酸梅汤'), 'deadline-precision')
        original = _business(conn)
        pending = original['orders'][0]
        deadline = datetime.fromisoformat(order['pay_expire_at'])
        offset = deadline.astimezone(timezone(timedelta(hours=8)))
        naive = offset.replace(tzinfo=None)
        boundaries = (
            (offset, naive),
            (naive, offset),
            (naive, naive),
            (offset, offset.astimezone(timezone.utc)),
        )
        tick = timedelta(microseconds=1)
        for stored, instant in boundaries:
            candidate = {**pending, 'pay_expire_at': stored.isoformat()}
            unchanged = dict(candidate)
            assert service.ensure_payable(candidate, instant - tick) is None
            assert service.ensure_payable(candidate, instant) is None
            _service_error(
                410, 'PAY_EXPIRED', '支付超时，订单将自动取消', service.ensure_payable, candidate, instant + tick
            )
            assert candidate == unchanged
        with db.transaction(conn):
            changes = conn.total_changes
            assert service.lazy_cancel_if_expired(conn, pending, deadline) == pending
            assert conn.total_changes == changes
        assert _business(conn) == original

        payment = _pay(client, mine, order)
        paid = _business(conn)
        assert paid['orders'][0]['status'] == 'pending_accept'
        assert paid['payments'][0]['payment_no'] == payment['payment_no']
        with db.transaction(conn):
            changes = conn.total_changes
            refreshed = service.lazy_cancel_if_expired(conn, pending, deadline + tick)
            assert refreshed == paid['orders'][0]
            assert refreshed['cancel_reason'] is None
            assert conn.total_changes == changes
            serialized = service.serialize_order(conn, refreshed, paid['items'])
        _service_error(400, 'STATE_INVALID', '订单当前状态不允许支付', service.ensure_payable, refreshed)
        assert [node['reached'] for node in serialized['progress']] == [True, True, False, False]
        order_id = order['id']
        assert _ok(client.get(f'{ORDERS}/{order_id}', headers=mine)) == serialized
        assert _business(conn) == paid
