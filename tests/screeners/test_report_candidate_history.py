import json, sqlite3
from datetime import date
import pytest
from src.screeners.report_archive_repository import ReportScanArchiveRepositoryMixin
from ati_shared_sdk.common.screener_report_replay import payload_hash

class Store(ReportScanArchiveRepositoryMixin):
    def __init__(self):
        self.db=sqlite3.connect(':memory:'); self.db.row_factory=sqlite3.Row
        self.db.executescript('''
        CREATE TABLE screeners_runs(id INTEGER PRIMARY KEY, run_id TEXT, definition_id INTEGER, revision_id INTEGER, mode TEXT,session_date TEXT);
        CREATE TABLE screeners_definitions(id INTEGER,screener_id TEXT);
        CREATE TABLE screeners_definition_revisions(id INTEGER,definition_hash TEXT,definition_id INTEGER,definition_json TEXT);
        CREATE TABLE screeners_recommendation_events (
            id INTEGER PRIMARY KEY, session_run_id INTEGER, observation_key TEXT UNIQUE,
            symbol_key TEXT, status TEXT, input_json TEXT, output_json TEXT, created_at TEXT
        );
        CREATE TABLE screeners_run_stages(id INTEGER,run_id TEXT,stage_key TEXT);
        CREATE TABLE screeners_stage_symbol_results(id INTEGER,stage_id INTEGER,symbol_key TEXT,status TEXT,input_json TEXT,output_json TEXT,created_at TEXT,reason_code TEXT,error_json TEXT);
        CREATE TABLE screeners_report_scan_days(day_key TEXT,screener_id TEXT,definition_hash TEXT,session_date TEXT,plan_hash TEXT,plan_json TEXT);
        CREATE TABLE screeners_report_scan_revisions(day_key TEXT,scan_json TEXT,available_at TEXT);
        INSERT INTO screeners_definitions VALUES(1,'s');
        INSERT INTO screeners_definition_revisions VALUES(1,'frozen',1,'{"id":"s","filters":[1]}'),(2,'changed',1,'{"id":"s","filters":[2]}');
        INSERT INTO screeners_runs VALUES(1,'run',1,1,'SESSION','2026-10-23'),(2,'other',1,2,'SESSION','2026-10-22');
        INSERT INTO screeners_run_stages VALUES(1,'run','RESULTS'),(2,'other','RESULTS');
        ''')
        for eid,stage,status,at in [(1,1,'PENDING_FIELDS','2026-10-23T13:30:00'),(2,1,'FILTERED','2026-10-23T13:31:00'),(3,2,'WATCHING','2026-10-22T13:30:00')]:
            inp=dict(cycleId='cycle',cycleAt=at+'+00:00',rank=1,summaryVisible=True)
            out=dict(symbol='A',contract={'conId':1},fields={})
            self.db.execute('INSERT INTO screeners_stage_symbol_results(id,stage_id,symbol_key,status,input_json,output_json,created_at) VALUES(?,?,?,?,?,?,?)',(eid,stage,'conid:1',status,json.dumps(inp),json.dumps(out),at))
    async def fetch_all(self,sql,params=()):
        return [dict(r) for r in self.db.execute(sql,params).fetchall()]

    async def fetch_one(self, sql, params=()):
        row = self.db.execute(sql, params).fetchone()
        return dict(row) if row is not None else None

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
    with pytest.raises(ValueError,match='definition_changed'):
        await Store().report_candidate_history('s',definition_hash='changed',session_date=date(2026,10,23))


