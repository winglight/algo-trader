from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from src.risk.models import RiskRule
from src.risk_service.config import RiskServiceSettings
from src.risk_service.service import RiskService


class _BlockingMarketDataHelper:
    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.unblock = asyncio.Event()

    async def ensure_subscription(self, *args, **kwargs):
        self.entered.set()
        await self.unblock.wait()
        return SimpleNamespace(
            success=True,
            symbol_state="active",
            subscribers=[],
            dom_subscribers=[],
            ticker_subscribers=[],
            bar_subscribers=[],
            historical_bars=[],
        )

    async def release_subscription(self, *args, **kwargs):
        return SimpleNamespace(
            success=True,
            error=None,
            symbol_state="active",
            subscribers=[],
            dom_subscribers=[],
            ticker_subscribers=[],
            bar_subscribers=[],
        )


@pytest.mark.asyncio
async def test_market_data_refresh_does_not_block_list_rules() -> None:
    service = RiskService(RiskServiceSettings())
    service.engine.upsert_rule(
        RiskRule(
            id="mes:strategy_exit:1",
            symbol="MES",
            enabled=True,
            rule_type="strategy_exit",
            notes='exit_config: {"template_id":"t1","exit_mode":"atr","stop_loss_mode":"atr","take_profit_mode":"atr","atr_timeframe":"5m"}',
        )
    )
    helper = _BlockingMarketDataHelper()
    service.configure_market_data_helper(helper, owner_id="risk-service")

    refresh_task = asyncio.create_task(service.refresh_market_data_subscriptions())
    await asyncio.wait_for(helper.entered.wait(), timeout=1.0)

    rules = await asyncio.wait_for(service.list_rules(), timeout=0.2)
    assert any(rule.id == "mes:strategy_exit:1" for rule in rules)

    helper.unblock.set()
    await asyncio.wait_for(refresh_task, timeout=1.0)
