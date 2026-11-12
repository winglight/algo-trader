import asyncio
import json
import sqlite3

from src.ai_provider.provider import LocalLlmProviderConfig, LocalLlmProviderStore, LocalLlmProviderWrite, LocalLlmService, ProviderRevisionConflict, INSTALLED_AGENT


def test_selected_reverse_agent_does_not_require_a_socket_on_the_vps(monkeypatch,tmp_path):
    monkeypatch.setenv('ATI_LOCAL_AGENT_SOCKET',str(tmp_path/'absent.sock'))
    config=LocalLlmProviderConfig('local_agent','Remote Codex',INSTALLED_AGENT,'codex','',True,300,
        revision=2,agent_session_device_id='fixture-verified-device')
    status=config.public()
    assert status['configState']=='configured' and status['configured'] is True
    assert status['healthState']=='unknown','Only a completed probe can assert remote device health'
    local=LocalLlmProviderConfig('local_agent','Local Codex',INSTALLED_AGENT,'codex','',True,300)
    assert local.public()['healthState']=='unavailable'


class Store(LocalLlmProviderStore):
    """Run the production SQL against an isolated relational store."""
    def __init__(self, db):
        super().__init__(lambda: None, encryption_secret="fixture")
        self.db = db

    async def fetch_one(self, sql, parameters):
        row = self.db.execute(sql, parameters).fetchone()
        await asyncio.sleep(0)  # expose overlapping reads to competing writers
        return dict(row) if row else None

    async def execute(self, sql, parameters):
        result = self.db.execute(sql, parameters)
        self.db.commit()
        return result


def test_connection_test_of_saved_remote_provider_keeps_pin_without_writing(monkeypatch,tmp_path):
    monkeypatch.setenv('ATI_LOCAL_AGENT_SOCKET',str(tmp_path/'absent.sock'))
    async def check():
        db=sqlite3.connect(':memory:');db.row_factory=sqlite3.Row
        db.execute('CREATE TABLE config (config_key TEXT PRIMARY KEY, config_value TEXT, description TEXT)')
        store=Store(db)
        fields=dict(providerType='local_agent',name='Saved Codex',baseUrl=INSTALLED_AGENT,model='codex',
            enabled=True,timeoutSeconds=300,agentSessionDeviceId='fixture-device')
        saved=await store.save(LocalLlmProviderWrite(**fields,expectedRevision=0))
        calls=[]
        async def complete(config,messages,binding):
            assert config==saved and config.config_digest
            assert binding is None and messages
            calls.append(config)
            return '{"status":"ok"}'
        service=LocalLlmService(store,native_completion=complete)
        result=await service.test_provider(LocalLlmProviderWrite(**fields,expectedRevision=saved.revision))
        assert result['ok'] is True and result['model']=='codex' and len(calls)==1
        assert await store.get()==saved,'A health check must not rewrite settings or advance the revision'
        draft=await store.resolve(LocalLlmProviderWrite(**dict(fields,timeoutSeconds=120),expectedRevision=saved.revision))
        assert draft.config_digest is None,'A changed draft cannot impersonate the saved configuration'
        db.close()
    asyncio.run(check())


def test_legacy_migration_preserves_credentials_and_rejects_stale_writes():
    async def check():
        db = sqlite3.connect(':memory:')
        db.row_factory = sqlite3.Row
        db.execute('CREATE TABLE config (config_key TEXT PRIMARY KEY, config_value TEXT, description TEXT)')
        store = Store(db)
        legacy = {'schemaVersion': 1, 'providerType': 'openai', 'baseUrl': 'https://example.test', 'model': 'model', 'apiKey': 'private-fixture'}
        ciphertext = store._fernet.encrypt(json.dumps(legacy).encode()).decode()
        db.execute('INSERT INTO config VALUES (?, ?, ?)', (store.LEGACY_CONFIG_KEY, ciphertext, 'legacy'))
        initial = await store.get()
        assert initial.revision == 0
        assert 'private-fixture' not in str(initial.public())
        write = LocalLlmProviderWrite(providerType='openai', baseUrl=initial.base_url, model='next', expectedRevision=0)
        saved = await store.save(write)
        assert saved.api_key == 'private-fixture' and saved.revision == 1
        assert db.execute('SELECT config_value FROM config WHERE config_key=?', (store.LEGACY_CONFIG_KEY,)).fetchone()[0] == ciphertext
        assert (await store.get()).model == 'next'
        try:
            await store.save(write)
            assert False, 'stale revision accepted'
        except ProviderRevisionConflict:
            pass
        writes = [LocalLlmProviderWrite(providerType='openai', baseUrl=initial.base_url, model=model, expectedRevision=1) for model in ('one', 'two')]
        results = await asyncio.gather(*(store.save(item) for item in writes), return_exceptions=True)
        assert sum(isinstance(value, ProviderRevisionConflict) for value in results) == 1
        assert (await store.get()).revision == 2
        db.close()
    asyncio.run(check())


def test_unreadable_legacy_is_not_replaced():
    async def check():
        db = sqlite3.connect(':memory:')
        db.row_factory = sqlite3.Row
        db.execute('CREATE TABLE config (config_key TEXT PRIMARY KEY, config_value TEXT, description TEXT)')
        store = Store(db)
        db.execute('INSERT INTO config VALUES (?, ?, ?)', (store.LEGACY_CONFIG_KEY, 'invalid-ciphertext', 'legacy'))
        try:
            await store.save(LocalLlmProviderWrite())
            assert False, 'corrupt credentials replaced'
        except RuntimeError as exc:
            assert str(exc) == 'local_llm_provider_config_unreadable'
        assert db.execute('SELECT count(*) FROM config').fetchone()[0] == 1
        db.close()
    asyncio.run(check())
