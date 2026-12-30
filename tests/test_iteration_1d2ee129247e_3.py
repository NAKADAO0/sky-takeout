from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

from app.db import get_connection, transaction


CART = '/api/v1/cart'
ITEMS = '/api/v1/cart/items'
STORES = '/api/v1/stores'
CATEGORIES = '/api/v1/categories'
DISHES = '/api/v1/merchant/dishes'
CROSS_STORE = '购物车仅支持单店订单，请先清空其他店铺条目'
STALE_CART = '购物车已变更，请刷新后重新确认'
INVALID_FLAVOR = '菜品规格或口味不可用'
INVALID_FIELDS = '购物车条目字段不完整或包含非法字段'
INVALID_ARRAYS = 'expected 必须为数组，items 必须为非空数组'
CONFIRM_REQUIRED = '切换店铺须明确确认并提供非空的原购物车快照'
ERROR_CODES = {
    400: 'VALIDATION_ERROR',
    401: 'UNAUTHORIZED',
    403: 'FORBIDDEN',
    404: 'NOT_FOUND',
    409: 'CONFLICT',
}


def _headers(client, username='customer1'):
    try:
        from conftest import auth_header, login
    except ModuleNotFoundError as exc:
        if exc.name != 'conftest':
            raise
        from tests.conftest import auth_header, login
    return auth_header(login(client, username))


def _ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def _error(response, status, message):
    assert response.status_code == status, response.text
    assert response.json() == {'detail': {'code': ERROR_CODES[status], 'detail': message}}


def _cart(client, headers):
    return _ok(client.get(CART, headers=headers))['items']


def _stores(client, keyword=None):
    params = {} if keyword is None else {'q': keyword}
    return _ok(client.get(STORES, params=params))['items']


def _menu(client, store_id):
    return _ok(client.get(f'{STORES}/{store_id}/menu'))


def _dish(client, store_id, name, quantity=1, spec=None):
    dish, = [row for row in _menu(client, store_id)['items'] if row['name'] == name]
    return {
        'store_id': store_id,
        'dish_id': dish['id'],
        'dish_name': name,
        'quantity': quantity,
        'spec': dish['spec'] if spec is None else spec,
        'price': dish['price'],
    }


def _edit_dish(client, merchant, item, **changes):
    url = DISHES + '/' + str(item['dish_id'])
    return _ok(client.patch(url, headers=merchant, json=changes))


def _primary(item):
    return {key: item[key] for key in ('store_id', 'dish_id', 'spec', 'quantity')}


def _targets(snapshot):
    return [{key: value for key, value in row.items() if key != 'id'} for row in snapshot]


def _plan(expected, targets, confirm=False):
    return {
        **_primary(targets[0]),
        'action': 'install',
        'confirm_switch': confirm,
        'expected': expected,
        'items': targets,
    }


def _add(client, headers, item, **changes):
    return _ok(client.post(ITEMS, headers=headers, json={**_primary(item), **changes}))


def _switch_url(snapshot):
    return ITEMS + '/' + str(snapshot[0]['id']) + '?switch=1'


def _reject(client, headers, before, message, status=400, *, delete=None, **body):
    if delete is None:
        response = client.post(ITEMS, headers=headers, **body)
    else:
        response = client.request('DELETE', delete, headers=headers, **body)
    _error(response, status, message)
    assert _cart(client, headers) == before


def _saved(client, headers, result, wanted, primary=0):
    rows = _cart(client, headers)
    assert _targets(rows) == wanted
    ids = [row['id'] for row in rows]
    assert ids == sorted(set(ids)) and ids[0] > 0
    assert result == {'id': ids[primary], **_primary(wanted[primary]), 'items': rows}
    return rows


def _switched(client, headers, response, old, targets):
    body = _ok(response)
    assert set(body) == {'id', 'deleted', 'installed'}
    assert body['id'] == old[0]['id'] and body['deleted'] is True
    saved = _saved(client, headers, body['installed'], targets)
    assert {row['id'] for row in old}.isdisjoint(row['id'] for row in saved)
    return saved


def _stored_cart(conn):
    rows = conn.execute(
        'SELECT id, user_id, store_id, dish_id, spec, quantity, created_at FROM cart_items ORDER BY id'
    )
    return [tuple(row) for row in rows]


