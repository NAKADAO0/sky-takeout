import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from app import db


_CREATED = '2024-02-29T23:55:30.123456+05:45'
_EXPIRES = '2024-03-01T00:10:30.123456+05:45'
_MAX_ID = 9223372036854775807
_NO_EXPIRY = (
    'INSERT INTO orders (order_no, user_id, store_id, address, contact, total_amount, status, '
    'idempotency_key, created_at, updated_at) '
    "VALUES ('missing-expiry', 2, 1, '东街', '13800000000', 2800, 'pending_pay', 'missing', ?, ?)"
)


def _rows(conn, sql, params=()):
    return [tuple(row) for row in conn.execute(sql, params)]


def _scalar(conn, sql, params=()):
    return conn.execute(sql, params).fetchone()[0]


def _reject(conn, reason, operation=db.init_schema):
    before = tuple(conn.iterdump())
    nested = conn.in_transaction
    with pytest.raises(sqlite3.IntegrityError, match=reason):
        operation(conn)
    assert conn.in_transaction == nested
    assert tuple(conn.iterdump()) == before


def _reject_edits(conn, cases):
    assert not conn.in_transaction
    for statement, params, reason in cases:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute(statement, params)
        _reject(conn, reason)
        conn.rollback()


def _trace_schema_initialization(conn):
    assert not conn.in_transaction
    statements = []
    conn.set_trace_callback(statements.append)
    try:
        db.init_schema(conn)
    finally:
        conn.set_trace_callback(None)
    assert not conn.in_transaction
    return [' '.join(statement.upper().split()).rstrip(';') for statement in statements]


def _order(conn, number, store=1, user=2, status='completed', expiry=_EXPIRES):
    conn.execute(
        'INSERT INTO orders (id, order_no, user_id, store_id, address, contact, total_amount, status, '
        'idempotency_key, pay_expire_at, created_at, updated_at) '
        "VALUES (?, ?, ?, ?, '东街', '13800000000', 2800, ?, ?, ?, ?, ?)",
        (number, f'SO{number}', user, store, status, f'checkout-{number}', expiry, _CREATED, _CREATED),
    )


def _old_items(conn):
    conn.execute('DROP TABLE order_items')
    conn.execute(
        'CREATE TABLE order_items ('
        'id INTEGER PRIMARY KEY, order_id INTEGER NOT NULL REFERENCES orders(id), '
        'dish_id INTEGER NOT NULL, dish_name TEXT NOT NULL, price INTEGER NOT NULL, '
        'spec TEXT NOT NULL, quantity INTEGER NOT NULL)'
    )


def _item(conn, number, dish, name='旧菜单菜品', spec='standard', order=1):
    conn.execute(
        'INSERT INTO order_items (id, order_id, dish_id, dish_name, price, spec, quantity) '
        'VALUES (?, ?, ?, ?, 1400, ?, 2)',
        (number, order, dish, name, spec),
    )


def _dish(conn, name, number=None):
    cursor = conn.execute(
        'INSERT INTO dishes (id, store_id, category_id, name, price, created_at, updated_at) '
        'VALUES (?, 1, 2, ?, 890, ?, ?)',
        (number, name, _CREATED, _CREATED),
    )
    return cursor.lastrowid


def _audit(conn, actor, action, target, kind='dish', role='merchant', result='success'):
    conn.execute(
        'INSERT INTO audit_logs (actor_user_id, actor_role, action, target_type, target_id, result, created_at) '
        'VALUES (?, ?, ?, ?, ?, ?, ?)',
        (actor, role, action, kind, str(target), result, _CREATED),
    )


def _remove_category_sync(conn):
    conn.execute('DROP TRIGGER wp3_categories_enabled_insert')
    conn.execute('DROP TRIGGER wp3_categories_enabled_update')
    conn.execute('DROP INDEX idx_categories_status_sort')


def test_healthy_wal_reader_and_concurrent_identical_toggles(qa_client_factory):
    factory, path = qa_client_factory
    first, second = factory(), factory()
    session = first.post('/api/v1/auth/login', json={'username': 'admin', 'password': 'admin123'})
    assert session.status_code == 200
    identity = session.json()
    assert identity['user']['role'] == 'admin'
    headers = {'Authorization': 'Bearer ' + identity['access_token']}
    with closing(db.get_connection(path)) as writer:
        with db.transaction(writer):
            writer.execute('CREATE TABLE merchant_changes (store_id INTEGER, previous INTEGER, current INTEGER)')
            writer.execute(
                'CREATE TRIGGER record_merchant_toggle AFTER UPDATE OF enabled ON merchants '
                'BEGIN INSERT INTO merchant_changes VALUES (NEW.id, OLD.enabled, NEW.enabled); END'
            )
        version = _scalar(writer, 'PRAGMA schema_version')
        initial = _scalar(writer, 'SELECT sort FROM categories WHERE id = 1')
        with db.transaction(writer):
            writer.execute('UPDATE categories SET sort = sort + 1 WHERE id = 1')
            with closing(db.get_connection(path)) as reader:
                assert _scalar(reader, 'PRAGMA journal_mode') == 'wal'
                assert _scalar(reader, 'PRAGMA foreign_keys') == 1
                assert _scalar(reader, 'PRAGMA busy_timeout') == 5000
                assert _scalar(reader, 'SELECT sort FROM categories WHERE id = 1') == initial
                assert _scalar(reader, 'PRAGMA schema_version') == version
                assert reader.total_changes == 0
                assert not reader.in_transaction
        barrier = Barrier(2, timeout=5)

        def toggle(client):
            barrier.wait()
            return client.post(
                '/api/v1/admin/merchants/1/toggle', headers=headers, json={'target_enabled': 0},
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(toggle, (first, second), timeout=15))
        assert [(r.status_code, r.json()) for r in responses] == [(200, {'id': 1, 'enabled': 0})] * 2
        assert _rows(writer, 'SELECT id, enabled FROM merchants WHERE id IN (1, 2) ORDER BY id') == [
            (1, 0), (2, 1),
        ]
        assert _rows(writer, 'SELECT * FROM merchant_changes') == [(1, 1, 0)]
        assert _rows(
            writer,
            'SELECT actor_user_id, actor_role, target_type, target_id, result FROM audit_logs '
            "WHERE action = 'merchant.toggle' ORDER BY id",
        ) == [(identity['user']['id'], 'admin', 'merchant', '1', 'success')]
        assert _scalar(writer, 'PRAGMA schema_version') == version
    with closing(db.get_connection(path)) as reopened:
        assert _scalar(reopened, 'SELECT sort FROM categories WHERE id = 1') == initial + 1
        assert _scalar(reopened, 'SELECT enabled FROM merchants WHERE id = 1') == 0
        assert _rows(reopened, 'SELECT * FROM merchant_changes') == [(1, 1, 0)]
        assert reopened.total_changes == 0


def test_schema_migration_locks_before_catalog_reads_and_rechecks_completed_repairs(tmp_path):
    path = tmp_path / 'migration_lock.db'
    index_query = "SELECT name FROM pragma_index_info('idx_orders_user_status') ORDER BY seqno"
    writes = ('CREATE ', 'ALTER ', 'DROP ', 'INSERT ', 'UPDATE ', 'DELETE ', 'REPLACE ')
    with closing(db.get_connection(path)) as migrator, closing(db.get_connection(path)) as observer:
        with db.transaction(migrator):
            _order(migrator, 1)
            migrator.execute('DROP INDEX idx_orders_user_status')
        assert not migrator.in_transaction
        assert not observer.in_transaction
        assert _rows(observer, index_query) == []
        orders = _rows(observer, 'SELECT * FROM orders ORDER BY id')
        markers = _rows(observer, 'SELECT name FROM wp3_seed_state ORDER BY name')
        damaged_version = _scalar(observer, 'PRAGMA schema_version')
        statements = _trace_schema_initialization(migrator)
        assert statements[0] == 'BEGIN IMMEDIATE'
        assert statements[-1] == 'COMMIT'
        assert statements.count('BEGIN IMMEDIATE') == 1
        first_write = next(i for i, sql in enumerate(statements) if sql.startswith(writes))
        catalog_reads = [
            i for i, sql in enumerate(statements)
            if sql.startswith('SELECT ') and 'SQLITE_MASTER' in sql and 'INDEX' in sql
        ]
        repairs = [
            i for i, sql in enumerate(statements)
            if sql.startswith('CREATE INDEX ') and 'IDX_ORDERS_USER_STATUS' in sql
        ]
        assert len(repairs) == 1
        assert 0 < catalog_reads[0] < first_write <= repairs[0] < len(statements) - 1
        assert any(repairs[0] < i < len(statements) - 1 for i in catalog_reads)
        assert _rows(observer, index_query) == [('user_id',), ('status',)]
        assert _rows(observer, 'SELECT * FROM orders ORDER BY id') == orders
        assert _rows(observer, 'SELECT name FROM wp3_seed_state ORDER BY name') == markers
        repaired_version = _scalar(observer, 'PRAGMA schema_version')
        assert repaired_version > damaged_version
        corrected = tuple(observer.iterdump())
        recheck = _trace_schema_initialization(observer)
        assert recheck[0] == 'BEGIN IMMEDIATE'
        assert recheck[-1] == 'COMMIT'
        assert any('SQLITE_MASTER' in sql and 'INDEX' in sql for sql in recheck[1:-1])
        assert not any(sql.startswith(writes) for sql in recheck)
        assert _scalar(observer, 'PRAGMA schema_version') == repaired_version
        assert observer.total_changes == 0
        assert tuple(observer.iterdump()) == corrected
    with closing(db.get_connection(path)) as reopened:
        assert _rows(reopened, index_query) == [('user_id',), ('status',)]
        assert _rows(reopened, 'SELECT * FROM orders ORDER BY id') == orders
        assert _scalar(reopened, 'PRAGMA schema_version') == repaired_version
        assert reopened.total_changes == 0


