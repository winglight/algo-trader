"""Copilot persistence in the Trading System MariaDB, with durable event cursors."""
from __future__ import annotations
import hashlib
import json
import time
from uuid import uuid4

from ati_shared_sdk.common.change_workers import notifying_sessions, notify_committed
from ati_shared_sdk.common.copilot.contracts import CopilotError, canonical
from ati_shared_sdk.common.copilot.trade_plans import MINIMUM_RECOMMENDATION_REWARD_RISK
from ati_shared_sdk.database import BaseRepository
from src.copilot_conditional_events import RUN_CHANGED, TURN_CHANGED


SCHEMA = (
"""CREATE TABLE IF NOT EXISTS copilot_prompt_studies (
 id CHAR(32) PRIMARY KEY, owner CHAR(64) NOT NULL, revision BIGINT NOT NULL,
 created_at DOUBLE NOT NULL, packet LONGTEXT NOT NULL, INDEX prompt_owner(owner,created_at))""",
'''CREATE TABLE IF NOT EXISTS copilot_sessions (
 id VARCHAR(64) PRIMARY KEY, owner CHAR(64) NOT NULL, scope_key CHAR(64) NOT NULL,
 scope_json LONGTEXT NOT NULL, active_turn VARCHAR(64), event_seq BIGINT NOT NULL DEFAULT 0,
 created_at DOUBLE NOT NULL, updated_at DOUBLE NOT NULL,
 UNIQUE KEY copilot_scope_owner (owner, scope_key), INDEX copilot_recent_owner (owner,updated_at,id))''',
'''CREATE TABLE IF NOT EXISTS copilot_turns (
 id VARCHAR(64) PRIMARY KEY, session_id VARCHAR(64) NOT NULL, request_id VARCHAR(128) NOT NULL,
 input_digest CHAR(64) NOT NULL, feature VARCHAR(64) NOT NULL, state VARCHAR(24) NOT NULL,
 input_json LONGTEXT NOT NULL, result_json LONGTEXT, error_code VARCHAR(128),
 worker_id VARCHAR(64), lease_until DOUBLE, created_at DOUBLE NOT NULL, updated_at DOUBLE NOT NULL,
 UNIQUE KEY copilot_turn_request (session_id,request_id), INDEX copilot_pending (state,created_at),
 INDEX copilot_first_turn (session_id,created_at,id),
 FOREIGN KEY (session_id) REFERENCES copilot_sessions(id))''',
'''CREATE TABLE IF NOT EXISTS copilot_events (
 event_id BIGINT AUTO_INCREMENT PRIMARY KEY, session_id VARCHAR(64) NOT NULL,
 turn_id VARCHAR(64), sequence BIGINT NOT NULL, event_type VARCHAR(80) NOT NULL,
 payload_json LONGTEXT NOT NULL, created_at DOUBLE NOT NULL,
 UNIQUE KEY copilot_session_event (session_id,sequence),
 FOREIGN KEY (session_id) REFERENCES copilot_sessions(id))''',
'''CREATE TABLE IF NOT EXISTS copilot_artifacts (
 id VARCHAR(64) PRIMARY KEY, session_id VARCHAR(64) NOT NULL, turn_id VARCHAR(64) NOT NULL,
 artifact_hash CHAR(64) NOT NULL, payload_json LONGTEXT NOT NULL, created_at DOUBLE NOT NULL,
 UNIQUE KEY copilot_turn_artifact (turn_id), FOREIGN KEY (session_id) REFERENCES copilot_sessions(id))''',
'''CREATE TABLE IF NOT EXISTS copilot_candidate_versions (
 artifact_id VARCHAR(64) NOT NULL, version INT NOT NULL, request_id VARCHAR(128) NOT NULL,
 input_hash CHAR(64) NOT NULL, version_hash CHAR(64) NOT NULL, state VARCHAR(32) NOT NULL,
 payload_json LONGTEXT NOT NULL, created_at DOUBLE NOT NULL,
 PRIMARY KEY (artifact_id,version), UNIQUE KEY copilot_candidate_request (artifact_id,request_id),
 FOREIGN KEY (artifact_id) REFERENCES copilot_artifacts(id))''',
'''CREATE TABLE IF NOT EXISTS copilot_context_snapshots (
 id VARCHAR(64) PRIMARY KEY, session_id VARCHAR(64) NOT NULL, context_hash CHAR(64) NOT NULL,
 payload_json LONGTEXT NOT NULL, created_at DOUBLE NOT NULL,
 FOREIGN KEY (session_id) REFERENCES copilot_sessions(id))''',
'''CREATE TABLE IF NOT EXISTS copilot_recommendation_settings (
 owner CHAR(64) PRIMARY KEY, minimum_reward_risk DECIMAL(6,2) NOT NULL, revision BIGINT NOT NULL)''',
)
RECOMMENDATION_SETTINGS = 'SELECT minimum_reward_risk,revision FROM copilot_recommendation_settings WHERE owner=?'
AUTOMATION_RUNS = """FROM copilot_sessions s JOIN copilot_turns t ON t.session_id=s.id
    WHERE s.owner=? AND JSON_EXTRACT(s.scope_json,'$.automationTask') IS NOT NULL
    AND t.request_id LIKE 'auto:%' AND JSON_EXTRACT(t.input_json,'$._automation') IS NOT NULL"""
