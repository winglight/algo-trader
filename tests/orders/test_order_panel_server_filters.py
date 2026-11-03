"""533 must remain visible when 46 newer MNQ rejections fill the first page."""
import json

import pytest

from tests.orders.test_native_future_order_visibility import Repository, client


@pytest.fixture
def repository():
    repo = Repository()
    repo.db.execute("UPDATE orders SET created_at='2026-11-02 15:35:12' WHERE id=536")
    repo.db.execute('ALTER TABLE orders ADD COLUMN strategy TEXT')
    repo.columns.add('strategy')

    def insert(identifier, symbol, side, effect, price, at, status='Filled'):
        row = dict(repo.db.execute('SELECT * FROM orders WHERE id=534').fetchone())
        row.update(id=identifier, symbol=symbol, side=side, position_effect=effect,
            avg_fill_price=price, created_at=at, executed_at=at, status=status,
            contract_fingerprint='conid:124' if symbol=='QQQ' else 'conid:123',
            sec_type='STK' if symbol=='QQQ' else 'FUT',
            strategy='spec-deployment:43' if symbol=='QQQ' else 'spec-deployment:6',
            metrics_owner_id='spec-deployment:43' if symbol=='QQQ' else 'spec-deployment:6',
            quantity=40 if symbol=='QQQ' else 1, filled_quantity=40 if symbol=='QQQ' else 0,
            raw_payload=json.dumps({'position_effect':effect, 'metadata':{
                'performanceEntryLinks':[{'order_id':'533', 'quantity':40}] if effect=='CLOSE' else []}}),
            entry_order_links=json.dumps([{'order_id':'533', 'quantity':40}] if effect=='CLOSE' else []))
        repo.db.execute('INSERT INTO orders ('+','.join(row)+') VALUES ('+','.join('?' for _ in row)+')', tuple(row.values()))

    insert(533,'QQQ','BUY','OPEN',698.06,'2026-11-02 15:35:09')
    insert(535,'QQQ','SELL','CLOSE',696.08,'2026-11-02 15:35:18')
    insert(583,'QQQ','SELL','OPEN',682.04,'2026-11-02 20:35:05')
    for identifier in range(537,583):
        insert(identifier,'MNQ','BUY','CLOSE',28000,'2026-11-02 16:00:00','Rejected')
    for oid, price, fee, at in [(533,698.06,1.00012,'2026-11-02 15:35:12'),(535,696.08,1.57369,'2026-11-02 15:52:57')]:
        meta={'extensions':{'accounting':{'performanceVersion':'fill-lot-performance.v2',
            'executionEvidence':{'account':'SYNTHETIC','contractMultiplier':'1'}}}}
        repo.db.execute("INSERT INTO order_fills VALUES (?, 'ibkr_paper', ?, ?, 40, ?, ?, NULL, 'USD','USD','USD',1,?)",
                        (oid,'execution-'+str(oid),at,price,fee,json.dumps(meta)))
    yield repo
    repo.db.close()


def test_symbol_and_active_scope_are_applied_before_the_first_fifty_rows(repository):
    with client(repository) as api:
        unfiltered=api.get('/orders',params={'page_size':50}).json()
        ids={row['id'] for row in unfiltered['items']}
        assert 535 in ids and 533 not in ids  # Screenshot reproduction.
        scoped=api.get('/orders',params={'symbol':'QQQ','scope':'active','page_size':50}).json()
        assert scoped['total']==3 and scoped['has_next'] is False
        assert {row['id'] for row in scoped['items']}=={533,535,583}
        active=api.get('/orders',params={'scope':'active','page_size':50}).json()
        assert active['total']==5 and 533 in {row['id'] for row in active['items']}


def test_strategy_scope_and_counts_are_server_side(repository):
    with client(repository) as api:
        result=api.get('/orders',params={'strategy':'spec-deployment:43','scope':'active','page_size':1}).json()
        assert result['total']==3 and result['has_next'] is True
        assert result['items'][0]['id']==583
        result=api.get('/orders',params={'strategy':'spec-deployment:43','scope':'active','page_size':1,'page':3}).json()
        assert result['items'][0]['id']==533 and result['has_next'] is False
        contradictory=api.get('/orders',params={'scope':'active','status':'Rejected'}).json()
        assert contradictory['total']==0 and contradictory['items']==[]


def test_pnl_scope_filters_canonical_amounts_before_pagination(repository):
    with client(repository) as api:
        first=api.get('/orders',params={'scope':'pnl','page_size':1}).json()
        second=api.get('/orders',params={'scope':'pnl','page_size':1,'page':2}).json()
        assert first['total']==second['total']==2
        assert [first['items'][0]['id'],second['items'][0]['id']]==[535,536]
        assert first['items'][0]['pnl']==pytest.approx(-81.77381)
        result=api.get('/orders',params={'scope':'pnl','symbol':'QQQ','strategy':'spec-deployment:43'}).json()
        assert result['total']==1 and result['items'][0]['id']==535
        assert api.get('/orders',params={'scope':'invalid'}).status_code==422