def test_nested_transactions_preserve_outer_work_and_original_constraint_error():
    with closing(db.get_connection(':memory:')) as conn:
        with db.transaction(conn):
            conn.execute('UPDATE categories SET sort = 41 WHERE id = 1')
            with pytest.raises(sqlite3.IntegrityError, match='UNIQUE constraint failed'):
                with db.transaction(conn):
                    conn.execute('UPDATE categories SET sort = 99 WHERE id = 1')
                    conn.execute("UPDATE users SET username = 'admin' WHERE id = 2")
            assert conn.in_transaction
            assert _scalar(conn, 'SELECT sort FROM categories WHERE id = 1') == 41
            with db.transaction(conn):
                conn.execute('UPDATE categories SET sort = 42 WHERE id = 2')
        before = tuple(conn.iterdump())
        with pytest.raises(sqlite3.IntegrityError, match='UNIQUE constraint failed'):
            with db.transaction(conn):
                conn.execute('DELETE FROM dishes WHERE id = 1')
                with db.transaction(conn):
                    conn.execute("UPDATE OR ROLLBACK users SET username = 'admin' WHERE id = 2")
        assert not conn.in_transaction
        assert tuple(conn.iterdump()) == before
        assert _rows(conn, 'SELECT sort FROM categories WHERE id IN (1, 2) ORDER BY id') == [(41,), (42,)]
        assert _scalar(conn, 'SELECT name FROM dishes WHERE id = 1') == '宫保鸡丁'


def test_managed_object_ownership_and_stale_definitions_on_reconnect(tmp_path):
    path = tmp_path / 'catalog.db'
    with closing(db.get_connection(path)) as conn:
        original = _rows(conn, 'SELECT * FROM wp3_seed_state ORDER BY name')
        with db.transaction(conn):
            conn.execute('DROP INDEX idx_orders_idempotency_key')
            conn.execute('CREATE INDEX IDX_ORDERS_IDEMPOTENCY_KEY ON merchants(enabled)')
        before = tuple(conn.iterdump())
        with pytest.raises(sqlite3.IntegrityError, match='idx_orders_idempotency_key 已被其他表 merchants 占用'):
            db.get_connection(path).close()
        assert tuple(conn.iterdump()) == before
        with db.transaction(conn):
            conn.execute('DROP INDEX IDX_ORDERS_IDEMPOTENCY_KEY')
            conn.execute(
                'CREATE UNIQUE INDEX IDX_ORDERS_IDEMPOTENCY_KEY '
                'ON orders(idempotency_key COLLATE NOCASE DESC) WHERE user_id > 0'
            )
            conn.execute(
                'CREATE TRIGGER wp3_items_dish_insert AFTER INSERT ON merchants BEGIN SELECT NEW.id; END'
            )
            _reject(conn, '受管触发器 wp3_items_dish_insert 已被其他表占用')
            conn.execute('DROP TRIGGER wp3_items_dish_insert')
            conn.execute('CREATE TRIGGER wp3_orders_expiry_insert AFTER INSERT ON orders BEGIN SELECT 1; END')
            conn.execute('DROP TRIGGER wp3_categories_enabled_update')
            conn.execute(
                'CREATE TRIGGER wp3_categories_enabled_update AFTER UPDATE ON categories BEGIN SELECT 1; END'
            )
            conn.execute('UPDATE categories SET enabled = 0 WHERE id = 2')
            conn.execute('DROP INDEX idx_merchants_review_enabled')
            conn.execute('CREATE INDEX idx_merchants_review_enabled ON merchants(enabled, review_status)')
    with closing(db.get_connection(path)) as conn:
        assert _rows(conn, 'SELECT status, enabled FROM categories WHERE id = 2') == [('disabled', 0)]
        assert _rows(
            conn,
            "SELECT [unique], partial FROM pragma_index_list('orders') "
            "WHERE name = 'idx_orders_idempotency_key'",
        ) == [(1, 0)]
        assert _rows(
            conn,
            "SELECT name, [desc], coll FROM pragma_index_xinfo('idx_orders_idempotency_key') WHERE [key] = 1",
        ) == [('idempotency_key', 0, 'BINARY')]
        assert _rows(
            conn, "SELECT name FROM pragma_index_info('idx_merchants_review_enabled') ORDER BY seqno",
        ) == [('review_status',), ('enabled',)]
        assert not _rows(conn, "SELECT name FROM sqlite_master WHERE name = 'wp3_orders_expiry_insert'")
        assert _rows(conn, 'SELECT * FROM wp3_seed_state ORDER BY name') == original
        with db.transaction(conn):
            conn.execute('UPDATE categories SET enabled = 1 WHERE id = 2')
            assert _rows(conn, 'SELECT status, enabled FROM categories WHERE id = 2') == [('enabled', 1)]
            conn.execute("UPDATE categories SET status = 'disabled' WHERE id = 2")
        version = _scalar(conn, 'PRAGMA schema_version')
    with closing(db.get_connection(path)) as conn:
        assert _rows(conn, 'SELECT status, enabled FROM categories WHERE id = 2') == [('disabled', 0)]
        assert _scalar(conn, 'PRAGMA schema_version') == version
        assert conn.total_changes == 0


@pytest.mark.parametrize('fault', ('inconsistent_row', 'obsolete_trigger', 'missing_trigger'))
def test_category_preflight_repairs_each_isolated_fault_on_reconnect(tmp_path, fault):
    path = tmp_path / 'isolated_categories.db'
    index_query = "SELECT name, tbl_name, sql FROM sqlite_master WHERE type = 'index' ORDER BY name"
    trigger_query = (
        "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'categories' ORDER BY name"
    )
    state_query = 'SELECT status, enabled FROM categories WHERE id = 2'
    other_query = 'SELECT * FROM categories WHERE id <> 2 ORDER BY id'
    marker_query = 'SELECT name FROM wp3_seed_state ORDER BY name'
    trigger_name = 'wp3_categories_enabled_update'
    with closing(db.get_connection(path)) as conn:
        original_triggers = dict(_rows(conn, trigger_query))
        indexes = _rows(conn, index_query)
        markers = _rows(conn, marker_query)
        other_categories = _rows(conn, other_query)
        links = _rows(conn, 'SELECT id, category_id FROM dishes ORDER BY id')
        columns = _rows(conn, 'PRAGMA table_info(categories)')
        assert _rows(conn, state_query) == [('enabled', 1)]
        with db.transaction(conn):
            conn.execute('DROP TRIGGER wp3_categories_enabled_update')
            if fault == 'inconsistent_row':
                conn.execute('UPDATE categories SET enabled = 0 WHERE id = 2')
                conn.execute(original_triggers[trigger_name])
            elif fault == 'obsolete_trigger':
                conn.execute(
                    'CREATE TRIGGER wp3_categories_enabled_update AFTER UPDATE OF status, enabled ON categories '
                    'BEGIN SELECT NEW.id; END'
                )
        assert _rows(conn, index_query) == indexes
        assert _rows(conn, marker_query) == markers
        assert _rows(conn, 'PRAGMA table_info(categories)') == columns
        installed = dict(_rows(conn, trigger_query))
        if fault == 'inconsistent_row':
            assert installed == original_triggers
            assert _rows(conn, state_query) == [('enabled', 0)]
        else:
            assert _rows(conn, state_query) == [('enabled', 1)]
            assert installed['wp3_categories_enabled_insert'] == original_triggers['wp3_categories_enabled_insert']
            if fault == 'obsolete_trigger':
                assert installed[trigger_name] != original_triggers[trigger_name]
            else:
                assert trigger_name not in installed
        assert _rows(conn, other_query) == other_categories
    expected = ('disabled', 0) if fault == 'inconsistent_row' else ('enabled', 1)
    opposite = ('enabled', 1) if expected[1] == 0 else ('disabled', 0)
    with closing(db.get_connection(path)) as conn:
        assert _rows(conn, state_query) == [expected]
        assert dict(_rows(conn, trigger_query)) == original_triggers
        assert _rows(conn, index_query) == indexes
        assert _rows(conn, marker_query) == markers
        assert _rows(conn, other_query) == other_categories
        assert _rows(conn, 'SELECT id, category_id FROM dishes ORDER BY id') == links
        with db.transaction(conn):
            conn.execute('UPDATE categories SET enabled = ? WHERE id = 2', (opposite[1],))
            assert _rows(conn, state_query) == [opposite]
            conn.execute('UPDATE categories SET status = ? WHERE id = 2', (expected[0],))
            assert _rows(conn, state_query) == [expected]
        version = _scalar(conn, 'PRAGMA schema_version')
        persisted = tuple(conn.iterdump())
    with closing(db.get_connection(path)) as conn:
        assert conn.total_changes == 0
        assert not conn.in_transaction
        assert _scalar(conn, 'PRAGMA schema_version') == version
        assert _rows(conn, state_query) == [expected]
        assert tuple(conn.iterdump()) == persisted


