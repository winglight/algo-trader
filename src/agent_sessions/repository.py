"""Native mappings, writer fencing and durable visible events in the core DB."""
import hashlib
import json
import time
from uuid import uuid4
from ati_shared_sdk.database import BaseRepository


def canonical(value):return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False)
def digest(value):return hashlib.sha256(canonical(value).encode()).hexdigest()


class AgentError(ValueError):
    def __init__(self,code,status=409):self.code,self.status=code,status;super().__init__(code)


SCHEMA=(
'''CREATE TABLE IF NOT EXISTS agent_native_sessions (
 id CHAR(32) PRIMARY KEY,owner CHAR(64) NOT NULL,context_key CHAR(64) NOT NULL,
 device_key CHAR(64) NOT NULL,provider VARCHAR(16) NOT NULL,native_id VARCHAR(128),native_model VARCHAR(128),native_prepared BOOLEAN NOT NULL DEFAULT FALSE,
 writer_hash CHAR(64) NOT NULL,writer_epoch BIGINT NOT NULL DEFAULT 1,
 created_at DOUBLE NOT NULL,updated_at DOUBLE NOT NULL,
 UNIQUE KEY agent_context_owner(owner,context_key))''',
'''CREATE TABLE IF NOT EXISTS agent_native_commands (
 session_id CHAR(32) NOT NULL,request_id VARCHAR(128) NOT NULL,input_hash CHAR(64) NOT NULL,
 command_json LONGTEXT NOT NULL,state VARCHAR(32) NOT NULL,receipt_json LONGTEXT,
 created_at DOUBLE NOT NULL,updated_at DOUBLE NOT NULL,
 PRIMARY KEY(session_id,request_id),FOREIGN KEY(session_id) REFERENCES agent_native_sessions(id))''',
'''CREATE TABLE IF NOT EXISTS agent_native_events (
 event_id BIGINT AUTO_INCREMENT PRIMARY KEY,device_key CHAR(64) NOT NULL,
 native_sequence BIGINT NOT NULL,session_id CHAR(32) NOT NULL,payload_json LONGTEXT NOT NULL,
 created_at DOUBLE NOT NULL,UNIQUE KEY agent_native_delivery(device_key,native_sequence),
 FOREIGN KEY(session_id) REFERENCES agent_native_sessions(id))''',
'''CREATE TABLE IF NOT EXISTS agent_native_cursors (
 device_key CHAR(64) PRIMARY KEY,sequence BIGINT NOT NULL DEFAULT 0)''',)


