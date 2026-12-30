import sqlite3
from contextlib import closing
from datetime import datetime

import pytest

from app import db
from app.routers import admin as admin_api
from app.routers import merchant as merchant_api


API = '/api/v1'
MERCHANTS = '/admin/merchants'
CATEGORIES = '/admin/categories'
STATS = '/admin/stats'
AUDITS = '/admin/audit-logs'
STORE = '/merchant/store'
DISHES = '/merchant/dishes'
BOARD = '/merchant/orders'
SALES = '/merchant/stats'
ORDERS = '/orders'
CART = '/cart/items'
MISSING = 9223372036854775807
VALIDATION = 'VALIDATION_ERROR'
REFERENCE_MESSAGE = '该菜品已被购物车或历史订单引用，请改为下架'
DUPLICATE_MESSAGE = '本店已存在同名同规格的菜品'


def _call(client, actor, method, path, payload=None, expected=200, **params):
    headers = actor['headers'] if actor is not None else {}
    response = client.request(method, API + path, headers=headers, json=payload, params=params)
    assert response.status_code == expected, (method, path, response.text)
    return response.json()


def _login(client, username, password=None):
    if password is None:
        password = {
            'admin': 'admin123',
            'merchant1': 'merchant123',
            'merchant2': 'merchant123',
            'customer1': 'customer123',
            'customer2': 'customer123',
        }[username]
    body = {'username': username, 'password': password}
    result = _call(client, None, 'POST', '/auth/login', body)
    assert result['user']['username'] == username
    return {**result['user'], 'headers': {'Authorization': 'Bearer ' + result['access_token']}}


def _items(client, actor, path, **params):
    return _call(client, actor, 'GET', path, **params)['items']


def _ids(rows):
    return [row['id'] for row in rows]


def _url(path, row):
    return path + '/' + str(row['id'])


def _problem(client, actor, method, path, payload, status, code, detail=None):
    body = _call(client, actor, method, path, payload, expected=status)
    expected = {'detail': code} if detail is None else {'code': code, 'detail': detail}
    assert body == expected


def _event(actor, action, target_type, target_id, result='success'):
    return actor['id'], actor['role'], action, target_type, str(target_id), result


def _events(client, admin):
    page = _call(client, admin, 'GET', AUDITS, page_size=100)
    assert page['total'] == len(page['items'])
    assert (page['page'], page['page_size']) == (1, 100)
    events = []
    for row in reversed(page['items']):
        assert datetime.fromisoformat(row['created_at']).utcoffset() is not None
        events.append((
            row['actor_user_id'], row['actor_role'], row['action'],
            row['target_type'], row['target_id'], row['result'],
        ))
    return events


def _rows(conn, query):
    return [dict(row) for row in conn.execute(query)]


def _snapshot(path):
    with closing(db.get_connection(path)) as conn:
        conn.execute('BEGIN')
        return {
            'users': _rows(conn, 'SELECT id, username, role, enabled, created_at, updated_at FROM users ORDER BY id'),
            'merchants': _rows(conn, 'SELECT * FROM merchants ORDER BY id'),
            'categories': _rows(conn, 'SELECT * FROM categories ORDER BY id'),
            'dishes': _rows(conn, 'SELECT * FROM dishes ORDER BY id'),
            'cart': _rows(conn, 'SELECT * FROM cart_items ORDER BY id'),
            'orders': _rows(conn, 'SELECT * FROM orders ORDER BY id'),
            'items': _rows(conn, 'SELECT * FROM order_items ORDER BY id'),
            'payments': _rows(conn, 'SELECT * FROM payments ORDER BY id'),
        }


def _add(client, buyer, dish, quantity, spec):
    payload = {'dish_id': dish['id'], 'store_id': dish['store_id'], 'quantity': quantity, 'spec': spec}
    item = _call(client, buyer, 'POST', CART, payload)
    assert (item['dish_id'], item['quantity'], item['spec']) == (dish['id'], quantity, spec)
    return item


def _checkout(client, buyer, key):
    payload = {
        'address': '梧桐路8号 18:30送达 备注请放前台',
        'contact': '林女士 13800000001',
        'idempotency_key': key,
    }
    order = _call(client, buyer, 'POST', ORDERS, payload)
    assert order['status'] == 'pending_pay'
    assert _items(client, buyer, '/cart') == []
    return order


def _pay(client, buyer, order, result='success'):
    return _call(client, buyer, 'POST', _url(ORDERS, order) + '/pay', {'result': result})


def _paid_order(client, buyer, key, lines):
    for dish, quantity, spec in lines:
        _add(client, buyer, dish, quantity, spec)
    order = _checkout(client, buyer, key)
    paid = _pay(client, buyer, order)
    assert paid['status'] == 'pending_accept'
    assert paid['payment']['amount'] == sum(dish['price'] * quantity for dish, quantity, spec in lines)
    return _call(client, buyer, 'GET', _url(ORDERS, order))