def test_category_column_replacement_and_trigger_side_effect_rollback(tmp_path):
    with closing(db.get_connection(tmp_path / 'categories.db')) as conn:
        links = _rows(conn, 'SELECT id, category_id FROM dishes ORDER BY id')
        sequence = _scalar(conn, "SELECT seq FROM sqlite_sequence WHERE name = 'categories'")
        with db.transaction(conn):
            _remove_category_sync(conn)
            conn.execute('ALTER TABLE categories DROP COLUMN enabled')
            conn.execute('ALTER TABLE categories ADD COLUMN enabled INTEGER DEFAULT 1')
            db.init_schema(conn)
            assert _scalar(conn, 'SELECT COUNT(*) FROM categories WHERE enabled = 1') == 10
            _remove_category_sync(conn)
            conn.execute('ALTER TABLE categories DROP COLUMN enabled')
            conn.execute("UPDATE categories SET status = 'disabled' WHERE id = 2")
            db.init_schema(conn)
            assert _rows(conn, 'SELECT status, enabled FROM categories WHERE id = 2') == [('disabled', 0)]
            _remove_category_sync(conn)
            conn.execute('ALTER TABLE categories DROP COLUMN status')
            conn.execute('UPDATE categories SET enabled = 0 WHERE id = 2')
            db.init_schema(conn)
            assert _rows(conn, 'SELECT status, enabled FROM categories WHERE id = 2') == [('disabled', 0)]
            _remove_category_sync(conn)
            conn.execute('ALTER TABLE categories DROP COLUMN status')
            conn.execute("ALTER TABLE categories ADD COLUMN status TEXT COLLATE NOCASE DEFAULT 'enabled'")
            conn.execute("UPDATE categories SET status = 'ENABLED' WHERE id = 1")
            conn.execute('UPDATE categories SET status = NULL WHERE id = 3')
            conn.execute('CREATE INDEX idx_categories_status_sort ON categories(status, sort)')
            conn.execute('CREATE TABLE category_events (category_id INTEGER)')
            conn.execute(
                'CREATE TRIGGER watch_categories AFTER UPDATE ON categories '
                'BEGIN INSERT INTO category_events VALUES (NEW.id); END'
            )
            _reject(conn, '分类状态恢复不完整或产生额外写入')
            assert not _rows(conn, 'SELECT * FROM category_events')
            conn.execute('DROP TRIGGER watch_categories')
            db.init_schema(conn)
        assert _rows(conn, 'SELECT id, status, enabled FROM categories WHERE id <= 4 ORDER BY id') == [
            (1, 'disabled', 0), (2, 'disabled', 0), (3, 'disabled', 0), (4, 'enabled', 1),
        ]
        assert _rows(
            conn,
            "SELECT name, type, [notnull], dflt_value FROM pragma_table_info('categories') "
            "WHERE name IN ('status', 'enabled') ORDER BY name",
        ) == [('enabled', 'INTEGER', 1, '1'), ('status', 'TEXT', 1, "'enabled'")]
        assert _rows(conn, 'SELECT id, category_id FROM dishes ORDER BY id') == links
        assert _scalar(conn, "SELECT seq FROM sqlite_sequence WHERE name = 'categories'") == sequence
        with db.transaction(conn):
            conn.execute(
                'INSERT INTO categories (name, status, enabled, created_at, updated_at) '
                "VALUES ('矛盾状态', 'enabled', 0, ?, ?)", (_CREATED, _CREATED),
            )
            assert _rows(conn, 'SELECT id, status, enabled FROM categories WHERE id > 10') == [
                (sequence + 1, 'disabled', 0),
            ]
            conn.execute("UPDATE categories SET status = 'enabled' WHERE id = 1")
            conn.execute('UPDATE categories SET enabled = 1 WHERE id = 2')
        assert _rows(conn, 'SELECT status, enabled FROM categories WHERE id <= 2 ORDER BY id') == [
            ('enabled', 1), ('enabled', 1),
        ]
        assert not _rows(conn, 'PRAGMA foreign_key_check')


def test_cart_quantity_check_alone_requires_rebuild_on_reconnect(tmp_path):
    path = tmp_path / 'cart_quantity_limit.db'
    index_query = (
        "SELECT name, sql FROM sqlite_master WHERE type = 'index' AND tbl_name = 'cart_items' ORDER BY name"
    )
    row_query = 'SELECT id, user_id, store_id, dish_id, spec, quantity, created_at FROM cart_items ORDER BY id'
    table_query = "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'cart_items'"
    marker_query = 'SELECT name FROM wp3_seed_state ORDER BY name'
    original = [(17, 2, 1, 1, '少辣', 10, _CREATED), (18, 3, 1, 2, '原味', 1, _EXPIRES)]
    with closing(db.get_connection(path)) as conn:
        columns = _rows(conn, 'PRAGMA table_info(cart_items)')
        references = _rows(conn, 'PRAGMA foreign_key_list(cart_items)')
        indexes = _rows(conn, index_query)
        markers = _rows(conn, marker_query)
        with db.transaction(conn):
            conn.execute('DROP TABLE cart_items')
            conn.execute(
                'CREATE TABLE cart_items ('
                'id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL REFERENCES users(id), '
                'store_id INTEGER NOT NULL REFERENCES merchants(id), dish_id INTEGER NOT NULL REFERENCES dishes(id), '
                'spec TEXT NOT NULL, quantity INTEGER NOT NULL CHECK(quantity BETWEEN 1 AND 10), '
                "created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')), "
                'UNIQUE(user_id, store_id, dish_id, spec))'
            )
            conn.execute('CREATE UNIQUE INDEX idx_cart_items_quad ON cart_items(user_id, store_id, dish_id, spec)')
            conn.execute('CREATE INDEX idx_cart_items_user ON cart_items(user_id)')
            conn.executemany('INSERT INTO cart_items VALUES (?, ?, ?, ?, ?, ?, ?)', original)
            with pytest.raises(sqlite3.IntegrityError, match='CHECK constraint failed'):
                conn.execute('UPDATE cart_items SET quantity = 99 WHERE id = 17')
        assert _rows(conn, row_query) == original
        assert _rows(conn, 'PRAGMA table_info(cart_items)') == columns
        assert _rows(conn, 'PRAGMA foreign_key_list(cart_items)') == references
        assert _rows(conn, index_query) == indexes
        assert _rows(conn, marker_query) == markers
        assert 'CHECK' in _scalar(conn, table_query).upper()
        old_version = _scalar(conn, 'PRAGMA schema_version')
    with closing(db.get_connection(path)) as conn:
        assert _rows(conn, row_query) == original
        assert _scalar(conn, 'PRAGMA schema_version') > old_version
        assert 'CHECK' not in _scalar(conn, table_query).upper()
        assert _rows(conn, 'PRAGMA table_info(cart_items)') == columns
        assert _rows(conn, 'PRAGMA foreign_key_list(cart_items)') == references
        assert _rows(conn, index_query) == indexes
        assert _rows(conn, marker_query) == markers
        with db.transaction(conn):
            changed = conn.execute('UPDATE cart_items SET quantity = 99 WHERE id = 17')
            assert changed.rowcount == 1
            with pytest.raises(sqlite3.IntegrityError, match='UNIQUE'):
                conn.execute(
                    "INSERT INTO cart_items (user_id, store_id, dish_id, spec, quantity) VALUES (2, 1, 1, '少辣', 1)"
                )
            with pytest.raises(sqlite3.IntegrityError, match='FOREIGN KEY'):
                conn.execute('UPDATE cart_items SET dish_id = 99999 WHERE id = 18')
        expected = [(17, 2, 1, 1, '少辣', 99, _CREATED), original[1]]
        assert _rows(conn, row_query) == expected
        version = _scalar(conn, 'PRAGMA schema_version')
    with closing(db.get_connection(path)) as conn:
        assert conn.total_changes == 0
        assert _scalar(conn, 'PRAGMA schema_version') == version
        assert _rows(conn, row_query) == expected
        assert not _rows(conn, 'PRAGMA foreign_key_check')


