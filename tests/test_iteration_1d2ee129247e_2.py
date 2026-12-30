import sqlite3
from contextlib import closing

import pytest

from app import db
from app.audit import write_audit_log
from app.order_service import create_order


_ORIGINAL_IDS = (1, 2, 3, 7, 8, 9, 13)
_STAMP = '2024-02-29T23:58:30+08:00'
_INSERT_DISH = (
    'INSERT INTO dishes (id, store_id, category_id, name, price, description, spec, on_sale, '
    'created_at, updated_at) VALUES (:id, :store_id, :category_id, :name, :price, :description, '
    ':spec, :on_sale, :created_at, :updated_at)'
)
_INSERT_CART = (
    'INSERT INTO cart_items (user_id, store_id, dish_id, spec, quantity) VALUES (?, 1, 1, ?, ?)'
)
_INSERT_PAYMENT = (
    'INSERT INTO payments (order_id, user_id, amount, payment_no, idempotency_key, result, status, '
    "created_at, updated_at) VALUES (?, 2, 2800, ?, ?, 'success', 'success', ?, ?)"
)


def _rows(conn, sql, params=()):
    return [tuple(row) for row in conn.execute(sql, params)]


def _menu(conn):
    return {row['id']: dict(row) for row in conn.execute('SELECT * FROM dishes ORDER BY id')}


def _dish_data(row):
    return (
        row['store_id'], row['category_id'], row['name'], row['spec'], row['price'],
        row['description'], row['on_sale'],
    )


def _flags(conn):
    return {row[0] for row in conn.execute('SELECT name FROM wp3_seed_state')}


def _visible_counts(conn):
    return _rows(
        conn,
        'SELECT COUNT(DISTINCT m.id), COUNT(c.id) FROM merchants m '
        'LEFT JOIN dishes d ON d.store_id = m.id AND d.on_sale = 1 '
        'LEFT JOIN categories c ON c.id = d.category_id AND c.enabled = 1 '
        "AND c.status = 'enabled' WHERE m.review_status = 'approved' AND m.enabled = 1",
    )[0]


def _restore_dishes(conn, catalog, layout):
    conn.executemany(
        _INSERT_DISH,
        [dict(catalog[source_id], id=old_id) for old_id, source_id in layout],
    )


def _legacy_menu(conn, *, three_stores=False):
    catalog = _menu(conn)
    conn.execute('DROP TABLE dishes')
    conn.execute("DELETE FROM wp3_seed_state WHERE name = 'dishes_v1_2'")
    if three_stores:
        users = _rows(conn, 'SELECT * FROM users WHERE id <= 6 ORDER BY id')
        stores = _rows(conn, 'SELECT * FROM merchants WHERE id <= 3 ORDER BY id')
        categories = _rows(conn, 'SELECT * FROM categories WHERE sort <= 40 ORDER BY id')
        conn.execute('DROP TABLE merchants')
        conn.execute('DROP TABLE users')
        conn.execute('DROP TABLE categories')
        conn.execute("DELETE FROM wp3_seed_state WHERE name GLOB 'owner:*'")
    db.init_schema(conn)
    if three_stores:
        conn.executemany('INSERT INTO users VALUES (?, ?, ?, ?, ?, ?, ?, ?)', users)
        conn.executemany('INSERT INTO merchants VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)', stores)
        conn.executemany('INSERT INTO categories VALUES (?, ?, ?, ?, ?, ?, ?)', categories)
    _restore_dishes(conn, catalog, enumerate(_ORIGINAL_IDS, 1))
    return catalog


def _dish_owner(conn, dish_id):
    return conn.execute(
        'SELECT m.user_id FROM merchants m JOIN dishes d ON d.store_id = m.id WHERE d.id = ?',
        (dish_id,),
    ).fetchone()[0]


def _create_dish(conn, store_id, name, price, spec='standard'):
    stamp = db.now_iso()
    cursor = conn.execute(
        'INSERT INTO dishes (store_id, category_id, name, price, spec, created_at, updated_at) '
        'VALUES (?, 1, ?, ?, ?, ?, ?)',
        (store_id, name, price, spec, stamp, stamp),
    )
    dish_id = cursor.lastrowid
    write_audit_log(
        _dish_owner(conn, dish_id), 'merchant', 'merchant.dish.create', 'dish', dish_id, 'success', conn=conn,
    )
    return dish_id


def _rename_dish(conn, dish_id, name, spec):
    actor = _dish_owner(conn, dish_id)
    cursor = conn.execute(
        'UPDATE dishes SET name = ?, spec = ?, updated_at = ? WHERE id = ?',
        (name, spec, db.now_iso(), dish_id),
    )
    assert cursor.rowcount == 1
    write_audit_log(actor, 'merchant', 'merchant.dish.update', 'dish', dish_id, 'success', conn=conn)


def _delete_dish(conn, dish_id):
    actor = _dish_owner(conn, dish_id)
    cursor = conn.execute('DELETE FROM dishes WHERE id = ?', (dish_id,))
    assert cursor.rowcount == 1
    write_audit_log(actor, 'merchant', 'merchant.dish.delete', 'dish', dish_id, 'success', conn=conn)


def _place_order(conn, dish_id, key):
    conn.execute(
        'INSERT INTO cart_items (user_id, store_id, dish_id, spec, quantity) '
        'SELECT 2, store_id, id, spec, 1 FROM dishes WHERE id = ?',
        (dish_id,),
    )
    order = create_order(
        conn, 2, {'address': '旧址一号', 'contact': '顾客甲', 'idempotency_key': key},
    )
    return order['id']


def _added_dishes(before, after):
    return [
        (i, row['store_id'], row['name'], row['spec'], row['price'])
        for i, row in after.items() if i not in before
    ]


def _schema_snapshot(conn):
    objects = _rows(
        conn, 'SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name',
    )
    sequences = _rows(conn, 'SELECT name, seq FROM sqlite_sequence ORDER BY name')
    return objects, sequences


