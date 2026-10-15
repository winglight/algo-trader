from types import SimpleNamespace
from contextlib import asynccontextmanager
from datetime import datetime
from unittest.mock import AsyncMock

import pytest
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.options_service.preferences import check_draft_reconnection
from src.options_service.imports import check_review_reconnection
from src.options_service.imports import LocalImportService


def test_inactive_draft_can_choose_current_account_but_active_round_cannot():
    old = dict(broker='IBKR', environment='PAPER', account_id='paper-account', profile_id='ibkr_paper', expected_generation=6)
    current = dict(execution_target=old, status='DRAFT', plan=None)
    target = lambda **changes: SimpleNamespace(model_dump=lambda **kwargs: {**old, 'expected_generation': 7, **changes})
    assert check_draft_reconnection(current, target()) == old
    for changes in ({'account_id':'other-account'},{'broker':'ALPACA','profile_id':'alpaca_paper','expected_generation':1},{'environment':'LIVE'}):
        assert check_draft_reconnection(current,target(**changes))==old
    with pytest.raises(OptionDomainError,match='active round'):
        check_draft_reconnection({**current,'status':'RUNNING'},target())


def test_pending_import_can_be_reviewed_on_another_current_adapter():
    old = dict(broker='IBKR', environment='PAPER', account_id='paper-account', profile_id='ibkr_paper', expected_generation=16)
    new = {**old, 'expected_generation': 17}
    check_review_reconnection(dict(context=old, status='REVIEWED'), new)
    check_review_reconnection(dict(context=None, status='RECEIVED'), new)
    for changes in ({'account_id':'another-account'},{'broker':'ALPACA','profile_id':'another-profile','expected_generation':1}):
        check_review_reconnection(dict(context=old,status='REVIEWED'),{**new,**changes})
    with pytest.raises(OptionDomainError,match='accepted review remains immutable'):
        check_review_reconnection(dict(context=old,status='ACCEPTED'),new)



@pytest.mark.asyncio
async def test_repeated_pending_read_failure_does_not_emit_another_import_state():
    result = SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: [{'identity':'pending'}]))
    async def execute(query, *args):
        if query == 'SELECT UTC_TIMESTAMP(6) AS now':
            return SimpleNamespace(mappings=lambda: SimpleNamespace(one=lambda: {'now':datetime.utcnow()}))
        return result
    session = SimpleNamespace(execute=AsyncMock(side_effect=execute))
    @asynccontextmanager
    async def sessions():
        yield session
    current = {'status':'REVIEW_PENDING','reasons':[]}
    service = LocalImportService.__new__(LocalImportService)
    service.sessions = sessions
    service.review = AsyncMock(side_effect=OptionDomainError('EXECUTION_TARGET_CHANGED','Reconnected'))
    service.read = AsyncMock(return_value=current)
    service.save = AsyncMock()
    await service.run_once()
    await service.run_once()
    assert current['reasons'] == ['EXECUTION_TARGET_CHANGED']
    service.save.assert_awaited_once()
    service.review.assert_awaited()