def test_quantity_modes_validation_and_ordinary_deletion(qa_client):
    client = qa_client
    auth = _headers(client)
    user_id = _ok(client.get('/api/v1/auth/me', headers=auth))['id']
    dish = _dish(client, 1, '宫保鸡丁')
    basic = {'dish_id': dish['dish_id'], 'quantity': 1}
    _error(client.post(ITEMS, json=basic), 401, 'UNAUTHORIZED')
    assert _cart(client, auth) == []
    first = _ok(client.post(ITEMS, headers=auth, json=basic))
    assert first['id'] > 0
    assert first == {**_primary(dish), 'id': first['id'], 'user_id': user_id}
    assert _add(client, auth, dish, quantity=98, spec='  standard  ') == dict(first, quantity=99)
    variant = dict(dish, spec='规' * 64, quantity=2)
    second = _add(client, auth, variant, if_absent=True)
    assert second == {**_primary(variant), 'id': second['id'], 'user_id': user_id}
    assert second['id'] != first['id']
    before = [dict(dish, id=first['id'], quantity=99), dict(variant, id=second['id'])]
    assert _cart(client, auth) == before
    _reject(client, auth, before, '单菜品最多 99 份', json=basic)
    _reject(client, auth, before, '购物车中已存在该菜品规格', 409, json=dict(basic, if_absent=True))
    missing = dict(basic, spec='未选择的规格', replace=True)
    _reject(client, auth, before, '购物车中不存在该菜品规格', json=missing)
    for raw, message in (
        (b'{', '请求体必须为有效 JSON'),
        (b'\xff', '请求体必须为有效 JSON'),
        (b'null', '请求体必须为对象'),
        (b'[]', '请求体必须为对象'),
        (br'{"dish_id":1,"quantity":1,"spec":"\ud800"}', '规格参数非法'),
    ):
        _reject(client, auth, before, message, content=raw)
    for field, values, message in (
        ('dish_id', (True, 0, -1, 1 << 63, '1'), '菜品参数非法'),
        ('store_id', (False, 0, -1, 1 << 63, 1.0), '店铺参数非法'),
        ('quantity', (True, 0, -1, 100, 1.0, '1', None), '数量必须在 1~99 之间'),
        ('spec', (None, 1, '', ' 　', '规' * 65), '规格参数非法'),
        ('replace', (1, 'true', None), 'replace 必须为布尔值'),
        ('if_absent', (0, 'false', None), 'if_absent 必须为布尔值'),
    ):
        for value in values:
            _reject(client, auth, before, message, json={**basic, field: value})
    flags = dict(basic, replace=True, if_absent=True)
    _reject(client, auth, before, 'replace 和 if_absent 不能同时为 true', json=flags)
    _reject(client, auth, before, '菜品不存在', json=dict(basic, dish_id=(1 << 63) - 1))
    _reject(client, auth, before, '菜品不属于指定店铺', json=dict(basic, store_id=2))
    for quantity in (1, 1, 99, 3):
        changed = _add(client, auth, dish, replace=True, quantity=quantity, spec=' standard ')
        assert changed == dict(first, quantity=quantity)
        assert _cart(client, auth) == [dict(before[0], quantity=quantity), before[1]]
    current = _cart(client, auth)
    for item_id in (0, -1, 1 << 63, -(1 << 63) - 1):
        _reject(client, auth, current, '购物车条目不存在', 404, delete=f'{ITEMS}/{item_id}')
    url = ITEMS + '/' + str(first['id'])
    assert _ok(client.delete(url, headers=auth)) == {'id': first['id'], 'deleted': True}
    assert _cart(client, auth) == [before[1]]
    _reject(client, auth, [before[1]], '购物车条目不存在', 404, delete=url)


