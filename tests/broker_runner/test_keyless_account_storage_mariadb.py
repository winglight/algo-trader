"""Exercise the legacy schema upgrade and keyless registry against isolated MariaDB."""

import asyncio
import os
import re
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

import pytest

from algo_trader_broker_sdk import AccountSummaryItem
from ati_shared_sdk.database import DatabaseSettings, create_async_engine
from src.broker_runner.account_repository import BrokerAccountRepository
from src.broker_runner.account_service import BrokerAccountProfileService
from src.broker_runner.performance_scope import persisted_performance_scope
from tests.broker_runner.test_database_account_profiles import _catalog


@pytest.mark.integration
@pytest.mark.asyncio
async def test_legacy_upgrade_plain_credentials_and_concurrent_account_discovery():
    url = os.getenv('ATI_OPTIONS_TEST_DB_URL')
    if not url:
        pytest.skip('Explicit isolated MariaDB test URL required')
    assert urlparse(url).path.lstrip('/').startswith('ati_options_test')
    engine = create_async_engine(DatabaseSettings(url))
    repository = BrokerAccountRepository(engine.session_factory())
    name = 'keyless_' + uuid4().hex[:16]
    profile_uuid = None
    try:
        # Start with the old account column and no new credential store. On a
        # fresh test database this exercises the actual additive upgrade.
        sql = (Path(__file__).resolve().parents[2] / 'data/algo_trader.sql').read_text()
        sql = sql.split('CREATE TABLE IF NOT EXISTS strategy_packages', 1)[0]
        sql = re.sub(r'CREATE TABLE IF NOT EXISTS broker_adapter_profile_credentials \(.*?\n\);', '', sql, flags=re.S)
        sql = sql.replace('broker_account_ref VARCHAR(191) NULL', 'broker_account_ref_enc BLOB NULL')
        sql = '\n'.join(line for line in sql.splitlines() if not line.lstrip().startswith('--'))
        for statement in sql.split(';'):
            if statement.strip():
                await repository.execute(statement)
        await repository.ensure_account_storage()
        await repository.ensure_account_storage()  # restart is idempotent
        await repository.seed_adapter_type(_catalog())
        service = BrokerAccountProfileService(repository)
        created = await service.create_profile({
            'profile_id': name, 'adapter_type': 'alpaca_paper', 'config': {'data_feed': 'iex'},
            'secrets': {'api_key': 'fixture-key', 'secret': 'fixture-secret'},
        }, actor='test')
        assert created['credentials'] == {'configured': True} and 'secrets' not in created
        profile = await repository.get_profile(name)
        profile_uuid = profile.id
        raw = await repository.fetch_one(
            'SELECT secrets_json FROM broker_adapter_profile_credentials WHERE profile_id = ?', (profile.id,))
        assert 'fixture-key' in raw['secrets_json']
        assert await repository.get_profile_secrets(profile.id) == {'api_key': 'fixture-key', 'secret': 'fixture-secret'}
        await repository.clear_profile_secrets(profile.id)
        assert await repository.get_profile_secrets(profile.id) is None
        await repository.put_profile_secrets(profile.id, {'api_key': 'replacement'}, updated_by='test')
        assert await repository.get_profile_secrets(profile.id) == {'api_key': 'replacement'}

        legacy_id = str(uuid4())
        # Retain an unreadable legacy account; no key or crypto library is used.
        columns = await repository.fetch_all('SHOW COLUMNS FROM broker_accounts')
        if any(row['Field'] == 'broker_account_ref_enc' for row in columns):
            await repository.execute('''INSERT INTO broker_accounts
                (id,profile_id,broker_account_ref_enc,broker_account_ref_hash,status,created_at,updated_at)
                VALUES (?, ?, ?, ?, 'unverified', UTC_TIMESTAMP(6), UTC_TIMESTAMP(6))''',
                (legacy_id, profile.id, b'broken-legacy-ciphertext', 'e' * 64))
        else:
            await repository.execute('''INSERT INTO broker_accounts
                (id,profile_id,broker_account_ref_hash,status,created_at,updated_at)
                VALUES (?, ?, ?, 'unverified', UTC_TIMESTAMP(6), UTC_TIMESTAMP(6))''',
                (legacy_id, profile.id, 'e' * 64))
        await repository.execute('UPDATE broker_adapter_profiles SET current_broker_account_id=? WHERE id=?',
                                 (legacy_id, profile.id))
        rows = [AccountSummaryItem('CURRENT-TEST', 'NetLiquidation', '1000', 'USD')]
        other_worker = BrokerAccountProfileService(repository)
        accounts = await asyncio.gather(service.ensure_account_binding(name, rows),
                                        other_worker.ensure_account_binding(name, rows))
        assert accounts[0] == accounts[1] and accounts[0] != legacy_id
        scope = await persisted_performance_scope(service, name, 'alpaca_paper')
        assert scope['account'] == 'CURRENT-TEST'
        assert scope['brokerAccountId'] == accounts[0]
        retained = await repository.account_view(legacy_id)
        assert retained['broker_account_ref'] is None
        if 'broker_account_ref_enc' in retained:
            assert retained['broker_account_ref_enc'] == b'broken-legacy-ciphertext'
        assert not await repository.bind_broker_account(
            profile=profile, account_id=str(uuid4()), account_ref='STALE', account_hash='a' * 64,
            masked='stale', currency='USD', updated_by='stale-worker')
        all_rows = await repository.fetch_all('SELECT id FROM broker_accounts WHERE profile_id=?', (profile.id,))
        assert len(all_rows) == 2
        assert await service.ensure_account_binding(name, [AccountSummaryItem('OTHER', 'NetLiquidation', '1', 'USD')]) == accounts[0]
        # A record imported with a readable native identity retains its old ID
        # and index; existing admission fences/history must continue to match.
        await repository.execute('UPDATE broker_accounts SET broker_account_ref_hash=? WHERE id=?',
                                 ('b' * 64, accounts[0]))
        await repository.execute('UPDATE broker_adapter_profiles SET current_broker_account_id=NULL, revision=revision+1 WHERE id=?',
                                 (profile.id,))
        assert await service.ensure_account_binding(name, rows) == accounts[0]
        assert (await repository.account_view(accounts[0]))['broker_account_ref_hash'] == 'b' * 64

    finally:
        if profile_uuid:
            await repository.execute('DELETE FROM broker_adapter_profile_credentials WHERE profile_id=?', (profile_uuid,))
            await repository.execute('DELETE FROM broker_accounts WHERE profile_id=?', (profile_uuid,))
            await repository.execute('DELETE FROM broker_adapter_profiles WHERE id=?', (profile_uuid,))
        await engine.dispose()