AUTOMATION_RUN_FIELDS = 't.id,t.state,t.input_json,t.result_json,t.error_code,t.automation_plan_error,t.created_at,t.updated_at'


def _automation_run(row):
    origin = json.loads(row['input_json'])['_automation']
    config = origin['configuration']
    result = json.loads(row['result_json'] or '{}')
    monitor = None
    if result.get('tradePlans'):
        monitor = dict(status='unconfirmed' if config.get('autoExecute') else 'suggested')
        if row['automation_plan_error']:
            monitor = dict(status='not_armed', reason=row['automation_plan_error'], revision=1)
    return dict(
        id=row['id'], taskId=origin['taskId'], revision=origin['revision'], cause=origin['cause'],
        name=config['name'], symbol=config['symbol'], timeframe=config['timeframe'],
        environment=origin['environment'], state=row['state'], errorCode=row['error_code'],
        createdAt=row['created_at'], updatedAt=row['updated_at'],
        **({'planMonitor': monitor} if monitor else {}),
        **{key: result[key] for key in ('answer', 'recommendation', 'tradePlans', 'watches',
                                       'suggestedPlan', 'analysisNotes') if key in result},
    )


def _recommendation_settings(value, revision):
    return dict(minimumRewardRisk=format(value.normalize(), 'f'), revision=revision)