def test_switch_requires_explicit_intent_complete_snapshot_and_valid_primary(qa_client_factory):
    factory, db_path = qa_client_factory
    client = factory()
    auth = _headers(client)
    old = [_dish(client, 1, '宫保鸡丁', 2), _dish(client, 1, '酸梅汤', 3)]
    result = _ok(client.post(ITEMS, headers=auth, json=_plan([], old)))
    before = _saved(client, auth, result, old)
    assert len(before) == 2
    target = _dish(client, 2, '白切鸡')
    plan = _plan(before, [target], True)
    anchor = before[0]['id']
    plain = f'{ITEMS}/{anchor}'
    switch = _switch_url(before)
    with closing(get_connection(db_path)) as conn:
        original = _stored_cart(conn)
        for query in ('?switch=', '?switch=0', '?switch=true', '?switch=1&switch=1', '?switch=1&switch=0'):
            _reject(client, auth, before, 'switch 只能指定一次且值必须为 1', delete=plain + query)
        for query in (
            '?action=install',
            '?action=delete&action=install',
            '?expected=[]',
            '?items=x',
            '?confirm_switch=0',
        ):
            _reject(client, auth, before, '整车切换必须指定 switch=1', delete=plain + query)
        for body in (
            plan, {'action': 'install'}, {'switch': 1}, {'confirm_switch': False}, {'expected': []},
            {'items': []}, {'store_id': 2}, {'dish_id': target['dish_id']}, {'quantity': 1}, {'price': 1},
        ):
            _reject(client, auth, before, '整车切换必须指定 switch=1', delete=plain, json=body)
        for raw in (b'', b'{', b'\xff'):
            _reject(client, auth, before, '请求体必须为有效 JSON', delete=switch, content=raw)
        _reject(client, auth, before, '请求体必须为有效 JSON', delete=plain, content=b'{')
        _reject(client, auth, before, '请求体必须为对象', delete=switch, json=[])
        _reject(client, auth, before, '整车安装必须指定 action=install', delete=switch, json={})
        cases = [
            ({'action': 'add'}, '整车安装必须指定 action=install'),
            ({'replace': True}, 'install 不能与 replace 或 if_absent 同时使用'),
            ({'if_absent': True}, 'install 不能与 replace 或 if_absent 同时使用'),
            ({'expected': None}, INVALID_ARRAYS),
            ({'items': {}}, INVALID_ARRAYS),
            ({'items': []}, INVALID_ARRAYS),
            ({'confirm_switch': 1}, 'confirm_switch 必须为布尔值'),
            ({'confirm_switch': 'true'}, 'confirm_switch 必须为布尔值'),
            ({'confirm_switch': False}, CONFIRM_REQUIRED),
            ({'expected': []}, CONFIRM_REQUIRED),
            ({'expected': [old[0]]}, INVALID_FIELDS),
            ({'expected': [None]}, INVALID_FIELDS),
            ({'items': [dict(target, id=anchor)]}, INVALID_FIELDS),
            ({'items': [target, 1]}, INVALID_FIELDS),
            ({'items': [dict(target, store_id=None)]}, '店铺或菜名参数非法'),
            ({'items': [dict(target, dish_name='  ')]}, '店铺或菜名参数非法'),
            ({'items': [dict(target, dish_name=9)]}, '店铺或菜名参数非法'),
            ({'items': [dict(target, price=0)]}, '菜品价格必须为正整数分'),
            ({'items': [dict(target, price=True)]}, '菜品价格必须为正整数分'),
            ({'items': [dict(target, price=1 << 63)]}, '菜品价格必须为正整数分'),
            ({'expected': [dict(before[0], id=True)]}, '购物车条目编号非法'),
            ({'expected': [dict(before[0], id=1 << 63)]}, '购物车条目编号非法'),
            ({'items': [target, dict(target, quantity=100)]}, '数量必须在 1~99 之间'),
            ({'items': [target, old[0]]}, '目标购物车只能包含一家店铺'),
            ({'quantity': True}, '数量必须在 1~99 之间'),
        ]
        for field, value in (('store_id', 1), ('dish_id', old[0]['dish_id']), ('spec', '大份'), ('quantity', 2)):
            cases.append(({field: value}, '顶层主项必须与目标购物车第一项一致'))
        for changes, message in cases:
            _reject(client, auth, before, message, delete=switch, json={**plan, **changes})
            assert _stored_cart(conn) == original
        for field in ('expected', 'items', 'confirm_switch', 'action'):
            incomplete = {key: value for key, value in plan.items() if key != field}
            messages = {
                'expected': INVALID_ARRAYS,
                'items': INVALID_ARRAYS,
                'confirm_switch': 'confirm_switch 必须为布尔值',
                'action': '整车安装必须指定 action=install',
            }
            _reject(client, auth, before, messages[field], delete=switch, json=incomplete)
        reversed_plan = dict(plan, expected=before[::-1])
        _reject(client, auth, before, '切换条目与原购物车快照首项不符', 409, delete=switch, json=reversed_plan)
        for stale in (
            before[:1],
            [before[0], before[0]],
            [before[0], dict(before[1], quantity=4)],
            [dict(before[0], price=1), before[1]],
            [dict(before[0], dish_name='旧名称'), before[1]],
            [before[0], dict(before[1], spec='旧规格')],
        ):
            _reject(client, auth, before, STALE_CART, 409, delete=switch, json=dict(plan, expected=stale))
        same = _plan(before, old, True)
        message = '切换店铺需要有效的原购物车条目和不同的目标店铺'
        _reject(client, auth, before, message, 409, delete=switch, json=same)
        for flags in ({}, {'replace': True}, {'if_absent': True}):
            payload = {**_primary(target), **flags, 'confirm_switch': True, 'expected': before}
            _reject(client, auth, before, CROSS_STORE, 409, json=payload)
        for payload in (plan, dict(plan, confirm_switch=False), dict(plan, switch_item_id=anchor, switch=1)):
            _reject(client, auth, before, CROSS_STORE, 409, json=payload)
        response = client.post(ITEMS + '?switch=1', headers=auth, json=plan)
        _error(response, 409, CROSS_STORE)
        assert _stored_cart(conn) == original
    assert _cart(client, auth) == before


