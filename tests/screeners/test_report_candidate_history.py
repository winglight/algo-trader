import json, sqlite3
from datetime import date
import pytest
from src.screeners.repository import ScreenersRepository
from ati_shared_sdk.common.screener_report_replay import payload_hash

class Store(ScreenersRepository):
    def __init__(self):
        self.db=sqlite3.connect(':memory:'); self.db.row_factory=sqlite3.Row
        self.db.executescript('''
        CREATE TABLE screeners_runs(run_id TEXT, definition_id INTEGER, revision_id INTEGER, mode TEXT,session_date TEXT);
        CREATE TABLE screeners_definitions(id INTEGER,screener_id TEXT);
        CREATE TABLE screeners_definition_revisions(id INTEGER,definition_hash TEXT);
        CREATE TABLE screeners_run_stages(id INTEGER,run_id TEXT,stage_key TEXT);
        CREATE TABLE screeners_stage_symbol_results(id INTEGER,stage_id INTEGER,symbol_key TEXT,status TEXT,input_json TEXT,output_json TEXT,created_at TEXT);
        CREATE TABLE screeners_report_scan_days(day_key TEXT,screener_id TEXT,definition_hash TEXT,session_date TEXT);
        CREATE TABLE screeners_report_scan_revisions(day_key TEXT,scan_json TEXT,available_at TEXT);
        INSERT INTO screeners_definitions VALUES(1,'s');
        INSERT INTO screeners_definition_revisions VALUES(1,'frozen'),(2,'changed');
        INSERT INTO screeners_runs VALUES('run',1,1,'SESSION','2026-10-23'),('other',1,2,'SESSION','2026-10-22');
        INSERT INTO screeners_run_stages VALUES(1,'run','RESULTS'),(2,'other','RESULTS');
        ''')
        for eid,stage,status,at in [(1,1,'PENDING_FIELDS','2026-10-23T13:30:00'),(2,1,'FILTERED','2026-10-23T13:31:00'),(3,2,'WATCHING','2026-10-22T13:30:00')]:
            inp=dict(cycleId='cycle',cycleAt=at+'+00:00',rank=1,summaryVisible=True)
            out=dict(symbol='A',contract={'conId':1},fields={})
            self.db.execute('INSERT INTO screeners_stage_symbol_results VALUES(?,?,?,?,?,?,?)',(eid,stage,'conid:1',status,json.dumps(inp),json.dumps(out),at))
    async def fetch_all(self,sql,params=()):
        return [dict(r) for r in self.db.execute(sql,params).fetchall()]

@pytest.mark.asyncio
async def test_candidate_history_keeps_as_of_statuses_and_does_not_require_complete_scan_archive():
    store=Store()
    days=await store.report_candidate_days('s',definition_hash='frozen')
    assert days['sessionDates']==['2026-10-23']
    archive=await store.report_candidate_history('s',definition_hash='frozen',session_date=date(2026,10,23))
    assert [e['status'] for e in archive['events']]==['PENDING_FIELDS','FILTERED']
    assert not archive['instrumentSpecs']
    for event in archive['events']:
        assert event['contentHash']==payload_hash({k:v for k,v in event.items() if k!='contentHash'})

@pytest.mark.asyncio
async def test_candidate_history_never_substitutes_another_definition_revision():
    with pytest.raises(ValueError,match='missing'):
        await Store().report_candidate_history('s',definition_hash='changed',session_date=date(2026,10,23))
