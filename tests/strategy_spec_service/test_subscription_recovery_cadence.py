from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Mapping

import pytest

from ati_shared_sdk.common.market_data.api import MarketDataSubscriptionResponse
from ati_shared_sdk.common.schemas import StrategySpecDocument
from src.strategy_spec_service.service import StrategySpecService


class _RecoveryRepository:
    def __init__(self) -> None:
        self.events: list[dict] = []
        self.runtime_state: dict | None = None
        self.deployments: list[dict] = []

    async def record_event(self, **payload):
        self.events.append(payload)

    async def update_deployment_runtime(self, _deployment_id: int, *, runtime_state=None, **_kwargs):
        self.runtime_state = runtime_state
        return None

    async def list_deployments(self):
        return list(self.deployments)

    async def get_deployment(self, deployment_id: int):
        for deployment in self.deployments:
            if int(deployment.get("deployment_id") or 0) == int(deployment_id):
                return deployment
        return None


class _RecoveryMarketDataClient:
    def __init__(self) -> None:
        self.requests = []

    async def start_subscription(self, request):
        self.requests.append(request)
        return MarketDataSubscriptionResponse(
            subscription_id=request.subscription_id,
            symbol=request.symbol,
            status="attached",
        )


class _SnapshotMarketDataClient:
    def __init__(self, snapshots: list[dict]) -> None:
        self.snapshots = snapshots

    async def list_subscriptions(self, *, include_historical: bool = True, **_kwargs):
        return [
            SimpleNamespace(
                model_dump=lambda mode="python", payload=payload, exclude_none=True: payload
            )
            for payload in self.snapshots
        ]


def _freeze_service_datetime(monkeypatch: pytest.MonkeyPatch, current: datetime) -> None:
    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return current.astimezone(tz) if tz else current.replace(tzinfo=None)

    monkeypatch.setattr("src.strategy_spec_service.service.datetime", _FixedDateTime)


def test_strategy_spec_document_preserves_runtime_semantics_contract() -> None:
    document = StrategySpecDocument.model_validate(
        {
            "metadata": {"workflowId": "trend-tracker", "name": "Trend Tracker"},
            "runtimeSemanticsSpec": {
                "schemaVersion": "runtime_semantics.v1",
                "featureOwner": "stage_graph",
                "signalOwner": "stage_graph",
                "riskOwner": "risk_management_spec",
                "exitOwner": "exit_engine_spec",
                "orderOwner": "order_spec",
                "statefulFeatureRuntime": {
                    "checkpointScope": "deployment_node_partition",
                    "outOfOrderPolicy": "fail",
                    "gapPolicy": "require_replay",
                    "versionMismatchPolicy": "require_replay",
                },
            },
        }
    )

    assert document.runtime_semantics_spec is not None
    assert document.runtime_semantics_spec.schema_version == "runtime_semantics.v1"


def test_subscription_recovery_interval_uses_shortest_bar_timeframe() -> None:
    interval = StrategySpecService._market_data_subscription_recovery_interval_seconds(
        {
            "deployment_id": 1,
            "subscription_bindings": [
                {"stream": "bars", "timeframe": "bar_15m"},
                {"stream": "bars", "timeframe": "5m"},
                {"stream": "latest_price"},
            ],
        }
    )

    assert interval == 180.0


@pytest.mark.asyncio
async def test_subscription_recovery_queue_is_throttled_by_timeframe() -> None:
    service = StrategySpecService(market_data_client=object())
    calls: list[int] = []

    async def _recover(deployment_id: int) -> None:
        calls.append(deployment_id)

    service._recover_missing_market_data_subscriptions = _recover  # type: ignore[method-assign]
    deployment = {
        "deployment_id": 7,
        "subscription_bindings": [{"stream": "bars", "timeframe": "5m"}],
    }

    assert service._queue_market_data_subscription_recovery(deployment) == "queued"
    await asyncio.sleep(0)
    assert service._queue_market_data_subscription_recovery(deployment) == "skipped_by_cooldown"

    assert calls == [7]


@pytest.mark.asyncio
async def test_missing_subscription_recovery_bypasses_cooldown_for_owner_attach() -> None:
    service = StrategySpecService(market_data_client=object())
    calls: list[int] = []

    async def _recover(deployment_id: int) -> None:
        calls.append(deployment_id)

    service._recover_missing_market_data_subscriptions = _recover  # type: ignore[method-assign]
    deployment = {
        "deployment_id": 7,
        "subscription_bindings": [{"stream": "bars", "timeframe": "1h"}],
    }

    assert service._queue_market_data_subscription_recovery(deployment) == "queued"
    await asyncio.sleep(0)
    assert (
        service._queue_market_data_subscription_recovery(
            deployment,
            bypass_cooldown=True,
        )
        == "queued"
    )
    await asyncio.sleep(0)

    assert calls == [7, 7]


@pytest.mark.asyncio
async def test_subscription_recovery_wakes_runtime_when_cached_bars_are_pending() -> None:
    service = StrategySpecService()
    ensured: list[int] = []
    woken: list[int] = []

    async def _get_bundle(_version_id: int):
        return object()

    async def _resolve_pending(*, deployment, bundle):
        return [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "timeframe": "5m",
                "timestamp": "2026-07-10T01:30:00+00:00",
            }
        ]

    async def _ensure_runtime_task(deployment_id: int):
        ensured.append(deployment_id)

    def _wake_runtime(deployment_id: int):
        woken.append(deployment_id)

    service._get_version_bundle_or_raise = _get_bundle  # type: ignore[method-assign]
    service._resolve_pending_bar_triggers = _resolve_pending  # type: ignore[method-assign]
    service._ensure_runtime_task = _ensure_runtime_task  # type: ignore[method-assign]
    service._wake_deployment_runtime = _wake_runtime  # type: ignore[method-assign]

    await service._wake_deployment_runtime_for_pending_cached_bars(
        {
            "deployment_id": 8,
            "version_id": 33,
            "status": "running",
        }
    )

    assert ensured == [8]
    assert woken == [8]


@pytest.mark.asyncio
async def test_subscription_recovery_does_not_wake_runtime_without_pending_cached_bars() -> None:
    service = StrategySpecService()
    ensured: list[int] = []
    woken: list[int] = []

    async def _get_bundle(_version_id: int):
        return object()

    async def _resolve_pending(*, deployment, bundle):
        return []

    async def _ensure_runtime_task(deployment_id: int):
        ensured.append(deployment_id)

    def _wake_runtime(deployment_id: int):
        woken.append(deployment_id)

    service._get_version_bundle_or_raise = _get_bundle  # type: ignore[method-assign]
    service._resolve_pending_bar_triggers = _resolve_pending  # type: ignore[method-assign]
    service._ensure_runtime_task = _ensure_runtime_task  # type: ignore[method-assign]
    service._wake_deployment_runtime = _wake_runtime  # type: ignore[method-assign]

    await service._wake_deployment_runtime_for_pending_cached_bars(
        {
            "deployment_id": 8,
            "version_id": 33,
            "status": "running",
        }
    )

    assert ensured == []
    assert woken == []


def test_missing_subscription_trigger_honors_cooldown_without_forcing_existing() -> None:
    service = StrategySpecService(market_data_client=object())
    deployment = {
        "deployment_id": 8,
        "status": "running",
        "runtime_state": {},
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "stream": "bars",
                "timeframe": "5m",
                "realtimeRequired": True,
            }
        ],
    }
    calls: list[tuple[bool, bool]] = []

    def _queue(
        _deployment: dict,
        *,
        bypass_cooldown: bool = False,
        force_existing: bool = True,
        **_kwargs,
    ):
        calls.append((bypass_cooldown, force_existing))
        return "queued"

    service._queue_market_data_subscription_recovery = _queue  # type: ignore[method-assign]

    assert (
        service._trigger_missing_market_data_subscription_recovery(
            deployment,
            snapshots={},
        )
        == "queued"
    )

    assert calls == [(False, False)]


def test_bar_update_is_not_due_before_own_timeframe() -> None:
    reference = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)

    assert (
        StrategySpecService._bar_binding_update_due(
            {"stream": "bars", "timeframe": "1h"},
            reference_at=reference,
            now=reference + timedelta(minutes=47),
        )
        is False
    )


def test_bar_update_is_due_after_own_timeframe() -> None:
    reference = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)

    assert (
        StrategySpecService._bar_binding_update_due(
            {"stream": "bars", "timeframe": "bar_5m"},
            reference_at=reference,
            now=reference + timedelta(minutes=5, seconds=1),
        )
        is True
    )


def test_bar_update_is_not_due_when_market_is_closed_after_friday_close() -> None:
    pushed_at = datetime(2026, 7, 11, 0, 22, tzinfo=timezone.utc)
    after_friday_close = pushed_at + timedelta(hours=3)

    assert (
        StrategySpecService._bar_binding_update_due(
            {"stream": "bars", "symbol": "MNQ", "timeframe": "5m"},
            reference_at=pushed_at,
            now=after_friday_close,
        )
        is False
    )


def test_crypto_binding_uses_adapter_qualified_24x7_calendar() -> None:
    market_open, next_open = StrategySpecService._bar_binding_market_window(
        {
            "stream": "bars",
            "symbol": "BTC/USDT",
            "timeframe": "55m",
            "contractIdentity": {
                "symbol": "BTC/USDT",
                "secType": "CRYPTO_SPOT",
                "exchange": "OKX",
                "currency": "USDT",
                "localSymbol": "BTC-USDT",
            },
        },
        now=datetime(2026, 8, 20, 5, 0, tzinfo=timezone.utc),
    )

    assert market_open is True
    assert next_open is None