def test_install_preserves_existing_rows_and_rechecks_flavors(qa_client):
    client = qa_client
    auth = _headers(client)
    merchant = _headers(client, 'merchant1')
    meal = _dish(client, 1, '宫保鸡丁', 2, '大份')
    drink = _dish(client, 1, '酸梅汤', 1, '瓶装 · 500毫升')
    meal_data = _edit_dish(client, merchant, meal, spec=meal['spec'])
    drink_data = _edit_dish(client, merchant, drink, spec=drink['spec'])
    savory = dict(meal, spec='大份 · 不要葱', quantity=3)
    cold = dict(drink, spec='瓶装 · 500毫升 · 去冰', quantity=4)
    dessert = _dish(client, 1, '红糖糍粑', 2, 'standard · 少糖')
    extra = _dish(client, 1, '水煮牛肉', 1, 'standard · 免辣')
    for invalid in (
        dict(meal, spec='家庭份'),
        dict(meal, spec='家庭份 · 少盐'),
        dict(meal, spec='大份 · 无糖'),
        dict(meal, spec='大份 · 少辣 · 少盐'),
        dict(drink, spec='瓶装 · 500毫升 · 免辣'),
        dict(drink, spec='瓶装 · 去冰'),
        dict(dessert, spec='standard · 不要葱'),
    ):
        _reject(client, auth, [], INVALID_FLAVOR, json=_plan([], [extra, invalid]))
    duplicate = _plan([], [meal, dict(meal, spec=' 大份 ', quantity=5)])
    _reject(client, auth, [], '目标购物车存在重复菜品规格', json=duplicate)
    initial = [meal, savory, drink, cold]
    request = _plan([], [dict(meal, spec=' 大份 '), savory, drink, cold])
    reply = _ok(client.post(ITEMS, headers=auth, json=request))
    original = _saved(client, auth, reply, initial)
    assert original[0]['spec'] == '大份'
    assert original[2]['spec'] == '瓶装 · 500毫升'
    _reject(client, auth, original, STALE_CART, 409, json=request)
    legacy = dict(meal, spec='家庭份', quantity=5)
    added = _add(client, auth, legacy, if_absent=True)
    before = _cart(client, auth)
    assert before == original + [dict(legacy, id=added['id'])]
    retained = initial + [legacy]
    _reject(client, auth, before, '购物车中已存在这些条目', 409, json=_plan(before, retained))
    for targets in (
        initial + [dessert],
        [dict(meal, quantity=1), *retained[1:], dessert],
        [*retained[:-1], dict(legacy, quantity=6), dessert],
    ):
        message = '同店恢复不能移除或覆盖已有购物车条目'
        _reject(client, auth, before, message, 409, json=_plan(before, targets))
    request = _plan(before[::-1], [legacy, *initial, dessert])
    reply = _ok(client.post(ITEMS, headers=auth, json=request))
    saved = _saved(client, auth, reply, retained + [dessert], primary=4)
    assert saved[:-1] == before
    assert reply['id'] == added['id']
    _reject(client, auth, saved, STALE_CART, 409, json=request)
    next_plan = _plan(saved, [extra, *retained, dessert])
    for changes in (
        {'category_id': drink_data['category_id']},
        {'category_id': meal_data['category_id'], 'spec': '中份'},
    ):
        _edit_dish(client, merchant, meal, **changes)
        _reject(client, auth, saved, INVALID_FLAVOR, json=next_plan)
    _edit_dish(client, merchant, meal, spec='大份')
    reply = _ok(client.post(ITEMS, headers=auth, json=next_plan))
    final = _saved(client, auth, reply, retained + [dessert, extra], primary=len(saved))
    assert final[:-1] == saved
    assert reply['id'] == final[-1]['id']