def _merchant_headers(client, store_id=1):
    username = f'merchant{store_id}'
    response = client.post(
        '/api/v1/auth/login', json={'username': username, 'password': 'merchant123'},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body['user']['username'] == username
    assert body['user']['role'] == 'merchant'
    assert body['user']['merchant_id'] == store_id
    assert body['access_token']
    return {'Authorization': 'Bearer ' + body['access_token']}


def test_original_catalog_upgrades_once_and_preserves_existing_ids(qa_client_factory):
    _, path = qa_client_factory
    with closing(db.get_connection(path)) as conn:
        assert _visible_counts(conn) == (8, 38)
        with db.transaction(conn):
            catalog = _legacy_menu(conn, three_stores=True)
        original = _menu(conn)
        users = _rows(conn, 'SELECT * FROM users ORDER BY id')
        stores = _rows(conn, 'SELECT * FROM merchants ORDER BY id')
        assert _flags(conn) == {'dishes'}
        assert [row['name'] for row in original.values()] == [
            '宫保鸡丁', '麻婆豆腐', '酸梅汤', '白切鸡', '豉汁排骨', '冻柠茶', '招牌炒饭',
        ]
        assert len(users) == 6
        assert len(stores) == 3
        assert _rows(conn, 'PRAGMA foreign_key_check') == []

    with closing(db.get_connection(path)) as conn:
        assert db.table_counts(conn) == {
            'users': 12, 'merchants': 9, 'categories': 10, 'dishes': 40, 'cart_items': 0,
            'orders': 0, 'order_items': 0, 'payments': 0, 'audit_logs': 0,
        }
        assert _visible_counts(conn) == (8, 38)
        assert _rows(conn, 'SELECT * FROM users WHERE id <= 6 ORDER BY id') == users
        assert _rows(conn, 'SELECT * FROM merchants WHERE id <= 3 ORDER BY id') == stores
        upgraded = _menu(conn)
        assert {i: upgraded[i] for i in original} == original
        layout = (*_ORIGINAL_IDS, 4, 5, 6, 10, 11, 12, *range(14, 41))
        assert [_dish_data(row) for row in upgraded.values()] == [_dish_data(catalog[i]) for i in layout]
        assert upgraded[8]['name'] == '水煮牛肉'
        assert upgraded[14]['name'] == '剁椒鱼头'
        assert upgraded[40]['name'] == '手冲澳白拿铁'
        markers = _flags(conn)
        assert {'dishes', 'dishes_v1_2', 'owner:merchant4:4=7', 'owner:merchant9:9=12'} <= markers
        assert len(markers) == 14
        with db.transaction(conn):
            _rename_dish(conn, 1, '店主宫保鸡丁', '家庭份')
            _delete_dish(conn, 8)
            conn.execute("UPDATE categories SET enabled = 0 WHERE name = '川菜'")
        saved = _menu(conn)
        counts = db.table_counts(conn)
        assert counts['dishes'] == 39
        assert _visible_counts(conn) == (8, 35)

    with closing(db.bootstrap(path)) as conn:
        assert db.init_db(conn) == counts
        assert _menu(conn) == saved
        assert _flags(conn) == markers
        assert _rows(conn, "SELECT status, enabled FROM categories WHERE name = '川菜'") == [('disabled', 0)]
        assert _visible_counts(conn) == (8, 35)
        assert _rows(conn, 'PRAGMA foreign_key_check') == []


def test_sparse_full_layout_requires_evidence_for_every_missing_addition(qa_client_factory):
    _, path = qa_client_factory
    retained_ids = (*_ORIGINAL_IDS, 40)
    with closing(db.get_connection(path)) as conn:
        catalog = _menu(conn)
        original_counts = db.table_counts(conn)
        original_flags = _flags(conn)
        stores = _rows(conn, 'SELECT * FROM merchants ORDER BY id')
        users = _rows(conn, 'SELECT * FROM users ORDER BY id')
        categories = _rows(conn, 'SELECT * FROM categories ORDER BY id')
        assert len(catalog) == 40
        assert len(stores) == 9
        assert {'dishes', 'dishes_v1_2'} <= original_flags
        assert original_counts['audit_logs'] == 0
        with db.transaction(conn):
            conn.execute('DELETE FROM dishes WHERE id NOT IN (?, ?, ?, ?, ?, ?, ?, ?)', retained_ids)
        before = _menu(conn)
        sparse_counts = dict(original_counts, dishes=8)
        assert tuple(before) == retained_ids
        assert before == {i: catalog[i] for i in retained_ids}
        assert before[40]['name'] == '手冲澳白拿铁'
        assert _flags(conn) == original_flags
        assert db.table_counts(conn) == sparse_counts
        assert _visible_counts(conn) == (8, 6)
        assert _rows(conn, "SELECT seq FROM sqlite_sequence WHERE name = 'dishes'") == [(40,)]
        assert _rows(conn, 'SELECT * FROM audit_logs') == []
        assert _rows(conn, 'PRAGMA foreign_key_check') == []

        # 版本标记已存在时，即使没有删除审计也不得重新执行菜品补齐。
        assert db.init_db(conn) == sparse_counts
        assert _menu(conn) == before
        assert _flags(conn) == original_flags
        assert _rows(conn, 'SELECT * FROM audit_logs') == []
        assert _rows(conn, "SELECT seq FROM sqlite_sequence WHERE name = 'dishes'") == [(40,)]

    with closing(db.get_connection(path)) as conn:
        assert _menu(conn) == before
        assert db.table_counts(conn) == sparse_counts
        assert _flags(conn) == original_flags
        assert _visible_counts(conn) == (8, 6)
        assert _rows(conn, 'SELECT * FROM audit_logs') == []
        assert _rows(conn, "SELECT seq FROM sqlite_sequence WHERE name = 'dishes'") == [(40,)]
        assert _rows(conn, 'SELECT * FROM merchants ORDER BY id') == stores
        assert _rows(conn, 'SELECT * FROM users ORDER BY id') == users
        assert _rows(conn, 'SELECT * FROM categories ORDER BY id') == categories

        # 保持相同的业务数据，仅移除增量版本标记，检验旧库的缺项识别。
        with db.transaction(conn):
            removed = conn.execute("DELETE FROM wp3_seed_state WHERE name = 'dishes_v1_2'")
            assert removed.rowcount == 1
        assert _flags(conn) == original_flags - {'dishes_v1_2'}
        assert 'dishes' in _flags(conn)
        assert _menu(conn) == before
        assert db.table_counts(conn) == sparse_counts
        assert _rows(conn, 'PRAGMA foreign_key_check') == []

    with closing(db.get_connection(path)) as conn:
        after = _menu(conn)
        added = [row for i, row in after.items() if i not in before]
        missing = [row for i, row in catalog.items() if i not in before]
        assert len(added) == len(missing) == 32
        assert len(after) == 40
        assert set(after) - set(before) == set(range(41, 73))
        assert {i: after[i] for i in before} == before
        assert sorted(_dish_data(row) for row in added) == sorted(_dish_data(row) for row in missing)
        assert _rows(
            conn,
            'SELECT store_id, name, spec, COUNT(*) FROM dishes '
            'GROUP BY store_id, name, spec HAVING COUNT(*) > 1',
        ) == []
        assert db.table_counts(conn) == original_counts
        assert _visible_counts(conn) == (8, 38)
        assert _flags(conn) == original_flags
        assert _rows(conn, 'SELECT * FROM merchants ORDER BY id') == stores
        assert _rows(conn, 'SELECT * FROM users ORDER BY id') == users
        assert _rows(conn, 'SELECT * FROM categories ORDER BY id') == categories
        assert _rows(conn, 'SELECT * FROM audit_logs') == []
        assert _rows(conn, "SELECT seq FROM sqlite_sequence WHERE name = 'dishes'") == [(72,)]
        assert db.init_db(conn) == original_counts
        assert _menu(conn) == after

    with closing(db.bootstrap(path)) as conn:
        assert _menu(conn) == after
        assert _flags(conn) == original_flags
        assert db.table_counts(conn) == original_counts
        assert _visible_counts(conn) == (8, 38)
        assert _rows(conn, "SELECT seq FROM sqlite_sequence WHERE name = 'dishes'") == [(72,)]
        assert _rows(conn, 'PRAGMA foreign_key_check') == []


def test_recreated_seed_key_does_not_consume_next_missing_dish(qa_client_factory):
    factory, path = qa_client_factory
    client = factory()
    headers = _merchant_headers(client, 9)
    tail_query = (
        'SELECT id, store_id, name, spec, price, on_sale FROM dishes WHERE id >= 39 ORDER BY id'
    )
    with closing(db.get_connection(path)) as conn:
        catalog = _menu(conn)
        markers = _flags(conn)
        assert tuple(catalog) == tuple(range(1, 41))
        assert {'dishes', 'dishes_v1_2', 'owner:merchant9:9=12'} <= markers
        assert _rows(conn, tail_query) == [
            (39, 9, '草莓奶油千层', 'standard', 3000, 1),
            (40, 9, '手冲澳白拿铁', 'standard', 2200, 1),
        ]
        assert _rows(conn, 'SELECT * FROM audit_logs') == []

        # 构造仅缺最后一项的导入布局。保留版本标记，避免业务请求提前触发升级。
        with db.transaction(conn):
            removed = conn.execute('DELETE FROM dishes WHERE id = 40')
            assert removed.rowcount == 1
        assert tuple(_menu(conn)) == tuple(range(1, 40))
        assert _rows(conn, "SELECT seq FROM sqlite_sequence WHERE name = 'dishes'") == [(40,)]
        assert _rows(conn, 'SELECT * FROM audit_logs') == []

        renamed = client.patch(
            '/api/v1/merchant/dishes/39', headers=headers, json={'name': '鲜莓限定千层'},
        )
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()['id'] == 39
        assert renamed.json()['store_id'] == 9
        assert renamed.json()['name'] == '鲜莓限定千层'
        assert renamed.json()['spec'] == 'standard'
        assert renamed.json()['price'] == 3000
        recreated = client.post(
            '/api/v1/merchant/dishes', headers=headers,
            json={
                'name': '草莓奶油千层', 'spec': 'standard', 'price': 3388,
                'category_id': catalog[39]['category_id'], 'description': '店主新配方',
            },
        )
        assert recreated.status_code == 200, recreated.text
        assert recreated.json()['id'] == 41
        assert recreated.json()['store_id'] == 9
        assert recreated.json()['name'] == '草莓奶油千层'
        assert recreated.json()['spec'] == 'standard'
        assert recreated.json()['price'] == 3388
        expected_tail = [
            (39, 9, '鲜莓限定千层', 'standard', 3000, 1),
            (41, 9, '草莓奶油千层', 'standard', 3388, 1),
        ]
        before = _menu(conn)
        counts = db.table_counts(conn)
        audits = _rows(conn, 'SELECT * FROM audit_logs ORDER BY id')
        assert _rows(conn, tail_query) == expected_tail
        assert before[41]['description'] == '店主新配方'
        assert {i: before[i] for i in range(1, 39)} == {i: catalog[i] for i in range(1, 39)}
        assert 40 not in before
        assert counts['dishes'] == 40
        assert counts['audit_logs'] == 2
        assert _rows(
            conn,
            'SELECT actor_user_id, actor_role, action, target_type, target_id, result '
            'FROM audit_logs ORDER BY id',
        ) == [
            (12, 'merchant', 'merchant.dish.update', 'dish', '39', 'success'),
            (12, 'merchant', 'merchant.dish.create', 'dish', '41', 'success'),
        ]
        assert _flags(conn) == markers
        assert _rows(conn, 'PRAGMA foreign_key_check') == []
        with db.transaction(conn):
            removed = conn.execute("DELETE FROM wp3_seed_state WHERE name = 'dishes_v1_2'")
            assert removed.rowcount == 1
        assert _flags(conn) == markers - {'dishes_v1_2'}
        assert _menu(conn) == before

    with closing(db.get_connection(path)) as conn:
        after = _menu(conn)
        upgraded_counts = dict(counts, dishes=41)
        assert {i: after[i] for i in before} == before
        assert _added_dishes(before, after) == [(42, 9, '手冲澳白拿铁', 'standard', 2200)]
        assert _dish_data(after[42]) == _dish_data(catalog[40])
        assert _rows(conn, tail_query) == expected_tail + [(42, 9, '手冲澳白拿铁', 'standard', 2200, 1)]
        assert _rows(
            conn,
            'SELECT store_id, name, spec, COUNT(*) FROM dishes '
            'GROUP BY store_id, name, spec HAVING COUNT(*) > 1',
        ) == []
        assert _rows(conn, 'SELECT * FROM audit_logs ORDER BY id') == audits
        assert _flags(conn) == markers
        assert db.table_counts(conn) == upgraded_counts
        assert _visible_counts(conn) == (8, 39)
        assert _rows(conn, "SELECT seq FROM sqlite_sequence WHERE name = 'dishes'") == [(42,)]
        assert db.init_db(conn) == upgraded_counts
        assert _menu(conn) == after

    with closing(db.bootstrap(path)) as conn:
        assert db.table_counts(conn) == upgraded_counts
        assert _menu(conn) == after
        assert _flags(conn) == markers
        assert _rows(conn, tail_query) == expected_tail + [(42, 9, '手冲澳白拿铁', 'standard', 2200, 1)]
        assert _rows(conn, 'SELECT * FROM audit_logs ORDER BY id') == audits
        assert _rows(conn, "SELECT seq FROM sqlite_sequence WHERE name = 'dishes'") == [(42,)]
        assert _rows(conn, 'PRAGMA foreign_key_check') == []


@pytest.mark.parametrize('appended', [False, True])
def test_complete_historical_batches_keep_owner_edits_and_deletions(qa_client_factory, appended):
    _, path = qa_client_factory
    with closing(db.get_connection(path)) as conn:
        with db.transaction(conn):
            if appended:
                catalog = _legacy_menu(conn)
                _create_dish(conn, 1, '升级前的例汤', 900)
                _create_dish(conn, 2, '升级前的凉菜', 1200)
                additions = (4, 5, 6, 10, 11, 12, *range(14, 41))
                _restore_dishes(conn, catalog, enumerate(additions, 10))
                edited, removed = 10, 11
            else:
                conn.execute("DELETE FROM wp3_seed_state WHERE name = 'dishes_v1_2'")
                edited, removed = 4, 5
            _rename_dish(conn, edited, '砂锅牛肉', '双人份')
            conn.execute('UPDATE dishes SET price = 5177, on_sale = 0 WHERE id = ?', (edited,))
            _delete_dish(conn, removed)
            _delete_dish(conn, 2)
            tail = _create_dish(conn, 9, '短期限定面包', 1800)
            _delete_dish(conn, tail)
        before = _menu(conn)
        counts = db.table_counts(conn)
        audits = _rows(conn, 'SELECT * FROM audit_logs ORDER BY id')
        assert 'dishes_v1_2' not in _flags(conn)
        assert 'dishes' in _flags(conn)
        assert before[edited]['price'] == 5177
        assert removed not in before
        assert 2 not in before
        assert tail not in before
        assert counts['dishes'] == (40 if appended else 38)
        assert counts['audit_logs'] == (7 if appended else 5)
        assert db.init_db(conn) == counts
        assert _menu(conn) == before
        assert 'dishes_v1_2' in _flags(conn)
        assert _rows(conn, 'SELECT * FROM audit_logs ORDER BY id') == audits
        assert _rows(conn, "SELECT seq FROM sqlite_sequence WHERE name = 'dishes'") == [(tail,)]

    with closing(db.bootstrap(path)) as conn:
        assert _menu(conn) == before
        assert _rows(
            conn,
            'SELECT name, spec, price, on_sale FROM dishes WHERE id = ?',
            (edited,),
        ) == [('砂锅牛肉', '双人份', 5177, 0)]
        assert _rows(
            conn,
            "SELECT id FROM dishes WHERE store_id = 1 AND name IN ('麻婆豆腐', '夫妻肺片', '水煮牛肉')",
        ) == []
        assert db.table_counts(conn) == counts
        assert _rows(conn, 'SELECT * FROM audit_logs ORDER BY id') == audits
        assert _rows(conn, 'PRAGMA foreign_key_check') == []


def test_sparse_import_matches_audits_without_crossing_store_or_spec(qa_client_factory):
    factory, path = qa_client_factory
    client = factory()
    headers = _merchant_headers(client)
    denied = client.delete('/api/v1/merchant/dishes/11', headers=headers)
    assert denied.status_code == 403
    assert denied.json()['code'] == 'FORBIDDEN'
    with closing(db.get_connection(path)) as conn:
        assert _rows(
            conn,
            'SELECT actor_user_id, action, target_id, result FROM audit_logs',
        ) == [(4, 'merchant.dish.delete', '11', 'denied')]
        with db.transaction(conn):
            catalog = _legacy_menu(conn)
            conn.execute('DROP TABLE wp3_seed_state')
            custom = _create_dish(conn, 1, '水煮牛肉', 6388)
            _restore_dishes(conn, catalog, [(9, 5), (10, 6), (12, 11), (14, 14), (16, 15)])
            later = [(i + 1, i) for i in range(16, 39)]
            _restore_dishes(conn, catalog, later + [(40, 40), (41, 39)])
            _rename_dish(conn, 9, '店主拌牛杂', '小份')
            _rename_dish(conn, 16, '农家小炒肉', '加辣')
            _delete_dish(conn, 16)
            _delete_dish(conn, 2)
            large = _create_dish(conn, 2, '水晶虾饺', 5600, '双份')
            other = _create_dish(conn, 1, '水晶虾饺', 2900)
        before = _menu(conn)
        original_audits = _rows(conn, 'SELECT * FROM audit_logs ORDER BY id')
        assert (custom, large, other) == (8, 42, 43)
        assert _rows(conn, 'PRAGMA foreign_key_check') == []

    with closing(db.get_connection(path)) as conn:
        after = _menu(conn)
        assert {i: after[i] for i in before} == before
        assert _added_dishes(before, after) == [
            (44, 2, '水晶虾饺', 'standard', 2800), (45, 2, '双皮奶', 'standard', 1500),
        ]
        assert _rows(conn, "SELECT id, price FROM dishes WHERE name = '水煮牛肉'") == [(8, 6388)]
        assert _rows(
            conn, "SELECT id FROM dishes WHERE name IN ('农家小炒肉', '夫妻肺片', '麻婆豆腐')",
        ) == []
        assert _rows(
            conn, "SELECT store_id, spec, price FROM dishes WHERE name = '水晶虾饺' ORDER BY id",
        ) == [(2, '双份', 5600), (1, 'standard', 2900), (2, 'standard', 2800)]
        assert _rows(conn, 'SELECT * FROM audit_logs ORDER BY id') == original_audits
        assert {'dishes', 'dishes_v1_2'} <= _flags(conn)
        assert len(_flags(conn)) == 14
        counts = db.table_counts(conn)
        assert db.init_db(conn) == counts
        assert _menu(conn) == after
        assert _rows(conn, 'PRAGMA foreign_key_check') == []


def test_referenced_dish_rejects_deletion_and_upgrade_keeps_order_snapshot(qa_client_factory):
    factory, path = qa_client_factory
    client = factory()
    headers = _merchant_headers(client)
    with closing(db.get_connection(path)) as conn:
        assert _rows(conn, 'PRAGMA foreign_keys') == [(1,)]
        assert _rows(
            conn,
            "SELECT [table], [from], [to], on_delete FROM pragma_foreign_key_list('order_items') "
            "WHERE [from] = 'dish_id'",
        ) == [('dishes', 'dish_id', 'id', 'NO ACTION')]
        with db.transaction(conn):
            order_id = _place_order(conn, 4, 'historic-beef-order')
        original_menu = _menu(conn)
        orders = _rows(conn, 'SELECT * FROM orders ORDER BY id')
        snapshots = _rows(conn, 'SELECT * FROM order_items ORDER BY id')
        counts = db.table_counts(conn)
        assert counts['orders'] == counts['order_items'] == 1
        assert counts['cart_items'] == counts['payments'] == counts['audit_logs'] == 0
        assert _rows(
            conn,
            'SELECT order_id, dish_id, dish_name, price, unit_price_snapshot, spec, quantity FROM order_items',
        ) == [(order_id, 4, '水煮牛肉', 4600, 4600, 'standard', 1)]
        assert _rows(conn, 'SELECT total_amount, status FROM orders') == [(4600, 'pending_pay')]

        rejected = client.delete('/api/v1/merchant/dishes/4', headers=headers)
        assert rejected.status_code == 409
        assert rejected.json() == {
            'code': 'CONFLICT', 'detail': '该菜品已被购物车或历史订单引用，请改为下架',
        }
        assert _menu(conn) == original_menu
        assert _rows(conn, 'SELECT * FROM orders ORDER BY id') == orders
        assert _rows(conn, 'SELECT * FROM order_items ORDER BY id') == snapshots
        assert db.table_counts(conn) == counts

        with pytest.raises(sqlite3.IntegrityError, match='FOREIGN KEY'):
            with db.transaction(conn):
                with db.transaction(conn):
                    conn.execute('UPDATE dishes SET price = 9999 WHERE id = 5')
                assert _rows(conn, 'SELECT price FROM dishes WHERE id = 5') == [(9999,)]
                conn.execute('DELETE FROM dishes WHERE id = 4')
        assert not conn.in_transaction
        assert _menu(conn) == original_menu
        assert _rows(conn, 'SELECT * FROM audit_logs') == []
        assert _rows(conn, 'SELECT * FROM order_items ORDER BY id') == snapshots

        edited = client.patch(
            '/api/v1/merchant/dishes/4', headers=headers,
            json={'name': '砂锅牛肉', 'spec': '双人份', 'price': 5188, 'on_sale': 0},
        )
        assert edited.status_code == 200
        assert edited.json()['name'] == '砂锅牛肉'
        assert edited.json()['price'] == 5188
        assert edited.json()['on_sale'] == 0
        removed = client.delete('/api/v1/merchant/dishes/5', headers=headers)
        assert removed.status_code == 200
        assert removed.json() == {'id': 5, 'deleted': True}
        assert _rows(
            conn,
            'SELECT actor_user_id, action, target_id, result FROM audit_logs ORDER BY id',
        ) == [
            (4, 'merchant.dish.update', '4', 'success'),
            (4, 'merchant.dish.delete', '5', 'success'),
        ]
        assert _rows(conn, 'SELECT * FROM order_items ORDER BY id') == snapshots
        assert _rows(conn, 'PRAGMA foreign_key_check') == []
        saved_menu = _menu(conn)
        audits = _rows(conn, 'SELECT * FROM audit_logs ORDER BY id')
        saved_counts = db.table_counts(conn)
        assert saved_counts == dict(counts, dishes=39, audit_logs=2)
        assert 5 not in saved_menu
        assert _visible_counts(conn) == (8, 36)
        with db.transaction(conn):
            conn.execute("DELETE FROM wp3_seed_state WHERE name != 'dishes'")
        assert _flags(conn) == {'dishes'}

    with closing(db.get_connection(path)) as conn:
        assert db.table_counts(conn) == saved_counts
        assert _menu(conn) == saved_menu
        assert _rows(conn, 'SELECT * FROM orders ORDER BY id') == orders
        assert _rows(conn, 'SELECT * FROM order_items ORDER BY id') == snapshots
        assert _rows(conn, 'SELECT * FROM audit_logs ORDER BY id') == audits
        assert _rows(
            conn,
            'SELECT d.id, d.name, d.price, d.spec, d.on_sale, oi.dish_name, oi.unit_price_snapshot, oi.spec '
            'FROM order_items oi JOIN dishes d ON d.id = oi.dish_id',
        ) == [(4, '砂锅牛肉', 5188, '双人份', 0, '水煮牛肉', 4600, 'standard')]
        assert _rows(
            conn, "SELECT id FROM dishes WHERE store_id = 1 AND name IN ('水煮牛肉', '夫妻肺片')",
        ) == []
        assert {'dishes', 'dishes_v1_2'} <= _flags(conn)
        assert len(_flags(conn)) == 14
        assert _rows(conn, 'PRAGMA foreign_key_check') == []

    with closing(db.bootstrap(path)) as conn:
        assert db.init_db(conn) == saved_counts
        assert _menu(conn) == saved_menu
        assert _rows(conn, 'SELECT * FROM order_items ORDER BY id') == snapshots
        assert _rows(conn, 'SELECT * FROM audit_logs ORDER BY id') == audits
        assert _visible_counts(conn) == (8, 36)
        assert _rows(conn, 'PRAGMA foreign_key_check') == []


def test_deleted_custom_dishes_do_not_hide_missing_keys_around_live_order(qa_client_factory):
    _, path = qa_client_factory
    with closing(db.get_connection(path)) as conn:
        with db.transaction(conn):
            catalog = _legacy_menu(conn)
            first = _create_dish(conn, 1, '停售例汤', 900)
            beef = _create_dish(conn, 1, '水煮牛肉', 4988)
            last = _create_dish(conn, 1, '停售凉菜', 1200)
            order_id = _place_order(conn, beef, 'live-custom-beef')
            _delete_dish(conn, first)
            _delete_dish(conn, last)
            _restore_dishes(conn, catalog, [(40, 40)])
        assert (first, beef, last) == (8, 9, 10)
        before = _menu(conn)
        snapshots = _rows(conn, 'SELECT * FROM order_items ORDER BY id')
        orders = _rows(conn, 'SELECT * FROM orders ORDER BY id')
        audits = _rows(conn, 'SELECT * FROM audit_logs ORDER BY id')
        assert len(before) == 9
        assert 'dishes' in _flags(conn)
        assert 'dishes_v1_2' not in _flags(conn)
        assert _rows(
            conn, 'SELECT order_id, dish_id, dish_name, unit_price_snapshot FROM order_items',
        ) == [(order_id, 9, '水煮牛肉', 4988)]
        assert _rows(
            conn,
            "SELECT target_id FROM audit_logs WHERE action = 'merchant.dish.delete' AND result = 'success' "
            'ORDER BY id',
        ) == [('8',), ('10',)]
        assert _rows(conn, 'PRAGMA foreign_key_check') == []
        counts = db.init_db(conn)
        after = _menu(conn)
        assert counts['dishes'] == 40
        assert counts['orders'] == counts['order_items'] == 1
        assert counts['payments'] == counts['cart_items'] == 0
        assert counts['audit_logs'] == 5
        assert {i: after[i] for i in before} == before
        assert set(after) - set(before) == set(range(41, 72))
        restored = sorted(_dish_data(row) for i, row in after.items() if i not in before)
        expected = sorted(
            _dish_data(row) for i, row in catalog.items() if i not in (*_ORIGINAL_IDS, 4, 40)
        )
        assert len(restored) == len(expected) == 31
        assert restored == expected
        assert _rows(conn, "SELECT id, price FROM dishes WHERE name = '水煮牛肉'") == [(9, 4988)]
        assert _rows(conn, "SELECT id FROM dishes WHERE name IN ('停售例汤', '停售凉菜')") == []
        assert _rows(conn, 'SELECT * FROM orders ORDER BY id') == orders
        assert _rows(conn, 'SELECT * FROM order_items ORDER BY id') == snapshots
        assert _rows(conn, 'SELECT * FROM audit_logs ORDER BY id') == audits
        assert _visible_counts(conn) == (8, 38)
        assert 'dishes_v1_2' in _flags(conn)

    with closing(db.bootstrap(path)) as conn:
        assert db.table_counts(conn) == counts
        assert _menu(conn) == after
        assert _rows(conn, 'SELECT * FROM order_items ORDER BY id') == snapshots
        assert _rows(conn, 'PRAGMA foreign_key_check') == []


def test_legacy_owners_are_verified_and_conflicting_accounts_stay_isolated(qa_client_factory):
    _, path = qa_client_factory
    with closing(db.get_connection(path)) as conn:
        with db.transaction(conn):
            _legacy_menu(conn)
            conn.execute(
                "DELETE FROM wp3_seed_state WHERE name GLOB 'owner:*' "
                "AND name NOT GLOB 'owner:merchant[5789]:*'"
            )
            conn.execute(
                "UPDATE merchants SET store_name = '原址老店', description = '旧介绍', "
                "business_status = 'closed' WHERE id = 1"
            )
            conn.execute("UPDATE merchants SET store_name = '湘味新店名' WHERE id = 4")
            conn.execute(
                "UPDATE merchants SET id = 25, store_name = '店主改名', description = '新介绍' WHERE id = 5"
            )
            write_audit_log(8, 'merchant', 'merchant.store.update', 'merchant', 25, 'success', conn=conn)
            conn.execute('DELETE FROM merchants WHERE id IN (7, 8)')
            conn.execute("UPDATE users SET role = 'customer' WHERE username = 'merchant7'")
            conn.execute(
                "UPDATE merchants SET id = 29, store_name = '独立烘焙店', description = '独立经营' WHERE id = 9"
            )
            conn.execute("UPDATE users SET username = 'merchant6_seed_1' WHERE username = 'merchant6'")
            digest, salt = db.hash_password('独立商家口令')
            local_user = conn.execute(
                'INSERT INTO users (username, password_hash, salt, role, created_at, updated_at) '
                "VALUES ('merchant6', ?, ?, 'merchant', ?, ?)",
                (digest, salt, _STAMP, _STAMP),
            ).lastrowid
            local_store = conn.execute(
                'INSERT INTO merchants (user_id, store_name, description, review_status, created_at, updated_at) '
                "VALUES (?, '橙光茶饮铺', '管理员创建的商店', 'approved', ?, ?)",
                (local_user, _STAMP, _STAMP),
            ).lastrowid
            write_audit_log(1, 'admin', 'merchant.create', 'merchant', local_store, 'success', conn=conn)
            custom = _create_dish(conn, local_store, '杨枝甘露', 3711)
        old_users = _rows(conn, 'SELECT * FROM users ORDER BY id')
        old_stores = _rows(conn, 'SELECT * FROM merchants ORDER BY id')
        old_audits = _rows(conn, 'SELECT * FROM audit_logs ORDER BY id')
        counts = db.init_db(conn)
        assert (counts['users'], counts['merchants'], counts['dishes']) == (17, 12, 41)
        assert _rows(conn, 'SELECT * FROM users WHERE id <= ? ORDER BY id', (local_user,)) == old_users
        assert _rows(conn, 'SELECT * FROM merchants WHERE id <= ? ORDER BY id', (local_store,)) == old_stores
        assert _rows(conn, 'SELECT * FROM audit_logs ORDER BY id') == old_audits
        distribution = dict(_rows(
            conn,
            'SELECT u.username, COUNT(d.id) FROM users u JOIN merchants m ON m.user_id = u.id '
            'LEFT JOIN dishes d ON d.store_id = m.id GROUP BY u.username',
        ))
        assert distribution == {
            'merchant1': 6, 'merchant2': 6, 'merchant3': 1, 'merchant4': 5, 'merchant5': 5,
            'merchant6_seed_1': 0, 'merchant6': 1, 'merchant6_seed_2': 4, 'merchant7_seed_1': 4,
            'merchant8_seed_1': 4, 'merchant9': 0, 'merchant9_seed_1': 5,
        }
        assert _rows(
            conn, 'SELECT id, name, price FROM dishes WHERE store_id = ?', (local_store,),
        ) == [(custom, '杨枝甘露', 3711)]
        assert _rows(
            conn, "SELECT store_name, business_status FROM merchants WHERE id = 1",
        ) == [('原址老店', 'closed')]
        markers = _flags(conn)
        assert len(markers) == 14
        assert 'owner:merchant5:25=8' in markers
        assert 'owner:merchant5:5=8' not in markers
        bindings = _rows(
            conn,
            'SELECT u.username, m.id, u.id FROM merchants m JOIN users u ON u.id = m.user_id '
            "WHERE u.username IN ('merchant6_seed_2', 'merchant7_seed_1', 'merchant8_seed_1', 'merchant9_seed_1')",
        )
        assert len(bindings) == 4
        for login, store_id, user_id in bindings:
            logical = login.split('_seed_')[0]
            assert f'owner:{logical}:{store_id}={user_id}' in markers
        saved_menu = _menu(conn)
        with db.transaction(conn):
            conn.execute("DELETE FROM wp3_seed_state WHERE name GLOB 'owner:merchant5:*'")
            conn.execute("UPDATE users SET username = '茶铺新账号' WHERE username = 'merchant6_seed_2'")

    with closing(db.get_connection(path)) as conn:
        assert _flags(conn) == markers
        assert db.table_counts(conn) == counts
        assert _menu(conn) == saved_menu
        assert _rows(
            conn,
            'SELECT COUNT(*) FROM dishes d JOIN merchants m ON m.id = d.store_id '
            "JOIN users u ON u.id = m.user_id WHERE u.username = '茶铺新账号'",
        ) == [(4,)]
        assert _rows(conn, 'SELECT * FROM audit_logs ORDER BY id') == old_audits
        assert db.init_db(conn) == counts
        assert _rows(conn, 'PRAGMA foreign_key_check') == []


def test_failed_schema_upgrade_is_atomic_and_repair_preserves_sequences(qa_client_factory):
    _, path = qa_client_factory
    with closing(db.get_connection(path)) as original:
        with db.transaction(original):
            order_id = _place_order(original, 1, 'legacy-payment-order')
            original.execute('ALTER TABLE cart_items RENAME TO spent_cart')
            original.execute(
                'CREATE TABLE cart_items (id INTEGER PRIMARY KEY AUTOINCREMENT, '
                'user_id INTEGER NOT NULL REFERENCES users(id), store_id INTEGER NOT NULL REFERENCES merchants(id), '
                'dish_id INTEGER NOT NULL REFERENCES dishes(id), spec TEXT NOT NULL, '
                'quantity INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)'
            )
            db._preserve_sequence(original, 'spent_cart', 'cart_items')
            original.execute('DROP TABLE spent_cart')
            retained = original.execute(
                'INSERT INTO cart_items (user_id, store_id, dish_id, spec, quantity, created_at) '
                "VALUES (2, 1, 1, 'standard', 3, ?)", (_STAMP,),
            ).lastrowid
            original.execute(
                "INSERT INTO cart_items VALUES (80, 3, 1, 1, 'standard', 1, ?)", (_STAMP,),
            )
            original.execute('DELETE FROM cart_items WHERE id = 80')
            original.execute('DROP TRIGGER wp3_categories_enabled_insert')
            original.execute('DROP TRIGGER wp3_categories_enabled_update')
            original.execute('ALTER TABLE categories DROP COLUMN enabled')
            original.execute("UPDATE categories SET status = 'disabled' WHERE name = '饮品'")
            original.execute('DROP TABLE payments')
            original.execute(
                'CREATE TABLE payments (id INTEGER PRIMARY KEY AUTOINCREMENT, '
                'order_id INTEGER NOT NULL REFERENCES orders(id), user_id INTEGER NOT NULL REFERENCES users(id), '
                'amount INTEGER NOT NULL, idempotency_key TEXT NOT NULL UNIQUE, result TEXT NOT NULL, '
                'status TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)'
            )
            # 故障输入为缺失支付状态的旧记录，订单和用户引用始终有效。
            original.executemany(
                "INSERT INTO payments VALUES (?, ?, 2, 2800, ?, 'failed', ?, ?, ?)",
                [
                    (7, order_id, 'old-failure', None, _STAMP, _STAMP),
                    (90, order_id, 'retired', 'failed', _STAMP, _STAMP),
                ],
            )
            original.execute('DELETE FROM payments WHERE id = 90')
        assert retained == 2
        assert _rows(original, 'PRAGMA foreign_key_check') == []
        schema = _schema_snapshot(original)
        old_cart = _rows(original, 'SELECT * FROM cart_items')
        old_payments = _rows(original, 'SELECT * FROM payments')
        old_categories = _rows(original, 'SELECT * FROM categories ORDER BY id')
        old_snapshots = _rows(original, 'SELECT * FROM order_items ORDER BY id')
        markers = _flags(original)
        failure = 'NOT NULL constraint failed: wp3_payments_migration[.]status'
        with pytest.raises(sqlite3.IntegrityError, match=failure):
            db.get_connection(path)
        assert _schema_snapshot(original) == schema
        assert _rows(original, 'SELECT * FROM cart_items') == old_cart
        assert _rows(original, 'SELECT * FROM payments') == old_payments
        assert _rows(original, 'SELECT * FROM categories ORDER BY id') == old_categories
        assert _rows(original, 'SELECT * FROM order_items ORDER BY id') == old_snapshots
        assert _flags(original) == markers
        assert not original.in_transaction

        with db.transaction(original):
            original.execute('UPDATE cart_items SET quantity = 4 WHERE id = ?', (retained,))
            with pytest.raises(sqlite3.IntegrityError, match=failure):
                db.init_db(original)
            assert original.in_transaction
            assert _schema_snapshot(original) == schema
            assert _rows(original, 'SELECT id, quantity FROM cart_items') == [(retained, 4)]
            assert _rows(original, 'SELECT * FROM payments') == old_payments
            assert _rows(original, 'SELECT * FROM categories ORDER BY id') == old_categories
            assert _rows(original, "SELECT name FROM sqlite_master WHERE name LIKE 'wp3%migration'") == []
            original.execute("UPDATE payments SET status = 'failed' WHERE id = 7")

        with closing(db.get_connection(path)) as upgraded:
            assert _rows(upgraded, 'PRAGMA foreign_keys') == [(1,)]
            assert _rows(upgraded, 'PRAGMA journal_mode') == [('wal',)]
            assert _rows(upgraded, 'PRAGMA busy_timeout') == [(5000,)]
            assert _rows(upgraded, 'SELECT * FROM cart_items') == [(2, 2, 1, 1, 'standard', 4, _STAMP)]
            assert _rows(upgraded, 'SELECT * FROM payments') == [
                (7, order_id, 2, 2800, 'LEGACY-7', 'old-failure', 'failed', 'failed', _STAMP, _STAMP),
            ]
            assert _rows(upgraded, 'SELECT * FROM order_items ORDER BY id') == old_snapshots
            assert _rows(
                upgraded, "SELECT status, enabled FROM categories WHERE name = '饮品'",
            ) == [('disabled', 0)]
            assert _rows(
                upgraded, 'SELECT enabled, COUNT(*) FROM categories GROUP BY enabled ORDER BY enabled',
            ) == [(0, 1), (1, 9)]
            assert _rows(
                upgraded, "SELECT COUNT(*) FROM pragma_index_list('cart_items') WHERE origin = 'u'",
            ) == [(1,)]
            indexes = {row[0] for row in upgraded.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
            assert {
                'idx_cart_items_quad', 'idx_cart_items_user', 'idx_payments_idempotency_key',
                'idx_payments_order_status',
            } <= indexes
            with db.transaction(upgraded):
                with pytest.raises(sqlite3.IntegrityError, match='UNIQUE'):
                    with db.transaction(upgraded):
                        upgraded.execute('UPDATE cart_items SET quantity = 99 WHERE id = 2')
                        upgraded.execute(_INSERT_CART, (2, 'standard', 1))
                assert _rows(upgraded, 'SELECT id, quantity FROM cart_items') == [(2, 4)]
                with db.transaction(upgraded):
                    different_spec = upgraded.execute(_INSERT_CART, (2, '大份', 1)).lastrowid
                    different_user = upgraded.execute(_INSERT_CART, (3, 'standard', 2)).lastrowid
                assert (different_spec, different_user) == (81, 82)
                assert upgraded.in_transaction
                assert _rows(original, 'SELECT id, quantity FROM cart_items') == [(2, 4)]
                for number, key in [('LEGACY-7', 'new-key'), ('PAY-NEW', 'old-failure')]:
                    with pytest.raises(sqlite3.IntegrityError, match='UNIQUE'):
                        with db.transaction(upgraded):
                            upgraded.execute(
                                "UPDATE orders SET status = 'pending_accept' WHERE id = ?", (order_id,),
                            )
                            upgraded.execute(_INSERT_PAYMENT, (order_id, number, key, _STAMP, _STAMP))
                    assert _rows(upgraded, 'SELECT status FROM orders') == [('pending_pay',)]
                    assert _rows(upgraded, 'SELECT id, status FROM payments') == [(7, 'failed')]
                payment_id = upgraded.execute(
                    _INSERT_PAYMENT, (order_id, 'PAY-NEW', f'pay:{order_id}:success', _STAMP, _STAMP),
                ).lastrowid
                upgraded.execute("UPDATE orders SET status = 'pending_accept' WHERE id = ?", (order_id,))
                assert payment_id == 91
                upgraded.execute("UPDATE categories SET enabled = 1 WHERE name = '饮品'")
                assert _rows(
                    upgraded, "SELECT status, enabled FROM categories WHERE name = '饮品'",
                ) == [('enabled', 1)]
                upgraded.execute("UPDATE categories SET status = 'disabled' WHERE name = '饮品'")
                upgraded.execute(
                    'INSERT INTO categories (name, status, enabled, created_at, updated_at) '
                    "VALUES ('旧端冲突分类', 'enabled', 0, ?, ?)", (_STAMP, _STAMP),
                )
            assert _rows(
                original, 'SELECT id, user_id, spec, quantity FROM cart_items ORDER BY id',
            ) == [(2, 2, 'standard', 4), (81, 2, '大份', 1), (82, 3, 'standard', 2)]
            assert _rows(
                original,
                "SELECT COUNT(*) FROM cart_items WHERE id > 2 AND created_at = "
                "strftime('%Y-%m-%dT%H:%M:%SZ', created_at)",
            ) == [(2,)]
            assert _rows(original, 'SELECT id, payment_no FROM payments ORDER BY id') == [
                (7, 'LEGACY-7'), (91, 'PAY-NEW'),
            ]
            assert _rows(
                original, "SELECT name FROM categories WHERE status = 'disabled' AND enabled = 0 ORDER BY id",
            ) == [('饮品',), ('旧端冲突分类',)]
            assert _rows(original, 'SELECT * FROM order_items ORDER BY id') == old_snapshots
            assert _rows(original, 'PRAGMA foreign_key_check') == []
            saved = _schema_snapshot(original)
            counts = db.table_counts(original)
            assert db.init_db(upgraded) == counts
            assert _schema_snapshot(original) == saved
            assert _flags(original) == markers


def test_bootstrap_seed_failure_rolls_back_earlier_category_inserts(qa_client_factory):
    _, path = qa_client_factory
    with closing(db.get_connection(path)) as conn:
        with db.transaction(conn):
            conn.execute("UPDATE categories SET name = '热卖', sort = 11 WHERE name = '热销'")
            conn.execute("UPDATE categories SET name = '本地菜' WHERE name = '川菜'")
            conn.execute('CREATE UNIQUE INDEX legacy_category_sort ON categories(sort)')
        before = _rows(conn, 'SELECT * FROM categories ORDER BY id')
        menu = _menu(conn)
        markers = _flags(conn)
        counts = db.table_counts(conn)
        sequence = _rows(conn, "SELECT seq FROM sqlite_sequence WHERE name = 'categories'")
        with pytest.raises(sqlite3.IntegrityError, match='categories[.]sort'):
            db.bootstrap(path)
        assert _rows(conn, 'SELECT * FROM categories ORDER BY id') == before
        assert _rows(conn, "SELECT seq FROM sqlite_sequence WHERE name = 'categories'") == sequence
        assert _menu(conn) == menu
        assert _flags(conn) == markers
        assert db.table_counts(conn) == counts
        assert not conn.in_transaction
        with db.transaction(conn):
            conn.execute("UPDATE categories SET sort = 21 WHERE name = '本地菜'")

    with closing(db.bootstrap(path)) as conn:
        assert _rows(
            conn, 'SELECT name, sort FROM categories WHERE sort <= 21 ORDER BY sort',
        ) == [('热销', 10), ('热卖', 11), ('川菜', 20), ('本地菜', 21)]
        assert db.table_counts(conn) == dict(counts, categories=12)
        assert _menu(conn) == menu
        assert _flags(conn) == markers
        assert db.init_db(conn) == dict(counts, categories=12)
        assert _rows(conn, 'PRAGMA foreign_key_check') == []
