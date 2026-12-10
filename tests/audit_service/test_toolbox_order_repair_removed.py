import pytest
from fastapi import HTTPException

from src.audit_service import api


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", [
    "orders_sync_reconcile", "orders_sync_backfill", "orders_consistency_check", "orders_repair_and_check",
])
async def test_removed_order_repair_is_neither_listed_nor_dispatched(tool):
    assert tool not in {item.id for item in api._AUDIT_TOOLBOX_DEFINITIONS}
    with pytest.raises(HTTPException) as error:
        await api._run_toolbox_task(None, tool, {})
    assert error.value.status_code == 404
