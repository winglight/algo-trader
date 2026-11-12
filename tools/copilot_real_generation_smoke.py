"""Opt-in real Codex → Core AI → Copilot → disposable MariaDB main-flow smoke.

Run with the workspace Python and PYTHONPATH including core/src and SDK/src.
Requires Docker, ATI_AI_TEST_DB_CONTAINER and an already authenticated Codex
auth.json. Only that auth file is mounted, read-only, into an ephemeral Agent.
No Studio, SPEC, MCP, broker, adoption or deployment service is started.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import AsyncExitStack, nullcontext
import importlib.util
import io
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import tarfile
import tempfile
import time
from urllib.parse import quote
from uuid import uuid4


def docker(*args, check=True):
    return subprocess.run(['docker', *args], check=check, capture_output=True, text=True)


def archive(repository, destination):
    data = subprocess.check_output(['git', '-C', str(repository), 'archive', 'HEAD'])
    destination.mkdir()
    with tarfile.open(fileobj=io.BytesIO(data)) as source:
        source.extractall(destination, members=[item for item in source.getmembers()
                                              if item.isfile() or item.isdir()], filter='data')


async def agent_entry():
    import sys
    sys.path.insert(0, '/opt/ati')
    from agent_container import import_auth, local_agent_socket
    import_auth()
    # Explicit native test settings; never import the host's model/MCP config.
    (Path(os.environ['CODEX_HOME'])/'config.toml').write_text(
        'model = "gpt-6.1-sol"\nmodel_reasoning_effort = "low"\n')
    for directory in (Path('/var/lib/ati-agent'), Path('/run/bridge')):
        directory.mkdir(parents=True, exist_ok=True)
        for parent, directories, files in os.walk(directory):
            os.chown(parent, 10001, 10001)
            for name in directories + files:
                os.chown(Path(parent) / name, 10001, 10001)
    os.setgid(10001)
    os.setuid(10001)
    async with local_agent_socket('/run/bridge/agent.sock', 'worker_orchestrator.codex_agent_adapter'):
        print('AGENT_SOCKET_READY', flush=True)
        await asyncio.Event().wait()


async def application_entry(config_path):
    import httpx
    import uvicorn
    from fastapi import FastAPI
    from ati_shared_sdk.common.license_state import LocalLicenseManager
    from ati_shared_sdk.common.http_security import create_access_token
    from ati_shared_sdk.database import DatabaseSettings, create_async_engine
    from src.ai_provider.provider import LocalLlmProviderStore, LocalLlmProviderWrite, LocalLlmService
    from src.copilot_service.application import create_app
    from src.copilot_service.authorization import ProductAuthority
    from src.copilot_service.core_ai import CoreAiClient
    from src.copilot_service.repository import CopilotRepository
    from src.copilot_service.service import CopilotService

    config = json.loads(Path(config_path).read_text())
    os.environ.update(config['environment'])
    db = create_async_engine(DatabaseSettings(dsn=config['dsn']))
    async with db.session_factory()() as session:
        await session.execute('CREATE TABLE config (config_key VARCHAR(255) PRIMARY KEY, config_value LONGTEXT, description TEXT)')
    store = LocalLlmProviderStore(db.session_factory(), encryption_secret=config['jwt'])
    await LocalLlmService(store).save_provider(LocalLlmProviderWrite(
        providerType='local_agent', baseUrl='local-agent://installed', model='codex',
        timeoutSeconds=300, expectedRevision=0))

    class TestLicense(LocalLicenseManager):
        def __init__(self): pass
        def snapshot(self): return config['license']
        def invalidate_state_cache(self): pass

    # Load the actual AI router without importing every unrelated business router.
    spec = importlib.util.spec_from_file_location('smoke_core_ai', '/app/src/server/routes/ai.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    core = FastAPI()
    core.state.license_manager = TestLicense()
    class ObservedProvider(LocalLlmService):
        async def run(self, **kwargs):
            result = await super().run(**kwargs)
            print(json.dumps({'event': 'core_inference', 'ok': result.ok,
                              'error': result.error, 'durationMs': result.duration_ms}), flush=True)
            return result
    core.state.ai_provider_service = ObservedProvider(store)
    core.include_router(module.router)
    receipts = []

    class RecordedCoreAi(CoreAiClient):
        async def complete(self, **kwargs):
            try:
                receipt = await self.complete_with_receipt(**kwargs)
            except Exception as error:
                print(json.dumps({'event': 'core_client_error', 'type': type(error).__name__}), flush=True)
                raise
            receipts.append({key: receipt[key] for key in ('providerVersion', 'providerRevision', 'model')})
            print(json.dumps({'event': 'real_inference_completed', 'call': len(receipts)}), flush=True)
            return receipt['output']

    async def core_url(): return core_base
    ai = RecordedCoreAi(core_url, tokens=config['environment']['ATI_OPTIONS_SERVICE_TOKENS'])
    service = CopilotService(CopilotRepository(db.session_factory()), ai,
                             ProductAuthority(lambda: config['license']), concurrency=1)
    assert service.native is None and service.context is None and service.assessments is None
    copilot = create_app(service, jwt_secret=config['jwt'])
    servers, tasks = [], []
    try:
        async with AsyncExitStack() as stack:
            bases = []
            for app in (core, copilot):
                await stack.enter_async_context(app.router.lifespan_context(app))
                sock = socket.socket()
                sock.bind(('127.0.0.1', 0))
                sock.listen(128)
                stack.callback(sock.close)
                bases.append(f'http://127.0.0.1:{sock.getsockname()[1]}')
                server = uvicorn.Server(uvicorn.Config(app, log_level='error', access_log=False, lifespan='off'))
                server.install_signal_handlers = lambda: None
                server.capture_signals = nullcontext
                servers.append(server)
                tasks.append(asyncio.create_task(server.serve(sockets=[sock])))
            core_base, copilot_base = bases
            async with asyncio.timeout(30):
                while not all(server.started for server in servers):
                    for task in tasks:
                        if task.done(): await task
                    await asyncio.sleep(.05)
            token = create_access_token('smoke-user', secret=config['jwt'], roles=['admin'], expire_minutes=30)
            async with httpx.AsyncClient(base_url=copilot_base, headers={'Authorization': 'Bearer '+token}, timeout=950) as client:
                response = await client.post('/copilot/sessions/resolve', json={'scope': {'domain': 'trading'}})
                response.raise_for_status()
                session_id = response.json()['id']
                response = await client.post(f'/copilot/sessions/{session_id}/turns', json={
                    'requestId': 'real-model-'+uuid4().hex, 'feature': 'strategy.generate',
                    'text': 'Generate an executable native entry workflow draft for an engineering integration test. '
                    'Use QQQ 5m bars with lookback 20, explicit subscription, long_only. Enter on a closed bar '
                    'when close > open. Include a trade_signal_batch output, an explicit ATR hard stop period 14 '
                    'multiple 1.5 using the native v3 exit lifecycle contract, and a native v3 risk overlay with '
                    'empty rules. Choose all nodes, ports and configuration from the supplied contract. '
                    'Do not call tools or network, claim current prices/backtests, import, deploy or submit orders. '
                    'Return a candidate that passes native validation and compilation; save as draft only.'})
                response.raise_for_status()
                turn_id = response.json()['id']
                async with client.stream('GET', f'/copilot/sessions/{session_id}/events') as stream:
                    stream.raise_for_status()
                    async for line in stream.aiter_lines():
                        if not line.startswith('data:'): continue
                        event = json.loads(line[5:])
                        kind = event.get('type')
                        if kind == 'generation.attempt':
                            print(json.dumps({'event': kind}), flush=True)
                        if kind in {'turn.completed', 'turn.failed'}: break
                result = await client.get('/copilot/artifacts/'+turn_id)
                if result.status_code != 200:
                    history = (await client.get(f'/copilot/sessions/{session_id}/messages')).json()
                    raise AssertionError({'artifactStatus': result.status_code, 'history': history})
                artifact = result.json()
                assert artifact['state'] == 'valid_candidate', {
                    'state': artifact['state'], 'attempts': artifact['attempts'],
                    'workflow': artifact['workflow']}
                assert artifact['adoptionEligible'] is True, artifact.get('adoptionBlockers')
                assert artifact['normalizedSpec'] and artifact['executionAuthority'] is False
                assert artifact['executionReady'] is False and artifact['version'] == 1
                workflow = artifact['workflow']
                assert workflow['entryWorkflow'] is True and workflow['status'] == 'draft'
                assert workflow['executionProfile']['timeframe'] == '5m'
                subscriptions = workflow['dataSubscriptionSpec']['subscriptions']
                assert any(item['symbol'] == 'QQQ' and item['timeframe'] == '5m' for item in subscriptions)
                rules = workflow['runtimeSpecs']['eeSpec']['rules']
                stop = next(rule for rule in rules if rule['semantic'] == 'hard_stop.atr_multiple' and rule['enabled'])
                assert int(stop['triggerParams']['atrPeriod']) == 14
                assert float(stop['triggerParams']['value']) == 1.5
                decision = next(node for node in workflow['nodes'] if node['type'] == 'decision.signal_rule_engine')
                assert decision['config']['direction'] == 'long_only'
                entry = decision['config']['entryRules']
                assert any(rule['left'] == {'type': 'bar', 'field': 'close'} and rule['operator'] == 'gt'
                           and rule['right'] == {'type': 'bar', 'field': 'open'} for rule in entry)
                assert receipts and all(r['providerRevision'] == 1 and len(r['providerVersion']) == 64 for r in receipts)
                async with db.session_factory()() as session:
                    rows = (await session.execute('SELECT id FROM copilot_artifacts WHERE id=?', (turn_id,))).fetchall()
                    assert len(rows) == 1
                print(json.dumps({'event': 'PASS', 'sessionId': session_id, 'turnId': turn_id,
                    'artifactHash': artifact['artifactHash'], 'state': artifact['state'],
                    'adoptionEligible': True, 'modelCalls': len(receipts), 'receipts': receipts,
                    'requestedNativeModel': 'gpt-6.1-sol', 'sourceCommits': config['sourceCommits'],
                    'attempts': artifact['attempts'], 'sameDatabase': True,
                    'studioSpecMcpConnected': False, 'executionAuthority': False}), flush=True)
    finally:
        for server in servers: server.should_exit = True
        await asyncio.gather(*tasks, return_exceptions=True)
        await db.dispose()


async def run(args):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives import serialization
    from ati_shared_sdk.common.product_grants import encode, sign_grant
    import pymysql
    root = Path(__file__).resolve().parents[1]
    workspace = root.parent
    auth = Path(os.environ.get('CODEX_HOME', str(Path.home()/'.codex'))) / 'auth.json'
    assert auth.is_file(), 'Existing Codex native authentication required'
    details = json.loads(docker('inspect', os.environ['ATI_AI_TEST_DB_CONTAINER']).stdout)[0]
    environment = dict(item.split('=', 1) for item in details['Config']['Env'] if '=' in item)
    password = environment.get('MARIADB_ROOT_PASSWORD', environment.get('MYSQL_ROOT_PASSWORD', ''))
    port = int(details['NetworkSettings']['Ports']['3306/tcp'][0]['HostPort'])
    admin = pymysql.connect(host='127.0.0.1', port=port, user='root', password=password, autocommit=True)
    identity = 'ati-copilot-smoke-'+uuid4().hex[:12]
    database = identity.replace('-', '_')
    containers = []
    with tempfile.TemporaryDirectory(prefix='ati-real-generation-') as directory:
        temporary = Path(directory)
        try:
            with admin.cursor() as cursor: cursor.execute('CREATE DATABASE '+database+' CHARACTER SET utf8mb4 COLLATE utf8mb4_bin')
            for repo, target in ((root, 'core'), (workspace/'ati-shared-sdk', 'sdk'), (workspace/'ati-worker-orchestrator', 'worker')):
                archive(repo, temporary/target)
            script = temporary/'smoke.py'
            script.write_text(Path(__file__).read_text())
            private_key = Ed25519PrivateKey.generate()
            private = encode(private_key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()))
            public = encode(private_key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw))
            now = int(time.time())
            grant = sign_grant(dict(iss='ati-cloud-platform', aud='ati-local-products', installationId=identity,
                environmentId='smoke-env', tenantId='smoke-tenant', userId='smoke-user', leaseId=identity,
                bindingGeneration=identity, iat=now, nbf=now, exp=now+1800, features={'copilot': True, 'options': False}), private_key=private, key_id='ephemeral-smoke')
            source_commits = {name: subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'HEAD'], text=True).strip()
                for name, repo in (('core', root), ('sdk', workspace/'ati-shared-sdk'), ('worker', workspace/'ati-worker-orchestrator'))}
            config = dict(dsn=f'mariadb://root:{quote(password,safe="")}@host.docker.internal:{port}/{database}', jwt=secrets.token_urlsafe(32), sourceCommits=source_commits,
                environment={'ATI_PRODUCT_GRANT_PUBLIC_KEYS': json.dumps({'ephemeral-smoke': public}),
                    'ATI_OPTIONS_SERVICE_TOKENS': json.dumps({'copilot': secrets.token_urlsafe(32)}), 'ATI_LOCAL_AGENT_SOCKET': '/run/bridge/agent.sock'},
                license=dict(install_id=identity, environment_id='smoke-env', license_state='active', runtime_lease=dict(
                    tenant_id='smoke-tenant', user_id='smoke-user', cloud_lease_id=identity, binding_generation=identity, license_status='active', product_grant=grant)))
            fixture = temporary/'fixture.json'
            fixture.write_text(json.dumps(config))
            docker('volume', 'create', identity)
            agent = identity+'-agent'
            containers.append(agent)
            docker('run', '-d', '--name', agent, '--user', '0', '--entrypoint', 'python',
                '--tmpfs', '/var/lib/ati-agent:rw,mode=700', '-v', str(auth)+':/run/ati-native-auth:ro',
                '-v', str(script)+':/smoke.py:ro', '-v', str(temporary/'worker/src')+':/worker:ro',
                '-e', 'PYTHONPATH=/worker', '-v', identity+':/run/bridge', args.agent_image, '/smoke.py', '--agent-entry')
            async with asyncio.timeout(30):
                while 'AGENT_SOCKET_READY' not in docker('logs', agent).stdout:
                    assert docker('inspect', '-f', '{{.State.Running}}', agent).stdout.strip() == 'true', 'Agent startup failed'
                    await asyncio.sleep(.2)
            application = identity+'-application'
            containers.append(application)
            process = await asyncio.create_subprocess_exec('docker', 'run', '--name', application, '--user', '0',
                '--entrypoint', 'python', '-v', str(temporary/'core')+':/app:ro',
                '-v', str(temporary/'sdk/src')+':/sdk:ro', '-v', str(script)+':/smoke.py:ro',
                '-v', str(fixture)+':/fixture.json:ro', '-v', identity+':/run/bridge:ro',
                '-e', 'PYTHONPATH=/app:/app/src:/sdk:/app/packages/broker-sdk/src',
                args.backend_image, '/smoke.py', '--application-entry', '/fixture.json')
            async with asyncio.timeout(1000):
                assert await process.wait() == 0, 'Real generation failed (see container output)'
        finally:
            for container in reversed(containers): docker('rm', '-f', container, check=False)
            docker('volume', 'rm', identity, check=False)
            with admin.cursor() as cursor: cursor.execute('DROP DATABASE IF EXISTS '+database)
            admin.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--agent-image', default='ati-local-agent:codex-arm64-54c6dcf93b2e1ca5')
    parser.add_argument('--backend-image', default='docker-backend:workbench-queries-20261110')
    parser.add_argument('--agent-entry', action='store_true')
    parser.add_argument('--application-entry')
    args = parser.parse_args()
    asyncio.run(agent_entry() if args.agent_entry else application_entry(args.application_entry) if args.application_entry else run(args))