def _board_entry(order, reminded):
    fields = ('dish_name', 'spec', 'quantity', 'unit_price_snapshot')
    entry = {key: value for key, value in order.items() if key not in ('items', 'progress', 'idempotency_key')}
    entry['items'] = [{field: item[field] for field in fields} for item in order['items']]
    entry['reminded'] = reminded
    return entry


def test_merchant_creation_validation_atomicity_and_persistence(qa_client_factory):
    factory, path = qa_client_factory
    client = factory()
    admin = _login(client, 'admin')
    initial = _snapshot(path)
    events = _events(client, admin)
    base = {'username': '  riverside  ', 'store_name': '  河畔小馆  ', 'password': 'River6'}
    invalid = (
        ({'store_name': '   '}, 400, 'riverside'),
        ({'username': '   '}, 400, 'new'),
        ({'password': '12345'}, 400, 'riverside'),
        ({'business_status': 'opening'}, 400, 'riverside'),
        ({'review_status': 'rejected'}, 400, 'riverside'),
        ({'username': '  merchant1  '}, 409, 'merchant1'),
    )
    for changes, status, target in invalid:
        code = VALIDATION if status == 400 else 'CONFLICT'
        _problem(client, admin, 'POST', MERCHANTS, {**base, **changes}, status, code)
        events.append(_event(admin, 'merchant.create', 'merchant', target, 'failed'))
        assert _events(client, admin) == events
        assert _snapshot(path) == initial

    created = _call(client, admin, 'POST', MERCHANTS, base)
    saved = _snapshot(path)
    merchant = saved['merchants'][-1]
    user = saved['users'][-1]
    assert created == {**merchant, 'username': 'riverside'}
    assert saved['users'][:-1] == initial['users']
    assert saved['merchants'][:-1] == initial['merchants']
    assert (user['username'], user['role'], user['enabled']) == ('riverside', 'merchant', 1)
    assert merchant['user_id'] == user['id']
    assert (merchant['store_name'], merchant['description']) == ('河畔小馆', '')
    assert (merchant['review_status'], merchant['business_status']) == ('approved', 'open')
    assert merchant['enabled'] == 1 and merchant['reject_reason'] is None
    assert merchant['created_at'] == merchant['updated_at']
    assert datetime.fromisoformat(merchant['created_at']).utcoffset() is not None
    assert _items(client, admin, MERCHANTS) == saved['merchants']
    events.append(_event(admin, 'merchant.create', 'merchant', created['id']))
    assert _events(client, admin) == events

    duplicate = {**base, 'store_name': '另一家店', 'password': 'OtherPassword'}
    _problem(client, admin, 'POST', MERCHANTS, duplicate, 409, 'CONFLICT')
    events.append(_event(admin, 'merchant.create', 'merchant', 'riverside', 'failed'))
    assert _snapshot(path) == saved

    # 在独立临时库增加真实唯一约束，使用户插入成功后的店铺插入失败。
    with closing(db.get_connection(path)) as conn, db.transaction(conn):
        conn.execute('CREATE UNIQUE INDEX qa_store_name_unique ON merchants(store_name)')
    collision = {**base, 'username': 'rollback_owner'}
    _problem(client, admin, 'POST', MERCHANTS, collision, 409, 'CONFLICT')
    events.append(_event(admin, 'merchant.create', 'merchant', 'rollback_owner', 'failed'))
    assert _snapshot(path) == saved
    assert _events(client, admin) == events

    reopened = factory()
    owner = _login(reopened, 'riverside', 'River6')
    assert (owner['id'], owner['merchant_id'], owner['role']) == (user['id'], merchant['id'], 'merchant')
    assert _call(reopened, owner, 'GET', STORE) == {k: v for k, v in merchant.items() if k != 'user_id'}
    assert _events(reopened, admin) == events
    assert _snapshot(path) == saved


