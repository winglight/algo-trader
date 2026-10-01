import json
import sqlite3
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.execution_settings import AccountOrderSettings, GlobalExecutionSettings
from broker_runner.execution_settings import ExecutionSettingsConflict, ExecutionSettingsStore


class Repository:
    def __init__(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.db.execute('CREATE TABLE config (config_key TEXT PRIMARY KEY, config_value TEXT, description TEXT)')

    async def fetch_one(self, sql, parameters):
        return self.db.execute(sql, parameters).fetchone()

    async def execute(self, sql, parameters):
        return self.db.execute(sql, parameters)


@pytest.mark.asyncio
async def test_defaults_do_not_write_and_account_values_are_isolated():
    repository = Repository()
    store = ExecutionSettingsStore(repository)
    assert (await store.read())['revision'] == 0
    assert repository.db.execute('SELECT COUNT(*) FROM config').fetchone()[0] == 0
    await store.write(AccountOrderSettings(preferences={'entryOrderType': 'LMT'}), expected_revision=0, account_id='A')
    assert (await store.read('A'))['settings']['preferences']['entryOrderType'] == 'LMT'
    assert (await store.read('B'))['settings']['preferences'] == {}
    assert (await store.read())['settings']['defaults']['entryOrderType'] == 'MKT'


@pytest.mark.asyncio
async def test_stale_editor_cannot_overwrite_new_revision():
    store = ExecutionSettingsStore(Repository())
    settings = GlobalExecutionSettings()
    assert (await store.write(settings, expected_revision=0))['revision'] == 1
    with pytest.raises(ExecutionSettingsConflict):
        await store.write(settings, expected_revision=0)
    assert (await store.write(settings, expected_revision=1))['revision'] == 2


@pytest.mark.asyncio
async def test_corrupt_values_fail_instead_of_reverting_to_defaults():
    repository = Repository()
    await repository.execute('INSERT INTO config VALUES (?, ?, ?)',
                             ('execution.global', json.dumps({'revision': 1, 'settings': {'unknown': True}}), ''))
    with pytest.raises(ValidationError):
        await ExecutionSettingsStore(repository).read()


@pytest.mark.asyncio
async def test_wrong_scope_cannot_persist_another_settings_schema():
    store = ExecutionSettingsStore(Repository())
    with pytest.raises(ValidationError):
        await store.write(GlobalExecutionSettings(), expected_revision=0, account_id='A')
    assert (await store.read('A'))['revision'] == 0


@pytest.mark.asyncio
async def test_interleaved_update_is_detected_by_compare_and_swap():
    repository = Repository()
    store = ExecutionSettingsStore(repository)
    await store.write(GlobalExecutionSettings(), expected_revision=0)
    execute = repository.execute

    async def racing_execute(sql, parameters):
        if sql.startswith('UPDATE'):
            competing = {'revision': 2, 'settings': GlobalExecutionSettings(requestTimeoutSeconds=20).model_dump(by_alias=True)}
            repository.db.execute('UPDATE config SET config_value = ?', (json.dumps(competing),))
        return await execute(sql, parameters)

    repository.execute = racing_execute
    with pytest.raises(ExecutionSettingsConflict):
        await store.write(GlobalExecutionSettings(), expected_revision=1)
    assert (await store.read())['settings']['requestTimeoutSeconds'] == 20


@pytest.mark.asyncio
async def test_account_api_preserves_account_settings_and_rejects_invalid_limits():
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from broker_runner.account_routes import router

    repository = Repository()

    async def get_profile(profile_id):
        return {'broker_account': {'id': 'account-' + profile_id}}

    app = FastAPI()
    app.state.broker_admin_api_token = 'test'
    app.state.broker_account_profile_service = SimpleNamespace(repository=repository, get_profile=get_profile)
    app.include_router(router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
        path = '/broker/admin/profiles/B/order-settings'
        assert (await client.get(path)).status_code == 401
        client.headers['X-Broker-Admin-Token'] = 'test'
        loaded = await client.get(path)
        assert loaded.status_code == 200
        assert loaded.json()['accountId'] == 'account-B'
        payload = {'revision': 0, 'settings': {'preferences': {'quoteMaxAgeSeconds': 31}}}
        assert (await client.put(path, json=payload)).status_code == 422
        payload['settings'] = {'preferences': {'entryOrderType': 'LMT'}}
        assert (await client.put(path, json=payload)).status_code == 200
        assert (await client.put(path, json=payload)).status_code == 412
        assert (await ExecutionSettingsStore(repository).read('account-B'))['revision'] == 1
        assert (await ExecutionSettingsStore(repository).read('account-A'))['revision'] == 0


@pytest.mark.asyncio
async def test_unverified_profile_can_save_execution_settings_without_account_discovery():
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from broker_runner.account_routes import router

    repository = Repository()
    async def get_profile(profile_id):
        return {"broker_account": None}
    app = FastAPI()
    app.state.broker_admin_api_token = "test"
    app.state.broker_account_profile_service = SimpleNamespace(repository=repository, get_profile=get_profile)
    app.include_router(router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                           headers={"X-Broker-Admin-Token": "test"}) as client:
        path = "/broker/admin/profiles/B/order-settings"
        loaded = await client.get(path)
        assert loaded.status_code == 200
        assert loaded.json()["accountId"] is None
        assert loaded.json()["profileId"] == "B"
        payload = {"revision": 0, "settings": {"preferences": {"entryOrderType": "LMT"}}}
        assert (await client.put(path, json=payload)).status_code == 200
        assert (await client.get(path)).json()["settings"]["preferences"]["entryOrderType"] == "LMT"
        assert (await ExecutionSettingsStore(repository).read(profile_id="B"))["revision"] == 1
        assert (await ExecutionSettingsStore(repository).read(profile_id="A"))["revision"] == 0
