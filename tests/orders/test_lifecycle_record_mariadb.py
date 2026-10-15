from datetime import datetime, timedelta, timezone
from uuid import uuid4
from unittest.mock import Mock

import pytest

from src.orders.repository import OrderRepository
from src.orders.models import OrderStatus
from tests.orders.test_options_groups_mariadb import database
from tests.orders.test_status_event_dedupe import _build_record
from ati_shared_sdk.common.options.account_evidence import account_key


@pytest.mark.asyncio
async def test_orphan_deactivation_is_fenced_by_native_identity_fill_and_actual_commit():
    async with database() as (_,__,sessions,target):
        repo = OrderRepository(sessions)
        listener = Mock()
        repo.add_change_listener(listener)
        order = _build_record()
        order.id = None
        order.command_id = str(uuid4())
        order.client_order_id = str(uuid4())
        order.execution_target_id = account_key(target)
        order.created_at = datetime.now(timezone.utc)-timedelta(seconds=2)
        order = await repo.create(order)
        listener.assert_called_once_with(order.id)
        cutoff = datetime.now(timezone.utc)
        await repo.update_fields(order.id,{'adapter_order_id':'native-id'})
        assert (await repo.deactivate_unidentified(order.id,cutoff=cutoff)).status == OrderStatus.SUBMITTED
        await repo.update_fields(order.id,{'adapter_order_id':None,'filled_quantity':1})
        assert (await repo.deactivate_unidentified(order.id,cutoff=cutoff)).status == OrderStatus.SUBMITTED
        await repo.update_fields(order.id,{'filled_quantity':0})
        listener.reset_mock()
        assert (await repo.deactivate_unidentified(order.id,cutoff=cutoff)).status == OrderStatus.INACTIVE
        listener.assert_called_once_with(order.id)
        assert (await repo.get_by_id(order.id)).rejection_reason.startswith('Auto-inactive: zombie order')