@pytest.mark.asyncio
async def test_discovery_exposes_changed_revision_but_execution_never_mixes_it():
    store = Store()
    compatible = await store.report_candidate_days('s', definition_hash='frozen')
    assert compatible['sessionDates'] == ['2026-10-23']
    days = await store.report_candidate_days('s', definition_hash='frozen', include_all_revisions=True)
    assert days['sessionDates'] == ['2026-10-22', '2026-10-23']
    with pytest.raises(ValueError, match='definition_changed'):
        await store.report_candidate_history('s', definition_hash='frozen', session_date=date(2026, 10, 22))
    archive = await store.report_candidate_history('s', definition_hash='changed', session_date=date(2026, 10, 22))
    assert archive['definitionScope'] == 'frozen'
    assert archive['definitionHash'] == 'changed'
    assert 'sourceRevisionId' not in archive['events'][0]  # Keep existing economic content hashes.
    for event in archive['events']:
        assert event['contentHash'] == payload_hash({k:v for k,v in event.items() if k != 'contentHash'})

@pytest.mark.asyncio
async def test_all_revision_discovery_keeps_screener_scope_and_pagination():
    store = Store()
    assert (await store.report_candidate_days('other-screener', definition_hash='frozen',
        include_all_revisions=True))['sessionDates'] == []
    first = await store.report_candidate_days('s', definition_hash='frozen',
        include_all_revisions=True, limit=1)
    assert first['sessionDates'] == ['2026-10-22']
    assert first['nextCursor'] == '2026-10-22'
    second = await store.report_candidate_days('s', definition_hash='frozen',
        include_all_revisions=True, after=date.fromisoformat(first['nextCursor']), limit=1)
    assert second['sessionDates'] == ['2026-10-23']
    assert second['nextCursor'] is None

@pytest.mark.asyncio
async def test_recent_revision_pending_enrichment_still_selects_primary_candidate():
    from datetime import datetime, timezone
    from ati_shared_sdk.common.screener_report_replay import select_candidate_events
    store = Store()
    for i, minute in enumerate([30, 35, 40], 10):
        stamp = f'2026-10-22T13:{minute}:00'
        inp = dict(cycleId=f'cycle-{i}', cycleAt=stamp+'+00:00', rank=1, summaryVisible=True)
        store.db.execute('INSERT INTO screeners_stage_symbol_results(id,stage_id,symbol_key,status,input_json,output_json,created_at) VALUES(?,?,?,?,?,?,?)',
            (i, 2, 'conid:1', 'PENDING_FIELDS', json.dumps(inp),
             json.dumps(dict(symbol='A', fields={}, contract={'conId': 1})), stamp))
    archive = await store.report_candidate_history('s', definition_hash='changed',
        session_date=date(2026, 10, 22))
    result = select_candidate_events(events=archive['events'],
        session_open=datetime(2026, 10, 22, 13, 30, tzinfo=timezone.utc),
        session_close=datetime(2026, 10, 22, 20, tzinfo=timezone.utc))
    assert [item.symbol for item in result.selections] == ['A']
    assert result.selections[0].selected_at == datetime(2026, 10, 22, 13, 50, tzinfo=timezone.utc)

@pytest.mark.asyncio
async def test_missing_history_is_not_a_revision_change_or_zero_result():
    with pytest.raises(ValueError, match='scan_plan_missing'):
        await Store().report_candidate_history('s', definition_hash='frozen', session_date=date(2026, 10, 30))

def test_late_candidate_records_cannot_leak_into_earlier_checkpoints():
    from datetime import datetime, timezone
    from ati_shared_sdk.common.screener_report_replay import select_candidate_events
    events = []
    for i, minute in enumerate([30, 35, 40], 1):
        event = {'eventId': i, 'cycleId': str(i), 'cycleAt': f'2026-10-22T13:{minute}:00+00:00',
                 'availableAt': '2026-10-22T14:20:00+00:00', 'instrumentId': 'conid:1',
                 'symbol': 'A', 'rank': 1, 'summaryVisible': True, 'status': 'PENDING_FIELDS',
                 'fields': {}, 'contract': {'conId': 1}, 'sourceRevisionId': 2,
                 'sourceDefinitionHash': 'changed'}
        event['contentHash'] = payload_hash(event)
        events.append(event)
    result = select_candidate_events(events=events,
        session_open=datetime(2026, 10, 22, 13, 30, tzinfo=timezone.utc),
        session_close=datetime(2026, 10, 22, 20, tzinfo=timezone.utc))
    assert result.selections[0].selected_at == datetime(2026, 10, 22, 14, 30, tzinfo=timezone.utc)

