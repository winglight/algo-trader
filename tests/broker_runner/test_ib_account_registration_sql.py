"""Real repository SQL against SQLite translation; no MariaDB lock-race claim."""
import sqlite3
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from src.broker_runner.account_repository import BrokerAccountRepository


class Result:
    def __init__(self, cursor): self.cursor=cursor; self.rowcount=cursor.rowcount
    def mappings(self): return self
    def first(self):
        value=self.cursor.fetchone()
        return dict(value) if value is not None else None


class Session:
    def __init__(self,db): self.db=db
    async def execute(self,sql,params=()):
        sql=sql.replace(' FOR UPDATE','').replace('UTC_TIMESTAMP(6)',"CURRENT_TIMESTAMP")
        return Result(self.db.execute(sql,params))
    async def commit(self): self.db.commit()
    async def rollback(self): self.db.rollback()


@pytest.fixture
def fixture():
    db=sqlite3.connect(':memory:'); db.row_factory=sqlite3.Row
    db.executescript('''CREATE TABLE broker_adapter_profiles(id TEXT PRIMARY KEY,revision INTEGER,current_broker_account_id TEXT,deleted_at TEXT,updated_by TEXT,updated_at TEXT);
    CREATE TABLE broker_accounts(id TEXT PRIMARY KEY,profile_id TEXT,broker_account_ref TEXT,broker_account_ref_hash TEXT,broker_account_masked TEXT,environment TEXT DEFAULT 'UNKNOWN',environment_source TEXT DEFAULT 'UNKNOWN',status TEXT,created_at TEXT,updated_at TEXT,deleted_at TEXT,UNIQUE(profile_id,broker_account_ref_hash));
    INSERT INTO broker_adapter_profiles(id,revision,current_broker_account_id) VALUES ('p',3,'paper');
    INSERT INTO broker_accounts(id,profile_id,broker_account_ref,broker_account_ref_hash,status) VALUES ('paper','p','P','hash-p','active');
    ''')
    @asynccontextmanager
    async def sessions():
        try: yield Session(db)
        except Exception: db.rollback(); raise
    repo=BrokerAccountRepository(sessions)
    return db,repo,SimpleNamespace(id='p',revision=3)


async def register(repo,profile,**overrides):
    args=dict(profile=profile,account_ref='L',account_hash='hash-l',masked='*L',environment='LIVE',actor='fixture')
    args.update(overrides)
    return await repo.register_observed_account(**args)


@pytest.mark.asyncio
async def test_registration_keeps_current_and_history(fixture):
    db,repo,profile=fixture
    account_id=await register(repo,profile)
    row=dict(db.execute('SELECT * FROM broker_accounts WHERE id=?',(account_id,)).fetchone())
    assert row['environment']=='LIVE' and row['environment_source']=='USER_CONFIRMED'
    assert row['status']=='disabled'
    assert tuple(db.execute('SELECT current_broker_account_id,revision FROM broker_adapter_profiles').fetchone())==('paper',4)
    assert db.execute("SELECT status FROM broker_accounts WHERE id='paper'").fetchone()[0]=='active'


@pytest.mark.asyncio
async def test_stale_profile_cannot_register_another_account(fixture):
    db,repo,profile=fixture
    await register(repo,profile)
    with pytest.raises(ValueError,match='revision changed'):
        await register(repo,profile,account_ref='X',account_hash='hash-x')
    assert db.execute('SELECT COUNT(*) FROM broker_accounts').fetchone()[0]==2


@pytest.mark.asyncio
async def test_existing_account_id_is_preserved_and_confirmed_environment_not_relabelled(fixture):
    db,repo,profile=fixture
    account_id=await register(repo,profile)
    profile.revision=4
    assert await register(repo,profile)==account_id
    profile.revision=5
    with pytest.raises(ValueError,match='cannot be relabelled'):
        await register(repo,profile,environment='PAPER')
    assert db.execute('SELECT environment FROM broker_accounts WHERE id=?',(account_id,)).fetchone()[0]=='LIVE'
    assert db.execute('SELECT revision FROM broker_adapter_profiles').fetchone()[0]==5


@pytest.mark.asyncio
async def test_soft_deleted_account_not_resurrected(fixture):
    db,repo,profile=fixture
    account_id=await register(repo,profile)
    db.execute('UPDATE broker_accounts SET deleted_at=CURRENT_TIMESTAMP WHERE id=?',(account_id,));db.commit()
    profile.revision=4
    with pytest.raises(ValueError,match='cannot be restored'):
        await register(repo,profile)
    assert db.execute('SELECT deleted_at FROM broker_accounts WHERE id=?',(account_id,)).fetchone()[0]