def test_confirmed_switch_is_atomic_owned_and_restores_legacy_specs(qa_client_factory):
    factory, db_path = qa_client_factory
    client = factory()
    owner = _headers(client)
    peer = _headers(client, 'customer2')
    merchant = _headers(client, 'merchant1')
    default = _dish(client, 1, '宫保鸡丁', 2)
    custom = _dish(client, 1, '麻婆豆腐', 3, '招牌·双人份')
    _edit_dish(client, merchant, default, spec='大份')
    basic = {'dish_id': default['dish_id'], 'quantity': 2}
    first = _ok(client.post(ITEMS, headers=owner, json=basic))
    second = _add(client, owner, custom)
    peer_item = _add(client, peer, default, quantity=8)
    original = _cart(client, owner)
    assert original == [dict(default, id=first['id']), dict(custom, id=second['id'])]
    assert first['spec'] == 'standard'
    independent = [dict(default, id=peer_item['id'], quantity=8)]
    assert _cart(client, peer) == independent
    chicken = _dish(client, 2, '白切鸡', 2)
    milk = _dish(client, 2, '双皮奶', 1, 'standard · 无糖')
    plans = [
        _plan(original, [chicken, milk], True),
        _plan(original, [dict(milk, quantity=5), dict(chicken, spec='standard · 少盐')], True),
    ]
    switch = _switch_url(original)
    plain = ITEMS + '/' + str(first['id'])
    _error(client.request('DELETE', switch, json=plans[0]), 401, 'UNAUTHORIZED')
    with closing(get_connection(db_path)) as conn:
        stored = _stored_cart(conn)
        _reject(client, peer, independent, '无权删除他人购物车条目', 403, delete=plain)
        _reject(client, peer, independent, '无权删除他人购物车条目', 403, delete=switch, json=plans[0])
        logs = conn.execute(
            'SELECT actor_user_id, actor_role, action, target_type, target_id, result '
            'FROM audit_logs WHERE action = ? ORDER BY id', ('cart.delete',)
        )
        audit = (peer_item['user_id'], 'customer', 'cart.delete', 'cart_item', str(first['id']), 'denied')
        assert [tuple(row) for row in logs] == [audit, audit]
        assert _stored_cart(conn) == stored
        for changed in (dict(chicken, dish_name='旧白切鸡'), dict(chicken, price=chicken['price'] + 1)):
            bad = _plan(original, [milk, changed], True)
            _reject(client, owner, original, '菜名或价格已变更，请重新确认', delete=switch, json=bad)
        missing = dict(chicken, dish_id=default['dish_id'])
        bad = _plan(original, [milk, missing], True)
        _reject(client, owner, original, '菜品不存在', delete=switch, json=bad)
        duplicate = _plan(original, [chicken, dict(chicken, spec=' standard ')], True)
        _reject(client, owner, original, '目标购物车存在重复菜品规格', delete=switch, json=duplicate)
        invalid = _plan(original, [chicken, dict(milk, spec='standard · 少辣')], True)
        _reject(client, owner, original, INVALID_FLAVOR, delete=switch, json=invalid)
        assert _stored_cart(conn) == stored
    barrier = Barrier(2, timeout=5)

    def submit_switch(payload):
        barrier.wait()
        return client.request('DELETE', switch, headers=owner, json=payload)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(submit_switch, plan) for plan in plans]
        responses = [future.result(timeout=15) for future in futures]
    statuses = [response.status_code for response in responses]
    assert sorted(statuses) == [200, 409]
    winner = statuses.index(200)
    _error(responses[1 - winner], 409, STALE_CART)
    current = _switched(client, owner, responses[winner], original, plans[winner]['items'])
    assert _cart(client, peer) == independent
    _reject(client, owner, current, STALE_CART, 409, delete=switch, json=plans[winner])
    reopened = factory()
    assert _cart(reopened, owner) == current
    assert _cart(reopened, peer) == independent
    back = _switch_url(current[::-1])
    invalid = _plan(current[::-1], [dict(default, spec='家庭份'), custom], True)
    _reject(reopened, owner, current, INVALID_FLAVOR, delete=back, json=invalid)
    draft = _targets(original)
    restore = _plan(current[::-1], draft, True)
    _edit_dish(reopened, merchant, custom, price=custom['price'] + 10)
    _reject(reopened, owner, current, '菜名或价格已变更，请重新确认', delete=back, json=restore)
    _edit_dish(reopened, merchant, custom, price=custom['price'])
    response = reopened.request('DELETE', back, headers=owner, json=restore)
    restored = _switched(reopened, owner, response, current[::-1], draft)
    assert [row['spec'] for row in restored] == ['standard', '招牌·双人份']
    assert _cart(client, owner) == restored
    assert _cart(client, peer) == independent
    _reject(client, owner, restored, STALE_CART, 409, delete=back, json=restore)


