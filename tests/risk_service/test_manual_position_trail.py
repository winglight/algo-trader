import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.risk.engine import PositionRiskContext
from src.risk_service.position_protection import PositionProtection, RISK


class MemoryRedis:
    def __init__(self):
        self.hashes = {}

    async def hgetall(self, key):
        return dict(self.hashes.get(key, {}))

    async def hset(self, key, field=None, value=None, *, mapping=None):
        self.hashes.setdefault(key, {}).update(mapping if mapping is not None else {field: value})


@pytest.mark.asyncio
@pytest.mark.parametrize("direction", [1, -1], ids=["long", "short"])
async def test_manual_trail_reanchors_ratchets_and_freezes_the_exact_position(direction):
    redis = MemoryRedis()
    service = SimpleNamespace(_redis_manager=SimpleNamespace(get_client=AsyncMock(return_value=redis)),
        _state_store=SimpleNamespace(get_position=AsyncMock(return_value=None)), _lock=asyncio.Lock(),
        _protective_stop_key=lambda **_: "fixture-position", _protective_position_is_current=AsyncMock(return_value=True))
    protection = service._position_protection = PositionProtection(service)
    protection.routing = AsyncMock(return_value=(None, RISK))
    base_time = datetime(2026, 11, 24, 12, tzinfo=UTC)
    position = PositionRiskContext("MNQ", direction, 100, market_price=100, market_timestamp=base_time,
                                   account="test", contract_id=42, position_owner_id="MANUAL", position_lifecycle_id="first")
    await protection.save_level(position, "sl", 100 - direction * 5)
    await protection.save_level(position, "tp", 100 + direction * 10)
    enabled = await protection.change_manual_trail(position, enabled=True, expected_revision=0)
    assert enabled.points == {"copilotStop": 5, "copilotTarget": 10}
    position.market_price = 100 + direction * 4
    position.market_timestamp = base_time + timedelta(seconds=2)
    assert await protection.evaluate_manual_levels(position) is None
    levels = await protection.levels(position)
    assert levels["sl"] == 100 - direction and levels["tp"] == 100 + direction * 14

    position.market_timestamp = base_time + timedelta(seconds=1)
    position.market_price = 100 - direction * 8
    assert await protection.evaluate_manual_levels(position) is None
    assert await protection.levels(position) == levels

    position.market_timestamp = base_time + timedelta(seconds=3)
    with pytest.raises(ValueError, match="revision_changed"):
        await protection.change_manual_trail(position, enabled=False, expected_revision=0)
    position.market_price = levels["tp"]
    assert (await protection.evaluate_manual_levels(position))["action"]["reason"] == "take_profit_reference_price"
    disabled = await protection.change_manual_trail(position, enabled=False, expected_revision=1)
    assert disabled.levels.stop == levels["sl"] and disabled.levels.target == levels["tp"]
    restarted = PositionProtection(service)
    assert (await restarted.levels(position))["trail_enabled"] == 0
    position.position_lifecycle_id = "reopened"
    assert await restarted.levels(position) == {}
