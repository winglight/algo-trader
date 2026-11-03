"""534/536: a native stop is a separate close, not a per-fill display copy."""
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ati_shared_sdk.common.orders import OrderSide, OrderType
from src.orders.close_admission import linked_entry_remaining
from src.orders.config import OrdersServiceSettings
from src.orders.models import OrderRecord, PositionEffect
from src.orders.repository import OrderRepository
from src.orders.routes.orders import router
from src.orders.service import OrderExecutionError, OrderExecutionService, OrderSubmission


class Repository(OrderRepository):
    def __init__(self):
        super().__init__(session_factory=lambda: None)
        self.db = sqlite3.connect(':memory:', check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.create_function('JSON_UNQUOTE', 1, lambda value: value)
        self.db.executescript('''
            CREATE TABLE orders (
                id INTEGER PRIMARY KEY, symbol TEXT, adapter_id TEXT, account TEXT,
                source TEXT, parent_order_id TEXT, side TEXT, status TEXT, quantity REAL,
                filled_quantity REAL, avg_fill_price REAL, commission REAL,
                created_at TEXT, executed_at TEXT, position_effect TEXT, order_type TEXT,
                sec_type TEXT, currency TEXT, contract_fingerprint TEXT, metrics_owner_id TEXT,
                adapter_metadata TEXT, raw_payload TEXT, entry_order_links TEXT,
                is_deleted INTEGER DEFAULT 0);
            CREATE TABLE order_fills (
                order_id INTEGER, adapter_id TEXT, adapter_execution_id TEXT, fill_time TEXT,
                quantity REAL, price REAL, commission REAL, realized_pnl REAL, currency TEXT,
                commission_currency TEXT, pnl_currency TEXT, price_multiplier REAL, adapter_metadata TEXT);
        ''')
        self.columns = {row[1] for row in self.db.execute('PRAGMA table_info(orders)')}
        for oid, side, price, effect, parent, source, when in [
            (534, 'BUY', 28835, 'OPEN', None, None, '2026-11-02 15:35:12'),
            (536, 'SELL', 28793.75, 'CLOSE', '534', 'native_future_protection', '2026-11-02 15:47:46'),
            (600, 'BUY', 28835, 'OPEN', '534', 'child_fill', '2026-11-02 15:35:12'),
        ]:
            links = [{'order_id':'534', 'quantity':1}] if effect == 'CLOSE' else []
            raw = {'position_effect':effect, 'metadata':{'performanceEntryLinks':links}}
            self.db.execute('''INSERT INTO orders (
                id,symbol,adapter_id,account,source,parent_order_id,side,status,quantity,
                filled_quantity,avg_fill_price,commission,created_at,executed_at,position_effect,
                order_type,sec_type,currency,contract_fingerprint,metrics_owner_id,
                adapter_metadata,raw_payload,entry_order_links)
                VALUES (?, 'MNQ','ibkr_paper','SYNTHETIC',?,?,?,'Filled',1,1,?,0.61,?,?,?,
                        'MKT','FUT','USD','conid:123','spec-deployment:44',?,?,?)''',
                (oid, source, parent, side, price, when, when, effect,
                 json.dumps({'schemaVersion':1, 'diagnostics':{}, 'extensions':{}}),
                 json.dumps(raw), json.dumps(links)))
            if source == 'child_fill':
                continue  # This display copy has no additional execution.
            metadata = {'extensions':{'accounting':{
                'performanceVersion':'fill-lot-performance.v2',
                'executionEvidence':{'account':'SYNTHETIC', 'contractMultiplier':'2'},
            }}}
            self.db.execute('''INSERT INTO order_fills VALUES
                (?, 'ibkr_paper', ?, ?, 1, ?, 0.61, NULL, 'USD', 'USD', 'USD', 1, ?)''',
                (oid, 'execution-'+str(oid), when, price, json.dumps(metadata)))

    async def _get_available_columns(self):
        return self.columns

    async def fetch_all(self, sql, params=()):
        return [dict(row) for row in self.db.execute(sql, params)]

    async def fetch_one(self, sql, params=()):
        row = self.db.execute(sql, params).fetchone()
        return dict(row) if row is not None else None

    async def performance_manifest_provider(self):
        return {'adapter_id':'ibkr_paper', 'profile_id':'ibkr_paper', 'environment':'PAPER'}


@pytest.fixture
def repository():
    repo = Repository()
    yield repo
    repo.db.close()


def client(repository):
    app = FastAPI()
    app.state.order_repository = repository
    app.include_router(router)
    return TestClient(app)


def test_default_list_keeps_open_and_native_close_with_separate_pnl(repository):
    with client(repository) as api:
        response = api.get('/orders', params={'symbol':'MNQ', 'status':'Filled'})
        assert response.status_code == 200, response.text
        body = response.json()
        assert body['total'] == 2
        by_id = {item['id']:item for item in body['items']}
        assert set(by_id) == {534, 536}
        assert by_id[534]['side'] == 'BUY' and by_id[534]['position_effect'] == 'OPEN'
        assert by_id[534]['pnl'] is None
        assert by_id[536]['side'] == 'SELL' and by_id[536]['position_effect'] == 'CLOSE'
        assert by_id[536]['parent_order_id'] == '534'
        assert by_id[536]['pnl'] == pytest.approx(-83.72)
        for oid in (534, 536):
            detail = api.get(f'/orders/{oid}').json()['order']
            assert detail['pnl'] == by_id[oid]['pnl']


def test_native_close_counts_and_pages_independently_of_fill_copies(repository):
    with client(repository) as api:
        first = api.get('/orders', params={'page_size':1}).json()
        second = api.get('/orders', params={'page_size':1, 'page':2}).json()
        assert first['total'] == second['total'] == 2
        assert [first['items'][0]['id'], second['items'][0]['id']] == [536, 534]
        assert first['has_next'] is True and second['has_next'] is False
        expanded = api.get('/orders', params={'include_child_orders':'true'}).json()
        assert expanded['total'] == 3
        assert {row['id'] for row in expanded['items']} == {534, 536, 600}
        assert {row['id']:row['pnl'] for row in expanded['items']}[534] is None
        closes = api.get('/orders', params={'position_effect':'CLOSE'}).json()
        assert closes['total'] == 1 and closes['items'][0]['id'] == 536


@pytest.mark.asyncio
async def test_native_close_consumes_entry_for_attribution_and_close_admission(repository):
    attributed = await repository.list_filled_orders_for_attribution(symbol='MNQ', account='SYNTHETIC')
    assert [row.id for row in attributed] == [534, 536]
    rows = await repository.list_close_admission_orders(symbol='MNQ', adapter_id='ibkr_paper', account='SYNTHETIC')
    assert {row.id for row in rows} == {534, 536}
    target = OrderRecord(id=999, symbol='MNQ', account='SYNTHETIC', adapter_id='ibkr_paper',
        side=OrderSide.SELL, sec_type='FUT', quantity=1, position_effect=PositionEffect.CLOSE,
        contract_fingerprint='conid:123', metrics_owner_id='spec-deployment:44',
        entry_order_links=[{'order_id':'534', 'quantity':1}])
    assert linked_entry_remaining(target, rows) == 0
    service = OrderExecutionService(repository=repository, settings=OrdersServiceSettings())
    service._load_open_position = AsyncMock(return_value=SimpleNamespace(position=1))  # Lagging broker snapshot.
    submission = OrderSubmission(symbol='MNQ', side=OrderSide.SELL, quantity=1,
                                 order_type=OrderType.MARKET, sec_type='FUT', account='SYNTHETIC')
    with pytest.raises(OrderExecutionError, match='close_quantity_already_filled_or_reserved'):
        await service._admit_close_submission(submission, target, 'ibkr_paper')


@pytest.mark.asyncio
async def test_metric_backfill_includes_executed_native_close(repository):
    # A native stop's missing broker PnL must not be skipped as a display copy.
    repository.db.execute('ALTER TABLE orders ADD COLUMN pnl REAL')
    repository.columns.add('pnl')
    # The candidate query checks these optional native metrics and timestamps.
    repository.db.execute('ALTER TABLE orders ADD COLUMN remaining_quantity REAL')
    repository.db.execute('ALTER TABLE orders ADD COLUMN client_order_id TEXT')
    repository.db.execute('UPDATE orders SET client_order_id = CAST(id AS TEXT), remaining_quantity=0')
    repository.columns.update({'remaining_quantity', 'client_order_id'})
    candidates = await repository.list_orders_missing_trade_metrics(lookback_hours=0)
    assert {row.id for row in candidates} == {534, 536}
