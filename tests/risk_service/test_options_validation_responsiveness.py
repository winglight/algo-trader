import asyncio
from threading import Event
from unittest.mock import patch
import pytest
from ati_shared_sdk.common.options.protection import ProtectionDetails
from tests.risk_service.test_options_protection_validation_cache import fixture


@pytest.mark.asyncio
async def test_cold_pure_validation_does_not_block_current_authority_or_lease_tasks():
    repository, row, original, target, _ = fixture()
    entered, release = Event(), Event()
    validate = ProtectionDetails.model_validate
    def slow(value, **kwargs):
        entered.set()
        assert release.wait(2), 'Event loop could not release detached validation'
        return validate(value, **kwargs)
    with patch.object(ProtectionDetails,'model_validate',side_effect=slow):
        task = asyncio.create_task(repository._read(None,'session',target))
        try:
            async with asyncio.timeout(1):
                while not entered.is_set():
                    await asyncio.sleep(0)
                release.set()
                assert await task == original
        finally:
            release.set()
            await asyncio.gather(task,return_exceptions=True)