def test_unqualified_binding_does_not_fall_back_to_us_equity_calendar() -> None:
    market_open, next_open = StrategySpecService._bar_binding_market_window(
        {"stream": "bars", "symbol": "BTC/USDT", "timeframe": "55m"},
        now=datetime(2026, 8, 20, 5, 0, tzinfo=timezone.utc),
    )

    assert market_open is True
    assert next_open is None


@pytest.mark.asyncio
async def test_binding_contract_identity_is_qualified_by_active_adapter() -> None:
    requests: list[dict[str, object]] = []

    async def _qualify(contract: Mapping[str, object]) -> Mapping[str, object]:
        requests.append(dict(contract))
        return {
            "symbol": "BTC/USDT",
            "secType": "CRYPTO_SPOT",
            "exchange": "OKX",
            "currency": "USDT",
            "localSymbol": "BTC-USDT",
            "instrumentId": "crypto-spot:BTC-USDT:OKX",
        }

    service = StrategySpecService(broker_contract_qualifier=_qualify)
    binding = await service._binding_with_adapter_contract_identity(
        {
            "subscriptionId": "BTC/USDT|bar_55m",
            "symbol": "BTC/USDT",
            "stream": "bars",
            "timeframe": "55m",
        }
    )

    assert requests == [{"symbol": "BTC/USDT"}]
    assert binding["secType"] == "CRYPTO_SPOT"
    assert binding["exchange"] == "OKX"
    assert binding["contractIdentity"]["instrumentId"] == ("crypto-spot:BTC-USDT:OKX")


def test_cme_daily_update_is_not_due_during_sunday_evening_session() -> None:
    friday_close = datetime(2026, 6, 26, 21, 0, tzinfo=timezone.utc)
    sunday_evening = datetime(2026, 6, 29, 1, 20, tzinfo=timezone.utc)

    assert (
        StrategySpecService._bar_binding_update_due(
            {"stream": "bars", "symbol": "MNQ", "timeframe": "1d"},
            reference_at=friday_close,
            now=sunday_evening,
        )
        is False
    )


def test_cme_daily_update_is_not_due_after_labor_day_without_a_daily_bar() -> None:
    friday_daily_boundary = datetime(2026, 9, 5, 0, 0, tzinfo=timezone.utc)
    tuesday_early_session = datetime(2026, 9, 8, 5, 45, tzinfo=timezone.utc)

    assert (
        StrategySpecService._bar_binding_update_due(
            {"stream": "bars", "symbol": "MNQ", "timeframe": "1d"},
            reference_at=friday_daily_boundary,
            now=tuesday_early_session,
        )
        is False
    )


def test_cme_daily_update_is_due_after_next_session_close() -> None:
    friday_close = datetime(2026, 6, 26, 21, 0, tzinfo=timezone.utc)
    monday_after_close = datetime(2026, 6, 29, 22, 1, tzinfo=timezone.utc)

    assert (
        StrategySpecService._bar_binding_update_due(
            {"stream": "bars", "symbol": "MNQ", "timeframe": "1d"},
            reference_at=friday_close,
            now=monday_after_close,
        )
        is True
    )


def test_cme_daily_mid_session_push_does_not_mask_completed_daily_close() -> None:
    midday_push = datetime(2026, 9, 8, 15, 15, tzinfo=timezone.utc)
    after_daily_close = datetime(2026, 9, 8, 22, 0, tzinfo=timezone.utc)

    assert (
        StrategySpecService._bar_binding_update_due(
            {"stream": "bars", "symbol": "MNQ", "timeframe": "1d"},
            reference_at=midday_push,
            now=after_daily_close,
        )
        is True
    )


def test_cme_daily_snapshot_stops_being_open_at_session_close() -> None:
    binding = {"stream": "bars", "symbol": "MNQ", "timeframe": "1d"}
    snapshot = {
        "historical_bars": [
            {"timestamp": "2026-09-08T04:00:00+00:00"},
        ]
    }
    processed_at = datetime(2026, 9, 7, 21, 0, tzinfo=timezone.utc)

    assert StrategySpecService._snapshot_has_only_open_newer_bar(
        binding,
        snapshot,
        processed_at=processed_at,
        now=datetime(2026, 9, 8, 20, 0, tzinfo=timezone.utc),
    )
    assert not StrategySpecService._snapshot_has_only_open_newer_bar(
        binding,
        snapshot,
        processed_at=processed_at,
        now=datetime(2026, 9, 8, 22, 0, tzinfo=timezone.utc),
    )


@pytest.mark.parametrize('processed', [
    '2026-10-30T21:00:00+00:00',  # Actual previous CME session close.
    '2026-10-31T00:00:00+00:00',  # Retained legacy runtime boundary.
])
@pytest.mark.parametrize('snapshot_has_bars', [False, True])
def test_open_monday_daily_bar_after_dst_weekend_does_not_create_processing_lag(
    monkeypatch: pytest.MonkeyPatch, processed: str, snapshot_has_bars: bool,
) -> None:
    now = datetime(2026, 11, 2, 14, 44, tzinfo=timezone.utc)
    _freeze_service_datetime(monkeypatch, now)
    service = StrategySpecService(market_data_client=object())
    binding = {'subscriptionId': 'MNQ|bar_1d', 'symbol': 'MNQ', 'stream': 'bars', 'timeframe': '1d'}
    deployment = {'deployment_id': 6, 'runtime_state': {
        'lastProcessedBarTimestamps': {'MNQ|bar_1d': processed},
    }, 'subscription_bindings': [binding]}
    snapshot = {'bar_subscribers': [{'owner_id': 'spec-deployment:6',
        'subscribed_at': '2026-11-02T13:35:03+00:00',
        'pushed_at': '2026-11-02T13:35:04+00:00'}]}
    if snapshot_has_bars:
        snapshot['historical_bars'] = [{'timestamp': '2026-11-02T05:00:00+00:00'}]
    snapshots = {'MNQ|bar_1d': snapshot}
    history = {'MNQ|bar_1d': {'count': 300, 'lastBarAt': '2026-11-02T05:00:00+00:00'}}
    payload = service._build_live_subscription_summaries(
        deployment, snapshots=snapshots, history_snapshots=history,
    )[0]['payload']
    assert payload['status'] == 'active'
    assert payload['processedUpdateDue'] is False
    assert payload['openNewerBarPending'] is True
    assert payload['processingLagSeconds'] == 0
    assert payload['reasonCode'] is None
    assert service._deployment_market_data_subscriptions_current(
        deployment, snapshots=snapshots, history_snapshots=history,
    )


@pytest.mark.parametrize('processed,now', [
    # An older missed closed session must still be recovered, even though
    # today's daily bar is open and follows a weekend.
    ('2026-10-29T21:00:00+00:00', '2026-11-02T14:44:00+00:00'),
    # Monday's daily bar becomes due at the actual 17:00 EST close.
    ('2026-10-30T21:00:00+00:00', '2026-11-02T22:01:00+00:00'),
])
def test_open_daily_label_does_not_hide_a_completed_missing_session(processed: str, now: str) -> None:
    binding = {'symbol': 'MNQ', 'stream': 'bars', 'timeframe': '1d'}
    assert not StrategySpecService._snapshot_has_only_open_newer_bar(
        binding, None, processed_at=datetime.fromisoformat(processed),
        now=datetime.fromisoformat(now),
        history_snapshot={'count': 300, 'lastBarAt': '2026-11-02T05:00:00+00:00'},
    )


def test_recoverable_cme_daily_binding_is_selected_after_session_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 9, 8, 22, 0, tzinfo=timezone.utc)
    _freeze_service_datetime(monkeypatch, now)
    binding = {
        "subscriptionId": "MNQ|bar_1d",
        "symbol": "MNQ",
        "stream": "bars",
        "timeframe": "1d",
    }
    service = StrategySpecService(market_data_client=object())

    recoverable = service._recoverable_market_data_subscription_bindings(
        {
            "deployment_id": 6,
            "subscription_bindings": [binding],
        },
        subscription_bindings=[binding],
        snapshots={
            "MNQ|bar_1d": {
                "historical_bars": [
                    {"timestamp": "2026-09-08T04:00:00+00:00"},
                ],
                "bar_subscribers": [
                    {
                        "owner_id": "spec-deployment:6",
                        "subscribed_at": "2026-09-08T15:15:03+00:00",
                        "pushed_at": "2026-09-08T15:15:03+00:00",
                    }
                ],
            }
        },
        history_snapshots={
            "MNQ|bar_1d": {
                "count": 300,
                "lastBarAt": "2026-09-08T04:00:00+00:00",
            }
        },
    )

    assert recoverable == [binding]


def test_cme_daily_calendar_timestamp_is_not_due_within_same_daily_bar() -> None:
    daily_timestamp = datetime(2026, 7, 9, 4, 0, tzinfo=timezone.utc)
    same_day = datetime(2026, 7, 9, 13, 40, tzinfo=timezone.utc)

    assert (
        StrategySpecService._bar_binding_update_due(
            {"stream": "bars", "symbol": "MNQ", "timeframe": "1d"},
            reference_at=daily_timestamp,
            now=same_day,
        )
        is False
    )