def test_cart_rebuild_rejects_bad_rows_and_preserves_business_objects(tmp_path):
    path = tmp_path / 'cart.db'
    with closing(db.get_connection(path)) as conn:
        with db.transaction(conn):
            conn.execute('DROP TABLE cart_items')
            assert not db._cart_ready(conn)
            conn.execute(
                'CREATE TABLE cart_items (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, '
                'store_id INTEGER NOT NULL, dish_id INTEGER NOT NULL, spec TEXT, quantity, '
                "created_at TEXT NOT NULL DEFAULT 'old')"
            )
            conn.executemany(
                'INSERT INTO cart_items VALUES (?, ?, ?, ?, ?, ?, ?)',
                [(11, 2, 1, 1, None, '99', _CREATED), (12, 3, 1, 2, '微辣', '1', _CREATED),
                 (120, 3, 1, 3, '旧规格', 2, _CREATED)],
            )
            conn.execute('DELETE FROM cart_items WHERE id = 120')
            conn.execute('CREATE TABLE cart_events (item_id INTEGER, note TEXT)')
            conn.execute('CREATE INDEX idx_cart_items_user ON cart_items(dish_id)')
            conn.execute('CREATE UNIQUE INDEX [one bulk] ON [cart_items](user_id) WHERE quantity = 99')
            conn.execute('CREATE INDEX "sp""ec" ON `cart_items`(spec)')
            conn.execute(
                'CREATE TRIGGER `cart``entry` AFTER INSERT ON cart_items '
                "BEGIN INSERT INTO cart_events VALUES (NEW.id, 'add;' || NEW.spec); END"
            )
        for value in (0, -1, 100, 1.5, '01', '100', ' 9', '9\x00tail', b'9', None):
            conn.execute('BEGIN IMMEDIATE')
            conn.execute('UPDATE cart_items SET quantity = ? WHERE id = 11', (value,))
            _reject(conn, '数量必须为 1 至 99 的整数')
            assert _scalar(conn, 'SELECT quantity FROM cart_items WHERE id = 11') == value
            conn.rollback()
        _reject_edits(conn, [
            ('UPDATE cart_items SET store_id = 2 WHERE id = 12', (), '购物车跨店或菜品归属'),
            ('UPDATE cart_items SET user_id = 2, store_id = 2, dish_id = 7 WHERE id = 12', (), '购物车跨店'),
            ('UPDATE cart_items SET user_id = 2, dish_id = 1, spec = NULL WHERE id = 12', (), 'UNIQUE'),
        ])
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('PRAGMA defer_foreign_keys = ON')
        conn.execute('UPDATE cart_items SET dish_id = 9999 WHERE id = 11')
        _reject(conn, '购物车条目引用的用户、店铺或菜品不存在')
        conn.rollback()
        objects = _rows(
            conn,
            "SELECT name, sql FROM sqlite_master WHERE tbl_name = 'cart_items' "
            "AND type IN ('index', 'trigger') AND name <> 'idx_cart_items_user' ORDER BY name",
        )
        db.init_schema(conn)
        assert _rows(
            conn, 'SELECT id, user_id, spec, quantity, typeof(quantity), created_at FROM cart_items ORDER BY id',
        ) == [(11, 2, 'standard', 99, 'integer', _CREATED), (12, 3, '微辣', 1, 'integer', _CREATED)]
        assert not _rows(conn, 'SELECT * FROM cart_events')
        assert _rows(
            conn,
            "SELECT name, sql FROM sqlite_master WHERE tbl_name = 'cart_items' AND sql IS NOT NULL "
            "AND type IN ('index', 'trigger') AND name NOT LIKE 'idx_cart_items_%' ORDER BY name",
        ) == objects
        insert = 'INSERT INTO cart_items (user_id, store_id, dish_id, spec, quantity) VALUES (2, 1, 1, ?, ?)'
        with db.transaction(conn):
            with pytest.raises(sqlite3.IntegrityError, match='UNIQUE'):
                conn.execute(insert, ('standard', 1))
            with pytest.raises(sqlite3.IntegrityError, match='UNIQUE'):
                conn.execute(insert, ('不同规格', 99))
            assert not _rows(conn, 'SELECT * FROM cart_events')
            assert conn.execute(insert, ('Standard', 1)).lastrowid == 121
        assert _rows(conn, 'SELECT * FROM cart_events') == [(121, 'add;Standard')]
    with closing(db.get_connection(path)) as conn:
        assert conn.total_changes == 0
        assert _rows(conn, 'SELECT id, quantity FROM cart_items ORDER BY id') == [(11, 99), (12, 1), (121, 1)]
        assert _rows(conn, 'SELECT * FROM cart_events') == [(121, 'add;Standard')]
        assert not _rows(conn, 'PRAGMA foreign_key_check')


def test_cart_missing_columns_and_obsolete_constraints(tmp_path):
    with closing(db.get_connection(tmp_path / 'cart_shapes.db')) as conn:
        with db.transaction(conn):
            conn.execute('DROP TABLE cart_items')
            conn.execute(
                'CREATE TABLE cart_items (serial INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, '
                'store_id INTEGER NOT NULL, dish_id INTEGER NOT NULL, quantity INTEGER NOT NULL, '
                "spec TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT 'old')"
            )
            conn.execute("INSERT INTO cart_items VALUES (7, 2, 1, 1, 1, '原味', 'old')")
            _reject(conn, '购物车缺少必需列 id')
            conn.execute('ALTER TABLE cart_items ADD COLUMN id INTEGER')
            _reject(conn, '购物车条目缺少 ID')
            conn.execute('UPDATE cart_items SET id = 7')
            _reject(conn, 'cart_items 含迁移表无法保留的列')
            assert _rows(conn, 'SELECT serial, id, spec FROM cart_items') == [(7, 7, '原味')]
            conn.execute('DROP TABLE cart_items')
            conn.execute(
                'CREATE TABLE cart_items (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, '
                'store_id INTEGER NOT NULL, dish_id INTEGER NOT NULL, quantity INTEGER CHECK(quantity <= 10))'
            )
            conn.execute('INSERT INTO cart_items VALUES (13, 2, 1, 1, 10)')
            db.init_schema(conn)
            conn.execute('UPDATE cart_items SET quantity = 99 WHERE id = 13')
            assert _rows(conn, 'SELECT id, spec, quantity FROM cart_items') == [(13, 'standard', 99)]
            assert _scalar(conn, 'SELECT datetime(created_at) IS NOT NULL FROM cart_items') == 1
        definitions = (
            'CREATE TABLE cart_items (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, '
            'store_id INTEGER NOT NULL, dish_id INTEGER NOT NULL, spec TEXT NOT NULL, '
            'quantity INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT NULL)',
            'CREATE TABLE cart_items (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, '
            'store_id INTEGER NOT NULL, dish_id INTEGER NOT NULL, spec TEXT NOT NULL, '
            "quantity INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT 'old')",
            'CREATE TABLE cart_items (id INTEGER PRIMARY KEY AUTOINCREMENT, '
            'user_id INTEGER NOT NULL REFERENCES users(id), store_id INTEGER NOT NULL REFERENCES merchants(id), '
            'dish_id INTEGER NOT NULL REFERENCES dishes(id), spec TEXT NOT NULL, quantity INTEGER NOT NULL, '
            "created_at TEXT NOT NULL DEFAULT 'old', UNIQUE(user_id, store_id, dish_id, spec COLLATE NOCASE))",
            'CREATE TABLE cart_items (id INTEGER PRIMARY KEY AUTOINCREMENT, '
            'user_id INTEGER NOT NULL REFERENCES users(id), store_id INTEGER NOT NULL REFERENCES merchants(id), '
            'dish_id INTEGER NOT NULL REFERENCES dishes(id), spec TEXT NOT NULL, quantity INTEGER NOT NULL, '
            "created_at TEXT NOT NULL DEFAULT 'old', UNIQUE(id, spec), UNIQUE(store_id, user_id, dish_id, spec))",
        )
        for declaration in definitions:
            with db.transaction(conn):
                conn.execute('DROP TABLE cart_items')
                conn.execute(declaration)
                conn.execute("INSERT INTO cart_items VALUES (15, 2, 1, 1, 'A', 2, ?)", (_CREATED,))
                conn.execute(
                    'CREATE UNIQUE INDEX idx_cart_items_quad ON cart_items(user_id, store_id, dish_id, spec)'
                )
                conn.execute('CREATE INDEX idx_cart_items_user ON cart_items(user_id)')
                db.init_schema(conn)
                assert _rows(conn, 'SELECT id, spec, quantity, created_at FROM cart_items') == [
                    (15, 'A', 2, _CREATED),
                ]
                assert _scalar(conn, "SELECT COUNT(*) FROM pragma_foreign_key_list('cart_items')") == 3
                assert _rows(
                    conn,
                    "SELECT x.name FROM pragma_index_list('cart_items') AS i "
                    "JOIN pragma_index_xinfo(i.name) AS x ON x.[key] = 1 WHERE i.origin = 'u' ORDER BY x.seqno",
                ) == [('user_id',), ('store_id',), ('dish_id',), ('spec',)]
                conn.execute(
                    "INSERT INTO cart_items (user_id, store_id, dish_id, spec, quantity) VALUES (2, 1, 1, 'a', 1)"
                )
                assert _rows(conn, 'SELECT spec FROM cart_items ORDER BY id') == [('A',), ('a',)]


def test_native_expiry_and_empty_table_upgrade_keep_frozen_contract(tmp_path):
    with closing(db.get_connection(tmp_path / 'empty_orders.db')) as conn:
        for upgrade in (False, True):
            with db.transaction(conn):
                if upgrade:
                    conn.execute('ALTER TABLE orders DROP COLUMN pay_expire_at')
                    db.init_schema(conn)
                assert _rows(
                    conn,
                    "SELECT type, [notnull], dflt_value FROM pragma_table_info('orders') "
                    "WHERE name = 'pay_expire_at'",
                ) == [('TEXT', 1, None)]
                assert not _rows(conn, "SELECT name FROM sqlite_master WHERE name GLOB 'wp3_orders_expiry_*'")
                with pytest.raises(sqlite3.IntegrityError, match='NOT NULL'):
                    conn.execute(_NO_EXPIRY, (_CREATED, _CREATED))
                with pytest.raises(sqlite3.IntegrityError, match='NOT NULL'):
                    _order(conn, 1, expiry=None)
                _order(conn, 1, expiry='')
                assert _rows(conn, 'SELECT id, pay_expire_at FROM orders') == [(1, '')]
                conn.execute('DELETE FROM orders')
        _reject_edits(conn, [
            ('ALTER TABLE orders DROP COLUMN cancel_reason', (), 'orders.cancel_reason'),
        ])
        with db.transaction(conn):
            conn.execute('ALTER TABLE orders DROP COLUMN pay_expire_at')
            conn.execute('ALTER TABLE orders ADD COLUMN pay_expire_at TEXT')
            _reject(conn, '订单支付期限列的类型、非空约束或默认值不符合要求')
            assert not _rows(conn, 'SELECT * FROM orders')


