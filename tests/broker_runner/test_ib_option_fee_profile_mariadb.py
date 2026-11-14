"""Real MariaDB fee transactions in a fresh, explicitly isolated socket-only DB."""
import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import pytest
from ati_shared_sdk.common.options import ibkr_fees as fees
from ati_shared_sdk.database import DatabaseSettings, create_async_engine
from src.broker_runner.account_errors import BrokerAccountManagementError
from src.broker_runner.account_models import AdapterType, ManagementMode, ReleaseTier
from src.broker_runner.account_repository import BrokerAccountRepository
from src.broker_runner.account_security import config_fingerprint
from src.broker_runner.account_service import BrokerAccountProfileService
from src.broker_runner.option_fee_profiles import IBOptionFeeProfiles


@pytest.mark.integration
@pytest.mark.asyncio
async def test_socket_isolated_mariadb_fee_migration_competing_writes_and_rollback():
    url=os.getenv('ATI_IB_FEE_TEST_DB_URL')
    if not url:
        pytest.skip('An explicit fresh socket-only MariaDB test database is required')
    parsed=urlparse(url)
    assert parsed.path.lstrip('/').startswith('ati_options_test_ib_fees_')
    assert parsed.hostname in {'localhost','127.0.0.1'} and parse_qs(parsed.query).get('unix_socket')
    engine=create_async_engine(DatabaseSettings(url))
    repo=BrokerAccountRepository(engine.session_factory())
    profile_id='fee-fixture-'+uuid4().hex[:12]
    profile_uuid=str(uuid4())
    try:
        # A brand-new container starts with the actual legacy profile schema.
        schema=(Path(__file__).resolve().parents[2]/'data/algo_trader.sql').read_text()
        schema=schema.split('CREATE TABLE IF NOT EXISTS strategy_packages',1)[0]
        schema=schema.replace('    connection_revision BIGINT NULL,\n','')
        schema='\n'.join(line for line in schema.splitlines() if not line.lstrip().startswith('--'))
        for statement in schema.split(';'):
            if statement.strip(): await repo.execute(statement)
        assert 'connection_revision' not in {row['Field'] for row in await repo.fetch_all('SHOW COLUMNS FROM broker_adapter_profiles')}
        await repo.seed_adapter_type(AdapterType('ibkr_paper','IB synthetic fee fixture','1','1',
            ManagementMode.DEPLOYMENT_SINGLETON,ReleaseTier.PUBLIC,'fixture.v1',config_schema={}))
        config={'stock_fee':'preserved','ib_flex_query_id':'123','ib_flex_accounts':'SYNTHETIC'}
        await repo.execute('''INSERT INTO broker_adapter_profiles (
            id,profile_id,adapter_type,display_name,environment,management_mode,enabled,
            lifecycle_status,configuration_status,diagnostic_codes_json,config_schema_version,
            config_json,config_fingerprint,revision,created_by,updated_by,created_at,updated_at)
            VALUES (?,?, 'ibkr_paper','Synthetic fee fixture','PAPER','deployment_singleton',1,
            'ready','valid','[]','fixture.v1',?, ?,7,'test','test',UTC_TIMESTAMP(6),UTC_TIMESTAMP(6))''',
            (profile_uuid,profile_id,__import__('json').dumps(config),config_fingerprint(config)))
        await repo.ensure_profile_connection_storage()
        await repo.ensure_profile_connection_storage()
        profile=await repo.get_profile(profile_id)
        assert profile.revision==7 and profile.connection_revision==7 and profile.config==config
        service=BrokerAccountProfileService(repo)
        api=IBOptionFeeProfiles(service)
        assert not (await api.settings(profile_id))['configured']

        def args(key, revision):
            return dict(expected_revision=revision,actor='synthetic',idempotency_key=key,correlation_id='socket-test')
        draft=fees.default_draft()
        # The actual MariaDB operation row lock makes concurrent exact retries one write.
        same=await asyncio.gather(*(api.configure(profile_id,draft,**args('same-key',7)) for _ in range(4)))
        assert len({row['operation_id'] for row in same})==1
        assert (await repo.get_profile(profile_id)).revision==8
        assert (await repo.get_profile(profile_id)).connection_revision==7
        with pytest.raises(BrokerAccountManagementError) as conflict:
            await api.configure(profile_id,{**draft,'plan':'LITE'},**args('same-key',7))
        assert conflict.value.code=='BROKER_PROFILE_IDEMPOTENCY_CONFLICT'

        competing=await asyncio.gather(
            api.configure(profile_id,{**draft,'plan':'LITE'},**args('writer-a',8)),
            api.configure(profile_id,{**draft,'tax_rate':'0'},**args('writer-b',8)),return_exceptions=True)
        assert sum(isinstance(row,dict) for row in competing)==1
        refused=[row for row in competing if isinstance(row,Exception)]
        assert len(refused)==1 and isinstance(refused[0],BrokerAccountManagementError) and refused[0].status_code==412
        current=await repo.get_profile(profile_id)
        assert current.revision==9 and current.connection_revision==7
        assert current.config['stock_fee']=='preserved'

        sessions=engine.session_factory()
        crash=[True]
        @asynccontextmanager
        async def crashing_sessions():
            async with sessions() as real:
                class Proxy:
                    def __getattr__(self,name): return getattr(real,name)
                    async def execute(self,sql,parameters=None):
                        if crash[0] and "status = 'completed'" in sql:
                            crash[0]=False
                            raise RuntimeError('synthetic interruption after CAS before receipt')
                        return await real.execute(sql,parameters)
                yield Proxy()
        interrupted=IBOptionFeeProfiles(BrokerAccountProfileService(BrokerAccountRepository(crashing_sessions)))
        with pytest.raises(RuntimeError,match='interruption after CAS'):
            await interrupted.configure(profile_id,draft,**args('crash',9))
        after=await repo.get_profile(profile_id)
        assert after.revision==9 and after.config==current.config
        operation=await repo.get_operation_by_idempotency_key('crash')
        assert operation['status']=='running' and operation['target_revision'] is None
        resumed=await api.configure(profile_id,draft,**args('crash',9))
        assert resumed['revision']==10 and resumed['connection_revision']==7
        operation=await repo.get_operation(resumed['operation_id'])
        assert operation['status']=='completed' and operation['target_revision']==10
        await repo.fail_operation(resumed['operation_id'],code='LATE',message='synthetic',only_running=True)
        assert (await repo.get_operation(resumed['operation_id']))['status']=='completed'
        await api.configure(profile_id,draft,**args('crash',9))
        assert (await repo.get_profile(profile_id)).revision==10
        await repo.ensure_profile_connection_storage()
        assert (await repo.get_profile(profile_id)).connection_revision==7
        # An actual generic connection/credential mutation still advances the fence.
        await service.update_profile(profile_id,{'secret_action':'clear'},expected_revision=10,actor='synthetic')
        assert (await repo.get_profile(profile_id)).connection_revision==11
    finally:
        await engine.dispose()