class CopilotRepository(BaseRepository):
    def __init__(self, session_factory, *, signals=None):
        super().__init__(notifying_sessions(session_factory, signals))
        self.event_listener = None

    async def ensure_schema(self):
        for sql in SCHEMA:
            await self.execute(sql)
        await self.execute('ALTER TABLE copilot_turns ADD COLUMN IF NOT EXISTS automation_plan_error VARCHAR(128) NULL')
        # MariaDB upgrades existing installations without changing list bounds.
        await self.execute('ALTER TABLE copilot_sessions ADD INDEX IF NOT EXISTS copilot_recent_owner (owner,updated_at,id)')
        await self.execute('ALTER TABLE copilot_turns ADD INDEX IF NOT EXISTS copilot_first_turn (session_id,created_at,id)')
        # Upgrade immutable artifacts without replacing their original bytes.
        await self.execute("""INSERT IGNORE INTO copilot_candidate_versions
            (artifact_id,version,request_id,input_hash,version_hash,state,payload_json,created_at)
            SELECT id,1,'generation',artifact_hash,artifact_hash,
                COALESCE(JSON_UNQUOTE(JSON_EXTRACT(payload_json,'$.state')),'invalid_candidate'),payload_json,created_at
            FROM copilot_artifacts""")

    async def _one(self, session, sql, params=()):
        rows = await self._consume(await session.execute(sql, params), many=False)
        return rows[0] if rows else None

    async def recommendation_settings(self, owner):
        row = await self.fetch_one(RECOMMENDATION_SETTINGS, (owner,))
        if row is None:
            return _recommendation_settings(MINIMUM_RECOMMENDATION_REWARD_RISK, 0)
        return _recommendation_settings(row['minimum_reward_risk'], row['revision'])

    async def save_recommendation_settings(self, owner, minimum_reward_risk, expected_revision):
        if expected_revision == 0:
            saved = await self.execute('''INSERT IGNORE INTO copilot_recommendation_settings
                (owner,minimum_reward_risk,revision) VALUES (?,?,1)''', (owner, minimum_reward_risk))
        else:
            saved = await self.execute('''UPDATE copilot_recommendation_settings
                SET minimum_reward_risk=?,revision=revision+1 WHERE owner=? AND revision=?''',
                (minimum_reward_risk, owner, expected_revision))
        if saved.rowcount != 1:
            raise CopilotError('COPILOT_RECOMMENDATION_SETTINGS_CONFLICT')
        return _recommendation_settings(minimum_reward_risk, expected_revision + 1)

    async def resolve(self, owner, scope):
        encoded = canonical(scope)
        scope_key = hashlib.sha256(encoded.encode()).hexdigest()
        identity = uuid4().hex
        # INSERT IGNORE is limited to this immutable uniqueness key; fetch the
        # actual row rather than returning a speculative ID on a duplicate.
        await self.execute('INSERT IGNORE INTO copilot_sessions (id,owner,scope_key,scope_json,created_at,updated_at) VALUES (?,?,?,?,?,?)',
                           (identity,owner,scope_key,encoded,time.time(),time.time()))
        result = await self.fetch_one('SELECT id,scope_json,event_seq,active_turn FROM copilot_sessions WHERE owner=? AND scope_key=?', (owner,scope_key))
        if result is None:
            raise CopilotError('COPILOT_SESSION_UNAVAILABLE',503)
        return dict(id=result['id'],scope=json.loads(result['scope_json']),cursor=result['event_seq'],activeTurn=result['active_turn'])

    async def session(self, owner, identity):
        result = await self.fetch_one('SELECT * FROM copilot_sessions WHERE id=? AND owner=?', (identity,owner))
        if result is None:
            raise CopilotError('COPILOT_NOT_FOUND',404)
        return result

    async def recent_sessions(self, owner, limit=20, *, has_activity=False):
        activity_filter = ' AND s.event_seq>0' if has_activity else ''
        rows = await self.fetch_all(f'''SELECT s.id,s.scope_json,s.event_seq,s.active_turn,s.updated_at,
            (SELECT t.input_json FROM copilot_turns t WHERE t.session_id=s.id
             ORDER BY t.created_at,t.id LIMIT 1) AS first_input
            FROM copilot_sessions s WHERE s.owner=? AND JSON_EXTRACT(s.scope_json,'$.automationTask') IS NULL
            {activity_filter} ORDER BY s.updated_at DESC,s.id DESC LIMIT ?''',
            (owner,limit))
        result=[]
        for row in rows:
            first=json.loads(row['first_input']) if row.get('first_input') else {}
            result.append(dict(id=row['id'],scope=json.loads(row['scope_json']),cursor=row['event_seq'],
                activeTurn=row['active_turn'],title=str(first.get('text','')).strip()[:100],updatedAt=row['updated_at']))
        return result

    async def automation_runs(self, owner, *, before, limit):
        query = f"SELECT {AUTOMATION_RUN_FIELDS} {AUTOMATION_RUNS}"
        params = [owner]
        if before:
            cursor = await self.fetch_one(f"SELECT t.created_at {AUTOMATION_RUNS} AND t.id=?", (owner, before))
            if cursor is None:
                raise CopilotError('COPILOT_CURSOR_INVALID', 400)
            query += " AND (t.created_at<? OR (t.created_at=? AND t.id<?))"
            params.extend([cursor['created_at'], cursor['created_at'], before])
        rows = await self.fetch_all(query + " ORDER BY t.created_at DESC,t.id DESC LIMIT ?", (*params, limit + 1))
        return dict(items=[_automation_run(row) for row in rows[:limit]],
                    nextCursor=rows[limit - 1]['id'] if len(rows) > limit else None)

    async def automation_run(self, owner, run_id):
        row = await self.fetch_one(f"SELECT {AUTOMATION_RUN_FIELDS} {AUTOMATION_RUNS} AND t.id=?", (owner, run_id))
        return _automation_run(row) if row is not None else None

    async def record_automation_plan_error(self, turn_id, code):
        await self.execute("""UPDATE copilot_turns SET automation_plan_error=?
            WHERE id=? AND request_id LIKE 'auto:%' AND state='completed'""", (code, turn_id))

    async def _event(self, session, identity, turn, kind, payload, *, principal=None):
        await session.execute('UPDATE copilot_sessions SET event_seq=event_seq+1,updated_at=? WHERE id=?', (time.time(),identity))
        row = await self._one(session,'SELECT event_seq FROM copilot_sessions WHERE id=?',(identity,))
        await session.execute('INSERT INTO copilot_events (session_id,turn_id,sequence,event_type,payload_json,created_at) VALUES (?,?,?,?,?,?)',
                              (identity,turn,row['event_seq'],kind,canonical(payload),time.time()))
        notify_committed(session, TURN_CHANGED, identity)
        if self.event_listener is not None:
            session.after_commit(lambda: self.event_listener(identity))
        if principal:
            notify_committed(session, RUN_CHANGED, canonical([turn, principal]))

    @staticmethod
    def _automation_principal(request_id, payload):
        if request_id.startswith('auto:') and payload.get('_automation'):
            return payload.get('_principal')
        return None

    async def begin(self, owner, identity, request_id, payload):
        digest = hashlib.sha256(canonical({key:value for key,value in payload.items() if not key.startswith('_')}).encode()).hexdigest()
        async with self.session_factory() as session:
            parent = await self._one(session,'SELECT id FROM copilot_sessions WHERE id=? AND owner=? FOR UPDATE',(identity,owner))
            if parent is None:
                raise CopilotError('COPILOT_NOT_FOUND',404)
            previous = await self._one(session,'SELECT id,state,input_digest FROM copilot_turns WHERE session_id=? AND request_id=?',(identity,request_id))
            if previous:
                if previous['input_digest'] != digest:
                    raise CopilotError('IDEMPOTENCY_CONFLICT')
                return dict(id=previous['id'],state=previous['state'],duplicate=True)
            turn = uuid4().hex
            result = await session.execute('UPDATE copilot_sessions SET active_turn=? WHERE id=? AND active_turn IS NULL',(turn,identity))
            if result.rowcount != 1:
                raise CopilotError('COPILOT_SESSION_BUSY')
            if payload['feature'] == 'chat':
                settings = await self._one(session, RECOMMENDATION_SETTINGS, (owner,))
                threshold = settings['minimum_reward_risk'] if settings is not None else MINIMUM_RECOMMENDATION_REWARD_RISK
                payload = dict(payload, _minimumRewardRisk=format(threshold.normalize(), 'f'))
            await session.execute('INSERT INTO copilot_turns (id,session_id,request_id,input_digest,feature,state,input_json,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)',
                                  (turn,identity,request_id,digest,payload['feature'],'queued',canonical(payload),time.time(),time.time()))
            await self._event(session,identity,turn,'turn.accepted',dict(turnId=turn,state='queued'),
                              principal=self._automation_principal(request_id, payload))
        return dict(id=turn,state='queued',duplicate=False)

    async def claim(self, worker):
        async with self.session_factory() as session:
            row = await self._one(session,"SELECT * FROM copilot_turns WHERE state='queued' ORDER BY created_at,id LIMIT 1 FOR UPDATE SKIP LOCKED")
            if row is None:
                return None
            await session.execute("UPDATE copilot_turns SET state='running',worker_id=?,lease_until=?,updated_at=? WHERE id=?",(worker,time.time()+30,time.time(),row['id']))
            row['input'] = json.loads(row['input_json'])
            await self._event(session,row['session_id'],row['id'],'turn.started',dict(turnId=row['id'],state='running'),
                              principal=self._automation_principal(row['request_id'], row['input']))
        return row

    async def heartbeat(self, worker):
        await self.execute("UPDATE copilot_turns SET lease_until=? WHERE worker_id=? AND state='running'",(time.time()+30,worker))

    async def expire(self):
        rows = await self.fetch_all("SELECT id,worker_id FROM copilot_turns WHERE state='running' AND lease_until<?",(time.time(),))
        for row in rows:
            await self.finish(row['id'],row['worker_id'],error='COPILOT_OUTCOME_UNKNOWN',expired=True)

    async def emit(self, turn, worker, kind, payload):
        async with self.session_factory() as session:
            row = await self._one(session,"SELECT session_id FROM copilot_turns WHERE id=? AND worker_id=? AND state='running' FOR UPDATE",(turn,worker))
            if row is None:
                raise CopilotError('COPILOT_TURN_NOT_ACTIVE')
            await self._event(session,row['session_id'],turn,kind,payload)

    async def finish(self, turn, worker, *, result=None, error=None, expired=False):
        async with self.session_factory() as session:
            row = await self._one(session,"SELECT session_id,lease_until,feature,request_id,input_json FROM copilot_turns WHERE id=? AND worker_id=? AND state='running' FOR UPDATE",(turn,worker))
            if row is None or (expired and row['lease_until'] >= time.time()):
                return False
            state = 'outcome_unknown' if expired or error in {'COPILOT_OUTCOME_UNKNOWN','COPILOT_ADOPTION_OUTCOME_UNKNOWN'} else 'failed' if error else 'completed'
            if result and 'artifactHash' in result:
                await session.execute('INSERT INTO copilot_artifacts (id,session_id,turn_id,artifact_hash,payload_json,created_at) VALUES (?,?,?,?,?,?)',
                                      (turn,row['session_id'],turn,result['artifactHash'],canonical(result),time.time()))
                await session.execute('INSERT INTO copilot_candidate_versions (artifact_id,version,request_id,input_hash,version_hash,state,payload_json,created_at) VALUES (?,1,?,?,?,?,?,?)',
                    (turn,'generation',result['artifactHash'],result['artifactHash'],result['state'],canonical(result),time.time()))
            await session.execute('UPDATE copilot_turns SET state=?,result_json=?,error_code=?,updated_at=? WHERE id=?',
                                  (state,canonical(result) if result is not None else None,error,time.time(),turn))
            await session.execute('UPDATE copilot_sessions SET active_turn=NULL WHERE id=? AND active_turn=?',(row['session_id'],turn))
            await self._event(session,row['session_id'],turn,'turn.completed' if not error else 'turn.failed',
                              dict(turnId=turn,state=state,result=self.summary(result) if row['feature']=='strategy.generate' else result,errorCode=error),
                              principal=self._automation_principal(row['request_id'], json.loads(row['input_json'])))
        return True

    async def events(self, owner, identity, after, limit=200):
        await self.session(owner,identity)
        rows = await self.fetch_all('SELECT sequence,event_type,payload_json FROM copilot_events WHERE session_id=? AND sequence>? ORDER BY sequence LIMIT ?', (identity,after,limit))
        return [dict(sequence=row['sequence'],type=row['event_type'],payload=json.loads(row['payload_json'])) for row in rows]

    @staticmethod
    def summary(result):
        return {key:result[key] for key in ('state','artifactHash','adoptionEligible','adoptionBlockers','executionAuthority','executionReady','contextId','contextHash') if result and key in result}

    async def history(self, owner, identity, before=None, limit=30):
        await self.session(owner,identity)
        query = 'SELECT id,request_id,feature,state,input_json,result_json,error_code,created_at,updated_at,(SELECT MAX(v.version) FROM copilot_candidate_versions v WHERE v.artifact_id=copilot_turns.id) AS candidate_version,(SELECT c.id FROM copilot_context_snapshots c WHERE c.id=copilot_turns.id) AS context_id FROM copilot_turns WHERE session_id=?'
        params = [identity]
        if before:
            cursor = await self.fetch_one('SELECT created_at,id FROM copilot_turns WHERE id=? AND session_id=?',(before,identity))
            if cursor is None:
                raise CopilotError('COPILOT_CURSOR_INVALID',400)
            query += ' AND (created_at<? OR (created_at=? AND id<?))'
            params.extend([cursor['created_at'],cursor['created_at'],cursor['id']])
        rows = await self.fetch_all(query+' ORDER BY created_at DESC,id DESC LIMIT ?',tuple(params+[limit]))
        return [dict(id=row['id'],requestId=row['request_id'],feature=row['feature'],state=row['state'],contextId=row['context_id'],
                     input={key:value for key,value in json.loads(row['input_json']).items() if not key.startswith('_')},
                     result=(dict(self.summary(json.loads(row['result_json'])),currentVersion=row['candidate_version']) if row['feature']=='strategy.generate' else json.loads(row['result_json'])) if row['result_json'] else None,errorCode=row['error_code'],createdAt=row['created_at'],respondedAt=row.get('updated_at') if row['result_json'] else None) for row in rows]

    async def interrupt(self, owner, turn):
        async with self.session_factory() as session:
            row = await self._one(session,'SELECT t.* FROM copilot_turns t JOIN copilot_sessions s ON s.id=t.session_id WHERE t.id=? AND s.owner=? FOR UPDATE',(turn,owner))
            if row is None:
                raise CopilotError('COPILOT_NOT_FOUND',404)
            if row['state'] not in {'queued','running'}:
                return dict(id=turn,state=row['state'],interrupted=False)
            await session.execute("UPDATE copilot_turns SET state='interrupted',updated_at=? WHERE id=?",(time.time(),turn))
            await session.execute('UPDATE copilot_sessions SET active_turn=NULL WHERE id=? AND active_turn=?',(row['session_id'],turn))
            await self._event(session,row['session_id'],turn,'turn.interrupted',dict(turnId=turn,state='interrupted'),
                              principal=self._automation_principal(row['request_id'], json.loads(row['input_json'])))
            return dict(id=turn,state='interrupted',interrupted=True)

    async def artifact(self, owner, identity, version=None):
        row = await self.fetch_one('SELECT a.id,a.session_id FROM copilot_artifacts a JOIN copilot_sessions s ON s.id=a.session_id WHERE a.id=? AND s.owner=?',(identity,owner))
        if row is None:
            raise CopilotError('COPILOT_NOT_FOUND',404)
        versions=await self.fetch_all('SELECT version,request_id,version_hash,state,created_at FROM copilot_candidate_versions WHERE artifact_id=? ORDER BY version DESC',(identity,))
        if not versions:
            raise CopilotError('COPILOT_CANDIDATE_MIGRATION_REQUIRED',503)
        selected=versions[0]['version'] if version is None else version
        content=await self.fetch_one('SELECT payload_json,version_hash FROM copilot_candidate_versions WHERE artifact_id=? AND version=?',(identity,selected))
        if content is None:
            raise CopilotError('COPILOT_VERSION_NOT_FOUND',404)
        return dict(json.loads(content['payload_json']),id=identity,sessionId=row['session_id'],version=selected,
                    versionHash=content['version_hash'],currentVersion=versions[0]['version'],versions=[dict(version=item['version'],requestId=item['request_id'],versionHash=item['version_hash'],state=item['state'],createdAt=item['created_at']) for item in versions])

    async def save_version(self, owner, identity, request_id, expected, workflow, payload):
        input_hash=hashlib.sha256(canonical(dict(expectedVersion=expected,workflow=workflow)).encode()).hexdigest()
        async with self.session_factory() as session:
            parent=await self._one(session,'SELECT a.id,a.session_id FROM copilot_artifacts a JOIN copilot_sessions s ON s.id=a.session_id WHERE a.id=? AND s.owner=? FOR UPDATE',(identity,owner))
            if parent is None:
                raise CopilotError('COPILOT_NOT_FOUND',404)
            previous=await self._one(session,'SELECT version,input_hash FROM copilot_candidate_versions WHERE artifact_id=? AND request_id=?',(identity,request_id))
            if previous:
                if previous['input_hash']!=input_hash:
                    raise CopilotError('IDEMPOTENCY_CONFLICT')
                selected=previous['version']
            else:
                head=await self._one(session,'SELECT MAX(version) AS head FROM copilot_candidate_versions WHERE artifact_id=?',(identity,))
                if head['head']!=expected:
                    raise CopilotError('COPILOT_VERSION_CONFLICT')
                selected=expected+1
                await session.execute('INSERT INTO copilot_candidate_versions (artifact_id,version,request_id,input_hash,version_hash,state,payload_json,created_at) VALUES (?,?,?,?,?,?,?,?)',
                    (identity,selected,request_id,input_hash,payload['artifactHash'],payload['state'],canonical(payload),time.time()))
                await self._event(session,parent['session_id'],None,'candidate.version.saved',dict(artifactId=identity,version=selected,versionHash=payload['artifactHash'],state=payload['state']))
        return await self.artifact(owner,identity,selected)

    async def save_context(self, turn, worker, packet):
        async with self.session_factory() as session:
            row=await self._one(session,"SELECT session_id FROM copilot_turns WHERE id=? AND worker_id=? AND state='running' FOR UPDATE",(turn,worker))
            if row is None:
                raise CopilotError('COPILOT_TURN_NOT_ACTIVE')
            await session.execute('INSERT INTO copilot_context_snapshots (id,session_id,context_hash,payload_json,created_at) VALUES (?,?,?,?,?)',
                (turn,row['session_id'],packet['contextHash'],canonical(packet),time.time()))
            await self._event(session,row['session_id'],turn,'context.captured',dict(contextId=turn,contextHash=packet['contextHash'],parts=[dict(id=part['id'],kind=part['kind'],source=part['source']) for part in packet['parts']],missingInputs=packet['missingInputs']))

    async def context(self, owner, identity):
        row=await self.fetch_one('SELECT c.payload_json FROM copilot_context_snapshots c JOIN copilot_sessions s ON s.id=c.session_id WHERE c.id=? AND s.owner=?',(identity,owner))
        if row is None:
            raise CopilotError('COPILOT_NOT_FOUND',404)
        return json.loads(row['payload_json'])

    async def chat_turn(self, owner, identity):
        row=await self.fetch_one("SELECT t.* FROM copilot_turns t JOIN copilot_sessions s ON s.id=t.session_id WHERE t.id=? AND s.owner=? AND t.feature='chat' AND t.state='completed'",(identity,owner))
        if row is None:
            raise CopilotError('COPILOT_NOT_FOUND',404)
        return dict(id=row['id'],sessionId=row['session_id'],input=json.loads(row['input_json']),result=json.loads(row['result_json']))