def test_cme_daily_active_summary_zeroes_weekend_processing_lag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = StrategySpecService(market_data_client=object())
    friday_close = datetime(2026, 6, 26, 21, 0, tzinfo=timezone.utc)
    sunday_evening = datetime(2026, 6, 29, 1, 20, tzinfo=timezone.utc)

    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return sunday_evening.astimezone(tz) if tz else sunday_evening.replace(tzinfo=None)

    monkeypatch.setattr("src.strategy_spec_service.service.datetime", _FixedDateTime)
    deployment = {
        "deployment_id": 8,
        "runtime_state": {
            "lastProcessedBarTimestamps": {
                "MNQ|bar_1d": friday_close.isoformat(),
            }
        },
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_1d",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "1d",
            }
        ],
    }
    snapshots = {
        "MNQ|bar_1d": {
            "symbol": "MNQ",
            "timeframe": "bar_1d",
            "bar_subscribers": [
                {
                    "owner_id": "spec-deployment:8",
                    "pushed_at": sunday_evening.isoformat(),
                }
            ],
        }
    }

    summaries = service._build_live_subscription_summaries(deployment, snapshots=snapshots)

    assert summaries[0]["event_name"] == "subscription.active"
    assert summaries[0]["payload"]["stalenessSeconds"] == 0
    assert summaries[0]["payload"]["processingLagSeconds"] == 0
    assert summaries[0]["payload"]["processedUpdateDue"] is False


def test_cme_intraday_summary_pauses_staleness_after_friday_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = StrategySpecService(market_data_client=object())
    pushed_at = datetime(2026, 7, 11, 0, 22, tzinfo=timezone.utc)
    after_friday_close = pushed_at + timedelta(hours=3)
    _freeze_service_datetime(monkeypatch, after_friday_close)
    deployment = {
        "deployment_id": 8,
        "runtime_state": {
            "subscriptionRecovery": {
                "status": "in_progress",
                "reason": "recovery_task_started",
            }
        },
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
            }
        ],
    }
    snapshots = {
        "MNQ|bar_5m": {
            "symbol": "MNQ",
            "timeframe": "bar_5m",
            "bar_subscribers": [
                {
                    "owner_id": "spec-deployment:8",
                    "pushed_at": pushed_at.isoformat(),
                }
            ],
        }
    }

    summaries = service._build_live_subscription_summaries(deployment, snapshots=snapshots)

    assert summaries[0]["event_name"] == "subscription.market_closed"
    assert summaries[0]["severity"] == "info"
    assert summaries[0]["payload"]["status"] == "idle"
    assert summaries[0]["payload"]["stalenessSeconds"] == 0
    assert summaries[0]["payload"]["processingLagSeconds"] == 0
    assert summaries[0]["payload"]["processedUpdateDue"] is False
    assert summaries[0]["payload"]["marketOpen"] is False
    assert summaries[0]["payload"]["nextMarketOpenAt"] is not None
    assert summaries[0]["payload"]["recoveryStatus"] == "none"
    assert summaries[0]["payload"]["recoveryReason"] is None


def test_cme_intraday_missing_snapshot_does_not_recover_after_friday_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = StrategySpecService(market_data_client=object())
    after_friday_close = datetime(2026, 7, 11, 3, 22, tzinfo=timezone.utc)
    _freeze_service_datetime(monkeypatch, after_friday_close)
    deployment = {
        "deployment_id": 8,
        "status": "running",
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
                "realtimeRequired": True,
            }
        ],
    }

    assert (
        service._deployment_market_data_subscriptions_present(
            deployment,
            snapshots={},
        )
        is True
    )
    assert (
        service._deployment_market_data_subscriptions_current(
            deployment,
            snapshots={},
        )
        is True
    )
    assert (
        service._trigger_missing_market_data_subscription_recovery(
            deployment,
            snapshots={},
        )
        == "none"
    )

    summaries = service._build_live_subscription_summaries(deployment, snapshots={})

    assert summaries[0]["event_name"] == "subscription.market_closed"
    assert summaries[0]["payload"]["status"] == "idle"
    assert summaries[0]["payload"]["marketOpen"] is False


def test_present_but_stale_subscription_is_not_current() -> None:
    service = StrategySpecService(market_data_client=object())
    pushed_at = datetime.now(timezone.utc) - timedelta(minutes=7)
    deployment = {
        "deployment_id": 8,
        "subscription_bindings": [
            {"subscriptionId": "MNQ|bar_5m", "stream": "bars", "timeframe": "5m"}
        ],
    }
    snapshots = {
        "MNQ|bar_5m": {
            "bar_subscribers": [
                {
                    "owner_id": "spec-deployment:8",
                    "pushed_at": pushed_at.isoformat(),
                }
            ]
        }
    }

    assert (
        service._deployment_market_data_subscriptions_present(
            deployment,
            snapshots=snapshots,
        )
        is True
    )
    assert (
        service._deployment_market_data_subscriptions_current(
            deployment,
            snapshots=snapshots,
        )
        is False
    )


def test_recent_push_is_not_current_when_runtime_has_not_processed_bar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = StrategySpecService(market_data_client=object())
    now = datetime(2026, 7, 10, 15, 0, tzinfo=timezone.utc)
    _freeze_service_datetime(monkeypatch, now)
    deployment = {
        "deployment_id": 8,
        "runtime_state": {
            "lastProcessedBarTimestamps": {"MNQ|bar_5m": (now - timedelta(minutes=20)).isoformat()}
        },
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
            }
        ],
    }
    snapshots = {
        "MNQ|bar_5m": {
            "symbol": "MNQ",
            "timeframe": "bar_5m",
            "bar_subscribers": [
                {
                    "owner_id": "spec-deployment:8",
                    "pushed_at": now.isoformat(),
                }
            ],
        }
    }

    assert (
        service._deployment_market_data_subscriptions_present(
            deployment,
            snapshots=snapshots,
        )
        is True
    )
    assert (
        service._deployment_market_data_subscriptions_current(
            deployment,
            snapshots=snapshots,
        )
        is False
    )

    summaries = service._build_live_subscription_summaries(
        deployment,
        snapshots=snapshots,
    )

    assert summaries[0]["event_name"] == "subscription.stale"
    assert summaries[0]["payload"]["status"] == "stale"
    assert summaries[0]["payload"]["lastPushedAt"] == now.isoformat()
    assert (
        summaries[0]["payload"]["lastProcessedBarAt"] == (now - timedelta(minutes=20)).isoformat()
    )
    assert summaries[0]["payload"]["stalenessSeconds"] == 0
    assert summaries[0]["payload"]["processingLagSeconds"] >= 20 * 60
    assert summaries[0]["occurred_at"] == (now - timedelta(minutes=20)).isoformat()


def test_recent_push_with_stale_history_snapshot_reports_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = StrategySpecService(market_data_client=object())
    now = datetime(2026, 7, 10, 15, 0, tzinfo=timezone.utc)
    _freeze_service_datetime(monkeypatch, now)
    deployment = {
        "deployment_id": 8,
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_1h",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "1h",
            }
        ],
    }
    snapshots = {
        "MNQ|bar_1h": {
            "symbol": "MNQ",
            "timeframe": "bar_1h",
            "bar_subscribers": [
                {
                    "owner_id": "spec-deployment:8",
                    "pushed_at": now.isoformat(),
                }
            ],
        }
    }

    summaries = service._build_live_subscription_summaries(
        deployment,
        snapshots=snapshots,
        history_snapshots={
            "MNQ|bar_1h": {
                "count": 300,
                "firstBarAt": (now - timedelta(days=14)).isoformat(),
                "lastBarAt": (now - timedelta(hours=3)).isoformat(),
            }
        },
    )

    assert summaries[0]["event_name"] == "subscription.stale"
    assert summaries[0]["payload"]["status"] == "stale"
    assert summaries[0]["payload"]["lastPushedAt"] == now.isoformat()
    assert summaries[0]["payload"]["historyUpdateDue"] is True
    assert "历史缓存最新 bar" in summaries[0]["payload"]["reason"]


@pytest.mark.parametrize('timeframe,start,processed', [
    ('5m', '2026-11-02T14:50:00+00:00', '2026-11-02T14:55:00+00:00'),
    ('1h', '2026-11-02T13:00:00+00:00', '2026-11-02T14:00:00+00:00'),
    ('1d', '2026-11-02T05:00:00+00:00', '2026-10-31T00:00:00+00:00'),
])
@pytest.mark.parametrize('explicit_end', [False, True])
def test_raw_cache_open_labels_and_explicit_bar_ends_have_identical_health(
    monkeypatch: pytest.MonkeyPatch, timeframe: str, start: str, processed: str, explicit_end: bool,
) -> None:
    now = datetime(2026, 11, 2, 14, 57, tzinfo=timezone.utc)
    _freeze_service_datetime(monkeypatch, now)
    service = StrategySpecService(market_data_client=object())
    identity = f'MNQ|bar_{timeframe}'
    binding = {'subscriptionId': identity, 'symbol': 'MNQ', 'stream': 'bars', 'timeframe': timeframe}
    bar = {'symbol': 'MNQ', 'timestamp': start}
    if explicit_end:
        bar['end'] = (datetime.fromisoformat(start) + service._timeframe_interval_delta(timeframe)).isoformat()
    history = {'count': 300, 'lastBarAt': bar.get('end', start), 'lastBar': bar}
    deployment = {'deployment_id': 6, 'runtime_state': {
        'lastProcessedBarTimestamps': {identity: processed},
    }, 'subscription_bindings': [binding]}
    snapshot = {'bar_subscribers': [{'owner_id': 'spec-deployment:6',
        'pushed_at': ('2026-11-02T13:35:04+00:00' if timeframe == '1d' else processed)}]}
    if timeframe != '1d':
        snapshot['bar_subscribers'][0]['pushed_at'] = (datetime.fromisoformat(processed) + timedelta(seconds=1)).isoformat()
    for full_snapshot in [False, True]:
        if full_snapshot:
            snapshot['historical_bars'] = [bar]
        payload = service._build_live_subscription_summaries(
            deployment, snapshots={identity: snapshot}, history_snapshots={identity: history},
        )[0]['payload']
        assert payload['status'] == 'active'
        assert payload['lastProcessedBarAt'] == processed
        assert payload['processingLagSeconds'] == 0
        assert payload['processedUpdateDue'] is False
        assert payload['historyUpdateDue'] is False
        assert payload['reasonCode'] is None
    assert service._deployment_market_data_subscriptions_current(
        deployment, snapshots={identity: snapshot}, history_snapshots={identity: history},
    )


