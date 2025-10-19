import pytest

from src.common.market_data.bootstrap import (
    SubscriptionEnsureResult,
    SubscriptionReleaseResult,
)
from src.risk.models import RiskRule
from src.risk_service.application import _rule_metadata_factory
from src.risk_service.service import RiskService


class RecordingBootstrapper:
    def __init__(self) -> None:
        self.ensured: list[tuple[str, str, str | None, dict[str, float | None], dict[str, str]]] = []
        self.released: list[tuple[str, str, str | None]] = []
        self._ids: dict[tuple[str, str | None], str] = {}

    async def ensure_subscription(
        self,
        owner_id: str,
        symbol: str,
        timeframe: str | None,
        throttles,  # type: ignore[override]
        metadata=None,
    ) -> SubscriptionEnsureResult:
        payload = (
            owner_id,
            symbol,
            timeframe,
            dict(throttles),
            dict(metadata or {}),
        )
        self.ensured.append(payload)
        subscription_id = f"{symbol}:{timeframe or 'none'}"
        self._ids[(symbol, timeframe)] = subscription_id
        return SubscriptionEnsureResult(
            success=True,
            subscription_id=subscription_id,
            attempts=1,
        )

    async def release_subscription(
        self, owner_id: str, symbol: str, timeframe: str | None
    ) -> SubscriptionReleaseResult:
        self.released.append((owner_id, symbol, timeframe))
        subscription_id = self._ids.get((symbol, timeframe)) or f"{symbol}:{timeframe or 'none'}"
        return SubscriptionReleaseResult(
            success=True,
            subscription_id=subscription_id,
            attempts=1,
        )


@pytest.mark.anyio("asyncio")
async def test_risk_service_manages_market_data_subscriptions(risk_settings_factory) -> None:
    helper = RecordingBootstrapper()
    service = RiskService(settings=risk_settings_factory())
    service.configure_market_data_helper(
        helper,
        owner_id="risk-service",
        throttles={"ticker": 0.5},
        metadata_factory=_rule_metadata_factory,
    )

    await service.startup()
    assert helper.ensured == []

    await service.upsert_rule(RiskRule(rule_id="r1", symbol="ES"))
    await service.upsert_rule(RiskRule(rule_id="r2", symbol="NQ"))

    assert len(helper.ensured) == 2
    first_call = helper.ensured[0]
    assert first_call[1] == "ES"
    assert first_call[2] is None
    assert first_call[4]["origin"] == "risk-rules"
    assert first_call[4]["rule_count"] == "1"
    assert first_call[4]["timeframe"] == ""

    await service.remove_rule("r1")
    assert ("risk-service", "ES", None) in helper.released

    await service.shutdown()
    assert ("risk-service", "NQ", None) in helper.released
