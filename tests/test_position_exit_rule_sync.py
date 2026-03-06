from types import SimpleNamespace

import pytest

from src.risk.strategy_manager import StrategyRiskConfig, StrategyRiskManager
from src.strategy.registry import StrategyConfigModel
from src.strategy.resources import StrategyServiceResources


class _DummyRiskClient:
    def __init__(self) -> None:
        self.created_rules = []
        self.updated_rules = []

    async def create_rule(self, payload):
        self.created_rules.append(payload)

    async def update_rule(self, rule_id, payload):
        self.updated_rules.append((rule_id, payload))

    async def list_rules(self):
        return SimpleNamespace(items=[])


class _TemplateAwareRiskClient(_DummyRiskClient):
    def __init__(self, items) -> None:
        super().__init__()
        self._items = items

    async def list_rules(self):
        return SimpleNamespace(items=self._items)


class _DummyStrategy:
    def __init__(self, name: str, identifier: str, symbol: str) -> None:
        self.name = name
        self.identifier = identifier
        self.symbol = symbol
        self.active = True

    def evaluate_exit_signal(
        self,
        *,
        position: float,
        entry_price: float,
        account_equity,
        bar,
        is_dom: bool,
    ):
        # Fixed-RR: stop 10 points away, take-profit 30 points away
        return SimpleNamespace(
            stop_loss=entry_price - 10.0,
            take_profit=entry_price + 30.0,
            mode="fixed_rr",
        )


@pytest.mark.asyncio
async def test_sync_exit_rule_updates_risk_service_for_account_position():
    resources = StrategyServiceResources()
    resources.risk_manager = StrategyRiskManager()
    resources.risk_client = _DummyRiskClient()

    strategy = _DummyStrategy("mnq_strategy", "mnq-id", "MNQH4")
    config = StrategyConfigModel(
        strategy_type="dummy",
        title=strategy.name,
        description=None,
        enabled=True,
        parameters={},
        primary_symbol="MNQ",
    )
    resources._strategy_configs[strategy.name] = config
    resources._index_strategy_config(config)
    resources.risk_manager.register_strategy(
        StrategyRiskConfig(
            strategy_id=strategy.identifier,
            max_position=None,
            max_trade_quantity=None,
            max_unrealized_loss=None,
            allow_add_ons=True,
            stop_timeout=None,
            stop_reason="test",
        )
    )

    await resources.risk_manager.record_execution(
        strategy.identifier,
        symbol="MNQH4",
        net_position=1.0,
        avg_entry_price=100.0,
    )

    await resources._sync_exit_rules_for_strategy(strategy)

    assert len(resources.risk_client.created_rules) == 1
    rule = resources.risk_client.created_rules[0]
    assert rule.take_profit_offset == pytest.approx(30.0)
    assert rule.stop_loss_offset == pytest.approx(10.0)
    assert rule.id == f"{strategy.identifier}:MNQH4:fixed-exit"

    await resources._sync_exit_rules_for_strategy(strategy)
    assert len(resources.risk_client.created_rules) == 1


@pytest.mark.asyncio
async def test_sync_exit_rule_skips_creation_when_template_rule_exists_even_if_disabled():
    resources = StrategyServiceResources()
    resources.risk_manager = StrategyRiskManager()
    resources.risk_client = _TemplateAwareRiskClient(
        [
            SimpleNamespace(
                symbol="M2K",
                rule_type="strategy_exit",
                enabled=False,
                notes='exit_config: {"template_id":"12","exit_mode":"fixed_rr"}',
            )
        ]
    )

    strategy = _DummyStrategy("dom_1", "1", "M2K")
    config = StrategyConfigModel(
        strategy_type="dummy",
        title=strategy.name,
        description=None,
        enabled=True,
        parameters={},
        primary_symbol="M2K",
    )
    resources._strategy_configs[strategy.name] = config
    resources._index_strategy_config(config)
    resources.risk_manager.register_strategy(
        StrategyRiskConfig(
            strategy_id=strategy.identifier,
            max_position=None,
            max_trade_quantity=None,
            max_unrealized_loss=None,
            allow_add_ons=True,
            stop_timeout=None,
            stop_reason="test",
        )
    )
    await resources.risk_manager.record_execution(
        strategy.identifier,
        symbol="M2K",
        net_position=1.0,
        avg_entry_price=100.0,
    )

    await resources._sync_exit_rules_for_strategy(strategy)

    assert resources.risk_client.created_rules == []
    assert len(resources.risk_client.updated_rules) == 1
    rule_id, payload = resources.risk_client.updated_rules[0]
    assert rule_id == "1:M2K:fixed-exit"
    assert payload.enabled is False