def test_expiry_backfill_checks_offsets_side_effects_and_guard_repair(tmp_path):
    path = tmp_path / 'expiry.db'
    second_time = '2023-12-31T23:47:01-03:30'
    expected = [(1, _CREATED, _EXPIRES), (2, second_time, '2024-01-01T00:02:01-03:30')]
    with closing(db.get_connection(path)) as conn:
        with db.transaction(conn):
            _order(conn, 1)
            _order(conn, 2, user=3)
            conn.execute('UPDATE orders SET created_at = ? WHERE id = 2', (second_time,))
            conn.execute(
                'INSERT INTO order_items VALUES (9, 1, 1, ?, 1400, 1400, ?, 2, ?)',
                ('老菜名', '原味', _CREATED),
            )
            conn.execute('ALTER TABLE orders DROP COLUMN pay_expire_at')
        for value in ('无效时间', '2024-01-01T12:00:00', '9999-12-31T23:59:59+00:00', b'bad'):
            conn.execute('BEGIN IMMEDIATE')
            conn.execute('UPDATE orders SET created_at = ? WHERE id = 2', (value,))
            _reject(conn, '订单 2 的创建时间异常')
            assert _scalar(conn, 'SELECT created_at FROM orders WHERE id = 2') == value
            assert not _rows(conn, "SELECT name FROM pragma_table_info('orders') WHERE name = 'pay_expire_at'")
            conn.rollback()
        with db.transaction(conn):
            conn.execute('CREATE TABLE order_events (order_id INTEGER)')
            conn.execute(
                'CREATE TRIGGER record_order AFTER UPDATE ON orders '
                'BEGIN INSERT INTO order_events VALUES (NEW.id); END'
            )
            _reject(conn, '订单支付期限恢复不完整或产生额外写入')
            assert not _rows(conn, 'SELECT * FROM order_events')
            conn.execute('DROP TRIGGER record_order')
            db.init_schema(conn)
            assert _rows(conn, 'SELECT id, created_at, pay_expire_at FROM orders ORDER BY id') == expected
            assert _scalar(
                conn, "SELECT dflt_value FROM pragma_table_info('orders') WHERE name = 'pay_expire_at'",
            ) == "''"
            conn.execute('DROP TRIGGER wp3_orders_expiry_update')
            conn.execute('CREATE TRIGGER wp3_orders_expiry_update AFTER UPDATE ON orders BEGIN SELECT 1; END')
            conn.execute("UPDATE orders SET pay_expire_at = '' WHERE id = 1")
            _reject(conn, '已有订单缺少有效支付期限')
            conn.execute('UPDATE orders SET pay_expire_at = ? WHERE id = 1', (_EXPIRES,))
    with closing(db.get_connection(path)) as conn:
        assert _rows(conn, 'SELECT id, created_at, pay_expire_at FROM orders ORDER BY id') == expected
        assert _rows(conn, 'SELECT id, order_id, dish_name FROM order_items') == [(9, 1, '老菜名')]
        before = tuple(conn.iterdump())
        with db.transaction(conn):
            with pytest.raises(sqlite3.IntegrityError, match='orders.pay_expire_at'):
                conn.execute(_NO_EXPIRY, (_CREATED, _CREATED))
            with pytest.raises(sqlite3.IntegrityError, match='orders.pay_expire_at'):
                _order(conn, 3, expiry='')
            with pytest.raises(sqlite3.IntegrityError, match='orders.pay_expire_at'):
                conn.execute("UPDATE orders SET pay_expire_at = '' WHERE id = 2")
        assert tuple(conn.iterdump()) == before
        assert not _rows(conn, 'PRAGMA foreign_key_check')
    with closing(db.get_connection(path)) as conn:
        assert conn.total_changes == 0
        assert _rows(conn, 'SELECT id, created_at, pay_expire_at FROM orders ORDER BY id') == expected


def test_order_item_shape_snapshot_and_store_failures_are_atomic(tmp_path):
    with closing(db.get_connection(tmp_path / 'items.db')) as conn:
        with db.transaction(conn):
            _order(conn, 1)
            _order(conn, 2, store=2)
            conn.execute('DROP TABLE order_items')
            conn.execute('CREATE TABLE order_items (serial INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER)')
            _reject(conn, '订单明细缺少必要的历史快照字段')
            _old_items(conn)
            _item(conn, 8, 900, '已删除菜品', '')
        _reject_edits(conn, [
            ('DROP TABLE dishes', (), '已有订单明细缺少原始订单表或菜品表'),
            ('ALTER TABLE order_items ADD COLUMN created_at TEXT', (), '不符合原设计'),
            ('ALTER TABLE order_items ADD COLUMN unit_price_snapshot INTEGER', (), '不符合原设计'),
            ('ALTER TABLE order_items DROP COLUMN spec', (), '缺少必要的历史快照字段'),
            ('UPDATE order_items SET price = -1', (), '历史价格、数量或快照无法无损迁移'),
            ('UPDATE order_items SET quantity = 0', (), '历史价格、数量或快照无法无损迁移'),
            ('UPDATE order_items SET price = 3.5', (), '历史价格、数量或快照无法无损迁移'),
            ('UPDATE order_items SET spec = ?', (b'bad',), '历史价格、数量或快照无法无损迁移'),
            ("UPDATE order_items SET dish_name = '   '", (), '历史订单明细快照不完整'),
            ('UPDATE order_items SET dish_id = 7', (), '菜品归属冲突'),
            ('INSERT INTO order_items VALUES (9, 2, 900, ?, 1400, ?, 2)', ('另一店', '原味'), '菜品归属冲突'),
        ])
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('PRAGMA defer_foreign_keys = ON')
        conn.execute('ALTER TABLE order_items ADD COLUMN created_at TEXT')
        conn.execute('UPDATE order_items SET order_id = 999, dish_id = 1, created_at = ?', (_CREATED,))
        _reject(conn, '订单明细引用的订单或菜品不存在')
        conn.rollback()
        assert _rows(conn, 'SELECT id, dish_id, dish_name, price, spec FROM order_items') == [
            (8, 900, '已删除菜品', 1400, ''),
        ]
        with db.transaction(conn):
            conn.execute('UPDATE order_items SET dish_id = 1')
            db.init_schema(conn)
        assert _rows(
            conn,
            'SELECT id, dish_id, dish_name, price, unit_price_snapshot, spec, quantity, created_at FROM order_items',
        ) == [(8, 1, '已删除菜品', 1400, 1400, '', 2, _CREATED)]
        assert _scalar(conn, 'SELECT price FROM dishes WHERE id = 1') == 2800
        assert not _rows(conn, 'PRAGMA foreign_key_check')


def test_cascading_order_item_foreign_keys_are_replaced_without_repricing(tmp_path):
    with closing(db.get_connection(tmp_path / 'cascade.db')) as conn:
        with db.transaction(conn):
            _order(conn, 1)
            conn.execute('DROP TABLE order_items')
            conn.execute(
                'CREATE TABLE order_items (id INTEGER PRIMARY KEY AUTOINCREMENT, '
                'order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE, '
                'dish_id INTEGER NOT NULL REFERENCES dishes(id) ON UPDATE CASCADE, '
                'dish_name TEXT NOT NULL, price INTEGER NOT NULL, unit_price_snapshot INTEGER NOT NULL, '
                'spec TEXT NOT NULL, quantity INTEGER NOT NULL, created_at TEXT NOT NULL)'
            )
            conn.execute("INSERT INTO order_items VALUES (9, 1, 1, '历史名称', 1500, 1400, '旧规格', 2, ?)", (_EXPIRES,))
            conn.execute('CREATE INDEX item_price ON order_items(price)')
            original = _rows(conn, 'SELECT * FROM order_items')
            db.init_schema(conn)
            assert _rows(conn, 'SELECT * FROM order_items') == original
            assert _rows(
                conn,
                "SELECT [from], [table], on_update, on_delete FROM pragma_foreign_key_list('order_items') "
                'ORDER BY [from]',
            ) == [('dish_id', 'dishes', 'NO ACTION', 'NO ACTION'), ('order_id', 'orders', 'NO ACTION', 'NO ACTION')]
            with pytest.raises(sqlite3.IntegrityError, match='FOREIGN KEY'):
                conn.execute('DELETE FROM orders WHERE id = 1')
            with pytest.raises(sqlite3.IntegrityError, match='FOREIGN KEY'):
                conn.execute('UPDATE dishes SET id = 101 WHERE id = 1')
        assert _rows(conn, 'SELECT * FROM order_items') == original
        assert _rows(conn, "SELECT name FROM pragma_index_info('item_price')") == [('price',)]
        assert _scalar(conn, 'SELECT COUNT(*) FROM orders') == 1