def test_an_open_bar_cannot_hide_exactly_one_missing_closed_interval() -> None:
    binding = {'symbol': 'MNQ', 'stream': 'bars', 'timeframe': '1h'}
    assert not StrategySpecService._snapshot_has_only_open_newer_bar(
        binding, {'historical_bars': [{'timestamp': '2026-11-02T14:00:00+00:00'}]},
        processed_at=datetime(2026, 11, 2, 13, 0, tzinfo=timezone.utc),
        now=datetime(2026, 11, 2, 14, 57, tzinfo=timezone.utc),
    )


def test_processed_bar_newer_than_live_push_keeps_subscription_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = StrategySpecService(market_data_client=object())
    now = datetime(2026, 7, 10, 15, 0, tzinfo=timezone.utc)
    _freeze_service_datetime(monkeypatch, now)
    processed_at = now - timedelta(minutes=20)
    pushed_at = processed_at - timedelta(hours=1)
    deployment = {
        "deployment_id": 8,
        "runtime_state": {
            "lastProcessedBarTimestamps": {
                "MNQ|bar_1h": processed_at.isoformat()
            }
        },
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_1h",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "1h",
            }
        ],
    }
    snapshots = {
        "MNQ|bar_1h": {
            "symbol": "MNQ",
            "timeframe": "bar_1h",
            "bar_subscribers": [
                {
                    "owner_id": "spec-deployment:8",
                    "pushed_at": pushed_at.isoformat(),
                }
            ],
        }
    }
    history_snapshots = {
        "MNQ|bar_1h": {
            "count": 300,
            "firstBarAt": (pushed_at - timedelta(days=14)).isoformat(),
            "lastBarAt": pushed_at.isoformat(),
        }
    }

    assert (
        service._deployment_market_data_subscriptions_current(
            deployment,
            snapshots=snapshots,
            history_snapshots=history_snapshots,
        )
        is True
    )

    summaries = service._build_live_subscription_summaries(
        deployment,
        snapshots=snapshots,
        history_snapshots=history_snapshots,
    )

    assert summaries[0]["event_name"] == "subscription.active"
    assert summaries[0]["payload"]["status"] == "active"
    assert summaries[0]["payload"]["lastPushedAt"] == processed_at.isoformat()
    assert summaries[0]["payload"]["historyUpdateDue"] is False
    assert summaries[0]["payload"]["processedUpdateDue"] is False


def test_current_subscription_requires_fresh_history_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = StrategySpecService(market_data_client=object())
    now = datetime(2026, 7, 10, 15, 0, tzinfo=timezone.utc)
    _freeze_service_datetime(monkeypatch, now)
    deployment = {
        "deployment_id": 8,
        "runtime_state": {
            "lastProcessedBarTimestamps": {"MNQ|bar_1h": (now - timedelta(minutes=20)).isoformat()}
        },
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_1h",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "1h",
            }
        ],
    }
    snapshots = {
        "MNQ|bar_1h": {
            "bar_subscribers": [
                {
                    "owner_id": "spec-deployment:8",
                    "subscribed_at": (now - timedelta(hours=2)).isoformat(),
                    "pushed_at": now.isoformat(),
                }
            ],
        }
    }

    assert (
        service._deployment_market_data_subscriptions_current(
            deployment,
            snapshots=snapshots,
            history_snapshots={
                "MNQ|bar_1h": {
                    "count": 300,
                    "lastBarAt": (now - timedelta(hours=3)).isoformat(),
                }
            },
        )
        is False
    )


def test_current_subscription_rejects_empty_history_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = StrategySpecService(market_data_client=object())
    now = datetime(2026, 7, 31, 8, 5, tzinfo=timezone.utc)
    _freeze_service_datetime(monkeypatch, now)
    deployment = {
        "deployment_id": 2,
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_1d",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "1d",
            }
        ],
    }
    snapshots = {
        "MNQ|bar_1d": {
            "bar_subscribers": [
                {
                    "owner_id": "spec-deployment:2",
                    "subscribed_at": (now - timedelta(hours=2)).isoformat(),
                    "pushed_at": None,
                }
            ],
        }
    }

    assert (
        service._deployment_market_data_subscriptions_current(
            deployment,
            snapshots=snapshots,
            history_snapshots={
                "MNQ|bar_1d": {
                    "count": 0,
                    "firstBarAt": None,
                    "lastBarAt": None,
                }
            },
        )
        is False
    )


def test_recoverable_subscription_repairs_stale_history_despite_recent_push(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = StrategySpecService(market_data_client=object())
    now = datetime(2026, 7, 10, 15, 0, tzinfo=timezone.utc)
    _freeze_service_datetime(monkeypatch, now)
    deployment = {
        "deployment_id": 8,
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_1h",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "1h",
            }
        ],
    }
    snapshots = {
        "MNQ|bar_1h": {
            "bar_subscribers": [
                {
                    "owner_id": "spec-deployment:8",
                    "subscribed_at": (now - timedelta(hours=2)).isoformat(),
                    "pushed_at": now.isoformat(),
                }
            ],
        }
    }

    recoverable = service._recoverable_market_data_subscription_bindings(
        deployment,
        subscription_bindings=list(deployment["subscription_bindings"]),
        snapshots=snapshots,
        history_snapshots={
            "MNQ|bar_1h": {
                "count": 300,
                "lastBarAt": (now - timedelta(hours=3)).isoformat(),
            }
        },
    )

    assert recoverable == deployment["subscription_bindings"]


def test_new_hour_subscription_with_stale_history_gets_one_interval_to_push(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = StrategySpecService(market_data_client=object())
    now = datetime(2026, 7, 10, 15, 20, tzinfo=timezone.utc)
    _freeze_service_datetime(monkeypatch, now)
    deployment = {
        "deployment_id": 8,
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_1h",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "1h",
            }
        ],
    }
    snapshots = {
        "MNQ|bar_1h": {
            "bar_subscribers": [
                {
                    "owner_id": "spec-deployment:8",
                    "subscribed_at": (now - timedelta(minutes=5)).isoformat(),
                    "pushed_at": None,
                }
            ],
        }
    }
    history_snapshots = {
        "MNQ|bar_1h": {
            "count": 300,
            "lastBarAt": (now - timedelta(hours=3)).isoformat(),
        }
    }

    recoverable = service._recoverable_market_data_subscription_bindings(
        deployment,
        subscription_bindings=list(deployment["subscription_bindings"]),
        snapshots=snapshots,
        history_snapshots=history_snapshots,
    )

    assert recoverable == []


def test_open_newer_hour_bar_does_not_make_processed_subscription_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = StrategySpecService(market_data_client=object())
    now = datetime(2026, 7, 10, 15, 20, tzinfo=timezone.utc)
    _freeze_service_datetime(monkeypatch, now)
    open_bar_at = now.replace(minute=0, second=0)
    processed_at = open_bar_at
    deployment = {
        "deployment_id": 8,
        "runtime_state": {
            "lastProcessedBarTimestamps": {
                "MNQ|bar_1h": processed_at.isoformat()
            }
        },
        "subscription_bindings": [
            {
                    "subscriptionId": "MNQ|bar_1h",
                    "symbol": "MNQ",
                    "stream": "bars",
                    "timeframe": "1h",
            }
        ],
    }
    snapshots = {
        "MNQ|bar_1h": {
            "symbol": "MNQ",
                "timeframe": "bar_1h",
                "historical_bars": [
                    {"timestamp": (processed_at - timedelta(hours=1)).isoformat()},
                    {"timestamp": open_bar_at.isoformat()},
                ],
                "bar_subscribers": [
                    {
                        "owner_id": "spec-deployment:8",
                        "pushed_at": now.isoformat(),
                    }
                ],
            }
        }
    binding = deployment["subscription_bindings"][0]

    assert (
        service._snapshot_has_only_open_newer_bar(
            binding,
                {"bar_subscribers": snapshots["MNQ|bar_1h"]["bar_subscribers"]},
                processed_at=processed_at,
                now=now,
                history_snapshot={"lastBarAt": open_bar_at.isoformat()},
            )
            is True
        )
    summaries = service._build_live_subscription_summaries(
        deployment,
        snapshots={
            "MNQ|bar_1h": {
                "bar_subscribers": snapshots["MNQ|bar_1h"]["bar_subscribers"]
            }
        },
        history_snapshots={
            "MNQ|bar_1h": {
                "count": 300,
                "firstBarAt": "2026-06-10T03:00:00+00:00",
                "lastBarAt": open_bar_at.isoformat(),
            }
        },
    )

    assert summaries[0]["event_name"] == "subscription.active"
    assert summaries[0]["payload"]["status"] == "active"
    assert summaries[0]["payload"]["processedUpdateDue"] is False
    assert summaries[0]["payload"]["openNewerBarPending"] is True