def test_failure_audit_lock_and_storage_error_preserve_business_errors(qa_client_factory, caplog):
    factory, path = qa_client_factory
    client = factory()
    admin = _login(client, 'admin')
    owner = _login(client, 'merchant1')
    initial = _snapshot(path)
    events = _events(client, admin)
    invalid = {
        'username': 'sensitive_owner', 'store_name': '  ',
        'description': 'private-description', 'password': 'PrivatePassword99',
    }
    request = client.build_request('POST', API + MERCHANTS, headers=admin['headers'], json=invalid)
    actor = admin_api._admin_dependency(request)
    payload = admin_api.MerchantCreatePayload(**invalid)
    dish = {'name': '桂花米糕', 'price': 901}

    # 先完成真实鉴权，再由独立 SQLite 写事务持续占用写锁。
    with closing(db.get_connection(path)) as writer, db.transaction(writer):
        with pytest.raises(admin_api.HTTPException) as caught:
            admin_api.create_merchant(payload, request, actor)
        assert (caught.value.status_code, caught.value.detail) == (400, VALIDATION)
        _problem(client, owner, 'POST', DISHES, dish, 409, 'CONFLICT', '菜品写入冲突，请稍后重试')
    assert _snapshot(path) == initial
    assert _events(client, admin) == events

    _problem(client, admin, 'POST', MERCHANTS, invalid, 400, VALIDATION)
    events.append(_event(admin, 'merchant.create', 'merchant', 'sensitive_owner', 'failed'))
    added = _call(client, owner, 'POST', DISHES, dish)
    events.append(_event(owner, 'merchant.dish.create', 'dish', added['id']))
    assert _events(client, admin) == events
    saved = _snapshot(path)
    assert saved['dishes'] == initial['dishes'] + [added]
    assert saved['users'] == initial['users']
    assert saved['merchants'] == initial['merchants']

    # 临时库的审计归档依赖缺失，SQLite 在实际 INSERT 时产生非锁 OperationalError。
    with closing(db.get_connection(path)) as conn:
        conn.execute(
            'CREATE TRIGGER qa_audit_archive AFTER INSERT ON audit_logs '
            'BEGIN INSERT INTO qa_missing_archive (audit_id) VALUES (NEW.id); END'
        )
        try:
            duplicate = {**invalid, 'username': 'merchant1', 'store_name': '冲突店铺'}
            _problem(client, admin, 'POST', MERCHANTS, duplicate, 409, 'CONFLICT')
        finally:
            conn.execute('DROP TRIGGER qa_audit_archive')
    assert _snapshot(path) == saved
    assert _events(client, admin) == events
    records = [record for record in caplog.records if record.name == 'app.routers.admin']
    assert len(records) == 2
    for record in records:
        assert record.levelname == 'ERROR'
        assert record.getMessage() == 'merchant.create 失败审计写入异常 (OperationalError)'
        assert record.exc_info is None and record.stack_info is None
        assert invalid['password'] not in record.getMessage()
        assert invalid['description'] not in record.getMessage()
    for message in (' DATABASE IS LOCKED ', 'database is busy', 'database table is locked: audit_logs'):
        assert admin_api._is_sqlite_lock(sqlite3.OperationalError(message))
    assert admin_api._is_sqlite_lock(sqlite3.OperationalError('database schema is locked: main'))
    assert not admin_api._is_sqlite_lock(sqlite3.OperationalError('no such table: audit_logs'))
    assert not admin_api._is_sqlite_lock(sqlite3.OperationalError('cannot open locked archive'))


