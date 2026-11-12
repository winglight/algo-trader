"""Actual shared-DB policy/event/Provider version boundary; no model or trades."""
import asyncio
import pytest
from ati_shared_sdk.common.copilot_assessments import AssessmentRepository,AssessmentPolicy,AssessmentError
from src.ai_provider.provider import LocalLlmProviderStore,LocalLlmProviderWrite
from tests.mariadb_fixture import isolated_database


@pytest.mark.integration
def test_policy_cas_immutable_native_subject_and_exact_encrypted_provider_version():
    async def check():
        async with isolated_database() as db:
            repository=AssessmentRepository(db.session_factory())
            await repository.execute('CREATE TABLE config(config_key VARCHAR(255) PRIMARY KEY,config_value LONGTEXT COLLATE utf8mb4_bin,description TEXT)')
            await repository.ensure_schema();await repository.ensure_schema()
            assert (await repository.policy()).mode=='OFF'
            writes=await asyncio.gather(*(repository.save_policy(AssessmentPolicy(mode=mode),0) for mode in ['ADVISORY','REQUIRED']),return_exceptions=True)
            assert sum(isinstance(result,AssessmentError) for result in writes)==1
            policy=await repository.policy();assert policy.revision==1
            providers=LocalLlmProviderStore(db.session_factory(),encryption_secret='synthetic-test-secret')
            saved=await providers.save(LocalLlmProviderWrite(providerType='local_agent',baseUrl='local-agent://installed',model='codex',expectedRevision=0))
            assert len(saved.config_digest)==64
            assert await repository.provider_version()==saved.config_digest==(await providers.get()).config_digest
            changed=await providers.save(LocalLlmProviderWrite(providerType='local_agent',baseUrl='local-agent://installed',model='claude',expectedRevision=1))
            assert changed.config_digest!=saved.config_digest and await repository.provider_version()==changed.config_digest
            payload={'instrument':'fixture-only','quantity':'1'}
            subject=await repository.register('orders','ORDER_INTENT','native-fixture-intent','STOCK',payload)
            assert (await repository.register('orders','ORDER_INTENT','native-fixture-intent','STOCK',payload))==subject
            with pytest.raises(AssessmentError,match='SUBJECT_CHANGED'):
                await repository.register('orders','ORDER_INTENT','native-fixture-intent','STOCK',{**payload,'quantity':'2'})
            claims=await asyncio.gather(*(repository.claim(subject,policy,'o'*64,{'fixture':'synthetic-only'}) for _ in range(2)))
            assert sum(created for _,created in claims)==1 and claims[0][0]['id']==claims[1][0]['id']
            await repository.retire(subject['event_id'],'synthetic-cancelled')
            with pytest.raises(AssessmentError,match='SUBJECT_RETIRED'):
                await repository.register('orders','ORDER_INTENT','native-fixture-intent','STOCK',payload)
    asyncio.run(check())