def test_open_newer_bar_does_not_hide_older_unprocessed_closed_bars() -> None:
    service = StrategySpecService(market_data_client=object())
    now = datetime(2026, 7, 21, 15, 47, tzinfo=timezone.utc)
    processed_at = datetime(2026, 7, 21, 15, 15, tzinfo=timezone.utc)
    open_bar_at = datetime(2026, 7, 21, 15, 45, tzinfo=timezone.utc)
    binding = {
        "subscriptionId": "MNQ|bar_5m",
        "symbol": "MNQ",
        "stream": "bars",
        "timeframe": "5m",
    }

    assert (
        service._snapshot_has_only_open_newer_bar(
            binding,
            None,
            processed_at=processed_at,
            now=now,
            history_snapshot={"lastBarAt": open_bar_at.isoformat()},
        )
        is False
    )


def test_recent_live_push_has_processing_grace_before_marking_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = StrategySpecService(market_data_client=object())
    now = datetime(2026, 7, 28, 2, 0, 12, tzinfo=timezone.utc)
    _freeze_service_datetime(monkeypatch, now)
    processed_at = datetime(2026, 7, 28, 1, 55, tzinfo=timezone.utc)
    pushed_at = datetime(2026, 7, 28, 2, 0, tzinfo=timezone.utc)
    deployment = {
        "deployment_id": 8,
        "runtime_state": {
            "lastProcessedBarTimestamps": {
                "MNQ|bar_5m": processed_at.isoformat(),
            }
        },
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
            }
        ],
    }

    summaries = service._build_live_subscription_summaries(
        deployment,
        snapshots={
            "MNQ|bar_5m": {
                "bar_subscribers": [
                    {
                        "owner_id": "spec-deployment:8",
                        "pushed_at": pushed_at.isoformat(),
                    }
                ]
            }
        },
    )

    assert summaries[0]["event_name"] == "subscription.active"
    assert summaries[0]["payload"]["status"] == "active"
    assert summaries[0]["payload"]["processedUpdateDue"] is False
    assert summaries[0]["payload"]["processingGraceActive"] is True
    assert summaries[0]["payload"]["reasonCode"] is None
    assert summaries[0]["payload"]["reason"] is None


def test_unprocessed_live_push_is_marked_stale_after_processing_grace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = StrategySpecService(market_data_client=object())
    now = datetime(2026, 7, 28, 2, 0, 45, tzinfo=timezone.utc)
    _freeze_service_datetime(monkeypatch, now)
    processed_at = datetime(2026, 7, 28, 1, 55, tzinfo=timezone.utc)
    pushed_at = datetime(2026, 7, 28, 2, 0, tzinfo=timezone.utc)
    deployment = {
        "deployment_id": 8,
        "runtime_state": {
            "lastProcessedBarTimestamps": {
                "MNQ|bar_5m": processed_at.isoformat(),
            }
        },
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
            }
        ],
    }

    summaries = service._build_live_subscription_summaries(
        deployment,
        snapshots={
            "MNQ|bar_5m": {
                "bar_subscribers": [
                    {
                        "owner_id": "spec-deployment:8",
                        "pushed_at": pushed_at.isoformat(),
                    }
                ]
            }
        },
    )

    assert summaries[0]["event_name"] == "subscription.stale"
    assert summaries[0]["payload"]["status"] == "stale"
    assert summaries[0]["payload"]["processedUpdateDue"] is True
    assert summaries[0]["payload"]["processingGraceActive"] is False
    assert summaries[0]["payload"]["reasonCode"] == "live_push_unprocessed"


def test_subscription_summary_clamps_processed_time_to_binding_latest_bar() -> None:
    service = StrategySpecService(market_data_client=object())
    now = datetime(2026, 6, 30, 10, 45, tzinfo=timezone.utc)
    latest_hour_bar = datetime(2026, 6, 30, 10, 0, tzinfo=timezone.utc)
    deployment = {
        "deployment_id": 8,
        "runtime_state": {
            "lastProcessedBarTimestamps": {
                "MNQ|bar_1h": now.isoformat(),
            }
        },
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_1h",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "1h",
            }
        ],
    }

    summaries = service._build_live_subscription_summaries(
        deployment,
        snapshots={
            "MNQ|bar_1h": {
                "bar_subscribers": [
                    {
                        "owner_id": "spec-deployment:8",
                        "pushed_at": now.isoformat(),
                    }
                ]
            }
        },
        history_snapshots={
            "MNQ|bar_1h": {
                "count": 300,
                "firstBarAt": "2026-06-11T06:00:00+00:00",
                "lastBarAt": latest_hour_bar.isoformat(),
            }
        },
    )

    assert summaries[0]["payload"]["lastBarAt"] == latest_hour_bar.isoformat()
    assert summaries[0]["payload"]["lastProcessedBarAt"] == latest_hour_bar.isoformat()


def test_history_item_timestamp_prefers_closed_bar_end() -> None:
    start_at = datetime(2026, 7, 1, 7, 40, tzinfo=timezone.utc)
    end_at = datetime(2026, 7, 1, 7, 45, tzinfo=timezone.utc)

    assert (
        StrategySpecService._history_item_timestamp(
        {
            "timestamp": start_at.isoformat(),
            "end": end_at.isoformat(),
            "is_closed": True,
        }
        )
        == end_at.isoformat()
    )


@pytest.mark.asyncio
async def test_unprocessed_live_push_runs_runtime_without_restarting_subscription() -> None:
    service = StrategySpecService()
    calls: list[tuple[str, int]] = []

    async def _ensure_runtime_task(deployment_id: int) -> None:
        calls.append(("ensure", deployment_id))

    def _wake_runtime(deployment_id: int) -> None:
        calls.append(("wake", deployment_id))

    async def _run_once(deployment_id: int) -> None:
        calls.append(("run_once", deployment_id))

    service._ensure_runtime_task = _ensure_runtime_task  # type: ignore[method-assign]
    service._wake_deployment_runtime = _wake_runtime  # type: ignore[method-assign]
    service._run_deployment_once = _run_once  # type: ignore[method-assign]

    await service._wake_runtime_for_unprocessed_live_pushes(
        {"deployment_id": 8, "status": "running"},
        [
            {
                "payload": {
                    "stream": "bars",
                    "status": "stale",
                    "lastPushedAt": datetime.now(timezone.utc).isoformat(),
                    "processedUpdateDue": True,
                }
            }
        ],
    )

    assert calls == [("ensure", 8), ("run_once", 8)]


@pytest.mark.asyncio
async def test_unprocessed_live_push_defers_when_runtime_is_already_running() -> None:
    service = StrategySpecService()
    calls: list[tuple[str, int]] = []
    lock = service._deployment_run_locks.setdefault(8, asyncio.Lock())  # noqa: SLF001
    await lock.acquire()

    async def _ensure_runtime_task(deployment_id: int) -> None:
        calls.append(("ensure", deployment_id))

    def _wake_runtime(deployment_id: int) -> None:
        calls.append(("wake", deployment_id))

    async def _run_once(deployment_id: int) -> None:
        calls.append(("run_once", deployment_id))

    service._ensure_runtime_task = _ensure_runtime_task  # type: ignore[method-assign]
    service._wake_deployment_runtime = _wake_runtime  # type: ignore[method-assign]
    service._run_deployment_once = _run_once  # type: ignore[method-assign]

    try:
        await service._wake_runtime_for_unprocessed_live_pushes(
            {"deployment_id": 8, "status": "running"},
            [
                {
                    "payload": {
                        "stream": "bars",
                        "status": "stale",
                        "lastPushedAt": datetime.now(timezone.utc).isoformat(),
                        "processedUpdateDue": True,
                    }
                }
            ],
        )
    finally:
        lock.release()

    assert calls == [("ensure", 8), ("wake", 8)]