def test_review_store_updates_and_idempotent_target_toggle(qa_client_factory):
    factory, path = qa_client_factory
    client = factory()
    admin = _login(client, 'admin')
    other = _login(client, 'merchant2')
    other_store = _call(client, other, 'GET', STORE)
    base_stats = _call(client, admin, 'GET', STATS)
    payload = {
        'username': '  dawn_owner ', 'password': 'Sunrise7', 'store_name': '  晨光小铺 ',
        'description': '  每日现做  ', 'review_status': 'pending', 'business_status': 'closed',
    }
    created = _call(client, admin, 'POST', MERCHANTS, payload)
    owner = _login(client, 'dawn_owner', 'Sunrise7')
    mid = created['id']
    review = _url(MERCHANTS, created) + '/review'
    toggle = _url(MERCHANTS, created) + '/toggle'
    assert owner['merchant_id'] == mid
    assert (created['store_name'], created['description']) == ('晨光小铺', '每日现做')
    assert (created['review_status'], created['business_status']) == ('pending', 'closed')
    assert mid not in _ids(_items(client, None, '/stores'))
    assert _call(client, owner, 'GET', STORE)['review_status'] == 'pending'
    stats = _call(client, admin, 'GET', STATS)
    for field in ('merchant_count', 'user_count', 'pending_merchant_count'):
        assert stats[field] == base_stats[field] + 1
    before = _snapshot(path)
    events = _events(client, admin)
    for fields, detail in (
        ({}, '未提供任何可更新字段'),
        ({'description': None}, '未提供任何可更新字段'),
        ({'store_name': '  ', 'description': '不可写入'}, '店铺名称不能为空'),
        ({'business_status': 'paused', 'description': '不可写入'}, '营业状态仅支持 open 或 closed'),
    ):
        _problem(client, owner, 'PATCH', STORE, fields, 400, VALIDATION, detail)
    for fields in ({'action': 'invalid'}, {'action': 'reject'}, {'action': 'reject', 'reject_reason': '  '}):
        _problem(client, admin, 'POST', review, fields, 400, VALIDATION)
    for value in (True, False, None, '0', 1.0, -1, 2, [1]):
        _problem(client, admin, 'POST', toggle, {'target_enabled': value}, 400, VALIDATION)
    missing = MERCHANTS + '/' + str(MISSING)
    _problem(client, admin, 'POST', missing + '/toggle', {'target_enabled': 0}, 404, 'NOT_FOUND')
    _problem(client, admin, 'POST', missing + '/review', {'action': 'approve'}, 404, 'NOT_FOUND')
    assert _snapshot(path) == before
    assert _events(client, admin) == events

    denied = {'code': 'FORBIDDEN', 'detail': '角色无权限'}
    _problem(client, other, 'POST', toggle, {'target_enabled': 0}, 403, denied)
    _problem(client, other, 'GET', AUDITS, None, 403, denied)
    events.append(_event(other, 'auth.access', 'merchant', mid, 'denied'))
    events.append(_event(other, 'auth.access', 'merchant', API + AUDITS, 'denied'))
    assert _events(client, admin) == events
    assert _snapshot(path) == before

    rejected = _call(client, admin, 'POST', review, {'action': 'reject', 'reject_reason': '补充资质'})
    assert rejected == {'id': mid, 'review_status': 'rejected', 'reject_reason': '补充资质'}
    events.append(_event(admin, 'merchant.review', 'merchant', mid))
    changes = {'store_name': '  晨光早餐  ', 'description': '', 'business_status': 'open'}
    updated = _call(client, owner, 'PATCH', STORE, changes)
    assert (updated['store_name'], updated['description'], updated['business_status']) == ('晨光早餐', '', 'open')
    assert updated['review_status'] == 'rejected' and updated['reject_reason'] == '补充资质'
    assert mid not in _ids(_items(client, None, '/stores'))
    events.append(_event(owner, 'merchant.store.update', 'merchant', mid))
    approved = _call(client, admin, 'POST', review, {'action': 'approve'})
    assert approved == {'id': mid, 'review_status': 'approved', 'reject_reason': None}
    events.append(_event(admin, 'merchant.review', 'merchant', mid))
    assert _events(client, admin) == events
    assert _ids(_items(client, None, '/stores', q='晨光早餐')) == [mid]
    assert _call(client, admin, 'GET', STATS)['pending_merchant_count'] == base_stats['pending_merchant_count']

    for target in (0, 1):
        desired = {'target_enabled': target}
        expected = {'id': mid, 'enabled': target}
        assert _call(client, admin, 'POST', toggle, desired) == expected
        events.append(_event(admin, 'merchant.toggle', 'merchant', mid))
        persisted = _snapshot(path)
        assert persisted['merchants'][-1]['enabled'] == target
        assert _call(client, admin, 'POST', toggle, desired) == expected
        assert _snapshot(path) == persisted
        assert _events(client, admin) == events
        assert (mid in _ids(_items(client, None, '/stores'))) == bool(target)
        if target == 0:
            _problem(client, owner, 'GET', STORE, None, 403, 'FORBIDDEN', '账号或所属商家已停用')
            events.append(_event(owner, 'auth.access', 'user', owner['id'], 'denied'))
        else:
            assert _call(client, owner, 'GET', STORE)['enabled'] == 1
    for body, target in ((None, 0), ({}, 1)):
        assert _call(client, admin, 'POST', toggle, body) == {'id': mid, 'enabled': target}
        events.append(_event(admin, 'merchant.toggle', 'merchant', mid))
        assert _items(client, admin, MERCHANTS)[-1]['enabled'] == target
    assert _events(client, admin) == events
    assert _call(client, other, 'GET', STORE) == other_store
    assert _call(factory(), owner, 'GET', STORE)['store_name'] == '晨光早餐'