def test_switch_rolls_back_partial_inserts_on_database_conflict(qa_client_factory):
    factory, db_path = qa_client_factory
    client = factory()
    auth = _headers(client)
    source = [_dish(client, 1, '水煮牛肉', 3), _dish(client, 1, '酸梅汤', 2)]
    installed = _ok(client.post(ITEMS, headers=auth, json=_plan([], source)))
    before = _saved(client, auth, installed, source)
    chicken = _dish(client, 2, '白切鸡')
    alternate = dict(chicken, spec='standard · 免辣', quantity=2)
    switch = _switch_url(before)
    with closing(get_connection(db_path)) as conn:
        # 私有临时库的真实唯一约束使第二种规格写入时冲突，检验删除和首次插入共同回滚。
        with transaction(conn):
            conn.execute('CREATE UNIQUE INDEX qa_cart_dish ON cart_items(user_id, store_id, dish_id)')
        original = _stored_cart(conn)
        request = _plan(before, [chicken, alternate], True)
        _reject(client, auth, before, '购物车写入冲突，请刷新后重试', 409, delete=switch, json=request)
        assert _stored_cart(conn) == original
        variant = dict(source[0], spec='standard · 少辣')
        response = client.post(ITEMS, headers=auth, json=_primary(variant))
        assert response.status_code == 409
        detail = response.json()['detail']
        assert detail['code'] == 'CONFLICT'
        assert detail['detail'].startswith('购物车写入冲突: ')
        assert _stored_cart(conn) == original
        repeated = _plan(before, [*source, variant])
        response = client.post(ITEMS, headers=auth, json=repeated)
        assert response.status_code == 409
        assert response.json()['detail']['code'] == 'CONFLICT'
        assert _stored_cart(conn) == original
    reopened = factory()
    assert _cart(reopened, auth) == before
    targets = [chicken, _dish(reopened, 2, '双皮奶', 4)]
    response = reopened.request('DELETE', switch, headers=auth, json=_plan(before, targets, True))
    saved = _switched(reopened, auth, response, before, targets)
    assert _cart(client, auth) == saved
    assert {row['store_id'] for row in saved} == {2}


def test_mixed_historical_cart_cannot_be_silently_overwritten(qa_client_factory):
    factory, db_path = qa_client_factory
    client = factory()
    auth = _headers(client)
    first = _dish(client, 1, '麻婆豆腐', 3)
    second = _dish(client, 2, '白切鸡', 2)
    created = _add(client, auth, first)
    with closing(get_connection(db_path)) as conn:
        # 构造历史混店数据，完整快照也不能授权静默丢弃其中一家店的条目。
        with transaction(conn):
            cursor = conn.execute(
                'INSERT INTO cart_items (user_id, store_id, dish_id, spec, quantity) VALUES (?, ?, ?, ?, ?)',
                (created['user_id'], second['store_id'], second['dish_id'], second['spec'], second['quantity']),
            )
            second_id = cursor.lastrowid
        mixed = _cart(client, auth)
        assert mixed == [dict(first, id=created['id']), dict(second, id=second_id)]
        raw = _stored_cart(conn)
        message = '当前购物车包含多个店铺，请先核对'
        _reject(client, auth, mixed, message, 409, json=_plan(mixed, [first]))
        plan = _plan(mixed, [second], True)
        _reject(client, auth, mixed, message, 409, delete=_switch_url(mixed), json=plan)
        assert _stored_cart(conn) == raw
    removed = _ok(client.delete(f'{ITEMS}/{second_id}', headers=auth))
    assert removed == {'id': second_id, 'deleted': True}
    assert _cart(client, auth) == mixed[:1]


