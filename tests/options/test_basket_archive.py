"""Retire a basket without deleting rounds or allowing a new entry."""
from contextlib import asynccontextmanager
from types import SimpleNamespace as N
from unittest.mock import AsyncMock
import pytest
from src.options_service.application import ArchiveBasket
from src.options_service.repository import LocalOptionsRepository
from ati_shared_sdk.common.options.errors import OptionDomainError


@pytest.mark.asyncio
async def test_archive_restore_keeps_history_and_rejects_active_round(monkeypatch):
    session=N(execute=AsyncMock())
    @asynccontextmanager
    async def sessions():
        yield session
    repo=LocalOptionsRepository(sessions)
    basket=dict(resource_version=3,status='READY',current_plan_id='old-plan')
    repo.basket=AsyncMock(return_value=basket)
    repo.previous=AsyncMock(return_value=None)
    repo.receipt=AsyncMock()
    active=AsyncMock(return_value={'n':1})
    monkeypatch.setattr('src.options_service.repository.row',active)
    revoke=AsyncMock()
    monkeypatch.setattr('src.options_service.grants.DailyGrantRepository.revoke_available',revoke)
    with pytest.raises(OptionDomainError,match='BASKET_ACTIVE'):
        await repo.archive('old',ArchiveBasket(expected_version=3),'owner','retire')
    session.execute.assert_not_called()
    active.return_value={'n':0}
    result=await repo.archive('old',ArchiveBasket(expected_version=3),'owner','retire')
    assert result['status']=='ARCHIVED' and result['resource_version']==4
    revoke.assert_awaited_once()
    assert all('DELETE' not in call.args[0] for call in session.execute.call_args_list)
    basket.update(status='ARCHIVED',resource_version=4)
    with pytest.raises(OptionDomainError,match='BASKET_ARCHIVED'):
        repo.version(basket,4)
    result=await repo.archive('old',ArchiveBasket(expected_version=4,restore=True),'owner','restore')
    assert result['status']=='READY'
    assert result['resource_version']==5
    repo.previous.return_value=result
    assert await repo.archive('old',ArchiveBasket(expected_version=4,restore=True),'owner','restore')==result
