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
        self.ensured: list[
            tuple[
                str,
                str,
                str | None,
                dict[str, float | None],
                frozenset[str],
                dict[str, str],
            ]
        ] = []
        self.released: list[tuple[str, str, str | None, frozenset[str]]] = []
        self._ids: dict[tuple[str, str | None], str] = {}

    async def ensure_subscription(
        self,
        owner_id: str,
        symbol: str,
        timeframe: str | None,
        throttles,  # type: ignore[override]
        *,
        source,
        streams,
        metadata=None,
    ) -> SubscriptionEnsureResult:
        stream_set = frozenset(streams)
        payload = (
            owner_id,
            symbol,
            timeframe,
            dict(throttles),
            stream_set,
            dict(metadata or {}),
        )
        self.ensured.append(payload)
        subscription_id = f"{symbol}:{timeframe or 'none'}"
        self._ids[(symbol, timeframe)] = subscription_id
        return SubscriptionEnsureResult(
            success=True,
            subscription_id=subscription_id,
            attempts=1,
            enabled_streams=stream_set,
        )

    async def release_subscription(
        self,
        owner_id: str,
        symbol: str,
        timeframe: str | None,
        *,
        source,
        streams=None,
        throttles=None,
    ) -> SubscriptionReleaseResult:
        stream_set = frozenset(streams or [])
        self.released.append((owner_id, symbol, timeframe, stream_set))
        subscription_id = self._ids.get((symbol, timeframe)) or f"{symbol}:{timeframe or 'none'}"
        return SubscriptionReleaseResult(
            success=True,
            subscription_id=subscription_id,
            attempts=1,
            enabled_streams=stream_set,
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

    await service.upsert_rule(RiskRule(id="r1", symbol="ES"))
    await service.upsert_rule(RiskRule(id="r2", symbol="NQ"))
    await service.refresh_market_data_subscriptions()

    assert len(helper.ensured) == 2
    symbols = {entry[1] for entry in helper.ensured}
    assert symbols == {"ES", "NQ"}
    for _, _, timeframe, _, streams, metadata in helper.ensured:
        assert timeframe is None
        assert streams == frozenset({"ticker"})
        assert metadata["origin"] == "risk-rules"

    await service.remove_rule("r1")
    await service.refresh_market_data_subscriptions()
    assert (
        "risk-service",
        "ES",
        None,
        frozenset(),
    ) in helper.released

    await service.shutdown()
    assert (
        "risk-service",
        "NQ",
        None,
        frozenset(),
    ) in helper.released