def test_historical_items_guard_parent_identity_and_return_to_native_foreign_keys(tmp_path):
    path = tmp_path / 'history.db'
    with closing(db.get_connection(path)) as conn:
        with db.transaction(conn):
            _order(conn, 1)
            _order(conn, 2, store=2, user=3)
            _old_items(conn)
            _item(conn, 1, 1, '旧宫保鸡丁', '旧规格')
            for number, dish, spec in (
                (2, 41, ''), (3, 42, '   '), (4, 45, '小份'), (5, _MAX_ID - 1, ''), (6, _MAX_ID, ' '),
            ):
                _item(conn, number, dish, '历史菜', spec)
    with closing(db.get_connection(path)) as conn:
        assert _rows(
            conn, 'SELECT dish_id, spec, unit_price_snapshot, created_at FROM order_items ORDER BY id',
        ) == [
            (1, '旧规格', 1400, _CREATED), (41, '', 1400, _CREATED), (42, '   ', 1400, _CREATED),
            (45, '小份', 1400, _CREATED), (_MAX_ID - 1, '', 1400, _CREATED), (_MAX_ID, ' ', 1400, _CREATED),
        ]
        assert _scalar(conn, "SELECT seq FROM sqlite_sequence WHERE name = 'dishes'") == 45
        with db.transaction(conn):
            conn.execute('DROP TRIGGER wp3_items_dish_update')
            conn.execute('CREATE TRIGGER wp3_items_dish_update BEFORE UPDATE ON order_items BEGIN SELECT 1; END')
            conn.execute('DROP TRIGGER wp3_items_order_parent_insert')
            db.init_schema(conn)
            assert _scalar(conn, "SELECT COUNT(*) FROM sqlite_master WHERE name GLOB 'wp3_items_*'") == 7
            before = tuple(conn.iterdump())
            invalid = (
                'INSERT INTO order_items SELECT 99, 1, 7, dish_name, price, unit_price_snapshot, spec, quantity, '
                'created_at FROM order_items WHERE id = 1',
                'UPDATE order_items SET dish_id = 7 WHERE id = 1',
                'UPDATE order_items SET order_id = 2 WHERE id = 2',
                'DELETE FROM dishes WHERE id = 1',
                'UPDATE dishes SET store_id = 2 WHERE id = 1',
                'UPDATE dishes SET id = 41 WHERE id = 2',
                'INSERT OR REPLACE INTO dishes SELECT * FROM dishes WHERE id = 1',
                'INSERT INTO dishes SELECT 41, store_id, category_id, name, price, description, spec, on_sale, '
                'created_at, updated_at FROM dishes WHERE id = 2',
                'UPDATE orders SET store_id = 2 WHERE id = 1',
                'INSERT OR REPLACE INTO orders SELECT * FROM orders WHERE id = 1',
            )
            for statement in invalid:
                with pytest.raises(sqlite3.IntegrityError, match='FOREIGN KEY constraint failed'):
                    conn.execute(statement)
                assert tuple(conn.iterdump()) == before
            assert _dish(conn, '历史迁移后新增') == 46
            conn.execute('UPDATE dishes SET price = 3800 WHERE id = 1')
            conn.execute('UPDATE order_items SET dish_id = dish_id WHERE id = 2')
        assert _scalar(conn, 'SELECT unit_price_snapshot FROM order_items WHERE id = 1') == 1400
        assert _scalar(conn, 'SELECT COUNT(*) FROM dishes WHERE id IN (41, 42, 45)') == 0
    with closing(db.get_connection(path)) as conn:
        assert conn.total_changes == 0
        assert _scalar(conn, 'SELECT COUNT(*) FROM order_items') == 6
        with db.transaction(conn):
            conn.execute('DELETE FROM order_items WHERE dish_id <> 1')
            db.init_schema(conn)
        assert not _rows(conn, "SELECT name FROM sqlite_master WHERE name GLOB 'wp3_items_*'")
        assert _rows(
            conn, "SELECT [table] FROM pragma_foreign_key_list('order_items') ORDER BY [table]",
        ) == [('dishes',), ('orders',)]
        assert _rows(conn, 'SELECT id, dish_name, unit_price_snapshot FROM order_items') == [(1, '旧宫保鸡丁', 1400)]
        assert not _rows(conn, 'PRAGMA foreign_key_check')


def test_unversioned_history_seeds_across_reserved_ranges_and_retries_atomically(tmp_path):
    path = tmp_path / 'reserved.db'
    with closing(db.get_connection(path)) as conn:
        with db.transaction(conn):
            conn.execute('DROP TABLE dishes')
            db.init_schema(conn)
            conn.execute("DELETE FROM wp3_seed_state WHERE name IN ('dishes', 'dishes_v1_2')")
            _order(conn, 1)
            _old_items(conn)
            _item(conn, 1, _MAX_ID, '旧菜', '')
        conn.execute('BEGIN IMMEDIATE')
        db.init_schema(conn)
        assert _dish(conn, '首个可用菜号') == 1
        conn.rollback()
        with db.transaction(conn):
            _item(conn, 2, 1, '宫保鸡丁')
            _item(conn, 3, 2, '麻婆豆腐', '')
            _item(conn, 4, 5, '白切鸡')
            _item(conn, 5, 6, '下架甲')
            _item(conn, 6, 9, '下架乙')
            _item(conn, 7, _MAX_ID - 1, '下架丙')
            conn.execute(
                'CREATE TRIGGER business_filter BEFORE INSERT ON dishes '
                "WHEN NEW.name = '水煮牛肉' BEGIN SELECT RAISE(IGNORE); END"
            )
        _reject(conn, '历史菜号预留期间补种数量不一致', db.init_db)
        assert _scalar(conn, 'SELECT COUNT(*) FROM dishes') == 0
        assert not _rows(conn, "SELECT seq FROM sqlite_sequence WHERE name = 'dishes'")
        assert not _rows(conn, "SELECT name FROM wp3_seed_state WHERE name LIKE 'dishes%'")
        conn.execute('DROP TRIGGER business_filter')
        counts = db.init_db(conn)
        assert counts['dishes'] == 39
        assert counts['order_items'] == 7
        assert _rows(conn, 'SELECT id FROM dishes ORDER BY id') == [
            (i,) for i in range(3, 45) if i not in (5, 6, 9)
        ]
        assert not _rows(conn, "SELECT id FROM dishes WHERE store_id = 1 AND name = '宫保鸡丁'")
        assert _rows(conn, "SELECT id, store_id, spec FROM dishes WHERE name = '麻婆豆腐'") == [(3, 1, 'standard')]
        assert _rows(conn, "SELECT store_id FROM dishes WHERE name = '白切鸡'") == [(2,)]
        assert _rows(conn, 'SELECT dish_id, spec FROM order_items WHERE id = 3') == [(2, '')]
        before = tuple(conn.iterdump())
        assert db.init_db(conn) == counts
        assert tuple(conn.iterdump()) == before
        with db.transaction(conn):
            assert _dish(conn, '补种后新增') == 45
    with closing(db.get_connection(path)) as conn:
        assert conn.total_changes == 0
        assert _scalar(conn, "SELECT seq FROM sqlite_sequence WHERE name = 'dishes'") == 45
        assert _scalar(conn, 'SELECT COUNT(*) FROM dishes') == 40
        assert not _rows(conn, 'PRAGMA foreign_key_check')


def test_dish_number_exhaustion_and_invalid_sequence_roll_back_entire_upgrade(tmp_path):
    with closing(db.get_connection(tmp_path / 'limit.db')) as conn:
        with db.transaction(conn):
            _order(conn, 1)
            _old_items(conn)
            _item(conn, 1, _MAX_ID - 1, '历史甲')
            _item(conn, 2, _MAX_ID, '历史乙')
        for value in (-1, 'invalid'):
            conn.execute('BEGIN IMMEDIATE')
            conn.execute("UPDATE sqlite_sequence SET seq = ? WHERE name = 'dishes'", (value,))
            _reject(conn, '菜品自增序列或主键异常')
            assert _scalar(conn, "SELECT seq FROM sqlite_sequence WHERE name = 'dishes'") == value
            conn.rollback()
        for floor in (_MAX_ID, _MAX_ID - 2):
            conn.execute('BEGIN IMMEDIATE')
            _dish(conn, '曾经使用的高位菜号', floor)
            conn.execute('DELETE FROM dishes WHERE id = ?', (floor,))
            _reject(conn, '菜品可用编号不足')
            assert _scalar(conn, "SELECT seq FROM sqlite_sequence WHERE name = 'dishes'") == floor
            assert _scalar(conn, 'SELECT COUNT(*) FROM order_items') == 2
            conn.rollback()
        with db.transaction(conn):
            conn.execute("DELETE FROM wp3_seed_state WHERE name = 'dishes_v1_2'")
            conn.execute('DELETE FROM dishes WHERE id = 40')
        conn.execute('BEGIN IMMEDIATE')
        _dish(conn, '仅剩一个空号', _MAX_ID - 3)
        conn.execute('DELETE FROM dishes WHERE id = ?', (_MAX_ID - 3,))
        _reject(conn, '菜品可用编号不足', db.init_db)
        assert _scalar(conn, 'SELECT COUNT(*) FROM dishes') == 39
        assert not _rows(conn, "SELECT name FROM wp3_seed_state WHERE name = 'dishes_v1_2'")
        conn.rollback()
        with db.transaction(conn):
            _dish(conn, '剩余两个空号', _MAX_ID - 4)
            conn.execute('DELETE FROM dishes WHERE id = ?', (_MAX_ID - 4,))
            assert db.init_db(conn)['dishes'] == 40
            assert _rows(conn, "SELECT id, store_id FROM dishes WHERE name = '手冲澳白拿铁'") == [
                (_MAX_ID - 3, 9),
            ]
            assert _dish(conn, '最后一个安全菜号') == _MAX_ID - 2
        assert _rows(conn, 'SELECT dish_id FROM order_items ORDER BY id') == [(_MAX_ID - 1,), (_MAX_ID,)]
        assert _scalar(conn, 'SELECT MAX(id) FROM dishes') == _MAX_ID - 2


