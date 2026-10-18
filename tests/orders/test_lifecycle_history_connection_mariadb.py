"""Stored lifecycle reads survive reconnection; native actions remain fenced."""
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.delivery_lots import DeliveryLotQuery
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.lifecycle_allocation import LifecycleAllocationQuery
from ati_shared_sdk.common.options.lifecycle_review import LifecycleReviewQuery
from src.orders.options_lifecycle_allocation import OptionLifecycleAllocationService
from tests.orders.test_options_groups_mariadb import database


@pytest.mark.asyncio
async def test_archived_lifecycle_and_delivery_reads_use_stored_account_scope_after_reconnection():
    async with database() as (_, __, sessions, target):
        guard=AsyncMock(side_effect=OptionDomainError('EXECUTION_TARGET_CHANGED','old connection'))
        service=OptionLifecycleAllocationService(N(repository=N(sessions=sessions),guard=N(guard=guard)),N())
        history=await service.query(LifecycleAllocationQuery(context=target,after_sequence=0,limit=20))
        assert history.receipts==[] and history.query.context==target
        delivery=await service.delivery_lots(DeliveryLotQuery(context=target,basket_id='old-basket',round_id='old-round'))
        assert delivery.items==[] and delivery.query.context==target
        guard.assert_not_awaited()
        with pytest.raises(OptionDomainError,match='old connection'):
            await service.review(LifecycleReviewQuery(context=target,event_ref='0'*64))
        guard.assert_awaited_once_with(target)
        with pytest.raises(OptionDomainError):
            await service.delivery_lots(DeliveryLotQuery(context=target,basket_id='old-basket',round_id='old-round',
                after_lot_id='0'*64,expected_checkpoint='1'*64))