class AgentRepository(BaseRepository):
    async def ensure_schema(self):
        for sql in SCHEMA:await self.execute(sql)
        await self.execute('ALTER TABLE agent_native_sessions ADD COLUMN IF NOT EXISTS native_model VARCHAR(128)')
        await self.execute('ALTER TABLE agent_native_sessions ADD COLUMN IF NOT EXISTS native_prepared BOOLEAN NOT NULL DEFAULT FALSE')

    async def _one(self,session,sql,params=()):
        rows=await self._consume(await session.execute(sql,params),many=False)
        return rows[0] if rows else None

    async def session(self,owner,identity):
        row=await self.fetch_one('SELECT * FROM agent_native_sessions WHERE owner=? AND id=?',(owner,identity))
        if row is None:raise AgentError('AGENT_SESSION_NOT_FOUND',404)
        return row

    async def by_context(self,owner,key):
        return await self.fetch_one('SELECT * FROM agent_native_sessions WHERE owner=? AND context_key=?',(owner,digest(key)))

    async def resolve(self,owner,key,device,provider,writer):
        now=time.time()
        await self.execute('INSERT IGNORE INTO agent_native_sessions(id,owner,context_key,device_key,provider,writer_hash,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)',
            (uuid4().hex,owner,digest(key),device,provider,digest(writer),now,now))
        return await self.by_context(owner,key)

    async def reserve(self,owner,identity,writer,request_id,command):
        async with self.session_factory() as transaction:
            session=await self._one(transaction,'SELECT * FROM agent_native_sessions WHERE owner=? AND id=? FOR UPDATE',(owner,identity))
            if session is None:raise AgentError('AGENT_SESSION_NOT_FOUND',404)
            if command['method']!='writer.takeover' and session['writer_hash']!=digest(writer):raise AgentError('AGENT_WRITER_OWNED_ELSEWHERE')
            previous=await self._one(transaction,'SELECT * FROM agent_native_commands WHERE session_id=? AND request_id=?',(identity,request_id))
            if previous:
                if previous['input_hash']!=digest(command):raise AgentError('AGENT_IDEMPOTENCY_CONFLICT')
                return json.loads(previous['receipt_json']) if previous['receipt_json'] and previous['state'] in {'completed','rejected'} else None
            await transaction.execute("INSERT INTO agent_native_commands VALUES (?,?,?,?,'started',NULL,?,?)",(identity,request_id,digest(command),canonical(command),time.time(),time.time()))
            return None

    async def receipt(self,owner,identity,request_id,command,receipt,writer):
        async with self.session_factory() as transaction:
            session=await self._one(transaction,'SELECT * FROM agent_native_sessions WHERE owner=? AND id=? FOR UPDATE',(owner,identity))
            if session is None:raise AgentError('AGENT_SESSION_NOT_FOUND',404)
            result=receipt.get('result') or {}
            if receipt['state']=='completed':
                if command['method'] in {'session.create','session.read','session.resume'}:
                    native=result.get('nativeSessionId')
                    if native is None and result.get('nativePrepared') is True and session['provider']=='claude':
                        await transaction.execute('UPDATE agent_native_sessions SET native_prepared=TRUE,updated_at=? WHERE id=?',(time.time(),identity))
                    else:
                        if not isinstance(native,str) or not 1<=len(native)<=128:raise AgentError('AGENT_NATIVE_MAPPING_INVALID',502)
                        if session['native_id'] not in (None,native):raise AgentError('AGENT_NATIVE_MAPPING_CHANGED')
                        await transaction.execute('UPDATE agent_native_sessions SET native_id=?,native_prepared=TRUE,updated_at=? WHERE id=?',(native,time.time(),identity))
                if command['method']=='writer.takeover':
                    epoch=command['params']['nextEpoch']
                    if result.get('writerEpoch')!=epoch or session['writer_epoch'] not in (epoch-1,epoch):raise AgentError('AGENT_WRITER_FENCED')
                    await transaction.execute('UPDATE agent_native_sessions SET writer_epoch=?,writer_hash=?,updated_at=? WHERE id=?',(epoch,digest(writer),time.time(),identity))
            if receipt['state']=='completed' and command['method'] in {'session.create','session.read','session.resume'} and isinstance(result.get('nativeModel'),str) and len(result['nativeModel'])<=128:
                await transaction.execute('UPDATE agent_native_sessions SET native_model=? WHERE id=?',(result['nativeModel'],identity))
            await transaction.execute('UPDATE agent_native_commands SET state=?,receipt_json=?,updated_at=? WHERE session_id=? AND request_id=?',
                (receipt['state'],canonical(receipt),time.time(),identity,request_id))

    async def cursor(self,device):
        row=await self.fetch_one('SELECT sequence FROM agent_native_cursors WHERE device_key=?',(device,))
        return row['sequence'] if row else 0

    async def record_event(self,device,frame):
        async with self.session_factory() as transaction:
            row=await self._one(transaction,'SELECT id FROM agent_native_sessions WHERE id=? AND owner=? AND device_key=?',(frame['sessionId'],frame['owner'],device))
            if row:
                payload=frame['payload'];thread=(payload.get('params') or {}).get('thread') or {}
                if payload.get('method')=='thread/started' and thread.get('nativeConfirmed') is True:
                    native=thread.get('id');model=thread.get('model')
                    if not isinstance(native,str) or not 1<=len(native)<=128:raise AgentError('AGENT_NATIVE_MAPPING_INVALID',502)
                    current=await self._one(transaction,'SELECT native_id FROM agent_native_sessions WHERE id=? FOR UPDATE',(row['id'],))
                    if current['native_id'] not in (None,native):raise AgentError('AGENT_NATIVE_MAPPING_CHANGED')
                    await transaction.execute('UPDATE agent_native_sessions SET native_id=?,native_prepared=TRUE,updated_at=? WHERE id=?',(native,time.time(),row['id']))
                    if isinstance(model,str) and len(model)<=128:await transaction.execute('UPDATE agent_native_sessions SET native_model=? WHERE id=?',(model,row['id']))
                await transaction.execute('INSERT IGNORE INTO agent_native_events(device_key,native_sequence,session_id,payload_json,created_at) VALUES (?,?,?,?,?)',
                    (device,frame['sequence'],row['id'],canonical(frame['payload']),time.time()))
            await transaction.execute('INSERT INTO agent_native_cursors VALUES (?,?) ON DUPLICATE KEY UPDATE sequence=GREATEST(sequence,VALUES(sequence))',(device,frame['sequence']))
            return row['id'] if row else None

    async def events(self,owner,identity,after=0,limit=100):
        await self.session(owner,identity)
        rows=await self.fetch_all('SELECT event_id,payload_json,created_at FROM agent_native_events WHERE session_id=? AND event_id>? ORDER BY event_id LIMIT ?',
            (identity,after,min(limit,100)))
        return [dict(sequence=row['event_id'],payload=json.loads(row['payload_json']),createdAt=row['created_at']) for row in rows]

    async def event_head(self):
        row=await self.fetch_one('SELECT COALESCE(MAX(event_id),0) AS head FROM agent_native_events')
        return row['head']

    async def history(self,owner,identity,before=None,limit=100):
        await self.session(owner,identity)
        sql='SELECT event_id,payload_json,created_at FROM agent_native_events WHERE session_id=?'
        params=[identity]
        if before is not None:sql+=' AND event_id<?';params.append(before)
        rows=await self.fetch_all(sql+' ORDER BY event_id DESC LIMIT ?',tuple(params+[min(limit,100)]))
        return dict(items=[dict(sequence=row['event_id'],payload=json.loads(row['payload_json']),createdAt=row['created_at']) for row in reversed(rows)],
                    nextCursor=rows[-1]['event_id'] if len(rows)==min(limit,100) else None)

    async def notifications(self,after):
        return await self.fetch_all('SELECT event_id,session_id FROM agent_native_events WHERE event_id>? ORDER BY event_id LIMIT 100',(after,))
