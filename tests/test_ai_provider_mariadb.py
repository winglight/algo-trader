"""Opt-in real MariaDB migration/CAS test; creates and drops its own database."""
import asyncio
import json
import os
import subprocess
from uuid import uuid4
from urllib.parse import quote
import pytest
import pymysql
from ati_shared_sdk.database import DatabaseSettings, create_async_engine
from src.ai_provider.provider import LocalLlmProviderStore, LocalLlmProviderWrite, ProviderRevisionConflict


@pytest.mark.integration
def test_real_mariadb_provider_migration_and_competing_writers():
    container = os.environ.get('ATI_AI_TEST_DB_CONTAINER')
    if not container:
        pytest.skip('Set ATI_AI_TEST_DB_CONTAINER to an isolated MariaDB container')
    # Credentials are kept in memory and never passed in argv or test output.
    details = json.loads(subprocess.check_output(['docker', 'inspect', container]))[0]
    settings = dict(item.split('=', 1) for item in details['Config']['Env'] if '=' in item)
    password = settings.get('MARIADB_ROOT_PASSWORD', settings.get('MYSQL_ROOT_PASSWORD', ''))
    port = int(details['NetworkSettings']['Ports']['3306/tcp'][0]['HostPort'])
    admin = pymysql.connect(host='127.0.0.1', port=port, user='root', password=password, autocommit=True)
    name = 'ati_copilot_test_' + uuid4().hex
    try:
        with admin.cursor() as cursor:
            cursor.execute('CREATE DATABASE ' + name)
            cursor.execute('CREATE TABLE ' + name + '.config (config_key VARCHAR(255) PRIMARY KEY, config_value LONGTEXT COLLATE utf8mb4_bin, description TEXT)')
        async def scenario():
            engine = create_async_engine(DatabaseSettings(dsn=f'mariadb://root:{quote(password, safe="")}@127.0.0.1:{port}/{name}'))
            try:
                store = LocalLlmProviderStore(engine.session_factory(), encryption_secret='fixture')
                legacy = dict(schemaVersion=1, providerType='openai', baseUrl='https://fixture.test', model='original', apiKey='fixture-private-key')
                ciphertext = store._fernet.encrypt(json.dumps(legacy).encode()).decode()
                await store.execute('INSERT INTO config (config_key,config_value,description) VALUES (?,?,?)', (store.LEGACY_CONFIG_KEY, ciphertext, 'fixture'))
                assert (await store.get()).revision == 0
                first = await store.save(LocalLlmProviderWrite(providerType='openai', baseUrl=legacy['baseUrl'], model='migrated', expectedRevision=0))
                assert first.revision == 1 and first.api_key == legacy['apiKey']
                writes = [LocalLlmProviderWrite(providerType='openai', baseUrl=legacy['baseUrl'], model=model, expectedRevision=1) for model in ('one', 'two')]
                results = await asyncio.gather(*(store.save(write) for write in writes), return_exceptions=True)
                assert sum(isinstance(result, ProviderRevisionConflict) for result in results) == 1
                assert (await store.get()).revision == 2
                old = await store.fetch_one('SELECT config_value FROM config WHERE config_key=?', (store.LEGACY_CONFIG_KEY,))
                assert old['config_value'] == ciphertext
                selected=await store.save(LocalLlmProviderWrite(providerType='local_agent',baseUrl='local-agent://installed',model='codex',expectedRevision=2,agentSessionDeviceId='actual-device-from-fixture'))
                assert selected.agent_session_device_id=='actual-device-from-fixture'
                saved=await store.get()
                assert saved.agent_session_device_id==selected.agent_session_device_id
                preserved=await store.save(LocalLlmProviderWrite(providerType='local_agent',baseUrl='local-agent://installed',model='codex',expectedRevision=3))
                assert preserved.agent_session_device_id==selected.agent_session_device_id
                local=await store.save(LocalLlmProviderWrite(providerType='local_agent',baseUrl='local-agent://installed',model='codex',expectedRevision=4,agentSessionDeviceId=''))
                assert local.agent_session_device_id=='' and (await store.get()).agent_session_device_id==''
            finally:
                await engine.dispose()
        asyncio.run(scenario())
    finally:
        with admin.cursor() as cursor:
            cursor.execute('DROP DATABASE IF EXISTS ' + name)
        admin.close()