def test_store_visibility_availability_and_category_changes_block_cart_writes(qa_client):
    client = qa_client
    auth = _headers(client)
    peer = _headers(client, 'customer2')
    merchant = _headers(client, 'merchant1')
    pending_owner = _headers(client, 'merchant3')
    admin = _headers(client, 'admin')
    pending, = _ok(client.get(DISHES, headers=pending_owner))['items']
    assert pending['name'] == '招牌炒饭'
    assert _stores(client, '待审小铺') == []
    for store_id in (3, 999999):
        for suffix in ('', '/menu'):
            _error(client.get(f'{STORES}/{store_id}{suffix}'), 404, '店铺不存在')
    pending_add = {'dish_id': pending['id'], 'quantity': 1}
    _reject(client, auth, [], '店铺尚未通过审核', json=pending_add)
    _ok(client.post('/api/v1/admin/merchants/3/review', headers=admin, json={'action': 'approve'}))
    visible, = _stores(client, '待审小铺')
    assert visible['dish_names'] == ['招牌炒饭'] and visible['sales_count'] == 0
    hot = _dish(client, 1, '夫妻肺片', 2)
    drink = _dish(client, 1, '酸梅汤')
    foreign = _dish(client, 2, '白切鸡', 3)
    old = _add(client, auth, hot)
    other = _add(client, peer, foreign)
    before = [dict(hot, id=old['id'])]
    independent = [dict(foreign, id=other['id'])]
    same_plan = _plan(before, [drink, hot])
    switch_plan = _plan(independent, [drink, hot], True)

    def verify_blocked(message):
        for options in ({}, {'replace': True}, {'if_absent': True}):
            body = {**_primary(hot), **options, 'quantity': 1}
            _reject(client, auth, before, message, json=body)
        _reject(client, auth, before, message, json=same_plan)
        url = _switch_url(independent)
        _reject(client, peer, independent, message, delete=url, json=switch_plan)

    toggle = '/api/v1/admin/merchants/1/toggle'
    _ok(client.post(toggle, headers=admin, json={'target_enabled': 0}))
    assert _stores(client, '川味人家') == []
    for suffix in ('', '/menu'):
        _error(client.get(f'{STORES}/1{suffix}'), 404, '店铺不存在')
    verify_blocked('店铺已停用')
    _ok(client.post(toggle, headers=admin, json={'target_enabled': 1}))
    shop = '/api/v1/merchant/store'
    _ok(client.patch(shop, headers=merchant, json={'business_status': 'closed'}))
    detail = _ok(client.get(STORES + '/1'))
    assert detail['business_status'] == 'closed'
    listing, = _stores(client, '川味人家')
    assert listing['business_status'] == 'closed' and '夫妻肺片' in listing['dish_names']
    assert any(row['id'] == hot['dish_id'] for row in _menu(client, 1)['items'])
    verify_blocked('店铺当前未营业')
    _ok(client.patch(shop, headers=merchant, json={'business_status': 'open'}))
    categories = _ok(client.get(CATEGORIES))['items']
    heat, = [row for row in categories if row['name'] == '热销']
    category_url = '/api/v1/admin/categories/' + str(heat['id'])
    _ok(client.patch(category_url, headers=admin, json={'enabled': 0}))
    assert _ok(client.get(CATEGORIES))['items'] == [row for row in categories if row != heat]
    menu = _menu(client, 1)
    assert all(row['category_id'] != heat['id'] for row in menu['items'])
    assert all(group['category_id'] != heat['id'] for group in menu['categories'])
    assert '夫妻肺片' not in _stores(client, '川味人家')[0]['dish_names']
    assert _menu(client, 3) == {'items': [], 'categories': []}
    empty, = _stores(client, '待审小铺')
    assert empty == dict(visible, dish_names=[])
    verify_blocked('菜品所属分类已停用')
    _ok(client.patch(category_url, headers=admin, json={'status': 'enabled'}))
    assert _ok(client.get(CATEGORIES))['items'] == categories
    assert _stores(client, '待审小铺') == [visible]
    _edit_dish(client, merchant, hot, on_sale=0)
    assert '夫妻肺片' not in _stores(client, '川味人家')[0]['dish_names']
    assert all(row['id'] != hot['dish_id'] for row in _menu(client, 1)['items'])
    verify_blocked('菜品已下架')
    _edit_dish(client, merchant, hot, on_sale=1)
    installed = _ok(client.post(ITEMS, headers=auth, json=same_plan))
    final = _saved(client, auth, installed, [hot, drink], primary=1)
    assert final[0] == before[0]
    assert _cart(client, peer) == independent


def _place_order(client, buyer, merchant, lines, key, outcome):
    _ok(client.post(ITEMS, headers=buyer, json=_plan([], lines)))
    payload = {'address': '测试园区一号楼', 'contact': '13800000000', 'idempotency_key': key}
    order = _ok(client.post('/api/v1/orders', headers=buyer, json=payload))
    assert _cart(client, buyer) == []
    order_id = order['id']
    url = f'/api/v1/orders/{order_id}'
    if outcome == 'cancelled':
        cancelled = _ok(client.post(url + '/cancel', headers=buyer))
        assert cancelled['status'] == 'cancelled'
        return
    paid = _ok(client.post(url + '/pay', headers=buyer, json={'result': 'success'}))
    assert paid['status'] == 'pending_accept'
    if outcome == 'completed':
        transition = f'/api/v1/merchant/orders/{order_id}/transition'
        for action in ('accept', 'deliver', 'complete'):
            result = _ok(client.post(transition, headers=merchant, json={'action': action}))
        assert result['status'] == 'completed'


