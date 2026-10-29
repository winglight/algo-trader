"""Lost parent ids must recover through a unique hash and exact database scope."""
import json
import sqlite3
from hashlib import sha256
from unittest.mock import AsyncMock

import pytest

from src.orders.repository import OrderRepository


@pytest.mark.asyncio
async def test_native_parent_lookup_is_exact_account_contract_and_admitted_intent():
    db=sqlite3.connect(':memory:');db.row_factory=sqlite3.Row
    db.execute('''CREATE TABLE orders (
        id INTEGER, adapter_id TEXT, account TEXT, sec_type TEXT, symbol TEXT,
        contract_fingerprint TEXT, position_effect TEXT, quantity REAL, is_deleted INTEGER,
        metrics_owner_id TEXT, client_order_id TEXT, adapter_order_id TEXT,
        side TEXT, status TEXT, raw_payload TEXT)''')
    original={'id':524,'adapter_id':'ibkr_paper','account':'DU_TEST','sec_type':'FUT','symbol':'MNQ',
        'contract_fingerprint':'conid:815824267','position_effect':'OPEN','quantity':1,'is_deleted':0,
        'metrics_owner_id':'spec-deployment:6','client_order_id':'entry','adapter_order_id':'173648',
        'side':'SELL','status':'Filled','raw_payload':json.dumps({'metadata':{'ibOpenClose':'O',
            'entryProtection':{'distancePoints':105}}})}
    def insert(row):
        db.execute('INSERT INTO orders ('+','.join(row)+') VALUES ('+','.join('?' for _ in row)+')',tuple(row.values()))
    for index,change in enumerate([
        {'account':'DU_OTHER'}, {'account':None}, {'contract_fingerprint':'conid:999'},
        {'adapter_id':'other'}, {'sec_type':'STK'}, {'symbol':'MES'}, {'quantity':2},
        {'position_effect':'CLOSE'}, {'metrics_owner_id':None}, {'is_deleted':1},
        {'client_order_id':'other-entry'},
    ]):insert({**original,'id':1000+index,**change})
    insert(original)
    async def fetch(sql,params):return [dict(row) for row in db.execute(sql,params)]
    repo=OrderRepository(session_factory=lambda:None);repo.fetch_all=AsyncMock(side_effect=fetch)
    kwargs=dict(account='DU_TEST',contract_fingerprint='conid:815824267',
                client_order_ref='fprot-'+sha256(b'entry').hexdigest()[:40])
    found=await repo.find_native_future_protection_parent(**kwargs)
    assert found.id==524 and found.client_order_id=='entry'
    sql=repo.fetch_all.await_args.args[0]
    assert 'account = ?' in sql and 'account IS NULL' not in sql
    assert 'BETWEEN' not in sql and 'LIMIT' not in sql
    # Ambiguity must fail closed even if two rows carry the same client hash.
    insert({**original,'id':525})
    assert await repo.find_native_future_protection_parent(**kwargs) is None
    db.close()