def test_dish_category_selection_validation_duplicates_and_visibility(qa_client_factory):
    factory, path = qa_client_factory
    client = factory()
    admin = _login(client, 'admin')
    owner = _login(client, 'merchant1')
    peer = _login(client, 'merchant2')
    for category in _items(client, admin, CATEGORIES):
        disabled = _call(client, admin, 'PATCH', _url(CATEGORIES, category), {'enabled': 0})
        assert (disabled['status'], disabled['enabled']) == ('disabled', 0)
    assert _items(client, None, '/categories') == []
    before = _snapshot(path)
    events = _events(client, admin)
    base = {'name': '  鲜梨盅  ', 'price': 1, 'spec': '   '}
    for changes, status, code, message in (
        ({}, 400, VALIDATION, '没有可用分类'),
        ({'name': '  '}, 400, VALIDATION, '菜品名称不能为空'),
        ({'price': 0}, 400, VALIDATION, 'price 必须为正整数'),
        ({'category_id': -1}, 400, VALIDATION, 'category_id 必须为正整数'),
        ({'on_sale': 2}, 400, VALIDATION, 'on_sale 仅支持 0 或 1'),
        ({'category_id': MISSING}, 404, 'NOT_FOUND', '分类不存在'),
    ):
        _problem(client, owner, 'POST', DISHES, {**base, **changes}, status, code, message)
    for value in (None, 'not-an-integer'):
        with pytest.raises(merchant_api.HTTPException) as caught:
            merchant_api._require_positive_int(value, 'dish_id')
        assert caught.value.status_code == 400
        assert caught.value.detail == {'code': VALIDATION, 'detail': 'dish_id 必须为整数'}
    for fields in ({'status': 'unknown'}, {'enabled': True}, {'enabled': 2}, {'enabled': 0, 'status': 'enabled'}):
        _problem(client, admin, 'POST', CATEGORIES, {'name': '无效分类', **fields}, 400, VALIDATION)
    assert _snapshot(path) == before
    assert _events(client, admin) == events

    first = _call(client, admin, 'POST', CATEGORIES, {'name': '鲜果', 'sort': 3, 'enabled': 1})
    second = _call(client, admin, 'POST', CATEGORIES, {'name': '果茶', 'sort': 3, 'status': 'enabled'})
    assert _items(client, None, '/categories') == [first, second]
    regular = _call(client, owner, 'POST', DISHES, base)
    assert regular['store_id'] == owner['merchant_id']
    assert (regular['category_id'], regular['name'], regular['spec']) == (first['id'], '鲜梨盅', 'standard')
    assert (regular['price'], regular['on_sale'], regular['description']) == (1, 1, '')
    variant = {**base, 'category_id': second['id'], 'spec': '  大份  ', 'price': 1201}
    large = _call(client, owner, 'POST', DISHES, variant)
    abroad = _call(client, peer, 'POST', DISHES, base)
    assert large['spec'] == '大份' and large['category_id'] == second['id']
    assert abroad['store_id'] == peer['merchant_id'] and abroad['id'] != regular['id']
    assert abroad['id'] not in _ids(_items(client, owner, DISHES))
    target = _url(DISHES, large)
    before = _snapshot(path)
    events = _events(client, admin)
    duplicate = {**base, 'spec': ' standard ', 'price': 8888}
    _problem(client, owner, 'POST', DISHES, duplicate, 409, 'CONFLICT', DUPLICATE_MESSAGE)
    for fields, status, code, message in (
        ({}, 400, VALIDATION, '未提供任何可更新字段'),
        ({'name': '   '}, 400, VALIDATION, '菜品名称不能为空'),
        ({'price': -2}, 400, VALIDATION, 'price 必须为正整数'),
        ({'category_id': 0}, 400, VALIDATION, 'category_id 必须为正整数'),
        ({'on_sale': -1}, 400, VALIDATION, 'on_sale 仅支持 0 或 1'),
        ({'category_id': MISSING, 'price': 5}, 404, 'NOT_FOUND', '分类不存在'),
        ({'spec': '  ', 'price': 5}, 409, 'CONFLICT', DUPLICATE_MESSAGE),
    ):
        _problem(client, owner, 'PATCH', target, fields, status, code, message)
    for method, body in (('PATCH', {'price': 3}), ('DELETE', None)):
        _problem(client, owner, method, DISHES + '/0', body, 400, VALIDATION, 'dish_id 必须为正整数')
        _problem(client, owner, method, DISHES + '/' + str(MISSING), body, 404, 'NOT_FOUND', '菜品不存在')
    assert _snapshot(path) == before
    assert _events(client, admin) == events
    _problem(client, peer, 'PATCH', target, {'category_id': MISSING}, 403, 'FORBIDDEN', '无权操作其他商家的菜品')
    events.append(_event(peer, 'merchant.dish.update', 'dish', large['id'], 'denied'))
    assert _snapshot(path) == before
    assert _events(client, admin) == events

    changes = {
        'name': '  雪梨清饮  ', 'price': 1305, 'description': '鲜榨',
        'spec': '  超大杯  ', 'category_id': first['id'], 'on_sale': 0,
    }
    updated = _call(client, owner, 'PATCH', target, changes)
    assert updated == {
        **large, **changes, 'name': '雪梨清饮', 'spec': '超大杯', 'updated_at': updated['updated_at'],
    }
    assert _items(client, owner, DISHES)[-1] == updated
    menu = '/stores/' + str(owner['merchant_id']) + '/menu'
    assert _ids(_items(client, None, menu)) == [regular['id']]
    enabled = _call(client, owner, 'PATCH', target, {'on_sale': 1})
    assert enabled == {**updated, 'on_sale': 1, 'updated_at': enabled['updated_at']}
    assert _ids(_items(client, None, menu)) == [regular['id'], large['id']]
    category_url = _url(CATEGORIES, first)
    hidden = _call(client, admin, 'PATCH', category_url, {'status': 'disabled'})
    assert hidden['enabled'] == 0 and _items(client, None, menu) == []
    sorted_hidden = _call(client, admin, 'PATCH', category_url, {'sort': 9})
    assert (sorted_hidden['enabled'], sorted_hidden['status'], sorted_hidden['sort']) == (0, 'disabled', 9)
    assert _items(client, None, '/categories') == [second]
    restored = _call(client, admin, 'PATCH', category_url, {'status': 'enabled', 'enabled': 1})
    assert restored['enabled'] == 1 and _ids(_items(client, None, menu)) == [regular['id'], large['id']]
    events = _events(client, admin)
    assert _call(client, owner, 'DELETE', target) == {'id': large['id'], 'deleted': True}
    events.append(_event(owner, 'merchant.dish.delete', 'dish', large['id']))
    _problem(client, owner, 'DELETE', target, None, 404, 'NOT_FOUND', '菜品不存在')
    reopened = factory()
    assert _events(reopened, admin) == events
    assert large['id'] not in _ids(_items(reopened, owner, DISHES))
    assert _items(reopened, peer, DISHES)[-1] == abroad
    assert _ids(_items(reopened, None, menu)) == [regular['id']]