@pytest.mark.asyncio
async def test_background_subscription_sync_wakes_unprocessed_live_push(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 7, 10, 15, 0, tzinfo=timezone.utc)
    _freeze_service_datetime(monkeypatch, now)
    deployment = {
        "deployment_id": 8,
        "package_id": 7,
        "version_id": 14,
        "status": "running",
        "runtime_state": {
            "lastProcessedBarTimestamps": {
                "MNQ|bar_1h": (now - timedelta(hours=3)).isoformat()
            }
        },
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_1h",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "1h",
                "realtimeRequired": True,
            }
        ],
    }
    repository = _RecoveryRepository()
    repository.deployments = [deployment]
    service = StrategySpecService(
        repository=repository,  # type: ignore[arg-type]
        market_data_client=_SnapshotMarketDataClient(
            [
                {
                    "subscription_id": "MNQ|bar_1h",
                    "symbol": "MNQ",
                    "timeframe": "bar_1h",
                    "bar_subscribers": [
                        {
                            "owner_id": "spec-deployment:8",
                            "stream": "bars",
                            "timeframe": "1h",
                            "subscribed_at": (now - timedelta(hours=5)).isoformat(),
                            "pushed_at": (now - timedelta(hours=3)).isoformat(),
                        }
                    ],
                }
            ]
        ),  # type: ignore[arg-type]
    )
    calls: list[tuple[str, int]] = []

    async def _ensure_runtime_projection(current: dict, **_kwargs):
        return current

    async def _wake_unprocessed(current: dict, rows: list[dict]):
        calls.append(("wake_unprocessed", int(current["deployment_id"])))
        assert rows[0]["payload"]["status"] == "stale"
        assert rows[0]["payload"]["processedUpdateDue"] is True
        return True

    async def _sync_history_cache_targets(_current: dict):
        calls.append(("sync_history", int(_current["deployment_id"])))

    def _queue_market_data_subscription_recovery(_current: dict, **_kwargs):
        calls.append(("queue_recovery", int(_current["deployment_id"])))
        return "queued"

    service._ensure_runtime_projection = _ensure_runtime_projection  # type: ignore[method-assign]
    service._wake_runtime_for_unprocessed_live_pushes = _wake_unprocessed  # type: ignore[method-assign]
    service._sync_history_cache_targets = _sync_history_cache_targets  # type: ignore[method-assign]
    service._queue_market_data_subscription_recovery = _queue_market_data_subscription_recovery  # type: ignore[method-assign]

    assert await service.synchronize_running_market_data_subscriptions() is True

    assert calls == [("wake_unprocessed", 8), ("queue_recovery", 8)]


@pytest.mark.asyncio
@pytest.mark.parametrize("history_ready", [None, False, True])
@pytest.mark.parametrize("active_recovery", [False, True])
async def test_periodic_sync_clears_persisted_in_progress_recovery_and_publishes(
    history_ready: bool | None,
    active_recovery: bool,
) -> None:
    now = datetime.now(timezone.utc).replace(microsecond=0)
    deployment = {
        "deployment_id": 8,
        "package_id": 7,
        "version_id": 35,
        "status": "running",
        "runtime_state": {
            "subscriptionRecovery": {
                "status": "in_progress",
                "updatedAt": (now - timedelta(minutes=10)).isoformat(),
            }
        },
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
            }
        ],
    }
    repository = _RecoveryRepository()
    repository.deployments = [deployment]
    if history_ready is not None:
        deployment["runtime_state"]["subscriptionRecovery"].update({
            "reason": "feature_history_warm_requested_waiting_for_coverage",
            "attemptCount": 4,
            "nextAllowedAt": (now + timedelta(minutes=20)).isoformat(),
        })
    service = StrategySpecService(
        repository=repository,  # type: ignore[arg-type]
        market_data_client=_SnapshotMarketDataClient(
            [{"subscription_id": "MNQ|bar_5m"}]
        ),
    )
    published: list[str] = []
    woke: list[int] = []

    async def _ensure_runtime_projection(current: dict, **_kwargs):
        return current

    async def _load_cached_history(*_args, **_kwargs):
        return {}

    async def _wake(current: dict):
        woke.append(int(current["deployment_id"]))

    async def _publish(_current: dict, *, reason: str):
        published.append(reason)

    async def _history_coverage(_current: dict, *, warm_if_missing: bool = True):
        assert warm_if_missing is False
        return history_ready

    service._ensure_runtime_projection = _ensure_runtime_projection  # type: ignore[method-assign]
    service._load_cached_history_snapshots = _load_cached_history  # type: ignore[method-assign]
    service._build_live_subscription_summaries = lambda *_args, **_kwargs: []  # type: ignore[method-assign]
    service._deployment_market_data_subscriptions_current = (  # type: ignore[method-assign]
        lambda *_args, **_kwargs: True
    )
    service._recoverable_market_data_subscription_bindings = (  # type: ignore[method-assign]
        lambda *_args, **_kwargs: []
    )
    service._wake_deployment_runtime_for_pending_cached_bars = _wake  # type: ignore[method-assign]
    service._publish_runtime_update = _publish  # type: ignore[method-assign]
    service._ensure_workflow_history_coverage = _history_coverage  # type: ignore[method-assign]

    recovery_task = None
    if active_recovery:
        recovery_task = asyncio.create_task(asyncio.Event().wait())
        service._subscription_recovery_tasks[8] = recovery_task
    try:
        assert await service.synchronize_running_market_data_subscriptions() is True
        if history_ready is False:
            # A cooldown changes the in-memory reason; the next periodic check
            # must still honour the persisted history repair state.
            assert await service.synchronize_running_market_data_subscriptions() is True
    finally:
        if recovery_task is not None:
            recovery_task.cancel()
            await asyncio.gather(recovery_task, return_exceptions=True)
    if active_recovery:
        assert repository.runtime_state is None
        assert not woke
        assert not published
        return
    if history_ready is False:
        assert repository.runtime_state is None
        recovery = service._subscription_recovery_state_for_deployment(deployment)
        assert recovery["status"] == "skipped_by_cooldown"
        assert recovery["attemptCount"] == 4
        assert recovery["nextAllowedAt"] == deployment["runtime_state"]["subscriptionRecovery"]["nextAllowedAt"]
        assert not service._subscription_recovery_tasks
        assert not woke
        assert not published
        return
    assert repository.runtime_state is not None
    recovery = repository.runtime_state["subscriptionRecovery"]
    assert recovery["status"] == "recovered"
    assert recovery["reason"] == "periodic_snapshot_confirmed_current"
    assert woke == [8]
    assert published == ["subscription_recovery_confirmed"]


@pytest.mark.asyncio
async def test_subscription_check_scheduler_uses_timeframe_due_time() -> None:
    now = datetime.now(timezone.utc).replace(microsecond=0)
    deployment = {
        "deployment_id": 8,
        "status": "running",
        "runtime_state": {
            "lastProcessedBarTimestamps": {
                "MNQ|bar_1h": (now - timedelta(minutes=42)).isoformat()
            }
        },
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_1h",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "1h",
            }
        ],
    }
    repository = _RecoveryRepository()
    repository.deployments = [deployment]
    service = StrategySpecService(repository=repository)  # type: ignore[arg-type]

    delay = await service.seconds_until_next_market_data_subscription_check(
        default_delay_seconds=300.0,
        min_delay_seconds=1.0,
        max_delay_seconds=3600.0,
    )

    assert 17 * 60 <= delay <= 18 * 60 + 2


@pytest.mark.asyncio
async def test_subscription_check_scheduler_honors_recovery_cooldown() -> None:
    now = datetime.now(timezone.utc).replace(microsecond=0)
    deployment = {
        "deployment_id": 8,
        "status": "running",
        "runtime_state": {
            "lastProcessedBarTimestamps": {
                "MNQ|bar_1h": (now - timedelta(hours=2)).isoformat()
            },
            "subscriptionsEnsuredAt": (now - timedelta(seconds=30)).isoformat(),
        },
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_1h",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "1h",
            }
        ],
    }
    repository = _RecoveryRepository()
    repository.deployments = [deployment]
    service = StrategySpecService(repository=repository)  # type: ignore[arg-type]

    delay = await service.seconds_until_next_market_data_subscription_check(
        default_delay_seconds=300.0,
        min_delay_seconds=1.0,
        max_delay_seconds=900.0,
    )

    assert 860 <= delay <= 900


@pytest.mark.asyncio
async def test_subscription_check_scheduler_honors_persisted_failed_recovery_cooldown() -> None:
    now = datetime.now(timezone.utc).replace(microsecond=0)
    deployment = {
        "deployment_id": 8,
        "status": "running",
        "runtime_state": {
            "subscriptionRecovery": {
                "status": "start_failed",
                "nextAllowedAt": (now + timedelta(minutes=4)).isoformat(),
            }
        },
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_1m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "1m",
            }
        ],
    }
    repository = _RecoveryRepository()
    repository.deployments = [deployment]
    service = StrategySpecService(repository=repository)  # type: ignore[arg-type]

    delay = await service.seconds_until_next_market_data_subscription_check(
        default_delay_seconds=15.0,
        min_delay_seconds=1.0,
        max_delay_seconds=900.0,
    )

    assert 235 <= delay <= 240


def test_missing_realtime_subscription_is_not_current_even_when_bar_processed() -> None:
    service = StrategySpecService(market_data_client=object())
    now = datetime.now(timezone.utc)
    deployment = {
        "deployment_id": 8,
        "runtime_state": {
            "lastProcessedBarTimestamps": {
                "MNQ|bar_5m": now.replace(second=0, microsecond=0).isoformat()
            }
        },
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "stream": "bars",
                "timeframe": "5m",
                "realtimeRequired": True,
            }
        ],
    }

    assert (
        service._deployment_market_data_subscriptions_current(
            deployment,
            snapshots={},
        )
        is False
    )


