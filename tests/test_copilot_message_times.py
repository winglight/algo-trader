"""Execute the read projections against isolated SQLite; no runtime DB is touched."""
import json
import sqlite3

import pytest

from src.agent_sessions.repository import AgentRepository, AgentError
from src.copilot_service.repository import CopilotRepository, CopilotError


def repository(cls, db):
    repo = object.__new__(cls)

    async def one(sql, parameters=()):
        row = db.execute(sql, parameters).fetchone()
        return dict(row) if row is not None else None

    async def all_(sql, parameters=()):
        return [dict(row) for row in db.execute(sql, parameters)]

    repo.fetch_one, repo.fetch_all = one, all_
    return repo


@pytest.mark.asyncio
async def test_native_live_and_paginated_history_share_original_persisted_time(monkeypatch):
    db = sqlite3.connect(':memory:'); db.row_factory = sqlite3.Row
    db.executescript('''CREATE TABLE agent_native_sessions(id TEXT, owner TEXT);
        CREATE TABLE agent_native_events(event_id INTEGER, session_id TEXT, payload_json TEXT, created_at REAL);
        INSERT INTO agent_native_sessions VALUES ('chat','owner'),('other-chat','other');''')
    payload = json.dumps({'method': 'item/completed', 'createdAt': 999999, 'params': {}})
    db.executemany('INSERT INTO agent_native_events VALUES (?,?,?,?)', [
        (1,'chat',payload,1000.125),(2,'chat',payload,1005.25),(3,'other-chat',payload,9999)])
    repo = repository(AgentRepository, db)
    monkeypatch.setattr('src.agent_sessions.repository.time.time', lambda: pytest.fail('Reads must not invent a timestamp'))
    live = await repo.events('owner', 'chat')
    page = await repo.history('owner', 'chat', limit=1)
    assert page == {'items': [live[1]], 'nextCursor': 2}
    earlier = await repo.history('owner', 'chat', before=page['nextCursor'])
    assert earlier['items'] == [live[0]]
    assert [item['createdAt'] for item in live] == [1000.125, 1005.25]
    assert await repo.events('owner', 'chat', after=1) == [live[1]]
    with pytest.raises(AgentError, match='AGENT_SESSION_NOT_FOUND'):
        await repo.history('other', 'chat')
    db.close()


@pytest.mark.asyncio
async def test_question_and_response_times_remain_distinct_and_owner_scoped(monkeypatch):
    db = sqlite3.connect(':memory:'); db.row_factory = sqlite3.Row
    db.executescript('''CREATE TABLE copilot_sessions(id TEXT, owner TEXT);
        CREATE TABLE copilot_turns(id TEXT,session_id TEXT,request_id TEXT,feature TEXT,state TEXT,
          input_json TEXT,result_json TEXT,error_code TEXT,created_at REAL,updated_at REAL);
        CREATE TABLE copilot_candidate_versions(artifact_id TEXT,version INTEGER);
        CREATE TABLE copilot_context_snapshots(id TEXT);
        INSERT INTO copilot_sessions VALUES ('chat','owner'),('other-chat','other');''')
    db.executemany('INSERT INTO copilot_turns VALUES (?,?,?,?,?,?,?,?,?,?)', [
        ('done','chat','request1','chat','completed','{"text":"question"}','{"answer":"reply"}',None,1000.25,1020.75),
        ('queued','chat','request2','chat','queued','{"text":"next question"}',None,None,2000,2001),
        ('foreign','other-chat','request3','chat','completed','{}','{}',None,3000,4000)])
    repo = repository(CopilotRepository, db)
    monkeypatch.setattr('src.copilot_service.repository.time.time', lambda: pytest.fail('Reads must not invent a timestamp'))
    history = await repo.history('owner', 'chat')
    assert len(history) == 2
    assert history[0]['respondedAt'] is None
    assert history[1]['createdAt'] == 1000.25 and history[1]['respondedAt'] == 1020.75
    assert (await repo.history('owner','chat',before='queued'))[0] == history[1]
    with pytest.raises(CopilotError, match='COPILOT_NOT_FOUND'):
        await repo.history('other','chat')
    db.close()