def _check_reference_guard(client, path, admin, owner, peer, dish):
    target = _url(DISHES, dish)
    before = _snapshot(path)
    events = _events(client, admin)
    _problem(client, peer, 'DELETE', target, None, 403, 'FORBIDDEN', '无权操作其他商家的菜品')
    events.append(_event(peer, 'merchant.dish.delete', 'dish', dish['id'], 'denied'))
    assert _snapshot(path) == before
    assert _events(client, admin) == events
    for attempt in range(2):
        _problem(client, owner, 'DELETE', target, None, 409, 'CONFLICT', REFERENCE_MESSAGE)
        assert _snapshot(path) == before, attempt
        assert _events(client, admin) == events


def test_cart_only_then_historical_reference_and_atomic_rejection(qa_client_factory):
    factory, path = qa_client_factory
    client = factory()
    admin = _login(client, 'admin')
    owner = _login(client, 'merchant1')
    peer = _login(client, 'merchant2')
    buyer = _login(client, 'customer1')
    dish = _call(client, owner, 'POST', DISHES, {'name': '砂锅米线', 'price': 1789, 'spec': '大碗'})
    _add(client, buyer, dish, 2, '大碗 · 少辣')
    original_cart = _items(client, buyer, '/cart')
    cart_state = _snapshot(path)
    assert len(cart_state['cart']) == 1 and cart_state['cart'][0]['dish_id'] == dish['id']
    assert cart_state['orders'] == [] and cart_state['items'] == []
    _check_reference_guard(client, path, admin, owner, peer, dish)
    assert _items(client, buyer, '/cart') == original_cart
    assert _items(client, owner, DISHES)[-1] == dish

    order = _checkout(client, buyer, 'history-reference')
    assert order['total_amount'] == 3578
    assert _pay(client, buyer, order, 'failed')['payment']['status'] == 'failed'
    assert _pay(client, buyer, order)['status'] == 'pending_accept'
    transition = _url(BOARD, order) + '/transition'
    before = _snapshot(path)
    events = _events(client, admin)
    assert before['cart'] == [] and len(before['items']) == 1
    assert before['items'][0]['dish_id'] == dish['id']
    assert [payment['status'] for payment in before['payments']] == ['failed', 'success']
    for fields in ({'action': 'reject'}, {'action': 'reject', 'reason': ''}, {'action': ' REJECT ', 'reason': '  '}):
        _problem(client, owner, 'POST', transition, fields, 400, VALIDATION, '拒单必须填写原因')
    _problem(client, owner, 'POST', transition, {'action': 'refund'}, 400, VALIDATION,
             'action 仅支持 accept、reject、deliver、complete')
    _problem(client, owner, 'POST', BOARD + '/0/transition', {'action': 'accept'}, 400, VALIDATION,
             'order_id 必须为正整数')
    missing = BOARD + '/' + str(MISSING) + '/transition'
    _problem(client, owner, 'POST', missing, {'action': 'accept'}, 404, 'NOT_FOUND', '订单不存在')
    _problem(client, owner, 'POST', transition, {'action': 'deliver'}, 400, 'STATE_INVALID',
             '当前状态 pending_accept 不允许执行 deliver')
    assert _snapshot(path) == before
    assert _events(client, admin) == events
    rejection = {'action': ' ReJeCt ', 'reason': '食材售罄'}
    _problem(client, peer, 'POST', transition, rejection, 403, 'FORBIDDEN', '无权操作其他商家的订单')
    events.append(_event(peer, 'merchant.order.transition', 'order', order['id'], 'denied'))
    assert _snapshot(path) == before
    assert _events(client, admin) == events
    assert _items(client, peer, BOARD) == []
    assert _call(client, admin, 'GET', STATS)['pending_count'] == 1

    rejected = _call(client, owner, 'POST', transition, rejection)
    assert (rejected['status'], rejected['cancel_reason']) == ('cancelled', '食材售罄')
    assert rejected['items'] == order['items'] and rejected['total_amount'] == 3578
    events.append(_event(owner, 'merchant.order.transition', 'order', order['id']))
    after = _snapshot(path)
    assert after['items'] == before['items'] and after['cart'] == []
    assert after['payments'] == [
        before['payments'][0],
        {**before['payments'][1], 'status': 'refunded', 'updated_at': after['payments'][1]['updated_at']},
    ]
    assert after['orders'][0]['cancel_reason'] == '食材售罄'
    _problem(client, owner, 'POST', transition, rejection, 400, 'STATE_INVALID',
             '当前状态 cancelled 不允许执行 reject')
    assert _snapshot(path) == after
    assert _events(client, admin) == events
    stats = _call(client, admin, 'GET', STATS)
    assert (stats['cancelled_count'], stats['pending_count'], stats['order_count']) == (1, 0, 1)
    assert stats['store_ranking'] == [] and stats['completed_sales_amount'] == 0
    assert _call(client, owner, 'GET', SALES) == {'completed_count': 0, 'sales_amount': 0}

    reopened = factory()
    _check_reference_guard(reopened, path, admin, owner, peer, dish)
    assert _snapshot(path) == after
    assert _call(reopened, buyer, 'GET', _url(ORDERS, order)) == rejected
    assert _items(reopened, owner, BOARD, status='cancelled') == [_board_entry(rejected, False)]
    off_sale = _call(reopened, owner, 'PATCH', _url(DISHES, dish), {'on_sale': 0})
    assert off_sale['on_sale'] == 0
    _problem(reopened, owner, 'DELETE', _url(DISHES, dish), None, 409, 'CONFLICT', REFERENCE_MESSAGE)
    assert _snapshot(path)['items'] == before['items']
    assert _items(reopened, owner, DISHES)[-1] == off_sale