def test_audit_detail_migration_retains_values_sequence_and_external_policy(tmp_path):
    path = tmp_path / 'audit.db'
    with closing(db.get_connection(path)) as conn:
        with db.transaction(conn):
            _audit(conn, 4, 'merchant.dish.update', 1)
            _audit(conn, 4, 'merchant.dish.delete', 2, result='denied')
            conn.execute('DELETE FROM audit_logs WHERE id = 2')
            conn.execute('ALTER TABLE audit_logs DROP COLUMN detail')
            db.init_schema(conn)
            assert _rows(conn, 'SELECT id, actor_user_id, action, detail, created_at FROM audit_logs') == [
                (1, 4, 'merchant.dish.update', '', _CREATED),
            ]
            conn.execute('ALTER TABLE audit_logs DROP COLUMN detail')
            conn.execute('ALTER TABLE audit_logs ADD COLUMN detail BLOB')
            _reject(conn, 'NOT NULL constraint failed')
            conn.execute('UPDATE audit_logs SET detail = 37')
            _reject(conn, '审计记录无法无损迁移')
            conn.execute('UPDATE audit_logs SET detail = ?', ('原始;明细',))
            conn.execute('CREATE INDEX legacy_policy ON /* old */ audit_logs(result)')
            before = tuple(conn.iterdump())
            with pytest.raises(sqlite3.DatabaseError, match='无法安全恢复 audit_logs 的 index'):
                db.init_schema(conn)
            assert tuple(conn.iterdump()) == before
            conn.execute('DROP INDEX legacy_policy')
            conn.execute('CREATE TABLE log_events (log_id INTEGER, note TEXT)')
            conn.execute(
                'CREATE TRIGGER [watch detail] AFTER UPDATE OF [detail], result ON [audit_logs] '
                "BEGIN INSERT INTO log_events VALUES (NEW.id, 'changed;' || NEW.detail); END"
            )
            conn.execute(
                "CREATE INDEX visible_logs ON audit_logs(target_id) WHERE result <> 'unknown;ignored'"
            )
            db.init_schema(conn)
            assert _rows(conn, 'SELECT id, target_id, result, detail FROM audit_logs') == [
                (1, '1', 'success', '原始;明细'),
            ]
            assert not _rows(conn, 'SELECT * FROM log_events')
            conn.execute("UPDATE audit_logs SET detail = '补记' WHERE id = 1")
            _audit(conn, 5, 'merchant.dish.update', 7)
        assert _rows(conn, 'SELECT * FROM log_events') == [(1, 'changed;补记')]
        assert _rows(conn, 'SELECT id, detail FROM audit_logs ORDER BY id') == [(1, '补记'), (3, '')]
    with closing(db.get_connection(path)) as conn:
        assert conn.total_changes == 0
        assert _rows(
            conn, "SELECT partial FROM pragma_index_list('audit_logs') WHERE name = 'visible_logs'",
        ) == [(1,)]
        assert _rows(conn, 'SELECT id, detail FROM audit_logs ORDER BY id') == [(1, '补记'), (3, '')]


def test_payment_legacy_inference_retries_refunds_and_rejected_ledger_changes(tmp_path):
    path = tmp_path / 'ledger.db'
    with closing(db.get_connection(path)) as conn:
        with db.transaction(conn):
            _order(conn, 1, status='pending_accept')
            _order(conn, 2, user=3, status='cancelled')
            _order(conn, 3, status='pending_pay')
            conn.execute('DROP TABLE payments')
            conn.execute(
                'CREATE TABLE payments (id INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER NOT NULL, '
                'amount, idempotency_key TEXT NOT NULL, result TEXT COLLATE NOCASE, created_at TEXT, updated_at TEXT)'
            )
            conn.executemany(
                'INSERT INTO payments VALUES (?, ?, 2800, ?, ?, ?, ?)',
                [(1, 1, 'pay:1:failed:a', 'failed', _CREATED, _CREATED),
                 (2, 1, 'pay:1:failed:b', 'failed', _CREATED, _CREATED),
                 (3, 1, 'pay:1:success', 'success', _CREATED, _EXPIRES),
                 (4, 2, 'pay:2:success', 'success', _CREATED, _EXPIRES),
                 (5, 3, 'pay:3:failed:a', 'failed', _CREATED, _CREATED)],
            )
        mismatch = '支付归属、金额、状态或成功记录数量与订单不符'
        _reject_edits(conn, [
            ('UPDATE payments SET amount = ? WHERE id = 1', ('2800',), '支付记录的主键、金额'),
            ('UPDATE payments SET amount = 2799 WHERE id = 1', (), mismatch),
            ("UPDATE payments SET result = 'success' WHERE id = 1", (), mismatch),
            ("UPDATE payments SET result = 'SUCCESS' WHERE id = 3", (), 'NOT NULL'),
            ("UPDATE payments SET result = 'success' WHERE id = 5", (), 'NOT NULL'),
            ('UPDATE payments SET order_id = 999 WHERE id = 2', (), 'NOT NULL'),
            ("UPDATE payments SET idempotency_key = 'pay:1:success' WHERE id = 2", (), 'UNIQUE'),
        ])
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('PRAGMA defer_foreign_keys = ON')
        conn.execute('UPDATE orders SET user_id = 999 WHERE id = 1')
        _reject(conn, '支付记录引用的订单或用户不存在')
        conn.rollback()
        db.init_schema(conn)
        expected = [
            (1, 1, 2, 2800, 'LEGACY-1', 'failed', 'failed'),
            (2, 1, 2, 2800, 'LEGACY-2', 'failed', 'failed'),
            (3, 1, 2, 2800, 'LEGACY-3', 'success', 'success'),
            (4, 2, 3, 2800, 'LEGACY-4', 'success', 'refunded'),
            (5, 3, 2, 2800, 'LEGACY-5', 'failed', 'failed'),
        ]
        query = 'SELECT id, order_id, user_id, amount, payment_no, result, status FROM payments ORDER BY id'
        assert _rows(conn, query) == expected
        assert _rows(conn, 'SELECT idempotency_key, created_at, updated_at FROM payments WHERE id = 4') == [
            ('pay:2:success', _CREATED, _EXPIRES),
        ]
        conn.execute('ALTER TABLE payments DROP COLUMN result')
        _reject_edits(conn, [
            ('UPDATE payments SET user_id = 3 WHERE id = 1', (), mismatch),
            ("UPDATE payments SET status = 'refunded' WHERE id = 3", (), mismatch),
            ("UPDATE payments SET status = 'unknown' WHERE id = 1", (), 'NOT NULL'),
        ])
        db.init_schema(conn)
        assert _rows(conn, query) == expected
        with db.transaction(conn):
            with pytest.raises(sqlite3.IntegrityError, match='UNIQUE'):
                conn.execute("UPDATE payments SET payment_no = 'LEGACY-3' WHERE id = 1")
            with pytest.raises(sqlite3.IntegrityError, match='UNIQUE'):
                conn.execute("UPDATE payments SET idempotency_key = 'pay:1:success' WHERE id = 1")
        assert _rows(conn, query) == expected
        assert not _rows(conn, 'PRAGMA foreign_key_check')
    with closing(db.get_connection(path)) as conn:
        assert conn.total_changes == 0
        assert _rows(conn, query) == expected
        assert _rows(conn, 'SELECT id, status FROM orders ORDER BY id') == [
            (1, 'pending_accept'), (2, 'cancelled'), (3, 'pending_pay'),
        ]


def test_payment_composite_and_partial_keys_cannot_replace_independent_unique_constraints(tmp_path):
    path = tmp_path / 'payment_keys.db'
    constraints = (
        "SELECT x.name, lower(x.coll) FROM pragma_index_list('payments') AS i "
        "JOIN pragma_index_xinfo(i.name) AS x ON x.[key] = 1 WHERE i.origin = 'u' "
        'AND (SELECT COUNT(*) FROM pragma_index_xinfo(i.name) WHERE [key] = 1) = 1 ORDER BY x.name'
    )
    with closing(db.get_connection(path)) as conn:
        with db.transaction(conn):
            _order(conn, 1, status='pending_pay')
            conn.execute('DROP TABLE payments')
            conn.execute(
                'CREATE TABLE payments (id INTEGER PRIMARY KEY AUTOINCREMENT, '
                'order_id INTEGER NOT NULL REFERENCES orders(id), user_id INTEGER NOT NULL REFERENCES users(id), '
                'amount INTEGER NOT NULL, payment_no TEXT NOT NULL, idempotency_key TEXT NOT NULL, '
                'result TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, '
                'UNIQUE(payment_no, idempotency_key))'
            )
            conn.execute('CREATE UNIQUE INDEX idx_payments_idempotency_key ON payments(idempotency_key)')
            conn.execute('CREATE INDEX idx_payments_order_status ON payments(order_id, status)')
            conn.execute("CREATE UNIQUE INDEX paid_numbers ON payments(payment_no) WHERE status = 'success'")
            conn.executemany(
                "INSERT INTO payments VALUES (?, 1, 2, 2800, ?, ?, 'failed', 'failed', ?, ?)",
                [(4, 'P-A', 'pay:1:failed:a', _CREATED, _CREATED),
                 (9, 'P-B', 'pay:1:failed:b', _CREATED, _EXPIRES)],
            )
        assert _rows(conn, constraints) == []
        original = _rows(conn, 'SELECT * FROM payments ORDER BY id')
        policy = _scalar(conn, "SELECT sql FROM sqlite_master WHERE name = 'paid_numbers'")
        orders = _rows(conn, 'SELECT * FROM orders ORDER BY id')
    with closing(db.get_connection(path)) as conn:
        assert _rows(conn, constraints) == [('idempotency_key', 'binary'), ('payment_no', 'binary')]
        assert _rows(conn, 'SELECT * FROM payments ORDER BY id') == original
        assert _rows(conn, 'SELECT * FROM orders ORDER BY id') == orders
        assert _scalar(conn, "SELECT sql FROM sqlite_master WHERE name = 'paid_numbers'") == policy
        with db.transaction(conn):
            with pytest.raises(sqlite3.IntegrityError, match='UNIQUE'):
                conn.execute("UPDATE payments SET payment_no = 'P-A' WHERE id = 9")
            with pytest.raises(sqlite3.IntegrityError, match='UNIQUE'):
                conn.execute("UPDATE payments SET idempotency_key = 'pay:1:failed:a' WHERE id = 9")
            assert _rows(conn, 'SELECT * FROM payments ORDER BY id') == original
            conn.execute("UPDATE payments SET payment_no = 'p-a' WHERE id = 9")
        assert _rows(conn, 'SELECT id, payment_no FROM payments ORDER BY id') == [(4, 'P-A'), (9, 'p-a')]
        version = _scalar(conn, 'PRAGMA schema_version')
    with closing(db.get_connection(path)) as conn:
        assert conn.total_changes == 0
        assert _scalar(conn, 'PRAGMA schema_version') == version
        assert _rows(conn, 'SELECT id, payment_no FROM payments ORDER BY id') == [(4, 'P-A'), (9, 'p-a')]
        assert not _rows(conn, 'PRAGMA foreign_key_check')


