from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from src.strategy_service.application import _seed_public_templates_if_available


@pytest.mark.asyncio
@pytest.mark.parametrize('error', [httpx.ReadTimeout('broker unavailable'), httpx.ConnectError('broker unavailable')])
async def test_optional_templates_do_not_block_saved_strategy_loading(error):
    resources = SimpleNamespace(seed_public_strategy_templates=AsyncMock())
    client = SimpleNamespace(get_manifest=AsyncMock(side_effect=error))
    assert not await _seed_public_templates_if_available(resources, client)
    resources.seed_public_strategy_templates.assert_not_awaited()


@pytest.mark.asyncio
async def test_template_programming_errors_are_not_silently_skipped():
    resources = SimpleNamespace(seed_public_strategy_templates=AsyncMock(side_effect=ValueError('invalid package')))
    client = SimpleNamespace(get_manifest=AsyncMock(return_value={'adapter_id': 'alpaca_paper'}))
    with pytest.raises(ValueError, match='invalid package'):
        await _seed_public_templates_if_available(resources, client)
