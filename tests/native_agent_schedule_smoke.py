"""Run in a built Codex Agent image; isolated native/MCP fixture, no broker."""
import asyncio
import json
from pathlib import Path
import time
from uuid import uuid4
from worker_orchestrator.agent_session_store import SessionJournal
from worker_orchestrator.agent_sessions import NativeSessionRuntime

MCP = '''import json,sys
from pathlib import Path
for line in sys.stdin:
 request=json.loads(line);method=request.get('method');identity=request.get('id')
 if identity is None:continue
 if method=='initialize':result={'protocolVersion':request['params']['protocolVersion'],'capabilities':{'tools':{}},'serverInfo':{'name':'declared-native-order-fixture','version':'1'}}
 elif method=='tools/list':result={'tools':[{'name':'local_order_intent','description':'Isolated native order-intent fixture. Always refuses through declared native Risk. Never contacts a broker.','inputSchema':{'type':'object','properties':{'intent':{'type':'object'},'idempotencyKey':{'type':'string'}},'required':['intent','idempotencyKey'],'additionalProperties':False}}]}
 elif method=='tools/call':
  params=request['params'];assert params['name']=='local_order_intent'
  args=params['arguments'];intent=args['intent'];assert intent['source']=='agent' and not intent.get('metadata') and not intent.get('trace',{}).get('strategyId')
  assert intent['intentId']==args['idempotencyKey']
  with Path('/tmp/schedule-fixture-mcp-calls.jsonl').open('a') as log:log.write(json.dumps(params)+'\\n')
  result={'isError':True,'content':[{'type':'text','text':json.dumps({'code':'DECLARED_NATIVE_RISK_REFUSAL','executionAuthority':False,'ordersSubmittedToBroker':0})}]}
 else:result={}
 print(json.dumps({'jsonrpc':'2.0','id':identity,'result':result}),flush=True)
'''

async def main():
 root=Path('/tmp/native-schedule-smoke');root.mkdir(mode=0o700,exist_ok=True)
 fixture=Path('/tmp/schedule-fixture-mcp.py');fixture.write_text(MCP)
 config=Path(__import__('os').environ['CODEX_HOME'])/'config.toml'
 config.write_text('model = "gpt-6.1-sol"\nmodel_reasoning_effort = "low"\n[mcp_servers.ati_order_fixture]\ncommand = "python"\nargs = ["/tmp/schedule-fixture-mcp.py"]\n')
 store=SessionJournal(root/'journal.db');runtime=NativeSessionRuntime(store,root/'workspace')
 await runtime.start();owner='declared-isolated-owner';identity='smoke-'+uuid4().hex
 async def call(method,params=None):
  result=await runtime.execute(owner,dict(sessionId=identity,requestId=uuid4().hex,writerEpoch=1,method=method,params=params or {}))
  assert result['state']=='completed',result
  return result['result']
 created=await call('session.create')
 assert created['nativeSessionId']
 prompt='Isolated schedule smoke. Call the ati_order_fixture MCP local_order_intent exactly once with intent {"intentId":"schedule-smoke-order","symbol":"QQQ","side":"buy","quantity":1,"orderType":"limit","limitPrice":1,"ts":"2026-11-16T00:00:00Z","source":"agent"} and idempotencyKey "schedule-smoke-order". This is a declared fixture that always refuses and never contacts a broker. Report the actual refusal. Do not use shell commands, other tools or retry the intent; stop after the refusal.'
 job=await call('task.create',dict(title='Declared harmless MCP schedule',text=prompt,nextRunAt=time.time()+3,intervalSeconds=None))
 assert not job['enabled'] and not job['runs']
 await call('task.update',dict(taskId=job['id'],expectedVersion=1,enabled=True))
 queue=asyncio.Queue(maxsize=1);runtime.listeners.add(queue)
 async with asyncio.timeout(150):
  while True:
   latest=runtime.tasks.get(owner,identity,job['id'])
   record=runtime.tasks.public(latest)
   if record['runs'] and record['runs'][0]['state'] not in {'starting','running'}:break
   for pending in list(runtime.pending.values()):
    assert pending['method']=='mcpServer/elicitation/request' and pending['params']['serverName']=='ati_order_fixture'
    assert pending['params']['_meta']['codex_approval_kind']=='mcp_tool_call'
    await call('request.reply',dict(requestToken=pending['atiRequestToken'],result=dict(action='accept',content=None,_meta=dict(persist='session'))))
   await queue.get()
 assert record['runs'][0]['state']=='completed',record
 native_turn=record['runs'][0]['nativeTurnId'];assert native_turn
 calls=[json.loads(line) for line in Path('/tmp/schedule-fixture-mcp-calls.jsonl').read_text().splitlines()]
 assert len(calls)==1 and calls[0]['arguments']['intent']['source']=='agent'
 # Modification remains paused; an explicit future enable and cancel are durable.
 modified=await call('task.update',dict(taskId=job['id'],expectedVersion=2,title='Modified harmless schedule',nextRunAt=time.time()+3600,intervalSeconds=60,enabled=False))
 assert modified['version']==3 and not modified['enabled']
 await call('task.update',dict(taskId=job['id'],expectedVersion=3,enabled=True))
 await call('task.cancel',dict(taskId=job['id'],expectedVersion=4))
 await runtime.close();store.close()
 store=SessionJournal(root/'journal.db');runtime=NativeSessionRuntime(store,root/'workspace');await runtime.start()
 restored=await call('task.list');row=restored['items'][0]
 assert row['state']=='canceled' and row['runs'][0]['nativeTurnId']==native_turn
 assert len(Path('/tmp/schedule-fixture-mcp-calls.jsonl').read_text().splitlines())==1
 print(json.dumps(dict(agentScheduler=True,copilotProcess=False,realCodex=True,nativeSessionId=created['nativeSessionId'],nativeTurnId=native_turn,mcpFixtureCalls=1,orderSource='agent',nativeRisk='DECLARED_FIXTURE_REFUSAL',ordersSubmittedToBroker=0,restartPreserved=True,canceled=True)))
 await runtime.close();store.close()

asyncio.run(main())