def test_original_full_batch_evidence_preserves_unaudited_store_and_menu_edits(tmp_path):
    path = tmp_path / 'original_batch.db'
    with closing(db.get_connection(path)) as conn:
        with db.transaction(conn):
            conn.execute("DELETE FROM wp3_seed_state WHERE name <> 'dishes'")
            conn.execute("UPDATE merchants SET store_name = '新招牌', description = '新介绍' WHERE id IN (5, 8)")
            conn.execute('DELETE FROM dishes WHERE store_id = 5 OR id = 40')
            conn.execute(
                "UPDATE dishes SET name = '本店沙拉', spec = '加量', price = 3999, description = '新配方' WHERE id = 32"
            )
        users = _rows(conn, 'SELECT * FROM users ORDER BY id')
        stores = _rows(conn, 'SELECT * FROM merchants ORDER BY id')
        menu = _rows(conn, 'SELECT * FROM dishes ORDER BY id')
        assert len(menu) == 34
    with closing(db.get_connection(path)) as conn:
        assert _rows(conn, 'SELECT * FROM users ORDER BY id') == users
        assert _rows(conn, 'SELECT * FROM merchants ORDER BY id') == stores
        assert _rows(conn, 'SELECT * FROM dishes ORDER BY id') == menu
        assert not _rows(conn, 'SELECT id FROM dishes WHERE store_id = 5 OR id = 40')
        assert _rows(conn, 'SELECT name, spec, price FROM dishes WHERE id = 32') == [('本店沙拉', '加量', 3999)]
        assert _rows(
            conn, "SELECT name FROM wp3_seed_state WHERE name GLOB 'owner:merchant5:*'",
        ) == [('owner:merchant5:5=8',)]
        assert _scalar(conn, "SELECT COUNT(*) FROM wp3_seed_state WHERE name GLOB 'owner:*'") == 12
        assert _scalar(conn, "SELECT COUNT(*) FROM wp3_seed_state WHERE name = 'dishes_v1_2'") == 1
        before = tuple(conn.iterdump())
        assert db.init_db(conn)['dishes'] == 34
        assert tuple(conn.iterdump()) == before


def test_created_merchant_cannot_capture_seed_binding_or_receive_seed_dishes(tmp_path):
    path = tmp_path / 'ownership.db'
    with closing(db.get_connection(path)) as conn:
        with db.transaction(conn):
            conn.execute("DELETE FROM wp3_seed_state WHERE name <> 'dishes'")
            conn.execute('DELETE FROM dishes WHERE store_id = 4')
            conn.execute("UPDATE merchants SET store_name = '自营门店', description = '自营介绍' WHERE id = 4")
            conn.execute("UPDATE merchants SET store_name = '改名定食', description = '本店介绍' WHERE id = 5")
            _audit(conn, 1, 'merchant.create', 4, kind='merchant', role='admin')
            conn.execute(
                'INSERT INTO users (username, password_hash, salt, role, enabled, created_at, updated_at) '
                "SELECT 'merchant4_seed_1', password_hash, salt, 'customer', 1, created_at, updated_at "
                'FROM users WHERE id = 2'
            )
        original = _rows(conn, 'SELECT * FROM merchants WHERE id IN (4, 5) ORDER BY id')
        counts = db.init_db(conn)
        assert (counts['users'], counts['merchants'], counts['dishes']) == (14, 10, 40)
        assert _rows(conn, 'SELECT * FROM merchants WHERE id IN (4, 5) ORDER BY id') == original
        assert not _rows(conn, 'SELECT id FROM dishes WHERE store_id = 4')
        assert _rows(
            conn,
            'SELECT u.username, u.role, m.id, m.store_name FROM users u JOIN merchants m ON m.user_id = u.id '
            'WHERE m.id = 10',
        ) == [('merchant4_seed_2', 'merchant', 10, '湘辣小馆')]
        assert _scalar(conn, 'SELECT COUNT(*) FROM dishes WHERE store_id = 10') == 5
        assert _scalar(conn, "SELECT role FROM users WHERE username = 'merchant4_seed_1'") == 'customer'
        assert _rows(
            conn, "SELECT name FROM wp3_seed_state WHERE name GLOB 'owner:merchant4:*'",
        ) == [('owner:merchant4:10=14',)]
        assert _rows(
            conn, "SELECT name FROM wp3_seed_state WHERE name GLOB 'owner:merchant5:*'",
        ) == [('owner:merchant5:5=8',)]
    with closing(db.get_connection(path)) as conn:
        assert conn.total_changes == 0
        assert db.init_db(conn) == counts
        assert not _rows(conn, 'SELECT id FROM dishes WHERE store_id = 4')


def test_seven_dish_upgrade_and_sparse_import_respect_audited_changes(tmp_path):
    path = tmp_path / 'legacy_menu.db'
    with closing(db.get_connection(path)) as conn:
        with db.transaction(conn):
            conn.execute("DELETE FROM wp3_seed_state WHERE name <> 'dishes'")
            conn.execute('DELETE FROM dishes WHERE id NOT IN (1, 2, 3, 7, 8, 9, 13)')
            conn.execute('UPDATE dishes SET id = id - 3 WHERE id BETWEEN 7 AND 9')
            conn.execute('UPDATE dishes SET id = 7 WHERE id = 13')
            conn.execute('DELETE FROM merchants WHERE id > 3')
            conn.execute('DELETE FROM users WHERE id > 6')
            conn.execute('DELETE FROM categories WHERE id > 4')
            conn.executemany(
                'UPDATE sqlite_sequence SET seq = ? WHERE name = ?',
                [(7, 'dishes'), (3, 'merchants'), (6, 'users'), (4, 'categories')],
            )
        seven = _rows(conn, 'SELECT * FROM dishes ORDER BY id')
        assert _rows(conn, 'SELECT id, store_id, name FROM dishes WHERE id >= 4 ORDER BY id') == [
            (4, 2, '白切鸡'), (5, 2, '豉汁排骨'), (6, 2, '冻柠茶'), (7, 3, '招牌炒饭'),
        ]
        counts = db.init_db(conn)
        assert (counts['users'], counts['merchants'], counts['categories'], counts['dishes']) == (12, 9, 10, 40)
        assert _rows(conn, 'SELECT * FROM dishes WHERE id <= 7 ORDER BY id') == seven
        assert _rows(conn, 'SELECT id, name FROM dishes WHERE id BETWEEN 8 AND 10 ORDER BY id') == [
            (8, '水煮牛肉'), (9, '夫妻肺片'), (10, '红糖糍粑'),
        ]
        conn.execute('BEGIN IMMEDIATE')
        conn.execute("DELETE FROM wp3_seed_state WHERE name = 'dishes_v1_2'")
        conn.execute("UPDATE dishes SET name = '改名凉菜', spec = '大份', price = 3900 WHERE id = 9")
        conn.execute('DELETE FROM dishes WHERE id = 10')
        _audit(conn, 4, 'merchant.dish.update', 9)
        _audit(conn, 4, 'merchant.dish.delete', 10)
        assert db.init_db(conn)['dishes'] == 39
        assert not _rows(conn, "SELECT id FROM dishes WHERE name IN ('夫妻肺片', '红糖糍粑')")
        assert _rows(conn, 'SELECT name, spec, price FROM dishes WHERE id = 9') == [('改名凉菜', '大份', 3900)]
        conn.rollback()
        with db.transaction(conn):
            conn.execute("DELETE FROM wp3_seed_state WHERE name = 'dishes_v1_2'")
            conn.execute('DELETE FROM dishes WHERE id IN (8, 10, 40)')
            conn.execute("UPDATE dishes SET name = '自选虾饺', spec = '双份' WHERE id = 11")
            _audit(conn, 4, 'merchant.dish.create', 8)
            _audit(conn, 4, 'merchant.dish.delete', 8)
            _audit(conn, 5, 'merchant.dish.update', 11)
            _audit(conn, 4, 'merchant.dish.delete', 10, result='denied')
            assert _dish(conn, '自制汤') == 41
            _audit(conn, 4, 'merchant.dish.create', 41)
            _order(conn, 1)
            _old_items(conn)
            _item(conn, 1, 8, '水煮牛肉')
        result = db.init_db(conn)
        assert result['dishes'] == 40
        assert _rows(conn, 'SELECT * FROM dishes WHERE id <= 7 ORDER BY id') == seven
        assert _rows(conn, 'SELECT id, store_id, name FROM dishes WHERE id >= 41 ORDER BY id') == [
            (41, 1, '自制汤'), (42, 1, '红糖糍粑'), (43, 9, '手冲澳白拿铁'),
        ]
        assert not _rows(conn, "SELECT id FROM dishes WHERE name IN ('水煮牛肉', '水晶虾饺')")
        assert _rows(conn, 'SELECT name, spec FROM dishes WHERE id = 11') == [('自选虾饺', '双份')]
        assert _rows(conn, 'SELECT dish_id, dish_name, unit_price_snapshot FROM order_items') == [(8, '水煮牛肉', 1400)]
        assert not _rows(conn, 'PRAGMA foreign_key_check')
        persisted = tuple(conn.iterdump())
    with closing(db.get_connection(path)) as conn:
        assert conn.total_changes == 0
        assert db.init_db(conn) == result
        assert tuple(conn.iterdump()) == persisted