@pytest.mark.asyncio
async def test_force_recovery_restarts_present_but_stale_subscription() -> None:
    pushed_at = datetime.now(timezone.utc) - timedelta(minutes=7)
    deployment = {
        "deployment_id": 8,
        "package_id": 7,
        "version_id": 14,
        "run_id": "spec-deployment-test",
        "runtime_state": {},
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
                "historyLookback": "300 bars",
            }
        ],
    }
    snapshots = {
        "MNQ|bar_5m": {
            "bar_subscribers": [
                {
                    "owner_id": "spec-deployment:8",
                    "subscribed_at": (pushed_at - timedelta(minutes=10)).isoformat(),
                    "pushed_at": pushed_at.isoformat(),
                }
            ]
        }
    }
    client = _RecoveryMarketDataClient()
    service = StrategySpecService(
        repository=_RecoveryRepository(),  # type: ignore[arg-type]
        market_data_client=client,  # type: ignore[arg-type]
    )
    service._load_market_data_subscription_snapshots = (  # type: ignore[method-assign]
        lambda: asyncio.sleep(0, result=snapshots)
    )
    service._get_version_bundle_or_raise = (  # type: ignore[method-assign]
        lambda _version_id: asyncio.sleep(0, result={})
    )
    service._sync_history_cache_targets = (  # type: ignore[method-assign]
        lambda *_args, **_kwargs: asyncio.sleep(0, result=None)
    )

    await service._ensure_market_data_subscriptions(
        deployment,
        raise_on_failure=True,
        collect_history_snapshot=False,
        force=True,
    )

    assert len(client.requests) == 1
    assert client.requests[0].subscription_id == "MNQ|bar_5m"
    assert client.requests[0].force_restart is True


@pytest.mark.asyncio
async def test_missing_subscription_recovery_does_not_restart_existing_stale_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 7, 10, 15, 0, tzinfo=timezone.utc)
    _freeze_service_datetime(monkeypatch, now)
    pushed_at = now - timedelta(minutes=8)
    deployment = {
        "deployment_id": 8,
        "package_id": 7,
        "version_id": 14,
        "run_id": "spec-deployment-test",
        "status": "running",
        "runtime_state": {},
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
                "historyLookback": "300 bars",
            },
            {
                "subscriptionId": "MNQ|bar_1d",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "1d",
                "historyLookback": "30 D",
            },
        ],
    }

    class MixedRecoveryClient(_SnapshotMarketDataClient):
        def __init__(self) -> None:
            super().__init__(
                [
                    {
                        "subscription_id": "MNQ|bar_5m",
                        "symbol": "MNQ",
                        "timeframe": "bar_5m",
                        "bar_subscribers": [
                            {
                                "owner_id": "spec-deployment:8",
                                "stream": "bars",
                                "timeframe": "5m",
                                "subscribed_at": (
                                    pushed_at - timedelta(minutes=10)
                                ).isoformat(),
                                "pushed_at": pushed_at.isoformat(),
                            }
                        ],
                    }
                ]
            )
            self.requests = []

        async def start_subscription(self, request):
            self.requests.append(request)
            return MarketDataSubscriptionResponse(
                subscription_id=request.subscription_id,
                symbol=request.symbol,
                status="attached",
            )

    repository = _RecoveryRepository()
    repository.deployments = [deployment]
    client = MixedRecoveryClient()
    service = StrategySpecService(
        repository=repository,  # type: ignore[arg-type]
        market_data_client=client,  # type: ignore[arg-type]
    )
    service._get_version_bundle_or_raise = (  # type: ignore[method-assign]
        lambda _version_id: asyncio.sleep(0, result={})
    )
    service._sync_history_cache_targets = (  # type: ignore[method-assign]
        lambda *_args, **_kwargs: asyncio.sleep(0, result=None)
    )
    service._load_cached_history_snapshots = (  # type: ignore[method-assign]
        lambda *_args, **_kwargs: asyncio.sleep(0, result={})
    )
    service._wait_and_wake_deployment_runtime_for_pending_cached_bars = (  # type: ignore[method-assign]
        lambda *_args, **_kwargs: asyncio.sleep(0, result=False)
    )
    service._subscription_recovery_force_existing[8] = False

    await service._recover_missing_market_data_subscriptions(8)

    assert [request.subscription_id for request in client.requests] == ["MNQ|bar_1d"]
    assert client.requests[0].force_restart is False
    assert repository.runtime_state is not None
    recovery = repository.runtime_state["subscriptionRecovery"]
    assert recovery["status"] == "in_progress"
    assert recovery["reason"] == "missing_subscription_attach_requested_waiting_for_data"


@pytest.mark.asyncio
async def test_forced_recovery_without_snapshots_only_restarts_requested_timeframe() -> None:
    deployment = {
        "deployment_id": 8,
        "package_id": 7,
        "version_id": 14,
        "run_id": "spec-deployment-test",
        "status": "running",
        "runtime_state": {},
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
            },
            {
                "subscriptionId": "MNQ|bar_1d",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "1d",
            },
        ],
    }
    client = _RecoveryMarketDataClient()
    repository = _RecoveryRepository()
    service = StrategySpecService(
        repository=repository,  # type: ignore[arg-type]
        market_data_client=client,  # type: ignore[arg-type]
    )
    service._get_version_bundle_or_raise = (  # type: ignore[method-assign]
        lambda _version_id: asyncio.sleep(0, result={})
    )
    service._load_market_data_subscription_snapshots_for_bindings = (  # type: ignore[method-assign]
        lambda *_args, **_kwargs: asyncio.sleep(0, result=None)
    )

    await service._ensure_market_data_subscriptions(
        deployment,
        raise_on_failure=True,
        collect_history_snapshot=False,
        force=True,
        target_subscription_ids=["MNQ|bar_1d"],
    )

    assert [request.subscription_id for request in client.requests] == ["MNQ|bar_1d"]


@pytest.mark.asyncio
async def test_history_warm_recheck_wakes_when_cached_bar_arrives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _RecoveryRepository()
    deployment = {
        "deployment_id": 8,
        "version_id": 14,
        "status": "running",
    }
    repository.deployments = [deployment]
    service = StrategySpecService(repository=repository)  # type: ignore[arg-type]
    attempts: list[int] = []

    async def _wake(_deployment, **_kwargs):
        attempts.append(1)
        return len(attempts) >= 3

    service._wake_deployment_runtime_for_pending_cached_bars = _wake  # type: ignore[method-assign]
    class Signals:
        def __init__(self):
            self.queue = asyncio.Queue()
            self.opened = False
        async def open(self):
            self.opened = True
            return self
        async def wait(self):
            return await self.queue.get()
    signals = Signals()
    service._history_change_signals = signals
    task = asyncio.create_task(service._wait_and_wake_deployment_runtime_for_pending_cached_bars(
        deployment, subscription_ids=["MNQ|bar_5m"],
    ))
    for _ in range(10):
        await asyncio.sleep(0)
    assert signals.opened
    assert len(attempts) == 1
    signals.queue.put_nowait([('market.history', 'AAPL:bar_5m')])
    for _ in range(10):
        await asyncio.sleep(0)
    assert len(attempts) == 1
    signals.queue.put_nowait([('market.history', 'MNQ:bar_5m')])
    for _ in range(10):
        await asyncio.sleep(0)
    assert len(attempts) == 2
    signals.queue.put_nowait([('market.history', 'MNQ:bar_5m')])
    assert await asyncio.wait_for(task, 1)
    assert len(attempts) == 3


@pytest.mark.parametrize("stale_timeframe", ["5m", "1h"])
@pytest.mark.parametrize("recent_push", [False, True])
@pytest.mark.asyncio
async def test_periodic_sync_automatically_recovers_only_stale_existing_binding(
    monkeypatch,
    stale_timeframe,
    recent_push,
):
    now = datetime(2026, 11, 4, 13, 35, tzinfo=timezone.utc)
    _freeze_service_datetime(monkeypatch, now)
    bindings = [
        {"subscriptionId": f"MNQ|bar_{tf}", "symbol": "MNQ", "stream": "bars", "timeframe": tf}
        for tf in ["5m", "1h", "1d"]
    ]
    processed = {"5m": now, "1h": now.replace(minute=0), "1d": now.replace(hour=0, minute=0)}
    snapshots = {}
    history = {}
    for binding in bindings:
        tf = binding["timeframe"]
        sid = binding["subscriptionId"]
        stale_at = now - timedelta(hours=3)
        pushed = now if recent_push or tf != stale_timeframe else stale_at
        snapshots[sid] = {
            "bar_subscribers": [
                {
                    "owner_id": "spec-deployment:8",
                    "subscribed_at": (now - timedelta(hours=5)).isoformat(),
                    "pushed_at": pushed.isoformat(),
                }
            ]
        }
        history[sid] = {
            "count": 300,
            "lastBarAt": (stale_at if tf == stale_timeframe else processed[tf]).isoformat(),
        }
    deployment = {
        "deployment_id": 8,
        "package_id": 7,
        "version_id": 14,
        "status": "running",
        "subscription_bindings": bindings,
        "runtime_state": {
            "lastProcessedBarTimestamps": {
                b["subscriptionId"]: processed[b["timeframe"]].isoformat() for b in bindings
            }
        },
    }
    repository = _RecoveryRepository()
    repository.deployments = [deployment]
    service = StrategySpecService(repository=repository, market_data_client=object())

    async def projection(current, **kwargs):
        return current

    async def load_snapshots():
        return snapshots

    async def load_history(*args, **kwargs):
        return history

    async def wake(*args, **kwargs):
        return False

    queued = []

    def queue(current, **kwargs):
        queued.append(kwargs)
        return "queued"

    monkeypatch.setattr(service, "_ensure_runtime_projection", projection)
    monkeypatch.setattr(service, "_load_market_data_subscription_snapshots", load_snapshots)
    monkeypatch.setattr(service, "_load_cached_history_snapshots", load_history)
    monkeypatch.setattr(service, "_wake_runtime_for_unprocessed_live_pushes", wake)
    monkeypatch.setattr(service, "_queue_market_data_subscription_recovery", queue)

    assert await service.synchronize_running_market_data_subscriptions()
    assert queued == [
        {
            "bypass_cooldown": False,
            "force_existing": not recent_push,
            "subscription_ids": [f"MNQ|bar_{stale_timeframe}"],
        }
    ]

    # Only fresh closed-bar evidence may clear the retained recovery status.
    sid = f"MNQ|bar_{stale_timeframe}"
    history[sid]["lastBarAt"] = processed[stale_timeframe].isoformat()
    snapshots[sid]["bar_subscribers"][0]["pushed_at"] = now.isoformat()
    deployment["runtime_state"]["subscriptionRecovery"] = {"status": "in_progress"}
    monkeypatch.setattr(service, "_wake_deployment_runtime_for_pending_cached_bars", wake)
    monkeypatch.setattr(service, "_publish_runtime_update", wake)
    assert await service.synchronize_running_market_data_subscriptions()
    assert len(queued) == 1
    assert repository.runtime_state["subscriptionRecovery"]["status"] == "recovered"
    summaries = service._build_live_subscription_summaries(
        deployment, snapshots=snapshots, history_snapshots=history
    )
    assert all(row["payload"]["status"] == "active" for row in summaries)