def test_order_snapshots_reminders_store_isolation_and_sales_ranking(qa_client_factory):
    factory, path = qa_client_factory
    client = factory()
    admin = _login(client, 'admin')
    owner = _login(client, 'merchant1')
    peer = _login(client, 'merchant2')
    buyer = _login(client, 'customer1')
    other = _login(client, 'customer2')
    store_name = _call(client, owner, 'GET', STORE)['store_name']
    peer_name = _call(client, peer, 'GET', STORE)['store_name']
    dishes = {dish['name']: dish for dish in _items(client, owner, DISHES)}
    foreign = {dish['name']: dish for dish in _items(client, peer, DISHES)}
    chicken = dishes['宫保鸡丁']
    drink = dishes['酸梅汤']
    ribs = foreign['豉汁排骨']
    first = _paid_order(client, buyer, 'main-meal', [(chicken, 2, '大份 · 少辣'), (drink, 1, '少冰')])
    held = _paid_order(client, other, 'waiting-meal', [(drink, 1, '常温')])
    peer_first = _paid_order(client, buyer, 'peer-first', [(ribs, 1, '原味')])
    peer_second = _paid_order(client, other, 'peer-second', [(ribs, 1, '少盐')])
    _add(client, other, ribs, 1, '原味')
    unpaid = _checkout(client, other, 'unpaid-meal')
    assert first['total_amount'] == 6400 and peer_first['total_amount'] == peer_second['total_amount'] == 3200
    stats = _call(client, admin, 'GET', STATS)
    assert (stats['order_count'], stats['pending_count'], stats['cancelled_count']) == (5, 4, 0)
    assert stats['store_ranking'] == [] and stats['completed_order_count'] == 0
    assert _ids(_items(client, owner, BOARD)) == [held['id'], first['id']]
    assert _ids(_items(client, peer, BOARD)) == [unpaid['id'], peer_second['id'], peer_first['id']]
    assert _items(client, owner, BOARD, status='pending_pay') == []

    reminder = {'action': 'remind', 'order_id': first['id']}
    before = _snapshot(path)
    _problem(client, other, 'POST', ORDERS, reminder, 403, 'FORBIDDEN', '无权限')
    assert _items(client, owner, BOARD)[-1]['reminded'] is False
    assert _snapshot(path) == before
    events = _events(client, admin)
    reminded = _call(client, buyer, 'POST', ORDERS, reminder)
    assert reminded['reminded'] is True and reminded['order_id'] == first['id']
    assert _snapshot(path) == before
    events.append(_event(buyer, 'order.remind', 'order', first['id']))
    assert _events(client, admin) == events
    changed = {'name': '新版鸡丁', 'spec': '小份', 'price': 3800, 'on_sale': 0}
    current = _call(client, owner, 'PATCH', _url(DISHES, chicken), changed)
    assert current['price'] == 3800 and current['on_sale'] == 0
    cancelled = _call(client, other, 'POST', _url(ORDERS, unpaid) + '/cancel')
    assert cancelled['status'] == 'cancelled'

    client = factory()
    board = _items(client, owner, BOARD, status='  pending_accept  ')
    assert board == [_board_entry(held, False), _board_entry(first, True)]
    assert _items(client, owner, BOARD, status='   ') == board
    assert board[1]['items'] == [
        {'dish_name': '宫保鸡丁', 'spec': '大份 · 少辣', 'quantity': 2, 'unit_price_snapshot': 2800},
        {'dish_name': '酸梅汤', 'spec': '少冰', 'quantity': 1, 'unit_price_snapshot': 800},
    ]
    assert board[1]['address'] == '梧桐路8号 18:30送达 备注请放前台'
    assert board[1]['contact'] == '林女士 13800000001'
    assert board[1]['reminded'] is True and board[0]['reminded'] is False
    assert all(row['reminded'] is False for row in _items(client, peer, BOARD))
    assert _items(client, peer, BOARD, status='pending_accept') == [
        _board_entry(peer_second, False), _board_entry(peer_first, False),
    ]
    assert _call(client, admin, 'GET', STATS)['cancelled_count'] == 1

    for seller, order in ((owner, first), (peer, peer_first), (peer, peer_second)):
        target = _url(BOARD, order) + '/transition'
        for action, status in ((' ACCEPT ', 'accepted'), ('deliver', 'delivering'), ('complete', 'completed')):
            result = _call(client, seller, 'POST', target, {'action': action})
            assert (result['id'], result['status']) == (order['id'], status)
            assert result['items'] == order['items'] and result['total_amount'] == order['total_amount']
            assert order['id'] in _ids(_items(client, seller, BOARD, status=status))
            if order['id'] == first['id'] and status != 'completed':
                assert _call(client, owner, 'GET', SALES) == {'completed_count': 0, 'sales_amount': 0}
                assert _call(client, admin, 'GET', STATS)['store_ranking'] == []
        completed = _snapshot(path)
        events = _events(client, admin)
        _problem(client, seller, 'POST', target, {'action': 'accept'}, 400, 'STATE_INVALID',
                 '当前状态 completed 不允许执行 accept')
        assert _snapshot(path) == completed
        assert _events(client, admin) == events
        if order['id'] == peer_first['id']:
            assert _call(client, admin, 'GET', STATS)['store_ranking'] == [
                {'store_name': store_name, 'completed_count': 1, 'sales_amount': 6400},
                {'store_name': peer_name, 'completed_count': 1, 'sales_amount': 3200},
            ]

    assert _call(client, owner, 'GET', SALES) == {'completed_count': 1, 'sales_amount': 6400}
    assert _call(client, peer, 'GET', SALES) == {'completed_count': 2, 'sales_amount': 6400}
    stats = _call(client, admin, 'GET', STATS)
    assert (stats['order_count'], stats['completed_order_count'], stats['completed_sales_amount']) == (5, 3, 12800)
    assert (stats['cancelled_count'], stats['pending_count']) == (1, 1)
    assert stats['store_ranking'] == [
        {'store_name': peer_name, 'completed_count': 2, 'sales_amount': 6400},
        {'store_name': store_name, 'completed_count': 1, 'sales_amount': 6400},
    ]
    assert stats['audit_log_count'] == len(_events(client, admin))
    assert _items(client, owner, BOARD, status='pending_accept') == [_board_entry(held, False)]
    finished = _items(client, owner, BOARD, status='completed')
    assert _ids(finished) == [first['id']] and finished[0]['reminded'] is True
    assert finished[0]['items'] == board[1]['items']