def test_public_catalog_groups_names_and_counts_only_completed_orders(qa_client):
    client = qa_client
    initial = _stores(client)
    assert [store['id'] for store in initial] == [1, 2, 4, 5, 6, 7, 8, 9]
    assert all(store['enabled'] == 1 and store['review_status'] == 'approved' for store in initial)
    assert all(type(store['sales_count']) is int and store['sales_count'] == 0 for store in initial)
    assert sum(len(store['dish_names']) for store in initial) == 38
    assert initial[0]['dish_names'] == ['宫保鸡丁', '麻婆豆腐', '酸梅汤', '水煮牛肉', '夫妻肺片', '红糖糍粑']
    assert initial[1]['dish_names'] == ['白切鸡', '豉汁排骨', '水晶虾饺', '干炒牛河', '双皮奶']
    assert _stores(client, '  小馆  ') == [initial[1], initial[2]]
    assert _stores(client, '   ') == initial
    for keyword in ('宫保鸡丁', '%', '_', '不存在的小店'):
        assert _stores(client, keyword) == []
    categories = _ok(client.get(CATEGORIES))['items']
    assert categories == sorted(categories, key=lambda row: (row['sort'], row['id']))
    assert all(row['status'] == 'enabled' and row['enabled'] == 1 for row in categories)
    menu = _menu(client, 1)
    groups = menu['categories']
    assert [group['category_name'] for group in groups] == ['热销', '川菜', '饮品', '甜品']
    assert [[row['name'] for row in group['items']] for group in groups] == [
        ['夫妻肺片'], ['宫保鸡丁', '麻婆豆腐', '水煮牛肉'], ['酸梅汤'], ['红糖糍粑'],
    ]
    assert [row for group in groups for row in group['items']] == menu['items']
    for group in groups:
        assert all(row['category_id'] == group['category_id'] for row in group['items'])
        assert all(row['category_name'] == group['category_name'] for row in group['items'])
        assert all(type(row['price']) is int and row['price'] > 0 for row in group['items'])
    assert '冻柠茶' not in [row['name'] for row in _menu(client, 2)['items']]
    buyer = _headers(client)
    first_owner = _headers(client, 'merchant1')
    second_owner = _headers(client, 'merchant2')
    meal = _dish(client, 1, '宫保鸡丁', 5)
    drink = _dish(client, 1, '酸梅汤', 3)
    chicken = _dish(client, 2, '白切鸡', 4)
    _place_order(client, buyer, first_owner, [meal, drink], 'catalog-complete-a', 'completed')
    assert _stores(client, '川味人家') == [dict(initial[0], sales_count=1)]
    _place_order(client, buyer, first_owner, [drink], 'catalog-complete-b', 'completed')
    _place_order(client, buyer, first_owner, [meal], 'catalog-cancelled', 'cancelled')
    _place_order(client, buyer, first_owner, [meal, drink], 'catalog-waiting', 'pending_accept')
    _place_order(client, buyer, second_owner, [chicken], 'catalog-other', 'completed')
    expected = [dict(initial[0], sales_count=2), dict(initial[1], sales_count=1), *initial[2:]]
    assert _stores(client) == expected
    assert _stores(client, ' 小馆 ') == [expected[1], expected[2]]
    category_id = next(row['category_id'] for row in menu['items'] if row['id'] == meal['dish_id'])
    variant = {'name': '宫保鸡丁', 'spec': '小份', 'price': 1500, 'category_id': category_id}
    created = _ok(client.post(DISHES, headers=first_owner, json=variant))
    assert _stores(client) == expected
    matching = [row for row in _menu(client, 1)['items'] if row['name'] == '宫保鸡丁']
    assert [(row['spec'], row['price']) for row in matching] == [('standard', 2800), ('小份', 1500)]
    _edit_dish(client, first_owner, meal, on_sale=0)
    active = _stores(client, '川味人家')[0]
    assert active['dish_names'] == initial[0]['dish_names'][1:] + ['宫保鸡丁']
    assert active['sales_count'] == 2
    matching = [row for row in _menu(client, 1)['items'] if row['name'] == '宫保鸡丁']
    assert [row['id'] for row in matching] == [created['id']]
    _ok(client.patch('/api/v1/merchant/store', headers=first_owner, json={'business_status': 'closed'}))
    assert _stores(client, '川味人家') == [dict(active, business_status='closed')]
    assert _stores(client, '粤鲜小馆') == [expected[1]]
