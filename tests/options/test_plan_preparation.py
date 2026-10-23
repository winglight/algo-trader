from datetime import datetime, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock
from contextlib import asynccontextmanager
import pytest
from pydantic import ValidationError
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.options_service.application import PreparePlan
from src.options_service.plan_preparation import review_preparation, conditional_confirmation
from tests.options.test_workspace_estimate_proof import saved


@pytest.mark.asyncio
@pytest.mark.parametrize('changed',['draft','version','source'])
async def test_preparation_requires_exact_saved_draft_version_and_source_before_risk(changed):
    draft=saved().model_dump(mode='json')
    from src.options_service.proposals import T01_PIN
    draft['spec']['template_pins']=[T01_PIN]
    current=dict(draft=draft,resource_version=7,origin=dict(selection=dict(snapshot_hash='a'*64)))
    request=PreparePlan(expected_version=7,spec=draft['spec'],reference_snapshot_hash='a'*64,reference_quote_as_of='2026-10-05T14:00:00Z')
    if changed=='draft':
        current['draft']=None
    elif changed=='version':
        current['resource_version']=8
    else:
        current['origin']['selection']['snapshot_hash']='b'*64
    risk=N(review_preparation=AsyncMock())
    @asynccontextmanager
    async def sessions():
        yield object()
    repo=N(sessions=sessions,basket=AsyncMock(),previous=AsyncMock(return_value=None))
    service=N(check_plan_source=AsyncMock(return_value=current),risk=risk,repository=repo)
    with pytest.raises(OptionDomainError,match='PLAN_DRAFT_CHANGED|PLAN_SOURCE_CHANGED'):
        await review_preparation(service,request,'owner','original-key')
    risk.review_preparation.assert_not_awaited()


@pytest.mark.asyncio
async def test_retry_recovers_original_preparation_without_new_account_or_risk_reads():
    draft=saved().model_dump(mode='json')
    request=PreparePlan(expected_version=7,spec=draft['spec'],reference_snapshot_hash='a'*64,reference_quote_as_of='2026-10-05T14:00:00Z')
    @asynccontextmanager
    async def sessions():
        yield object()
    receipt=dict(review_id='retained',execution_authority=False)
    repo=N(sessions=sessions,basket=AsyncMock(),previous=AsyncMock(return_value=receipt))
    source=AsyncMock()
    risk=N(review_preparation=AsyncMock())
    assert await review_preparation(N(repository=repo,check_plan_source=source,risk=risk),request,'owner','same-key')==receipt
    source.assert_not_awaited()
    risk.review_preparation.assert_not_awaited()


def test_rejected_or_forged_preparation_cannot_confirm():
    decision=dict(request_hash='a'*64,prepared=False,reasons=['ACCOUNT_BP_EXCEEDED'],evidence=None,
        execution_authority=False,basis='CONDITIONAL_PLAN_PREPARATION')
    with pytest.raises(OptionDomainError,match='PLAN_REVIEW_BLOCKED'):
        conditional_confirmation(dict(preparation=decision),datetime.now(timezone.utc))
    decision['prepared']=True
    with pytest.raises(ValidationError):
        conditional_confirmation(dict(preparation=decision),datetime.now(timezone.utc))