def test_zero_row_writes_return_conflicts_without_success_audit(qa_client_factory):
    factory, path = qa_client_factory
    client = factory()
    admin = _login(client, 'admin')
    owner = _login(client, 'merchant1')
    buyer = _login(client, 'customer1')
    ordered = _items(client, owner, DISHES)[0]
    order = _paid_order(client, buyer, 'guarded-order', [(ordered, 1, '标准')])
    unused = _call(client, owner, 'POST', DISHES, {'name': '临时套餐', 'price': 2500})
    before = _snapshot(path)
    events = _events(client, admin)
    # 临时库中的写保护触发器让真实 SQLite 语句返回零影响行，验证事务退出和错误映射。
    with closing(db.get_connection(path)) as conn, db.transaction(conn):
        conn.execute(
            'CREATE TRIGGER qa_hold_store BEFORE UPDATE OF business_status ON merchants '
            'BEGIN SELECT RAISE(IGNORE); END'
        )
        conn.execute(
            'CREATE TRIGGER qa_hold_dish_update BEFORE UPDATE ON dishes '
            'BEGIN SELECT RAISE(IGNORE); END'
        )
        conn.execute(
            'CREATE TRIGGER qa_hold_dish_delete BEFORE DELETE ON dishes '
            'BEGIN SELECT RAISE(IGNORE); END'
        )
        conn.execute(
            'CREATE TRIGGER qa_hold_order BEFORE UPDATE OF status ON orders '
            'BEGIN SELECT RAISE(IGNORE); END'
        )
    _problem(client, owner, 'PATCH', STORE, {'business_status': 'closed'}, 404, 'NOT_FOUND', '店铺不存在')
    dish_url = _url(DISHES, unused)
    for method, body in (('PATCH', {'price': 3000}), ('DELETE', None)):
        _problem(client, owner, method, dish_url, body, 409, 'CONFLICT', '菜品状态已被其他请求变更')
    transition = _url(BOARD, order) + '/transition'
    _problem(client, owner, 'POST', transition, {'action': 'reject', 'reason': '售罄'}, 409, 'CONFLICT',
             '订单状态已被其他请求变更')
    assert _snapshot(path) == before
    assert _events(client, admin) == events
    assert _items(client, owner, BOARD) == [_board_entry(order, False)]
    assert _items(client, owner, DISHES)[-1] == unused
    assert _call(client, owner, 'GET', STORE)['business_status'] == 'open'
    assert before['payments'][0]['status'] == 'success'