def test_history_recovery_allows_normal_bar_close_processing_grace(monkeypatch):
    now = datetime(2026, 11, 4, 13, 0, 10, tzinfo=timezone.utc)
    _freeze_service_datetime(monkeypatch, now)
    service = StrategySpecService(market_data_client=object())
    binding = {"subscriptionId": "MNQ|bar_1h", "symbol": "MNQ", "stream": "bars", "timeframe": "1h"}
    deployment = {"deployment_id": 8, "status": "running", "subscription_bindings": [binding]}
    snapshots = {
        "MNQ|bar_1h": {
            "bar_subscribers": [
                {
                    "owner_id": "spec-deployment:8",
                    "subscribed_at": "2026-11-04T10:00:00+00:00",
                    "pushed_at": now.isoformat(),
                }
            ]
        }
    }
    history = {"MNQ|bar_1h": {"count": 300, "lastBarAt": "2026-11-04T12:00:00+00:00"}}
    assert (
        service._trigger_missing_market_data_subscription_recovery(
            deployment, snapshots=snapshots, history_snapshots=history
        )
        == "none"
    )


@pytest.mark.parametrize(
    ('hour', 'snapshot_owner', 'snapshot_timeframe', 'recover'),
    [(3, 'spec-deployment:43', '5m', False),
     (16, 'spec-deployment:43', '5m', True),
     (3, 'spec-deployment:9', '5m', True),
     (3, 'spec-deployment:43', '1h', True)],
)
def test_recovery_uses_the_matching_qualified_subscription_calendar(
    monkeypatch, hour, snapshot_owner, snapshot_timeframe, recover,
):
    now = datetime(2026, 11, 18, hour, 11, tzinfo=timezone.utc)
    _freeze_service_datetime(monkeypatch, now)
    service = StrategySpecService(market_data_client=object())
    sid = 'QQQ|bar_5m'
    binding = dict(subscriptionId=sid, symbol='QQQ', stream='bars', timeframe='5m')
    deployment = dict(deployment_id=43, status='running', subscription_bindings=[binding])
    stale = now - timedelta(hours=2)
    snapshot = dict(
        subscription_id=sid, symbol='QQQ', sec_type='STK', exchange='SMART',
        timeframe=snapshot_timeframe, enable_bars=True,
        bar_subscribers=[dict(owner_id=snapshot_owner, subscribed_at=stale.isoformat())],
    )
    queued = []
    monkeypatch.setattr(service, '_queue_market_data_subscription_recovery',
                        lambda item, **options: queued.append(options) or 'queued')

    outcome = service._trigger_missing_market_data_subscription_recovery(
        deployment, snapshots={sid: snapshot},
        history_snapshots={sid: dict(count=20, lastBarAt=stale.isoformat())},
    )
    assert outcome == ('queued' if recover else 'none')
    assert bool(queued) is recover
    if not recover:
        assert service._deployment_market_data_subscriptions_current(
            deployment, snapshots={sid: snapshot},
            history_snapshots={sid: dict(count=20, lastBarAt=stale.isoformat())},
        )
    assert binding == dict(subscriptionId=sid, symbol='QQQ', stream='bars', timeframe='5m')


@pytest.mark.asyncio
async def test_queued_history_repair_rechecks_the_qualified_calendar(monkeypatch):
    from unittest.mock import AsyncMock

    now = datetime(2026, 11, 18, 3, 11, tzinfo=timezone.utc)
    _freeze_service_datetime(monkeypatch, now)
    sid = 'QQQ|bar_5m'
    binding = dict(subscriptionId=sid, symbol='QQQ', stream='bars', timeframe='5m')
    deployment = dict(deployment_id=43, status='running', subscription_bindings=[binding])
    stale = (now - timedelta(hours=2)).isoformat()
    snapshot = dict(subscription_id=sid, symbol='QQQ', sec_type='STK', exchange='SMART',
                    timeframe='5m', enable_bars=True,
                    bar_subscribers=[dict(owner_id='spec-deployment:43', subscribed_at=stale)])
    client = _SnapshotMarketDataClient([snapshot])
    client.repair_history_cache_range = AsyncMock()
    repository = _RecoveryRepository()
    repository.deployments = [deployment]
    service = StrategySpecService(repository=repository, market_data_client=client)
    service._subscription_recovery_force_existing[43] = False
    monkeypatch.setattr(service, '_load_cached_history_snapshots',
                        AsyncMock(return_value={sid: dict(count=20, lastBarAt=stale)}))
    monkeypatch.setattr(service, '_ensure_workflow_history_coverage', AsyncMock(return_value=True))
    monkeypatch.setattr(service, '_mark_market_data_subscriptions_ensured', AsyncMock(return_value=deployment))
    monkeypatch.setattr(service, '_wake_deployment_runtime_for_pending_cached_bars', AsyncMock())
    ensure = AsyncMock()
    monkeypatch.setattr(service, '_ensure_market_data_subscriptions', ensure)

    await service._recover_missing_market_data_subscriptions(43)

    client.repair_history_cache_range.assert_not_awaited()
    ensure.assert_not_awaited()
    assert repository.runtime_state['subscriptionRecovery']['reason'] == 'subscriptions_already_current'


@pytest.mark.asyncio
async def test_background_recovery_reaches_native_subscription_api_without_service_restart(
    monkeypatch,
):
    now = datetime(2026, 11, 4, 13, 35, tzinfo=timezone.utc)
    _freeze_service_datetime(monkeypatch, now)
    sid = "MNQ|bar_5m"
    binding = {"subscriptionId": sid, "symbol": "MNQ", "stream": "bars", "timeframe": "5m"}
    deployment = {
        "deployment_id": 8,
        "package_id": 7,
        "version_id": 14,
        "status": "running",
        "subscription_bindings": [binding],
        "runtime_state": {"lastProcessedBarTimestamps": {sid: now.isoformat()}},
    }
    repository = _RecoveryRepository()
    repository.deployments = [deployment]
    client = _RecoveryMarketDataClient()
    service = StrategySpecService(repository=repository, market_data_client=client)
    snapshots = {
        sid: {
            "bar_subscribers": [
                {
                    "owner_id": "spec-deployment:8",
                    "subscribed_at": (now - timedelta(hours=5)).isoformat(),
                    "pushed_at": (now - timedelta(hours=3)).isoformat(),
                }
            ]
        }
    }
    history = {sid: {"count": 300, "lastBarAt": (now - timedelta(hours=3)).isoformat()}}

    async def projection(current, **kwargs):
        return current

    async def load_snapshots(*args, **kwargs):
        return snapshots

    async def load_history(*args, **kwargs):
        return history

    async def bundle(*args, **kwargs):
        return {}

    async def no_op(*args, **kwargs):
        return False

    monkeypatch.setattr(service, "_ensure_runtime_projection", projection)
    monkeypatch.setattr(service, "_load_market_data_subscription_snapshots", load_snapshots)
    monkeypatch.setattr(
        service, "_load_market_data_subscription_snapshots_for_bindings", load_snapshots
    )
    monkeypatch.setattr(service, "_load_cached_history_snapshots", load_history)
    monkeypatch.setattr(service, "_get_version_bundle_or_raise", bundle)
    monkeypatch.setattr(service, "_sync_history_cache_targets", no_op)
    monkeypatch.setattr(service, "_wake_runtime_for_unprocessed_live_pushes", no_op)
    monkeypatch.setattr(service, "_wait_and_wake_deployment_runtime_for_pending_cached_bars", no_op)

    assert await service.synchronize_running_market_data_subscriptions()
    task = service._subscription_recovery_tasks[8]
    await task
    assert len(client.requests) == 1
    request = client.requests[0]
    assert request.subscription_id == sid
    assert request.owner_id == "spec-deployment:8"
    assert request.force_restart is True
    assert repository.runtime_state["subscriptionRecovery"]["status"] == "in_progress"
