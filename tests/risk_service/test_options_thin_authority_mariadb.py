"""The compact authority read verifies actual MariaDB payload bytes."""
from uuid import uuid4
import pytest
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.contract import content_hash
from tests.orders.test_options_groups_mariadb import inputs
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.risk_service.options_protection import OptionProtectionRepository,close_authority_projection
from tests.risk_service.test_options_protection_validation_cache import fixture
from tests.risk_service.test_exposure_repository_mariadb import database


@pytest.mark.integration
@pytest.mark.asyncio
async def test_sql_hash_checks_the_current_committed_unicode_payload_and_rejects_tampering():
    async with database() as (exposure,scope,__,sessions):
        from pathlib import Path
        sql=(Path(__file__).resolve().parents[2]/'data/algo_trader.sql').read_text()
        block=sql.split('-- ATI_OPTIONS_V9_PROTECTION_BEGIN')[1].split('-- ATI_OPTIONS_V9_PROTECTION_END')[0]
        async with sessions() as session:
            for statement in '\n'.join(l for l in block.splitlines() if not l.lstrip().startswith('--')).split(';'):
                if statement.strip():await session.execute(statement)
        _,_,original,_,_=fixture()
        target=ExecutionTarget(**scope.model_dump(),profile_id="profile",expected_generation=7)
        spec,_=inputs(target)
        identity='thin-synthetic-'+str(uuid4())
        details=original.model_copy(update={'spec':spec,'session':original.session.model_copy(update={
            'protection_session_id':identity,'execution_target':target,
            'plan_hash':content_hash('OptionExecutionSpec',spec.model_dump(mode='json'))}),
            'health_reasons':['测试源状态']})
        repository=OptionProtectionRepository(exposure)
        try:
            async with sessions() as session:await repository._save(session,details,'PROTECTION_INPUTS_OBSERVED',create=True)
            expected=close_authority_projection(details)
            assert await repository.close_authority(identity,target)==expected
            repository._validated.clear()
            assert await repository.close_authority(identity,target)==expected
            # The stored hash still names the original bytes; SQL sees changed
            # content and the fallback performs the same full conflict check.
            async with sessions() as session:
                await session.execute("UPDATE option_protection_session SET payload=REPLACE(payload,:old,:new) WHERE session_id=:id",
                    dict(id=identity,old='测试源状态',new='被修改源状态'))
            with pytest.raises(OptionDomainError,match='PROTECTION_STATE_CONFLICT'):
                await repository.close_authority(identity,target)
        finally:
            async with sessions() as session:
                await session.execute('DELETE FROM option_protection_session WHERE session_id=:id',dict(id=identity))
                await session.execute('DELETE FROM risk_exposure_outbox WHERE aggregate_id=:id',dict(id=identity))