@pytest.mark.asyncio
async def test_routing_only_revision_reuses_own_history_with_provenance():
    store = Store()
    stored = dict(id='s', revision=1, name='before', adapterBinding={'provider': 'a', 'environment': 'PAPER'}, filters=[1])
    changed = dict(stored, revision=2, name='after', adapterBinding={'provider': 'b', 'environment': 'LIVE', 'connectionProfileId': 'new'})
    store.db.execute('UPDATE screeners_definition_revisions SET definition_json=? WHERE id=1', (json.dumps(stored),))
    store.db.execute('UPDATE screeners_definition_revisions SET definition_json=? WHERE id=2', (json.dumps(changed),))
    days = await store.report_candidate_days('s', definition_hash='frozen', limit=1)
    assert days['sessionDates'] == ['2026-10-22']
    assert days['nextCursor'] == '2026-10-22'
    archive = await store.report_candidate_history('s', definition_hash='frozen', session_date=date(2026,10,22))
    assert archive['compatibleDefinitionHashes'] == ['frozen', 'changed']
    assert archive['events'][0]['sourceDefinitionHash'] == 'changed'
    assert archive['events'][0]['sourceRevisionId'] == 2
    assert archive['definitionHash'] == 'frozen'
    event = archive['events'][0]
    assert event['contentHash'] == payload_hash({k:v for k,v in event.items() if k!='contentHash'})

@pytest.mark.asyncio
async def test_routing_equivalence_does_not_cross_screener_owner_scope():
    store = Store()
    store.db.execute("INSERT INTO screeners_definitions VALUES(2,'other-owner')")
    store.db.execute("INSERT INTO screeners_definition_revisions VALUES(3,'foreign',2,?)", (json.dumps(dict(id='s',filters=[1])),))
    assert await store._report_compatible_revisions('s','frozen') == ('frozen',)

@pytest.mark.parametrize('field,value', [('filters',[2]), ('runtime',{'timezone':'UTC'}), ('discoverySources',[{'instrument':'FUT'}]), ('actions',{'strategyVersionId':999})])
def test_report_identity_preserves_economic_fields(field,value):
    from src.screeners.report_archive_repository import report_definition_identity
    before = dict(id='s', filters=[1], runtime={'timezone':'America/New_York'}, discoverySources=[{'instrument':'STK'}], actions={'strategyVersionId':1})
    assert report_definition_identity(before) != report_definition_identity(dict(before, **{field:value}))

@pytest.mark.asyncio
async def test_primary_instrument_terms_survive_later_optional_enrichment_failure():
    store = Store()
    out = json.loads(store.db.execute('SELECT output_json FROM screeners_stage_symbol_results WHERE id=1').fetchone()[0])
    spec = {'instrumentId':'conid:1','conId':1,'symbol':'A','secType':'STK','currency':'USD',
            'tickSize':0.01,'pointValue':1,'source':'broker-contract-details','observedAt':'2026-10-23T13:30:00+00:00'}
    out['fields']['reportInstrumentSpec'] = spec
    store.db.execute('UPDATE screeners_stage_symbol_results SET output_json=? WHERE id=1', (json.dumps(out),))
    archive = await store.report_candidate_history('s',definition_hash='frozen',session_date=date(2026,10,23))
    assert not archive['events'][1]['fields'].get('reportInstrumentSpec')
    assert archive['instrumentSpecs'] == [{'instrumentId':'conid:1','availableAt':'2026-10-23T13:30:00+00:00','spec':spec}]
