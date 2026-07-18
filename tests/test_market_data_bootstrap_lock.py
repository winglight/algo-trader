import asyncio
import threading
from types import SimpleNamespace

from ati_shared_sdk.common.market_data.bootstrap import MarketDataSubscriptionBootstrapper


class _FakeClient:
    async def start_subscription(self, _request):  # type: ignore[no-untyped-def]
        return SimpleNamespace(
            subscription_id="MNQ|bar_1m",
            symbol="MNQ",
            enable_dom=False,
            enable_ticker=False,
            enable_bars=True,
            symbol_state=None,
            subscribers=[],
            dom_subscribers=[],
            ticker_subscribers=[],
            bar_subscribers=[],
        )


def _ensure_once(
    bootstrapper: MarketDataSubscriptionBootstrapper,
):
    return asyncio.run(
        bootstrapper.ensure_subscription(
            owner_id="strategy-owner",
            symbol="MNQ",
            timeframe="bar_1m",
            source="strategy",
            streams=("bar",),
        )
    )


def test_bootstrapper_works_across_event_loops() -> None:
    bootstrapper = MarketDataSubscriptionBootstrapper(
        base_url="http://localhost:8102",
        client=_FakeClient(),
    )

    first = _ensure_once(bootstrapper)
    assert first.success is True

    errors: list[BaseException] = []
    second_results = []

    def _runner() -> None:
        try:
            second_results.append(_ensure_once(bootstrapper))
        except BaseException as exc:  # pragma: no cover - assertion path
            errors.append(exc)

    thread = threading.Thread(target=_runner, daemon=True)
    thread.start()
    thread.join(timeout=5.0)

    assert thread.is_alive() is False
    assert errors == []
    assert len(second_results) == 1
    assert second_results[0].success is True
