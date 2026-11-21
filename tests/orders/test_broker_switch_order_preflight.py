import sqlite3

import pytest

from tests.orders.test_native_future_order_visibility import client, repository


def test_preflight_uses_native_group_status_without_rewriting_legacy_rows(repository):
    repository.db.executescript("""
        CREATE TABLE option_order_group (group_id TEXT PRIMARY KEY, status TEXT);
        CREATE TABLE option_order_leg (order_id INTEGER PRIMARY KEY, group_id TEXT);
        INSERT INTO option_order_group VALUES
            ('filled', 'FILLED'), ('canceled', 'CANCELED'), ('rejected', 'REJECTED'),
            ('expired', 'EXPIRED'), ('awaiting', 'PENDING'), ('sending', 'SENDING'),
            ('unknown', 'SUBMISSION_UNKNOWN'), ('acknowledged', 'ACKNOWLEDGED'),
            ('partial', 'PARTIALLY_FILLED'), ('canceling', 'CANCEL_PENDING');
        INSERT INTO orders (id, status, is_deleted, sec_type) VALUES
            (1, 'PendingSubmit', 0, 'OPT'), (2, 'PendingSubmit', 0, 'OPT'),
            (3, 'PendingSubmit', 0, 'OPT'), (4, 'PendingSubmit', 0, 'OPT'),
            (5, 'PendingSubmit', 0, 'OPT'), (6, 'PendingSubmit', 0, 'OPT'),
            (7, 'Filled', 0, 'OPT'), (8, 'PendingSubmit', 1, 'OPT'),
            (9, 'Submitted', 0, 'STK'), (10, 'Unknown', 0, 'OPT');
        INSERT INTO option_order_leg VALUES (1, 'filled'), (2, 'canceled'), (3, 'rejected'),
            (4, 'expired'), (5, 'awaiting'), (6, 'awaiting'), (7, 'partial'), (8, 'canceling');
        INSERT INTO order_fills (order_id, adapter_execution_id, quantity) VALUES (1, 'option-fill', 1);
    """)
    with client(repository) as api:
        response = api.get('/orders/broker-switch/preflight')
        assert response.status_code == 200
        assert response.json() == {'total': 8}

        repository.db.execute("UPDATE option_order_group SET status='CANCELED'")
        repository.db.execute("UPDATE orders SET status='Cancelled' WHERE id IN (9,10)")
        assert api.get('/orders/broker-switch/preflight').json() == {'total': 0}
    assert repository.db.execute('SELECT status,is_deleted FROM orders WHERE id=1').fetchone()[:] == ('PendingSubmit', 0)
    assert repository.db.execute('SELECT adapter_execution_id FROM order_fills WHERE order_id=1').fetchone()[0] == 'option-fill'


def test_legacy_preflight_without_option_schema(repository):
    repository.db.executescript("""
        INSERT INTO orders (id, status, is_deleted, source) VALUES
            (1, 'PendingSubmit', 0, NULL), (2, 'Submitted', 1, NULL), (3, 'Unknown', 0, 'child_fill');
    """)
    with client(repository) as api:
        assert api.get('/orders/broker-switch/preflight').json() == {'total': 1}


@pytest.mark.asyncio
@pytest.mark.parametrize('table,columns', [('option_order_group', 'group_id,status'), ('option_order_leg', 'order_id,group_id')])
async def test_partial_option_schema_does_not_look_clear(repository, table, columns):
    repository.db.execute(f'CREATE TABLE {table} ({columns})')
    with pytest.raises(sqlite3.OperationalError, match='no such table'):
        await repository.count_broker_switch_blockers()
