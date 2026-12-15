from __future__ import annotations

import asyncio
import logging
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.market_data.api import (
    MarketDataHistoryCacheTarget,
    MarketDataServiceResponseError,
    MarketDataServiceUnavailable,
)
from ati_shared_sdk.common.orders_api import OrderServiceResponseError
from ati_shared_sdk.common.schemas import (
    StrategyPackageBundle,
    StrategyPackageManifest,
    StrategySpecDocument,
    StrategySpecMetadata,
    StrategySpecReleaseMetadata,
    compute_strategy_spec_hash,
)
from ati_shared_sdk.common.market_data.history_cache import history_cache_bar_key
from ati_shared_sdk.redis_client.serialization import serialize_message
from src.server.risk import OrderEvaluationResponse, RiskEventPayload
from src.strategy_spec_service import service as strategy_spec_service_module
from src.strategy_spec_service.schemas import (
    StrategySpecCreateFromSpecRequest,
    StrategySpecPerformanceDetailResponse,
    StrategySpecRuntimeLogGroupsResponse,
    StrategySpecDeploymentSummary,
)
from src.strategy_spec_service.service import StrategySpecService
from ati_shared_sdk.common.workflow_runtime.schemas import (
    StrategyStudioWorkflowDefinition,
    StrategyStudioWorkflowEdge,
    StrategyStudioWorkflowNode,
    StrategyStudioWorkflowNodeRun,
    StrategyStudioWorkflowRunState,
)
from ati_shared_sdk.common.workflow_runtime.workflow_engine import (
    StrategyStudioWorkflowEngine,
    WorkflowExecutionContext,
)


@pytest.fixture
def _open_market_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep subscription lifecycle tests independent from the wall-clock trading day."""
    monkeypatch.setattr(strategy_spec_service_module, "is_market_open", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        StrategySpecService,
        "_bar_binding_market_window",
        classmethod(lambda _cls, _binding, *, now: (True, None)),
    )


class _FakeRepository:
    def __init__(self, *, position_group_version: int = 17) -> None:
        self.events: list[dict] = []
        self.runtime_state: dict = {}
        self.entry_order_count = 0
        self.filled_order_count = 0
        self.completed_trade_count = 0
        self.position_snapshots: list[dict] = []
        self.position_group_version = position_group_version

    async def get_position_group_by_key(self, _key: str):
        return {"position_group_id": 7, "version_id": self.position_group_version}

    async def runtime_event_exists(self, **_kwargs):
        return False

    async def record_event(self, **payload):
        self.events.append(payload)

    async def update_position_group_snapshot(self, *_args, **kwargs):
        self.position_snapshots.append(dict(kwargs))
        return None

    async def update_deployment_runtime(self, _deployment_id: int, *, runtime_state=None, **_kwargs):
        if runtime_state is not None:
            self.runtime_state = runtime_state
        return None

    async def list_deployments(self):
        return []

    async def list_runtime_events(self, **_kwargs):
        event_type = _kwargs.get("event_type")
        rows = []
        for index, event in enumerate(self.events, start=1):
            if event_type is not None and event.get("event_type") != event_type:
                continue
            occurred_at = event.get("occurred_at")
            rows.append(
                {
                    "id": index,
                    "package_id": event.get("package_id"),
                    "version_id": event.get("version_id"),
                    "deployment_id": event.get("deployment_id"),
                    "run_id": event.get("run_id"),
                    "event_scope": event.get("event_scope"),
                    "event_type": event.get("event_type"),
                    "event_name": event.get("event_name"),
                    "trace_type": event.get("trace_type"),
                    "trace_id": event.get("trace_id"),
                    "node_id": event.get("node_id"),
                    "order_id": event.get("order_id"),
                    "position_group_id": event.get("position_group_id"),
                    "correlation_id": event.get("correlation_id"),
                    "severity": event.get("severity"),
                    "payload": event.get("payload") or {},
                    "occurred_at": occurred_at.isoformat()
                    if isinstance(occurred_at, datetime)
                    else occurred_at,
                }
            )
        limit = int(_kwargs.get("limit") or len(rows) or 1)
        return rows[-limit:]

    async def count_entry_orders_for_spec(self, **_kwargs):
        return self.entry_order_count

    async def count_orders_for_spec(self, **_kwargs):
        return self.filled_order_count

    async def count_completed_trades_for_spec(self, **_kwargs):
        return self.completed_trade_count


class _FakeRiskClient:
    def __init__(self, permitted: bool, reason: str | None = None) -> None:
        self.permitted = permitted
        self.reason = reason
        self.requests = []
        self.reload_requests = []

    async def evaluate_order(self, payload):
        self.requests.append(payload)
        return OrderEvaluationResponse(permitted=self.permitted, reason=self.reason, events=())

    async def register_spec_runtime(self, payload):
        self.requests.append(payload)

    async def reload_spec_runtime(self, symbols):
        self.reload_requests.append(list(symbols))


def test_runtime_contract_identity_cache_ttl_is_two_hours() -> None:
    service = StrategySpecService(repository=_FakeRepository())

    assert service._runtime_contract_identity_ttl_seconds == 2 * 60 * 60.0


class _FakeOrdersClient:
    def __init__(self) -> None:
        self.intents = []

    async def submit_order_intent(self, payload):
        self.intents.append(payload)
        order = SimpleNamespace(
            id=91,
            filled_quantity=1.0,
            quantity=1.0,
            realized_pnl=None,
            unrealized_pnl=None,
        )
        return SimpleNamespace(order=order)


@pytest.mark.asyncio
@pytest.mark.parametrize("perpetual", [False, True])
async def test_signed_crypto_spec_submits_exact_intent_only_on_confirmed_bar(monkeypatch, perpetual):
    repository, orders, risk = _FakeRepository(), _FakeOrdersClient(), _FakeRiskClient(True)
    service = StrategySpecService(repository=repository, orders_client=orders, risk_client=risk)
    market = {
        "schemaVersion": "crypto-market.v1", "marketDataInstrumentId": "crypto_spot.BTC-USDC",
        "nativeInstrumentId": "BTC-USD", "quantityUnit": "BASE", "fixedQuantity": "0.01234567",
        "instrument": {
            "schemaVersion": "instrument.v1", "instrumentId": "crypto-spot:BTC-USDC:OKX",
            "assetClass": "CRYPTO_SPOT", "displaySymbol": "BTC/USDC", "venue": "OKX",
            "baseCurrency": "BTC", "quoteCurrency": "USDC", "settlementCurrency": "USDC",
            "contractMultiplier": "1", "tickSize": "0.1", "quantityStep": "0.00000001",
            "minimumQuantity": "0.00001", "tradingCalendarId": "CRYPTO_24X7",
            "valuationPolicyId": "spot.cash.v1", "metadataVersion": 1,
        },
    }
    symbol = "BTC/USDC:USDC" if perpetual else "BTC/USDC"
    if perpetual:
        market.update(marketDataInstrumentId="crypto_future.BTC-USDC", nativeInstrumentId="BTC-USDC-SWAP",
                      quantityUnit="CONTRACTS", fixedQuantity="1.23")
        market["instrument"].update(
            instrumentId="crypto-perpetual:BTC-USDC:USDC:OKX", assetClass="CRYPTO_PERPETUAL",
            displaySymbol=symbol, perpetualContractKind="LINEAR", contractMultiplier="0.01",
            quantityStep="0.01", minimumQuantity="0.01", valuationPolicyId="crypto.perpetual.linear.usdc.v1",
        )
    spec = StrategySpecDocument.model_validate({
        "metadata": {"workflowId": "crypto-e2e", "name": "Crypto"},
        "cryptoMarket": market,
        "exitEngineSpec": _bundle_with_exit_engine().normalized_spec.exit_engine_spec.model_dump(by_alias=True),
        "stageGraphSpec": {"outputNodeId": "orders", "nodes": [
            {"nodeId":"orders","type":"execution.trade_signal_batch","title":"Batch",
             "outputObjectType":"trade_signal_batch"},
        ], "edges": []},
        "dataSubscriptionSpec": {"subscriptions": [
            {"subscriptionId":"btc-6h","symbol":"BTC-USDC","stream":"bars","timeframe":"6h",
             "metadata":{"instrumentId":market["marketDataInstrumentId"]}},
        ]},
    })
    bundle = service._build_bundle_from_spec(StrategySpecCreateFromSpecRequest(
        packageKey="crypto-e2e", versionLabel="v1", name="Crypto", normalizedSpec=spec,
    ))
    assert bundle.release_metadata.signature is not None
    deployment = {"deployment_id": 8, "package_id": 7, "version_id": 17,
                  "package_key": "crypto-e2e", "runtime_override": {}}
    binding = service._build_subscription_bindings(bundle, deployment)[0]
    assert binding["symbol"] == symbol
    assert binding["expectedNativeInstrumentId"] == market["nativeInstrumentId"]

    async def evaluate(_engine, workflow, **kwargs):
        assert workflow.execution_profile.symbol == symbol
        return SimpleNamespace(status="completed", error=None, output={
            "signals":[{"action":"sell" if perpetual else "buy","symbol":symbol,
                        "timestamp":kwargs["variables"]["eventTimestamp"]}],
        })

    monkeypatch.setattr(StrategyStudioWorkflowEngine, "run", evaluate)
    trigger = {"timeframe":"6h","timestamp":"2025-03-08T06:00:00Z","barStart":"2025-03-08T00:00:00Z"}
    await service._emit_runtime_signal_flow(bundle=bundle, deployment=deployment, trigger={**trigger,"isClosed":False})
    assert not orders.intents
    await service._emit_runtime_signal_flow(bundle=bundle, deployment=deployment, trigger={**trigger,"isClosed":True})
    assert len(orders.intents) == 1
    intent = orders.intents[0]
    assert intent["cryptoOrder"]["quantityDecimal"] == market["fixedQuantity"]
    assert intent["cryptoOrder"]["market"]["nativeInstrumentId"] == market["nativeInstrumentId"]
    assert intent["cryptoOrder"]["positionEffect"] == "OPEN"
    assert intent["symbol"] == symbol


class _RejectingOrdersClient:
    def __init__(self, error: OrderServiceResponseError) -> None:
        self.error = error
        self.intents = []

    async def submit_order_intent(self, payload):
        self.intents.append(payload)
        raise self.error


class _PendingOrdersClient:
    def __init__(self) -> None:
        self.intents = []

    async def submit_order_intent(self, payload):
        self.intents.append(payload)
        return SimpleNamespace(
            order=SimpleNamespace(
                id=92,
                status="Submitted",
                filled_quantity=0.0,
                quantity=1.0,
                realized_pnl=None,
                unrealized_pnl=None,
            )
        )


class _FakeEventPublisher:
    def __init__(self) -> None:
        self.messages: list[tuple[str, dict]] = []

    async def publish(self, channel: str, payload: dict) -> None:
        self.messages.append((channel, payload))


class _DeploymentListRepository(_FakeRepository):
    def __init__(self, deployments: list[dict]) -> None:
        super().__init__()
        self.deployments = deployments

    async def list_deployments(self):
        return list(self.deployments)


class _RuntimeLogPublishRepository(_FakeRepository):
    def __init__(self, deployment: dict) -> None:
        super().__init__()
        self.deployment = deployment

    async def get_deployment(self, deployment_id: int):
        if int(self.deployment.get("deployment_id") or 0) == deployment_id:
            return dict(self.deployment)
        return None


class _ExitCooldownRepository(_FakeRepository):
    async def find_latest_attributed_exit_order_for_spec(self, **_kwargs):
        return {
            "id": 101,
            "symbol": "MNQ",
            "position_effect": "CLOSE",
            "executed_at": "2026-06-11T02:39:21+00:00",
        }


def _deployment_row(**overrides) -> dict:
    row = {
        "deployment_id": 8,
        "package_id": 4,
        "version_id": 7,
        "package_key": "pkg-key",
        "package_name": "Spec Package",
        "deployment_version": 1,
        "version_no": 3,
        "version_label": "v3",
        "runtime_profile_key": "algo-trader-local-default",
        "status": "running",
        "run_id": "spec-deployment-8",
        "symbol_override": "MNQ",
        "runtime_override": {},
        "runtime_state": {},
        "subscription_bindings": [],
        "compatibility_snapshot": {},
        "deployment_validation": {},
        "created_at": "2026-06-08T00:00:00+00:00",
        "updated_at": "2026-06-08T00:00:00+00:00",
        "started_at": "2026-06-08T00:00:00+00:00",
        "stopped_at": None,
        "last_heartbeat_at": "2026-06-08T00:00:00+00:00",
    }
    row.update(overrides)
    return row


def _bundle_with_exit_engine() -> StrategyPackageBundle:
    spec = StrategySpecDocument.model_validate(
        {
            "metadata": {"workflowId": "wf-179d25a865", "name": "Runtime Hash"},
            "exitEngineSpec": {
                "schemaVersion": "ee.v2",
                "eeSpecId": "ee.base",
                "enabled": True,
                "strategyEESpec": {
                    "scope": "strategy_position",
                    "runtime": {"timeframe": "2s"},
                    "layers": {
                        "risk": [
                            {
                                "ruleId": "hard_stop.fixed_points",
                                "layer": "risk",
                                "type": "hardStop",
                                "enabled": True,
                                "params": {"mode": "fixed_points", "unit": "points", "value": 4},
                            }
                        ],
                        "profit": [],
                    },
                },
                "fallbackPolicy": {},
            },
        }
    )
    spec.spec_hash = compute_strategy_spec_hash(spec)
    return StrategyPackageBundle(
        manifest=StrategyPackageManifest(metadata={"workflowId": spec.metadata.workflow_id}),
        normalizedSpec=spec,
        compiledSpec={"workflowId": spec.metadata.workflow_id, "specHash": spec.spec_hash},
        uiLayout={},
        releaseMetadata=StrategySpecReleaseMetadata(
            packageKey="guest-default-context__wf-179d25a865",
            versionLabel="v1",
            specHash=spec.spec_hash,
            compilerVersion="test",
            exportedAt="2026-06-12T00:00:00+00:00",
            exportedBy="test",
        ),
        compatibilityReports=[],
    )


def _bundle_with_simulation_spec() -> StrategyPackageBundle:
    spec = StrategySpecDocument.model_validate(
        {
            "metadata": {"workflowId": "wf-179d25a865", "name": "TrendTracker 2.1 Pro"},
            "exitEngineSpec": _bundle_with_exit_engine().normalized_spec.exit_engine_spec.model_dump(by_alias=True),
            "simulationSpec": {
                "schemaVersion": "simulation.v2",
                "enabled": True,
                "profileId": "default_historical_replay",
                "executionModel": {"fillModel": "next_bar_open"},
            },
        }
    )
    spec.spec_hash = compute_strategy_spec_hash(spec)
    return StrategyPackageBundle(
        manifest=StrategyPackageManifest(metadata={"workflowId": spec.metadata.workflow_id}),
        normalizedSpec=spec,
        compiledSpec={"workflowId": spec.metadata.workflow_id, "specHash": spec.spec_hash},
        uiLayout={},
        releaseMetadata=StrategySpecReleaseMetadata(
            packageKey="guest-default-context__wf-179d25a865",
            versionLabel="v1",
            specHash=spec.spec_hash,
            compilerVersion="test",
            exportedAt="2026-06-12T00:00:00+00:00",
            exportedBy="test",
        ),
        compatibilityReports=[],
    )


def test_effective_risk_ee_summary_uses_effective_spec_hash() -> None:
    service = StrategySpecService(repository=_FakeRepository())
    bundle = _bundle_with_exit_engine()
    base_hash = bundle.normalized_spec.spec_hash
    deployment = _deployment_row(
        package_key="guest-default-context__wf-179d25a865",
        runtime_override={
            "riskEeOverlay": {
                "exitEngineSpec": {
                    "schemaVersion": "ee.v2",
                    "eeSpecId": "ee.overlay",
                    "enabled": True,
                    "strategyEESpec": {
                        "scope": "strategy_position",
                        "runtime": {"timeframe": "5m"},
                        "layers": {
                            "risk": [
                                {
                                    "ruleId": "time_stop.not_profitable",
                                    "layer": "risk",
                                    "type": "timeStop",
                                    "enabled": True,
                                    "params": {"maxHoldingBars": 8},
                                }
                            ],
                            "profit": [],
                        },
                    },
                    "fallbackPolicy": {},
                }
            }
        },
        symbol_override="MNQ",
    )

    summary = service._build_effective_risk_ee_summary(deployment, bundle)
    effective_spec = service._effective_spec_for_deployment(bundle, deployment)

    assert summary.spec_hash == compute_strategy_spec_hash(effective_spec)
    assert summary.spec_hash != base_hash
    assert summary.effective.exit_engine_spec is not None
    strategy_ee = summary.effective.exit_engine_spec["strategyEESpec"]
    assert strategy_ee["runtime"]["timeframe"] == "5m"
    assert strategy_ee["target"]["symbols"] == ["MNQ"]


def test_effective_spec_infers_empty_ee_target_from_deployment_subscription() -> None:
    service = StrategySpecService(repository=_FakeRepository())
    bundle = _bundle_with_exit_engine()
    spec_payload = bundle.normalized_spec.model_dump(
        by_alias=True,
        exclude_none=True,
        mode="json",
    )
    spec_payload["dataSubscriptionSpec"] = {
        "subscriptions": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
            }
        ]
    }
    bundle = bundle.model_copy(
        update={"normalized_spec": StrategySpecDocument.model_validate(spec_payload)}
    )
    deployment = _deployment_row(symbol_override=None)

    effective_spec = service._effective_spec_for_deployment(bundle, deployment)
    payload = service._risk_runtime_registration_payload(
        deployment=deployment,
        spec=effective_spec,
        status="running",
    )

    assert effective_spec.exit_engine_spec is not None
    assert effective_spec.exit_engine_spec.strategy_ee_spec is not None
    assert effective_spec.exit_engine_spec.strategy_ee_spec.target == {"symbols": ["MNQ"]}
    assert payload["metadata"]["deploymentId"] == 8
    assert payload["metadata"]["symbols"] == ["MNQ"]


def test_effective_spec_preserves_explicit_multi_symbol_ee_target_without_override() -> None:
    service = StrategySpecService(repository=_FakeRepository())
    bundle = _bundle_with_exit_engine()
    spec_payload = bundle.normalized_spec.model_dump(
        by_alias=True,
        exclude_none=True,
        mode="json",
    )
    spec_payload["dataSubscriptionSpec"] = {
        "subscriptions": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
            }
        ]
    }
    spec_payload["exitEngineSpec"]["strategyEESpec"]["target"] = {
        "symbols": ["MNQ", "NQ"]
    }
    bundle = bundle.model_copy(
        update={"normalized_spec": StrategySpecDocument.model_validate(spec_payload)}
    )

    effective_spec = service._effective_spec_for_deployment(
        bundle,
        _deployment_row(symbol_override=None),
    )

    assert effective_spec.exit_engine_spec is not None
    assert effective_spec.exit_engine_spec.strategy_ee_spec is not None
    assert effective_spec.exit_engine_spec.strategy_ee_spec.target == {
        "symbols": ["MNQ", "NQ"]
    }


def test_runtime_rule_summary_revalidates_declared_legacy_exit_engine() -> None:
    spec = StrategySpecDocument.model_validate(
        {
            "metadata": {"workflowId": "wf-legacy-ee", "name": "Legacy EE compatibility"},
            "exitEngineSpec": {
                "schemaVersion": "ee.v2",
                "eeSpecId": "ee.legacy",
                "strategyEESpec": None,
                "legacyAssetEESpec": {"schemaVersion": "legacy_asset_ee.v1"},
                "fallbackPolicy": {"whenStrategyEEMissing": "use_legacy_asset_ee"},
            },
        }
    )

    with pytest.raises(ValueError, match="requires an enabled strategyEESpec"):
        StrategySpecService._runtime_rule_payload_from_spec(spec)


def test_local_strategy_v3_activation_rejects_empty_exit_lifecycle() -> None:
    spec = StrategySpecDocument.model_validate(
        {
            "metadata": {"workflowId": "wf-v3-no-ee", "name": "Missing exit ownership"},
            "dataSubscriptionSpec": {
                "subscriptions": [
                    {
                        "subscriptionId": "bars:MNQ:5m",
                        "stream": "bars",
                        "symbol": "MNQ",
                        "timeframe": "5m",
                    }
                ]
            },
            "specLayeringMode": "strategy_v3",
            "strategyV3Projection": {
                "riskOverlay": {"schemaVersion": "strategy-risk-overlay.v3", "rules": []},
                "exitLifecycle": {"schemaVersion": "strategy-exit-lifecycle.v3", "rules": []},
            },
        }
    )

    with pytest.raises(ValueError, match="requires at least one enabled executable EE rule"):
        StrategySpecService._runtime_rule_payload_from_spec(spec)


@pytest.mark.asyncio
async def test_runtime_rule_payload_compiles_strategy_v3_projection_for_local_runner() -> None:
    spec = StrategySpecDocument.model_validate(
        {
            "metadata": {"workflowId": "wf-v3-local-runtime", "name": "V3 local runtime"},
            "dataSubscriptionSpec": {
                "subscriptions": [
                    {
                        "subscriptionId": "bars:MNQ:5m",
                        "stream": "bars",
                        "symbol": "MNQ",
                        "timeframe": "5m",
                    }
                ]
            },
            "specLayeringMode": "strategy_v3",
            "strategyV3Projection": {
                "riskOverlay": {
                    "schemaVersion": "strategy-risk-overlay.v3",
                    "rules": [
                        {
                            "ruleId": "max-symbol-position",
                            "ruleType": "max_symbol_position",
                            "subjectScope": "order_intent",
                            "phase": "continuous",
                            "action": "block",
                            "hardConstraint": True,
                            "params": {"maxSymbolPosition": 2},
                        }
                    ],
                },
                "exitLifecycle": {
                    "schemaVersion": "strategy-exit-lifecycle.v3",
                    "rules": [
                        {
                            "ruleId": "hard_stop.atr_multiple",
                            "layer": "risk",
                            "semantic": "hard_stop.atr_multiple",
                            "triggerParams": {
                                "mode": "atr_multiple",
                                "unit": "atr",
                                "value": 1,
                                "atrPeriod": 14,
                            },
                        },
                        {
                            "ruleId": "take_profit.rr",
                            "layer": "profit",
                            "semantic": "take_profit.rr",
                            "triggerParams": {"rr": 2},
                        },
                    ],
                },
            },
        }
    )

    assert spec.exit_engine_spec is None
    payload = StrategySpecService._runtime_rule_payload_from_spec(spec)
    normalized = StrategySpecService._spec_with_runtime_rule_payload(spec, payload)

    assert payload.exit_engine_spec is not None
    assert payload.risk_management_spec["rules"]["position"] == [
        {
            "ruleId": "max-symbol-position",
            "type": "max_symbol_position",
            "enabled": True,
            "action": "block",
            "hardConstraint": True,
            "params": {"maxSymbolPosition": 2},
        }
    ]
    assert payload.exit_engine_spec["strategyEESpec"]["runtime"]["timeframe"] == "5m"
    assert [
        rule["ruleId"]
        for layer in payload.exit_engine_spec["strategyEESpec"]["layers"].values()
        for rule in layer
    ] == ["hard_stop.atr_multiple", "take_profit.rr"]
    assert normalized.exit_engine_spec is not None
    assert normalized.exit_engine_spec.enabled is True
    bundle = _bundle_with_exit_engine().model_copy(update={"normalized_spec": spec})
    class VersionRepository(_FakeRepository):
        async def get_version_bundle(self, version_id):
            assert version_id == 47
            return bundle
    service = StrategySpecService(repository=VersionRepository())
    editable = await service.get_version_risk_ee_editable(47)
    thresholds = {item.parameter: item for item in editable.thresholds}
    assert thresholds["value"].unit == "ATR"
    assert "atrPeriod" not in thresholds
    assert "timeframe" not in thresholds
    thresholds["value"].value = 1.8
    thresholds["rr"].value = 3
    thresholds["maxSymbolPosition"].value = 5
    resolved = await service.resolve_version_risk_ee_editable(47, editable)
    assert resolved.risk_management_spec["rules"]["position"][0]["params"]["maxSymbolPosition"] == 5
    layers = resolved.exit_engine_spec["strategyEESpec"]["layers"]
    assert layers["risk"][0]["params"]["value"] == 1.8
    assert layers["risk"][0]["params"]["atrPeriod"] == 14
    assert layers["profit"][0]["params"]["rr"] == 3
    assert resolved.exit_engine_spec["strategyEESpec"]["runtime"]["timeframe"] == "5m"
    assert spec.strategy_v3_projection["exitLifecycle"]["rules"][0]["triggerParams"]["value"] == 1
    from fastapi import FastAPI
    import httpx
    from src.strategy_spec_service.api import router
    app = FastAPI()
    app.include_router(router)
    app.state.strategy_spec_service = service
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/spec/versions/47/risk-ee/editable/resolve", json=editable.model_dump(by_alias=True))
    assert response.status_code == 200, response.text
    assert set(response.json()) == {"riskManagementSpec", "exitEngineSpec"}
    assert response.json()["exitEngineSpec"]["strategyEESpec"]["layers"]["risk"][0]["params"]["value"] == 1.8
    editable.ee.timeframe = "1m"
    with pytest.raises(ValueError, match="cannot change ee.timeframe"):
        await service.resolve_version_risk_ee_editable(47, editable)


def test_risk_ee_contract_rejects_retired_strategy_configuration():
    from pydantic import ValidationError
    from src.strategy_spec_service.schemas import StrategySpecRiskEESpecPayload, StrategySpecRiskEEOverlayRequest

    for model in (StrategySpecRiskEESpecPayload, StrategySpecRiskEEOverlayRequest):
        for field in ("orderSpec", "simulationSpec"):
            with pytest.raises(ValidationError):
                model.model_validate({field: {"enabled": True}})


def test_risk_ee_validation_and_display_do_not_depend_on_retired_specs():
    from ati_shared_sdk.common.risk_ee_spec import validate_strategy_spec_risk_ee
    from src.strategy_spec_service.schemas import StrategySpecRiskEEValidationResponse

    spec = _bundle_with_exit_engine().normalized_spec
    original_issues = validate_strategy_spec_risk_ee(spec)
    modified = spec.model_copy(update={
        "order_spec": spec.order_spec.model_copy(update={"schema_version": "retired-order", "order_spec_id": None}),
        "simulation_spec": spec.simulation_spec.model_copy(update={"schema_version": "retired-simulation", "simulation_spec_id": None}),
    })
    assert validate_strategy_spec_risk_ee(modified) == original_issues
    payload = StrategySpecService._runtime_rule_payload_from_spec(modified)
    assert set(payload.model_dump(by_alias=True)) == {"riskManagementSpec", "exitEngineSpec"}
    display = StrategySpecService._runtime_rule_display(payload, "base_spec", StrategySpecRiskEEValidationResponse(ok=True))
    assert set(display) == {"risk", "exitEngine"}



@pytest.mark.asyncio
async def test_risk_runtime_registration_uses_effective_spec_hash() -> None:
    risk_client = _FakeRiskClient(permitted=True)
    repository = _FakeRepository()
    service = StrategySpecService(repository=repository, risk_client=risk_client)
    bundle = _bundle_with_exit_engine()
    deployment = _deployment_row(
        package_key="guest-default-context__wf-179d25a865",
        runtime_override={
            "riskEeOverlay": {
                "exitEngineSpec": {
                    "schemaVersion": "ee.v2",
                    "eeSpecId": "ee.overlay",
                    "enabled": True,
                    "strategyEESpec": {
                        "scope": "strategy_position",
                        "runtime": {"timeframe": "5m"},
                        "layers": {
                            "risk": [
                                {
                                    "ruleId": "hard_stop.fixed_points",
                                    "layer": "risk",
                                    "type": "hardStop",
                                    "enabled": True,
                                    "params": {
                                        "mode": "fixed_points",
                                        "unit": "points",
                                        "value": 4,
                                    },
                                }
                            ],
                            "profit": [],
                        },
                    },
                    "fallbackPolicy": {},
                }
            }
        },
        symbol_override="MNQ",
    )

    await service._register_risk_spec_runtime(deployment=deployment, bundle=bundle)

    payload = risk_client.requests[0]
    effective_spec = service._effective_spec_for_deployment(bundle, deployment)
    assert payload["specHash"] == compute_strategy_spec_hash(effective_spec)
    assert payload["specHash"] != bundle.normalized_spec.spec_hash
    assert payload["exitEngineSpec"]["strategyEESpec"]["runtime"]["timeframe"] == "5m"


@pytest.mark.asyncio
async def test_deployment_update_notifies_risk_to_reload_authoritative_spec_snapshot() -> None:
    risk_client = _FakeRiskClient(permitted=True)
    service = StrategySpecService(repository=_FakeRepository(), risk_client=risk_client)
    bundle = _bundle_with_exit_engine()
    deployment = _deployment_row(symbol_override="MNQ")

    await service._notify_risk_spec_runtime_reload(deployment=deployment, bundle=bundle)

    assert risk_client.reload_requests == [["MNQ"]]


@pytest.mark.asyncio
async def test_attributed_exit_order_extends_entry_cooldown() -> None:
    service = StrategySpecService(repository=_ExitCooldownRepository())
    deployment = _deployment_row(
        runtime_override={"cooldownSeconds": 300},
        runtime_state={},
    )
    now = datetime(2026, 6, 11, 2, 40, 11, tzinfo=timezone.utc)

    block = await service._resolve_attributed_exit_cooldown_block(
        deployment,
        symbol="MNQ",
        now=now,
        cooldown_seconds=300,
    )

    assert block is not None
    cooldown_until, remaining_seconds, detail = block
    assert cooldown_until == datetime(2026, 6, 11, 2, 44, 21, tzinfo=timezone.utc)
    assert remaining_seconds == 250
    assert detail["reason"] == "attributed_exit_cooldown_active"
    assert detail["exitOrderId"] == 101


@pytest.mark.asyncio
async def test_list_deployments_accepts_runtime_projection_model() -> None:
    deployment = _deployment_row()
    service = StrategySpecService(repository=_DeploymentListRepository([deployment]))

    async def _ensure_runtime_projection(current: dict, **_kwargs):
        return StrategySpecDeploymentSummary.model_validate(current)

    async def _get_runtime_log_groups(*_args, **_kwargs):
        raise AssertionError("deployment list should not load runtime log groups")

    service._ensure_runtime_projection = _ensure_runtime_projection  # type: ignore[method-assign]
    service.get_runtime_log_groups = _get_runtime_log_groups  # type: ignore[method-assign]

    response = await service.list_deployments()

    assert len(response.items) == 1
    assert response.items[0].deployment_id == 8
    assert response.items[0].status == "running"
    assert "runtimeLogGroups" not in response.items[0].model_dump(mode="json", by_alias=True)


def test_resolve_workflow_primary_atr_uses_primary_timeframe_feature() -> None:
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-primary-atr",
        name="Primary ATR",
        executionProfile={"symbol": "MNQ", "timeframe": "5m"},
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="bars_5m",
                type="source.market_bars",
                title="5m Bars",
                config={"symbol": "MNQ", "timeframe": "5m"},
            ),
            StrategyStudioWorkflowNode(
                nodeId="features_5m",
                type="feature.indicator_pack",
                title="5m Features",
            ),
            StrategyStudioWorkflowNode(
                nodeId="bars_1h",
                type="source.market_bars",
                title="1h Bars",
                config={"symbol": "MNQ", "timeframe": "1h"},
            ),
            StrategyStudioWorkflowNode(
                nodeId="features_1h",
                type="feature.indicator_pack",
                title="1h Features",
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(
                fromNodeId="bars_5m",
                toNodeId="features_5m",
                toInputKey="bars",
            ),
            StrategyStudioWorkflowEdge(
                fromNodeId="bars_1h",
                toNodeId="features_1h",
                toInputKey="bars",
            ),
        ],
        outputNodeId="features_5m",
    )
    run = StrategyStudioWorkflowRunState(
        runId="run-1",
        workflowId="wf-primary-atr",
        status="completed",
        startedAt="2026-06-08T02:00:00Z",
        nodeRuns=[
            StrategyStudioWorkflowNodeRun(
                nodeId="features_1h",
                nodeType="feature.indicator_pack",
                output={"data": {"latest": {"atr": 166.675}}},
            ),
            StrategyStudioWorkflowNodeRun(
                nodeId="features_5m",
                nodeType="feature.indicator_pack",
                output={"data": {"latest": {"atr": 58.19}}},
            ),
        ],
    )

    assert StrategySpecService._resolve_workflow_primary_atr(workflow, run) == pytest.approx(58.19)


def test_resolve_workflow_primary_atr_prefers_features_input_over_subscription_order() -> None:
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-primary-atr",
        name="Primary ATR",
        executionProfile={"symbol": "MNQ", "timeframe": "1d"},
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="bars_1d",
                type="source.market_bars",
                title="1d Bars",
                config={"symbol": "MNQ", "timeframe": "1d"},
            ),
            StrategyStudioWorkflowNode(
                nodeId="features_1d",
                type="feature.indicator_pack",
                title="1d Features",
            ),
            StrategyStudioWorkflowNode(
                nodeId="bars_5m",
                type="source.market_bars",
                title="5m Bars",
                config={"symbol": "MNQ", "timeframe": "5m"},
            ),
            StrategyStudioWorkflowNode(
                nodeId="features_5m",
                type="feature.indicator_pack",
                title="5m Features",
            ),
            StrategyStudioWorkflowNode(
                nodeId="risk",
                type="risk.trend_guardrails",
                title="Risk",
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(fromNodeId="bars_1d", toNodeId="features_1d", toInputKey="bars"),
            StrategyStudioWorkflowEdge(fromNodeId="bars_5m", toNodeId="features_5m", toInputKey="bars"),
            StrategyStudioWorkflowEdge(fromNodeId="features_5m", toNodeId="risk", toInputKey="features"),
            StrategyStudioWorkflowEdge(fromNodeId="features_1d", toNodeId="risk", toInputKey="trendFeatures"),
        ],
        outputNodeId="risk",
    )
    run = StrategyStudioWorkflowRunState(
        runId="run-1",
        workflowId="wf-primary-atr",
        status="completed",
        startedAt="2026-06-08T02:00:00Z",
        nodeRuns=[
            StrategyStudioWorkflowNodeRun(
                nodeId="features_1d",
                nodeType="feature.indicator_pack",
                output={"data": {"latest": {"atr": 92.735}}},
            ),
            StrategyStudioWorkflowNodeRun(
                nodeId="features_5m",
                nodeType="feature.indicator_pack",
                output={"data": {"latest": {"atr": 11.25}}},
            ),
        ],
    )

    assert StrategySpecService._resolve_workflow_primary_atr(workflow, run) == pytest.approx(11.25)


def test_resolve_workflow_primary_atr_ignores_non_primary_feature() -> None:
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-primary-atr",
        name="Primary ATR",
        executionProfile={"symbol": "MNQ", "timeframe": "5m"},
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="bars_1h",
                type="source.market_bars",
                title="1h Bars",
                config={"symbol": "MNQ", "timeframe": "1h"},
            ),
            StrategyStudioWorkflowNode(
                nodeId="features_1h",
                type="feature.indicator_pack",
                title="1h Features",
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(
                fromNodeId="bars_1h",
                toNodeId="features_1h",
                toInputKey="bars",
            ),
        ],
        outputNodeId="features_1h",
    )
    run = StrategyStudioWorkflowRunState(
        runId="run-1",
        workflowId="wf-primary-atr",
        status="completed",
        startedAt="2026-06-08T02:00:00Z",
        nodeRuns=[
            StrategyStudioWorkflowNodeRun(
                nodeId="features_1h",
                nodeType="feature.indicator_pack",
                output={"data": {"latest": {"atr": 166.675}}},
            ),
        ],
    )

    assert StrategySpecService._resolve_workflow_primary_atr(workflow, run) is None


def test_resolve_workflow_risk_atr_uses_exit_engine_timeframe() -> None:
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-risk-atr",
        name="Risk ATR",
        executionProfile={"symbol": "MNQ", "timeframe": "1d"},
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="bars_1d",
                type="source.market_bars",
                title="1d Bars",
                config={"symbol": "MNQ", "timeframe": "1d"},
            ),
            StrategyStudioWorkflowNode(
                nodeId="features_1d",
                type="feature.indicator_pack",
                title="1d Features",
            ),
            StrategyStudioWorkflowNode(
                nodeId="bars_5m",
                type="source.market_bars",
                title="5m Bars",
                config={"symbol": "MNQ", "timeframe": "5m"},
            ),
            StrategyStudioWorkflowNode(
                nodeId="features_5m",
                type="feature.indicator_pack",
                title="5m Features",
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(fromNodeId="bars_1d", toNodeId="features_1d", toInputKey="bars"),
            StrategyStudioWorkflowEdge(fromNodeId="bars_5m", toNodeId="features_5m", toInputKey="bars"),
        ],
        outputNodeId="features_1d",
    )
    run = StrategyStudioWorkflowRunState(
        runId="run-1",
        workflowId="wf-risk-atr",
        status="completed",
        startedAt="2026-06-09T09:15:00Z",
        nodeRuns=[
            StrategyStudioWorkflowNodeRun(
                nodeId="features_1d",
                nodeType="feature.indicator_pack",
                output={"data": {"latest": {"atr": 119.1312531746975}}},
            ),
            StrategyStudioWorkflowNodeRun(
                nodeId="features_5m",
                nodeType="feature.indicator_pack",
                output={"data": {"latest": {"atr": 18.75}}},
            ),
        ],
    )
    effective_spec = {
        "exitEngineSpec": {
            "strategyEESpec": {
                "runtime": {
                    "timeframe": "5m",
                },
            },
        },
    }

    assert StrategySpecService._resolve_workflow_risk_atr(
        workflow,
        run,
        effective_spec,
    ) == pytest.approx(18.75)


def test_resolve_workflow_risk_atr_uses_hard_stop_atr_timeframe() -> None:
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-risk-atr-rule-timeframe",
        name="Risk ATR Rule Timeframe",
        executionProfile={"symbol": "MNQ", "timeframe": "1d"},
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="bars_1d",
                type="source.market_bars",
                title="1d Bars",
                config={"symbol": "MNQ", "timeframe": "1d"},
            ),
            StrategyStudioWorkflowNode(
                nodeId="features_1d",
                type="feature.indicator_pack",
                title="1d Features",
            ),
            StrategyStudioWorkflowNode(
                nodeId="bars_5m",
                type="source.market_bars",
                title="5m Bars",
                config={"symbol": "MNQ", "timeframe": "5m"},
            ),
            StrategyStudioWorkflowNode(
                nodeId="features_5m",
                type="feature.indicator_pack",
                title="5m Features",
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(fromNodeId="bars_1d", toNodeId="features_1d", toInputKey="bars"),
            StrategyStudioWorkflowEdge(fromNodeId="bars_5m", toNodeId="features_5m", toInputKey="bars"),
        ],
        outputNodeId="features_1d",
    )
    run = StrategyStudioWorkflowRunState(
        runId="run-1",
        workflowId="wf-risk-atr-rule-timeframe",
        status="completed",
        startedAt="2026-06-10T00:22:06Z",
        nodeRuns=[
            StrategyStudioWorkflowNodeRun(
                nodeId="features_1d",
                nodeType="feature.indicator_pack",
                output={"data": {"latest": {"atr": 161.4495}}},
            ),
            StrategyStudioWorkflowNodeRun(
                nodeId="features_5m",
                nodeType="feature.indicator_pack",
                output={"data": {"latest": {"atr": 7.5}}},
            ),
        ],
    )
    effective_spec = {
        "exitEngineSpec": {
            "strategyEESpec": {
                "layers": {
                    "risk": [
                        {
                            "ruleId": "hard_stop.atr_multiple",
                            "type": "hardStop",
                            "enabled": True,
                            "params": {
                                "mode": "atr_multiple",
                                "unit": "atr",
                                "value": 2,
                                "atrTimeframe": "5m",
                            },
                        }
                    ],
                },
            },
        },
    }

    assert StrategySpecService._resolve_workflow_risk_atr(
        workflow,
        run,
        effective_spec,
    ) == pytest.approx(7.5)


def test_resolve_workflow_risk_atr_requires_explicit_timeframe_for_atr_rule() -> None:
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-risk-atr-no-timeframe",
        name="Risk ATR No Timeframe",
        executionProfile={"symbol": "MNQ", "timeframe": "1d"},
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="bars_1d",
                type="source.market_bars",
                title="1d Bars",
                config={"symbol": "MNQ", "timeframe": "1d"},
            ),
            StrategyStudioWorkflowNode(
                nodeId="features_1d",
                type="feature.indicator_pack",
                title="1d Features",
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(fromNodeId="bars_1d", toNodeId="features_1d", toInputKey="bars"),
        ],
        outputNodeId="features_1d",
    )
    run = StrategyStudioWorkflowRunState(
        runId="run-1",
        workflowId="wf-risk-atr-no-timeframe",
        status="completed",
        startedAt="2026-06-10T00:22:06Z",
        nodeRuns=[
            StrategyStudioWorkflowNodeRun(
                nodeId="features_1d",
                nodeType="feature.indicator_pack",
                output={"data": {"latest": {"atr": 161.4495}}},
            ),
        ],
    )
    effective_spec = {
        "exitEngineSpec": {
            "strategyEESpec": {
                "layers": {
                    "risk": [
                        {
                            "ruleId": "hard_stop.atr_multiple",
                            "type": "hardStop",
                            "enabled": True,
                            "params": {"mode": "atr_multiple", "unit": "atr", "value": 2},
                        }
                    ],
                },
            },
        },
    }

    assert StrategySpecService._resolve_workflow_risk_atr(workflow, run, effective_spec) is None


def test_resolve_workflow_risk_atr_does_not_fallback_to_wrong_timeframe() -> None:
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-risk-atr-missing",
        name="Risk ATR Missing",
        executionProfile={"symbol": "MNQ", "timeframe": "1d"},
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="bars_1d",
                type="source.market_bars",
                title="1d Bars",
                config={"symbol": "MNQ", "timeframe": "1d"},
            ),
            StrategyStudioWorkflowNode(
                nodeId="features_1d",
                type="feature.indicator_pack",
                title="1d Features",
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(fromNodeId="bars_1d", toNodeId="features_1d", toInputKey="bars"),
        ],
        outputNodeId="features_1d",
    )
    run = StrategyStudioWorkflowRunState(
        runId="run-1",
        workflowId="wf-risk-atr-missing",
        status="completed",
        startedAt="2026-06-09T09:15:00Z",
        nodeRuns=[
            StrategyStudioWorkflowNodeRun(
                nodeId="features_1d",
                nodeType="feature.indicator_pack",
                output={"data": {"latest": {"atr": 119.1312531746975}}},
            ),
        ],
    )
    effective_spec = {
        "exitEngineSpec": {
            "strategyEESpec": {
                "runtime": {
                    "timeframe": "5m",
                },
            },
        },
    }

    assert StrategySpecService._resolve_workflow_risk_atr(workflow, run, effective_spec) is None


def test_market_data_snapshot_alias_requires_matching_bar_timeframe() -> None:
    binding = {
        "subscriptionId": "MNQ|bar_1d",
        "symbol": "MNQ",
        "stream": "bars",
        "timeframe": "1d",
    }

    assert (
        StrategySpecService._market_data_snapshot_for_binding(
            binding,
            snapshots={
                "MNQ": {
                    "subscription_id": "MNQ",
                    "symbol": "MNQ",
                    "timeframe": "bar_5m",
                    "enable_bars": True,
                }
            },
        )
        is None
    )


class _RuntimeTriggerRepository(_FakeRepository):
    def __init__(self, deployment: dict) -> None:
        super().__init__()
        self.deployment = deployment

    async def get_deployment(self, deployment_id: int):
        if int(self.deployment["deployment_id"]) != int(deployment_id):
            return None
        return self.deployment

    async def update_deployment_runtime(
        self,
        deployment_id: int,
        *,
        status=None,
        run_id=None,
        runtime_state=None,
        subscription_bindings=None,
        heartbeat_at=None,
    ):
        if int(self.deployment["deployment_id"]) != int(deployment_id):
            return None
        if status is not None:
            self.deployment["status"] = status
        if run_id is not None:
            self.deployment["run_id"] = run_id
        if runtime_state is not None:
            self.deployment["runtime_state"] = runtime_state
        if subscription_bindings is not None:
            self.deployment["subscription_bindings"] = subscription_bindings
        if heartbeat_at is not None:
            self.deployment["last_heartbeat_at"] = heartbeat_at.isoformat()
        return self.deployment

    async def list_orders_for_spec(self, **_kwargs):
        return []

    async def list_runtime_events(self, **_kwargs):
        return await super().list_runtime_events(**_kwargs)


class _HistoryBarCache:
    def __init__(self, bars: list[dict]) -> None:
        self.bars = bars

    async def read_bars(self, **_kwargs):
        limit = _kwargs.get("limit")
        if limit is not None:
            return self.bars[-int(limit) :]
        return list(self.bars)


@pytest.mark.asyncio
async def test_pending_bar_triggers_use_latest_closed_bar_only() -> None:
    deployment = {
        "deployment_id": 8,
        "package_id": 7,
        "version_id": 31,
        "status": "running",
        "runtime_state": {
            "lastProcessedBarTimestamps": {
                "MNQ|bar_5m": "2026-07-01T09:15:00+00:00",
            },
            # A previous evaluation failed while another timeframe was still
            # warming. Attempts are diagnostic, not completion cursors.
            "lastAttemptedBarTimestamps": {
                "MNQ|bar_5m": "2026-07-01T09:25:00+00:00",
            },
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
    service = StrategySpecService(repository=_RuntimeTriggerRepository(deployment))
    service._history_bar_cache = _HistoryBarCache(  # type: ignore[assignment]
        [
            {
                "timestamp": "2026-07-01T08:55:00+00:00",
                "start": "2026-07-01T08:55:00+00:00",
                "end": "2026-07-01T09:00:00+00:00",
                "is_closed": True,
            },
            {
                "timestamp": "2026-07-01T09:15:00+00:00",
                "start": "2026-07-01T09:15:00+00:00",
                "end": "2026-07-01T09:20:00+00:00",
                "is_closed": True,
            },
            {
                "timestamp": "2026-07-01T09:20:00+00:00",
                "start": "2026-07-01T09:20:00+00:00",
                "end": "2026-07-01T09:25:00+00:00",
                "is_closed": True,
            },
        ]
    )

    triggers = await service._resolve_pending_bar_triggers(  # noqa: SLF001
        deployment=deployment,
        bundle=SimpleNamespace(),
    )

    assert [item["barEnd"] for item in triggers or []] == ["2026-07-01T09:25:00+00:00"]


class _StartDeploymentRepository(_RuntimeTriggerRepository):
    async def get_version_bundle(self, version_id: int):
        # Start now checks execution capability before changing persisted status.
        return _bundle_with_exit_engine()

    async def start_deployment_if_current(
        self,
        deployment_id: int,
        *,
        expected_version_id: int,
        expected_deployment_version: int,
        expected_status: str,
        started_at: datetime,
    ) -> bool:
        identity = (deployment_id, expected_version_id, expected_deployment_version, expected_status)
        current = tuple(
            self.deployment[key] for key in ("deployment_id", "version_id", "deployment_version", "status")
        )
        if identity != current:
            return False
        self.deployment.update(status="running", started_at=started_at.isoformat())
        return True


class _ResumeRepository(_FakeRepository):
    def __init__(self, deployments: list[dict]) -> None:
        super().__init__()
        self.deployments = deployments
        self.status_updates: list[tuple[int, str]] = []

    async def list_deployments(self):
        return list(self.deployments)

    async def update_deployment_status(self, deployment_id: int, *, status: str):
        self.status_updates.append((deployment_id, status))
        for deployment in self.deployments:
            if int(deployment["deployment_id"]) == int(deployment_id):
                deployment["status"] = status
                return deployment
        return None


class _FakeMarketDataClient:
    def __init__(self, latest_by_subscription: dict[str, datetime | None]) -> None:
        self.latest_by_subscription = latest_by_subscription
        self.calls: list[tuple[str, str | None]] = []

    async def fetch_latest_bar(self, symbol: str, *, subscription_id: str | None = None, force_refresh: bool = False):
        self.calls.append((symbol, subscription_id))
        return SimpleNamespace(
            timestamp=self.latest_by_subscription.get(str(subscription_id or "")),
            symbol=symbol,
            subscription_id=subscription_id,
            force_refresh=force_refresh,
        )

    async def fetch_historical(self, **_kwargs):
        return SimpleNamespace(items=[])


class _RefreshingLatestBarMarketDataClient(_FakeMarketDataClient):
    def __init__(
        self,
        latest_by_subscription: dict[str, datetime | None],
        refreshed_by_subscription: dict[str, datetime | None],
    ) -> None:
        super().__init__(latest_by_subscription)
        self.refreshed_by_subscription = refreshed_by_subscription
        self.force_refresh_calls: list[tuple[str, str | None]] = []

    async def fetch_latest_bar(self, symbol: str, *, subscription_id: str | None = None, force_refresh: bool = False):
        if force_refresh:
            self.force_refresh_calls.append((symbol, subscription_id))
            return SimpleNamespace(
                timestamp=self.refreshed_by_subscription.get(str(subscription_id or "")),
                symbol=symbol,
                subscription_id=subscription_id,
                force_refresh=force_refresh,
            )
        return await super().fetch_latest_bar(
            symbol,
            subscription_id=subscription_id,
            force_refresh=force_refresh,
        )


class _FakeRedisClient:
    def __init__(self, lists: dict[str, list[dict[str, object]]] | None = None) -> None:
        self.lists = lists or {}

    async def lrange(self, key: str, start: int, end: int):
        values = [serialize_message(item) for item in self.lists.get(key, [])]
        if end == -1:
            stop = None
        else:
            stop = end + 1
        return values[start:stop]

    async def llen(self, key: str):
        return len(self.lists.get(key, []))

    async def expire(self, _key: str, _seconds: int):
        return True


class _FakeRedisManager:
    def __init__(self, lists: dict[str, list[dict[str, object]]] | None = None) -> None:
        self.client = _FakeRedisClient(lists)

    async def get_client(self):
        return self.client


class _SlowRedisManager:
    async def get_client(self):
        await asyncio.sleep(0.05)
        return _FakeRedisClient()


class _BrokenRedisManager:
    async def get_client(self):
        raise RuntimeError("boom")


class _SubscriptionSnapshotClient:
    def __init__(self, snapshots: list[dict]) -> None:
        self.snapshots = snapshots

    async def list_subscriptions(self, *, include_historical: bool = True, **kwargs):
        self.include_historical = include_historical
        self.list_kwargs = dict(kwargs)
        return [
            SimpleNamespace(model_dump=lambda mode="python", payload=payload, exclude_none=True: payload)
            for payload in self.snapshots
        ]


class _LatestPriceContractClient:
    def __init__(self, payload: dict) -> None:
        self.payload = payload
        self.symbols: list[str] = []

    async def fetch_latest_price(self, symbol: str, **_kwargs):
        self.symbols.append(symbol)
        return SimpleNamespace(model_dump=lambda mode="python": self.payload)


class _SubscriptionIdentityClient:
    def __init__(self, snapshots: list[dict], *, latest_price_error: Exception | None = None) -> None:
        self.snapshots = snapshots
        self.latest_price_error = latest_price_error
        self.symbols: list[str] = []
        self.list_kwargs: dict | None = None

    async def list_subscriptions(self, *, include_historical: bool = True, **kwargs):
        self.include_historical = include_historical
        self.list_kwargs = dict(kwargs)
        return [
            SimpleNamespace(model_dump=lambda mode="python", exclude_none=True, payload=payload: payload)
            for payload in self.snapshots
        ]

    async def fetch_latest_price(self, symbol: str, **_kwargs):
        self.symbols.append(symbol)
        if self.latest_price_error is not None:
            raise self.latest_price_error
        return SimpleNamespace(model_dump=lambda mode="python": {})


class _RecoveringSubscriptionClient:
    def __init__(self) -> None:
        self.include_historical: bool | None = None
        self.started: list[object] = []
        self.snapshots: list[dict] = []

    async def list_subscriptions(self, *, include_historical: bool = True, **kwargs):
        self.include_historical = include_historical
        self.list_kwargs = dict(kwargs)
        return [
            SimpleNamespace(model_dump=lambda mode="python", payload=payload, exclude_none=True: payload)
            for payload in self.snapshots
        ]

    async def start_subscription(self, request):
        self.started.append(request)
        now = datetime.now(timezone.utc).isoformat()
        self.snapshots = [
            {
                "subscription_id": "MNQ|bar_5m",
                "symbol": "MNQ",
                "bar_subscribers": [
                    {
                        "owner_id": "spec-deployment:41",
                        "source": "strategy_spec_runtime",
                        "stream": "bars",
                        "timeframe": "5m",
                        "subscribed_at": now,
                        "pushed_at": now,
                    }
                ],
            }
        ]
        subscriber = SimpleNamespace(model_dump=lambda mode="json": self.snapshots[0]["bar_subscribers"][0])
        return SimpleNamespace(
            subscription_id="MNQ|bar_5m",
            status="attached",
            subscribers=[subscriber],
            bar_subscribers=[subscriber],
            ticker_subscribers=[],
            latest_price_subscribers=[],
            dom_subscribers=[],
            historical_bars=[],
        )


class _CachedHistorySubscriptionClient(_SubscriptionSnapshotClient):
    def __init__(self, snapshots: list[dict]) -> None:
        super().__init__(snapshots)
        self.historical_calls: list[dict[str, object]] = []

    async def fetch_historical(self, **kwargs):
        self.historical_calls.append(dict(kwargs))
        return SimpleNamespace(
            items=[
                SimpleNamespace(timestamp=datetime(2026, 6, 1, 0, 0, tzinfo=timezone.utc)),
                SimpleNamespace(timestamp=datetime(2026, 6, 1, 0, 5, tzinfo=timezone.utc)),
            ]
        )


class _UnavailableSubscriptionSnapshotClient:
    def __init__(self) -> None:
        self.started: list[object] = []
        self.historical_calls: list[dict[str, object]] = []

    async def list_subscriptions(self, *, include_historical: bool = True, **kwargs):
        self.list_kwargs = dict(kwargs)
        raise asyncio.TimeoutError()

    async def fetch_historical(self, **kwargs):
        self.historical_calls.append(dict(kwargs))
        return SimpleNamespace(items=[])

    async def start_subscription(self, request):
        self.started.append(request)
        return SimpleNamespace(
            subscription_id=request.subscription_id,
            status="attached",
            subscribers=[],
            bar_subscribers=[],
            ticker_subscribers=[],
            latest_price_subscribers=[],
            dom_subscribers=[],
            historical_bars=[],
        )


class _FailingSubscriptionRecoveryClient(_SubscriptionSnapshotClient):
    def __init__(self) -> None:
        super().__init__([])
        self.started: list[object] = []

    async def start_subscription(self, request):
        self.started.append(request)
        raise RuntimeError("missing timeframe rejected")


def _bundle_stub() -> SimpleNamespace:
    return SimpleNamespace(
        normalized_spec=SimpleNamespace(
            risk_management_spec=SimpleNamespace(strategy_rules=[]),
        )
    )


def test_daily_trade_limit_rule_resolver_ignores_disabled_rules() -> None:
    effective_spec = SimpleNamespace(
        risk_management_spec=SimpleNamespace(
            rules={
                "preEntry": [
                    {
                        "ruleId": "daily_trade_limit.default",
                        "type": "daily_trade_limit",
                        "enabled": False,
                        "params": {"maxTradesPerDay": 5},
                    }
                ]
            }
        )
    )

    assert StrategySpecService._resolve_daily_trade_limit_rule(effective_spec) is None


def test_entry_cooldown_block_uses_shared_runtime_rule() -> None:
    service = StrategySpecService(repository=_FakeRepository())
    now = datetime(2026, 6, 11, 2, 40, 11, tzinfo=timezone.utc)
    deployment = _deployment_row(
        runtime_state={
            "entryCooldowns": {
                "MNQ": {
                    "startedAt": "2026-06-11T02:39:21+00:00",
                    "until": "2026-06-11T02:44:21+00:00",
                    "seconds": 300,
                }
            }
        }
    )

    block = service._resolve_entry_cooldown_block(  # noqa: SLF001
        deployment,
        symbol="MNQ",
        now=now,
        cooldown_seconds=300,
    )

    assert block is not None
    cooldown_until, remaining_seconds = block
    assert cooldown_until == datetime(2026, 6, 11, 2, 44, 21, tzinfo=timezone.utc)
    assert remaining_seconds == 250
    assert (
        service._resolve_entry_cooldown_block(  # noqa: SLF001
            deployment,
            symbol="MNQ",
            now=datetime(2026, 6, 11, 2, 44, 22, tzinfo=timezone.utc),
            cooldown_seconds=300,
        )
        is None
    )


@pytest.mark.asyncio
async def test_daily_trade_limit_uses_shared_runtime_risk_rule() -> None:
    repository = _FakeRepository()
    repository.entry_order_count = 5
    service = StrategySpecService(repository=repository)
    effective_spec = SimpleNamespace(
        risk_management_spec=SimpleNamespace(
            rules={
                "preEntry": [
                    {
                        "ruleId": "daily_trade_limit.default",
                        "type": "daily_trade_limit",
                        "enabled": True,
                        "params": {"maxTradesPerDay": 5},
                    }
                ]
            }
        )
    )

    result = await service._evaluate_daily_trade_limit(  # noqa: SLF001
        deployment={
            "deployment_id": 8,
            "package_id": 7,
            "version_id": 17,
        },
        effective_spec=effective_spec,
    )

    assert result is not None
    assert result["blocked"] is True
    assert result["currentTrades"] == 5
    assert result["maxTradesPerDay"] == 5
    assert result["ruleResult"]["decision"] == "block"
    assert result["ruleResult"]["metrics"]["currentTradesForDay"] == 5


@pytest.mark.asyncio
async def test_max_completed_trades_counts_closed_round_trips_for_deployment() -> None:
    repository = _FakeRepository()
    repository.completed_trade_count = 1
    service = StrategySpecService(repository=repository)

    result = await service._evaluate_max_completed_trades(  # noqa: SLF001
        deployment={
            "deployment_id": 8,
            "package_id": 7,
            "version_id": 17,
            "runtime_override": {
                "maxCompletedTrades": 1,
                "_screenerSource": {"source": "manual-result-selection"},
            },
        }
    )

    assert result == {
        "ruleId": "max_completed_trades",
        "currentCompletedTrades": 1,
        "maxCompletedTrades": 1,
        "blocked": True,
        "reason": "maximum completed trades reached: 1 >= 1",
    }


def test_runtime_quantity_uses_explicit_deployment_quantity_over_signal_sizing() -> None:
    service = StrategySpecService(repository=_FakeRepository())
    deployment = {
        "runtime_override": {
            "quantity": 1000,
            "_screenerSource": {"source": "manual-result-selection"},
        }
    }

    assert service._resolve_runtime_quantity(  # noqa: SLF001
        deployment,
        {"effectiveQuantity": 25, "quantityMultiplier": 0.5},
    ) == 1000


def test_pretrade_risk_distance_uses_effective_fixed_stop_when_signal_omits_stop() -> None:
    bundle = _bundle_with_exit_engine()

    assert StrategySpecService._resolve_pretrade_risk_distance(
        {"price": 100},
        bundle.normalized_spec,
        3.5,
    ) == pytest.approx(4.0)


def test_pretrade_risk_distance_keeps_signal_value_authoritative() -> None:
    bundle = _bundle_with_exit_engine()

    assert StrategySpecService._resolve_pretrade_risk_distance(
        {"riskDistance": 2.5},
        bundle.normalized_spec,
        3.5,
    ) == pytest.approx(2.5)


def test_screener_quantity_overrides_order_and_symbol_position_risk_limits() -> None:
    service = StrategySpecService(repository=_FakeRepository())
    bundle = _bundle_with_exit_engine()
    spec_payload = bundle.normalized_spec.model_dump(
        by_alias=True,
        exclude_none=True,
        mode="json",
    )
    spec_payload["riskManagementSpec"] = {
        "schemaVersion": "risk.v2",
        "riskSpecId": "risk.screener",
        "enabled": True,
        "rules": {
            "order": [
                {
                    "ruleId": "max-order",
                    "type": "max_order_quantity",
                    "enabled": True,
                    "params": {"maxQuantity": 1},
                }
            ],
            "position": [
                {
                    "ruleId": "max-symbol",
                    "type": "max_symbol_position",
                    "enabled": True,
                    "params": {"maxSymbolPosition": 100},
                }
            ],
        },
    }
    bundle = bundle.model_copy(
        update={"normalized_spec": StrategySpecDocument.model_validate(spec_payload)}
    )

    effective = service._effective_spec_for_deployment(
        bundle,
        _deployment_row(
            runtime_override={
                "quantity": 1000,
                "_screenerSource": {"source": "manual-result-selection"},
            }
        ),
    )
    rules = effective.risk_management_spec.model_dump(
        by_alias=True, exclude_none=True, mode="json"
    )["rules"]

    assert rules["order"][0]["params"]["maxQuantity"] == 1000
    assert rules["position"][0]["params"]["maxSymbolPosition"] == 1000


def test_non_screener_quantity_does_not_change_risk_limits() -> None:
    service = StrategySpecService(repository=_FakeRepository())
    bundle = _bundle_with_exit_engine()
    spec_payload = bundle.normalized_spec.model_dump(
        by_alias=True, exclude_none=True, mode="json"
    )
    spec_payload["riskManagementSpec"] = {
        "schemaVersion": "risk.v2",
        "riskSpecId": "risk.studio",
        "enabled": True,
        "rules": {
            "position": [{
                "ruleId": "max-symbol",
                "type": "max_symbol_position",
                "enabled": True,
                "params": {"maxSymbolPosition": 100},
            }],
        },
    }
    bundle = bundle.model_copy(
        update={"normalized_spec": StrategySpecDocument.model_validate(spec_payload)}
    )

    effective = service._effective_spec_for_deployment(
        bundle,
        _deployment_row(runtime_override={"quantity": 1000}),
    )

    rules = effective.risk_management_spec.model_dump(
        by_alias=True, exclude_none=True, mode="json"
    )["rules"]
    assert rules["position"][0]["params"]["maxSymbolPosition"] == 100


def test_shared_close_pnl_is_calculated_from_entry_prices() -> None:
    order = {
        "orderId": 193,
        "symbol": "MNQ",
        "avgFillPrice": 150,
        "realizedPnl": 300.0,
        "unrealizedPnl": 0.0,
        "commission": 3.0,
        "entryOrderLinks": [
            {"order_id": "1", "strategy_id": "spec-deployment:15", "quantity": 1},
            {"order_id": "2", "strategy_id": "spec-deployment:17", "quantity": 2},
        ],
        "metadata": {},
    }

    entries = {
        "1": {"side": "BUY", "avg_fill_price": 100},
        "2": {"side": "BUY", "avg_fill_price": 100},
    }
    deployment_15 = StrategySpecService._allocate_order_to_performance_owners(
        order, {"spec-deployment:15"}, entries
    )
    deployment_17 = StrategySpecService._allocate_order_to_performance_owners(
        order, {"spec-deployment:17"}, entries
    )
    package = StrategySpecService._allocate_order_to_performance_owners(
        order, {"spec-deployment:15", "spec-deployment:17"}, entries
    )

    assert deployment_15 is not None
    assert deployment_17 is not None
    assert package is not None
    assert deployment_15["realizedPnl"] == pytest.approx(100.0)
    assert deployment_17["realizedPnl"] == pytest.approx(200.0)
    assert deployment_15["commission"] == pytest.approx(1.0)
    assert deployment_17["commission"] == pytest.approx(2.0)
    assert package["realizedPnl"] == pytest.approx(300.0)


@pytest.mark.asyncio
async def test_version_editable_resolver_changes_parameters_without_rule_selection() -> None:
    bundle = _bundle_with_exit_engine()
    spec_payload = bundle.normalized_spec.model_dump(
        by_alias=True, exclude_none=True, mode="json"
    )
    spec_payload["exitEngineSpec"]["strategyEESpec"]["arbitration"] = {
        "profitLayerMayOnlyTightenRisk": True
    }
    bundle = bundle.model_copy(
        update={"normalized_spec": StrategySpecDocument.model_validate(spec_payload)}
    )

    class _VersionRepository(_FakeRepository):
        async def get_version_bundle(self, version_id: int):
            assert version_id == 7
            return bundle

    service = StrategySpecService(repository=_VersionRepository())
    editable = await service.get_version_risk_ee_editable(7)
    editable.ee.hard_stop_value = 6

    resolved = await service.resolve_version_risk_ee_editable(7, editable)
    ee = resolved.exit_engine_spec

    assert ee is not None
    risk_rules = ee["strategyEESpec"]["layers"]["risk"]
    assert [rule["ruleId"] for rule in risk_rules] == ["hard_stop.fixed_points"]
    assert risk_rules[0]["params"]["value"] == 6


def test_runtime_quantity_allows_signal_sizing_without_deployment_quantity() -> None:
    service = StrategySpecService(repository=_FakeRepository())

    assert service._resolve_runtime_quantity(  # noqa: SLF001
        {"runtime_override": {}},
        {"effectiveQuantity": 25},
    ) == 25


def test_spec_runtime_quantity_keeps_strategy_signal_sizing_semantics() -> None:
    service = StrategySpecService(repository=_FakeRepository())

    assert service._resolve_runtime_quantity(  # noqa: SLF001
        {"runtime_override": {"quantity": 1000}},
        {"effectiveQuantity": 25, "quantityMultiplier": 0.5},
    ) == 25


def test_spec_runtime_ignores_screener_completed_trade_limit() -> None:
    service = StrategySpecService(repository=_FakeRepository())

    assert service._resolve_max_completed_trades(  # noqa: SLF001
        {"runtime_override": {"maxCompletedTrades": 1}}
    ) is None


@pytest.mark.asyncio
async def test_spec_runtime_is_never_stopped_by_screener_trade_limit() -> None:
    service = StrategySpecService(repository=_FakeRepository())
    service.stop_deployment = AsyncMock()

    stopped = await service._stop_deployment_if_completed_trade_limit_reached(  # noqa: SLF001
        {
            "deployment_id": 8,
            "runtime_override": {"maxCompletedTrades": 1},
        },
        evaluation={"blocked": True},
    )

    assert stopped is False
    service.stop_deployment.assert_not_awaited()


@pytest.mark.parametrize(
    ("symbol", "runtime_override"),
    [
        (None, {"quantity": 1000, "maxCompletedTrades": 1}),
        ("TNON", {"maxCompletedTrades": 1}),
        ("TNON", {"quantity": 0, "maxCompletedTrades": 1}),
        ("TNON", {"quantity": 1000, "maxCompletedTrades": 0}),
        ("TNON", {"quantity": 1000, "maxCompletedTrades": 1.5}),
    ],
)
def test_manual_screener_trade_requires_symbol_quantity_and_integer_trade_limit(
    symbol: str | None,
    runtime_override: dict[str, object],
) -> None:
    with pytest.raises(ValueError, match="screeners_trade_parameters_invalid"):
        StrategySpecService._validate_manual_screener_trade_parameters(  # noqa: SLF001
            symbol=symbol,
            runtime_override=runtime_override,
        )


def test_manual_screener_trade_accepts_required_parameters() -> None:
    StrategySpecService._validate_manual_screener_trade_parameters(  # noqa: SLF001
        symbol="TNON",
        runtime_override={"quantity": 1000, "maxCompletedTrades": 1},
    )


@pytest.mark.asyncio
async def test_completed_trade_limit_stops_running_deployment() -> None:
    repository = _FakeRepository()
    repository.completed_trade_count = 1
    repository.get_deployment = AsyncMock(
        return_value={
            "deployment_id": 8,
            "package_id": 7,
            "version_id": 17,
            "status": "running",
            "run_id": "spec-deployment-8",
            "runtime_override": {
                "maxCompletedTrades": 1,
                "_screenerSource": {"source": "manual-result-selection"},
            },
        }
    )
    service = StrategySpecService(repository=repository)
    service.stop_deployment = AsyncMock()

    stopped = await service._stop_deployment_if_completed_trade_limit_reached(  # noqa: SLF001
        await repository.get_deployment(8)
    )

    assert stopped is True
    service.stop_deployment.assert_awaited_once_with(8)
    assert repository.events[-1]["event_name"] == (
        "strategy_spec.deployment.completed_trade_limit_reached"
    )


@pytest.mark.asyncio
async def test_runtime_task_can_stop_itself_without_awaiting_itself() -> None:
    service = StrategySpecService(repository=_FakeRepository())
    current_task = asyncio.current_task()
    assert current_task is not None
    service._deployment_tasks[8] = current_task  # noqa: SLF001

    await service._cancel_runtime_task(8)  # noqa: SLF001

    assert 8 not in service._deployment_tasks  # noqa: SLF001


@pytest.mark.asyncio
async def test_reconciled_exit_closes_one_trade_and_stops_at_limit() -> None:
    repository = _FakeRepository()
    repository.completed_trade_count = 1
    repository.get_deployment = AsyncMock(
        return_value={
            "deployment_id": 8,
            "package_id": 7,
            "version_id": 17,
            "status": "running",
            "runtime_override": {
                "maxCompletedTrades": 1,
                "_screenerSource": {"source": "manual-result-selection"},
            },
        }
    )
    service = StrategySpecService(repository=repository)
    service.stop_deployment = AsyncMock()

    await service._reconcile_position_group_order_fill(  # noqa: SLF001
        {
            "position_group_id": 5,
            "deployment_id": 8,
            "status": "open",
            "net_quantity": 1000,
            "entry_order_id": 101,
            "metadata": {},
        },
        {
            "orderId": 102,
            "filledQuantity": 1000,
            "intentType": "EXIT",
            "positionEffect": "CLOSE",
            "status": "filled",
        },
    )

    assert repository.position_snapshots[-1]["status"] == "closed"
    assert repository.position_snapshots[-1]["exit_order_id"] == 102
    assert repository.position_snapshots[-1]["close_group"] is True
    service.stop_deployment.assert_awaited_once_with(8)


@pytest.mark.asyncio
async def test_new_entry_cycle_gets_a_new_position_group_after_close() -> None:
    repository = _FakeRepository()
    repository.get_active_position_group_for_deployment_symbol = AsyncMock(return_value=None)
    repository.get_position_group_by_key = AsyncMock(
        return_value={"position_group_id": 5, "status": "closed", "version_id": 17}
    )
    repository.create_position_group = AsyncMock(
        return_value={"position_group_id": 6, "status": "pending"}
    )
    service = StrategySpecService(repository=repository)

    group = await service._ensure_position_group(  # noqa: SLF001
        {
            "deployment_id": 8,
            "package_id": 7,
            "version_id": 17,
            "runtime_override": {
                "_screenerSource": {"source": "manual-result-selection"}
            },
        },
        symbol="TNON",
        signal_node_id="signal-node",
    )

    assert group["position_group_id"] == 6
    create_kwargs = repository.create_position_group.await_args.kwargs
    assert create_kwargs["group_key"].startswith("spec:8:TNON:trade:")
    assert create_kwargs["deployment_id"] == 8


@pytest.mark.asyncio
async def test_spec_runtime_keeps_existing_position_group_behavior() -> None:
    repository = _FakeRepository()
    closed_group = {"position_group_id": 5, "status": "closed", "version_id": 17}
    repository.get_active_position_group_for_deployment_symbol = AsyncMock()
    repository.get_position_group_by_key = AsyncMock(return_value=closed_group)
    repository.create_position_group = AsyncMock()
    service = StrategySpecService(repository=repository)

    group = await service._ensure_position_group(  # noqa: SLF001
        {
            "deployment_id": 8,
            "package_id": 7,
            "version_id": 17,
            "runtime_override": {},
        },
        symbol="TNON",
        signal_node_id="signal-node",
    )

    assert group == closed_group
    repository.get_active_position_group_for_deployment_symbol.assert_not_awaited()
    repository.create_position_group.assert_not_awaited()


@pytest.mark.asyncio
async def test_version_cutover_allocates_a_distinct_group_from_the_previous_version() -> None:
    repository = _FakeRepository()
    old_group = {"position_group_id": 5, "status": "closed", "version_id": 16}
    new_group = {"position_group_id": 6, "status": "open", "version_id": 17}
    repository.get_position_group_by_key = AsyncMock(side_effect=[old_group, None, old_group, new_group])
    repository.create_position_group = AsyncMock(return_value=new_group)
    service = StrategySpecService(repository=repository)
    deployment = {"deployment_id": 8, "package_id": 7, "version_id": 17, "runtime_override": {}}

    for _ in range(2):
        assert await service._ensure_position_group(deployment, symbol="TNON", signal_node_id="entry") == new_group

    repository.create_position_group.assert_awaited_once()
    args = repository.create_position_group.await_args.kwargs
    assert args["version_id"] == 17 and args["group_key"] != "spec:8:TNON"
    assert repository.get_position_group_by_key.await_args.args == (args["group_key"],)


@pytest.mark.asyncio
async def test_load_cached_history_snapshot_reads_summary_for_day_lookback() -> None:
    cache_key = history_cache_bar_key("NVDA", "bar_1m")
    manager = _FakeRedisManager({
        cache_key: [
            {"timestamp": "2026-09-29T19:59:00+00:00", "open": 1, "high": 2, "low": 1, "close": 2, "volume": 1},
            {"timestamp": "2026-09-29T20:00:00+00:00", "open": 2, "high": 3, "low": 2, "close": 3, "volume": 1},
        ]
    })
    service = StrategySpecService(redis_manager=manager)  # type: ignore[arg-type]

    summary = await service._load_cached_history_snapshot(
        {"symbol": "NVDA", "timeframe": "1m", "historyLookback": "10d"}
    )

    assert {key: summary[key] for key in ('count', 'firstBarAt', 'lastBarAt')} == {
        "count": 2,
        "firstBarAt": "2026-09-29T19:59:00+00:00",
        "lastBarAt": "2026-09-29T20:00:00+00:00",
    }
    assert summary['lastBar']['timestamp'] == '2026-09-29T20:00:00+00:00'
    assert 'end' not in summary['lastBar']


@pytest.mark.asyncio
async def test_load_cached_history_snapshot_logs_warning_on_timeout(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr("src.strategy_spec_service.service._MARKET_DATA_HISTORY_CACHE_TIMEOUT_SECONDS", 0.01)
    service = StrategySpecService(redis_manager=_SlowRedisManager())  # type: ignore[arg-type]

    with caplog.at_level(logging.WARNING, logger="src.strategy_spec_service.service"):
        result = await service._load_cached_history_snapshot({"symbol": "MNQ", "timeframe": "5m"})

    assert result is None
    assert "Timed out reading Redis historical bars for MNQ 5m after 0.01s" in caplog.text
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


@pytest.mark.asyncio
async def test_load_cached_history_snapshot_logs_exception_on_unexpected_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    service = StrategySpecService(redis_manager=_BrokenRedisManager())  # type: ignore[arg-type]

    with caplog.at_level(logging.ERROR, logger="src.strategy_spec_service.service"):
        result = await service._load_cached_history_snapshot({"symbol": "MNQ", "timeframe": "5m"})

    assert result is None
    assert "Failed to read Redis historical bars for MNQ 5m" in caplog.text
    assert any(record.exc_info for record in caplog.records if record.levelno >= logging.ERROR)


@pytest.mark.asyncio
async def test_emit_runtime_signal_flow_prefers_cached_workflow_node_inputs() -> None:
    repository = _FakeRepository()
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    cache_key = history_cache_bar_key("MNQ", "bar_5m")
    redis_manager = _FakeRedisManager(
        {
            cache_key: [
                {
                    "timestamp": ts.isoformat(),
                    "time": ts.isoformat(),
                    "open": close - 1.0,
                    "high": close + 1.0,
                    "low": close - 2.0,
                    "close": close,
                    "volume": 1000 + index,
                }
                for index, (ts, close) in enumerate(
                    [
                        (now - timedelta(minutes=10), 29981.0),
                        (now - timedelta(minutes=5), 29982.0),
                        (now, 29983.0),
                    ],
                    start=1,
                )
            ]
        }
    )
    service = StrategySpecService(repository=repository, redis_manager=redis_manager)  # type: ignore[arg-type]
    captured_inputs: dict[str, object] = {}
    captured_variables: dict[str, object] = {}

    async def _workflow_run(self, workflow, *, inputs=None, variables=None, run_id=None):
        captured_inputs.update(dict(inputs or {}))
        captured_variables.update(dict(variables or {}))
        return SimpleNamespace(
            status="completed",
            error=None,
            output={"runtimeSignals": [], "summary": {"action": "HOLD"}},
            node_runs=[],
        )

    original_run = StrategyStudioWorkflowEngine.run
    StrategyStudioWorkflowEngine.run = _workflow_run  # type: ignore[method-assign]
    try:
        service._build_workflow_definition = lambda *_args, **_kwargs: SimpleNamespace(  # type: ignore[method-assign]
            workflow_id="wf-cached-bars",
            execution_profile=SimpleNamespace(symbol="MNQ", timeframe="5m"),
            nodes=[
                SimpleNamespace(
                    node_id="mnq_5m_bars",
                    type="source.market_bars",
                    config={"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 300},
                )
            ],
        )
        deployment = {
            "deployment_id": 17,
            "package_id": 17,
            "version_id": 17,
            "package_key": "pkg-key",
            "package_name": "Trend Coded Signal",
            "runtime_override": {},
            "symbol_override": "MNQ",
        }

        await service._emit_runtime_signal_flow(
            deployment=deployment,
            bundle=_bundle_stub(),
            trigger={
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "timeframe": "5m",
                "timestamp": now.isoformat(),
            },
        )
    finally:
        StrategyStudioWorkflowEngine.run = original_run  # type: ignore[method-assign]

    assert "mnq_5m_bars" in captured_inputs
    assert isinstance(captured_inputs["mnq_5m_bars"], list)
    assert len(captured_inputs["mnq_5m_bars"]) == 2
    assert captured_inputs["mnq_5m_bars"][-1]["timestamp"] == (now - timedelta(minutes=5)).isoformat()
    assert captured_variables["triggerTimeframe"] == "5m"
    assert captured_variables["eventTimestamp"] == now.isoformat()


@pytest.mark.asyncio
async def test_build_workflow_runtime_inputs_skips_stale_cached_bars() -> None:
    now = datetime(2026, 7, 30, 15, 0, tzinfo=timezone.utc)
    stale_start = now - timedelta(hours=4)
    cache_key = history_cache_bar_key("MNQ", "bar_1h")
    redis_manager = _FakeRedisManager(
        {
            cache_key: [
                {
                    "timestamp": (stale_start + timedelta(hours=index)).isoformat(),
                    "time": (stale_start + timedelta(hours=index)).isoformat(),
                    "end": (stale_start + timedelta(hours=index + 1)).isoformat(),
                    "is_closed": True,
                    "open": 29980.0 + index,
                    "high": 29982.0 + index,
                    "low": 29978.0 + index,
                    "close": 29981.0 + index,
                    "volume": 1000 + index,
                }
                for index in range(2)
            ]
        }
    )
    service = StrategySpecService(repository=_FakeRepository(), redis_manager=redis_manager)  # type: ignore[arg-type]
    workflow = SimpleNamespace(
        execution_profile=SimpleNamespace(symbol="MNQ", timeframe="1h"),
        nodes=[
            SimpleNamespace(
                node_id="mnq_1h_bars",
                type="source.market_bars",
                config={"symbol": "MNQ", "timeframe": "1h", "lookbackBars": 300},
            )
        ],
    )

    inputs = await service._build_workflow_runtime_inputs(
        workflow=workflow,  # type: ignore[arg-type]
        deployment={"deployment_id": 17},
        end_at=now,
    )

    assert inputs == {}


@pytest.mark.asyncio
async def test_build_workflow_runtime_inputs_rejects_compiler_history_above_runtime_limit() -> None:
    service = StrategySpecService(  # type: ignore[arg-type]
        repository=_FakeRepository(),
        redis_manager=_FakeRedisManager({}),
    )
    service._workflow_engine = SimpleNamespace(  # type: ignore[assignment]
        _required_lookback_for_node=lambda _workflow, node_id: 1001 if node_id == "mnq_5m_bars" else 0
    )
    workflow = SimpleNamespace(
        execution_profile=SimpleNamespace(symbol="MNQ", timeframe="5m"),
        nodes=[
            SimpleNamespace(
                node_id="mnq_5m_bars",
                type="source.market_bars",
                config={"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 300},
            )
        ],
    )

    with pytest.raises(ValueError, match="requires 1001 bars, exceeding the runtime limit of 1000"):
        await service._build_workflow_runtime_inputs(
            workflow=workflow,  # type: ignore[arg-type]
            deployment={"deployment_id": 17},
            end_at=datetime(2026, 7, 30, 15, 0, tzinfo=timezone.utc),
        )


@pytest.mark.asyncio
async def test_build_workflow_runtime_inputs_keeps_last_closed_higher_timeframe_bar() -> None:
    now = datetime(2026, 7, 13, 0, 25, tzinfo=timezone.utc)
    cache_key = history_cache_bar_key("MNQ", "bar_1h")
    redis_manager = _FakeRedisManager(
        {
            cache_key: [
                {
                    "timestamp": "2026-07-10T20:00:00+00:00",
                    "time": "2026-07-10T20:00:00+00:00",
                    "end": "2026-07-10T21:00:00+00:00",
                    "is_closed": True,
                    "open": 29980.0,
                    "high": 29982.0,
                    "low": 29978.0,
                    "close": 29981.0,
                    "volume": 1000,
                }
            ]
        }
    )
    service = StrategySpecService(repository=_FakeRepository(), redis_manager=redis_manager)  # type: ignore[arg-type]
    workflow = SimpleNamespace(
        execution_profile=SimpleNamespace(symbol="MNQ", timeframe="5m"),
        nodes=[
            SimpleNamespace(
                node_id="mnq_1h_bars",
                type="source.market_bars",
                config={"symbol": "MNQ", "timeframe": "1h", "lookbackBars": 300},
            )
        ],
    )

    inputs = await service._build_workflow_runtime_inputs(
        workflow=workflow,  # type: ignore[arg-type]
        deployment={"deployment_id": 17},
        end_at=now,
        trigger_timeframe="5m",
    )

    assert inputs["mnq_1h_bars"][-1]["end"] == "2026-07-10T21:00:00+00:00"


@pytest.mark.asyncio
async def test_build_workflow_runtime_inputs_uses_latest_closed_daily_boundary() -> None:
    now = datetime(2026, 7, 9, 13, 40, tzinfo=timezone.utc)
    cache_key = history_cache_bar_key("MNQ", "bar_1d")
    redis_manager = _FakeRedisManager(
        {
            cache_key: [
                {
                    "timestamp": "2026-07-07T04:00:00+00:00",
                    "time": "2026-07-07T04:00:00+00:00",
                    "open": 29960.0,
                    "high": 29974.0,
                    "low": 29629.75,
                    "close": 29647.25,
                    "volume": 380666,
                },
                {
                    "timestamp": "2026-07-08T04:00:00+00:00",
                    "time": "2026-07-08T04:00:00+00:00",
                    "start": "2026-07-08T00:00:00+00:00",
                    "end": "2026-07-09T00:00:00+00:00",
                    "is_closed": True,
                    "open": 29387.0,
                    "high": 29558.0,
                    "low": 28910.25,
                    "close": 29468.5,
                    "volume": 3387588,
                },
                {
                    "timestamp": "2026-07-09T04:00:00+00:00",
                    "time": "2026-07-09T04:00:00+00:00",
                    "start": "2026-07-09T00:00:00+00:00",
                    "end": "2026-07-10T00:00:00+00:00",
                    "is_closed": True,
                    "open": 29410.0,
                    "high": 29582.5,
                    "low": 29395.0,
                    "close": 29536.75,
                    "volume": 159582,
                },
            ]
        }
    )
    service = StrategySpecService(repository=_FakeRepository(), redis_manager=redis_manager)  # type: ignore[arg-type]
    workflow = SimpleNamespace(
        execution_profile=SimpleNamespace(symbol="MNQ", timeframe="1d"),
        nodes=[
            SimpleNamespace(
                node_id="mnq_1d_bars",
                type="source.market_bars",
                config={"symbol": "MNQ", "timeframe": "1d", "lookbackBars": 300},
            )
        ],
    )

    inputs = await service._build_workflow_runtime_inputs(
        workflow=workflow,  # type: ignore[arg-type]
        deployment={"deployment_id": 8},
        end_at=now,
    )

    assert inputs["mnq_1d_bars"][-1]["timestamp"] == "2026-07-08T04:00:00+00:00"
    assert (
        service._latest_closed_workflow_bar_end(
            inputs["mnq_1d_bars"],
            timeframe="1d",
        )
        == datetime(2026, 7, 9, 0, 0, tzinfo=timezone.utc)
    )


@pytest.mark.asyncio
async def test_build_workflow_runtime_inputs_keeps_closed_cme_daily_provider_bar() -> None:
    now = datetime(2026, 9, 9, 4, 25, tzinfo=timezone.utc)
    cache_key = history_cache_bar_key("MNQ", "bar_1d")
    redis_manager = _FakeRedisManager(
        {
            cache_key: [
                {
                    "timestamp": "2026-09-08T04:00:00+00:00",
                    "open": 29534.5,
                    "high": 29683.75,
                    "low": 29521.75,
                    "close": 29638.75,
                    "volume": 697662,
                },
                {
                    "timestamp": "2026-09-09T04:00:00+00:00",
                    "open": 29528.0,
                    "high": 29608.5,
                    "low": 29489.75,
                    "close": 29593.75,
                    "volume": 184588,
                },
            ]
        }
    )
    service = StrategySpecService(
        repository=_FakeRepository(),
        redis_manager=redis_manager,
    )  # type: ignore[arg-type]
    workflow = SimpleNamespace(
        execution_profile=SimpleNamespace(symbol="MNQ", timeframe="5m"),
        nodes=[
            SimpleNamespace(
                node_id="mnq_1d_bars",
                type="source.market_bars",
                config={"symbol": "MNQ", "timeframe": "1d", "lookbackBars": 300},
            )
        ],
    )

    inputs = await service._build_workflow_runtime_inputs(
        workflow=workflow,  # type: ignore[arg-type]
        deployment={"deployment_id": 6},
        end_at=now,
        trigger_timeframe="5m",
    )

    assert [bar["timestamp"] for bar in inputs["mnq_1d_bars"]] == [
        "2026-09-08T04:00:00+00:00"
    ]
    assert inputs["mnq_1d_bars"][-1]["end"] == "2026-09-08T21:00:00+00:00"
    assert inputs["mnq_1d_bars"][-1]["is_closed"] is True


def test_cme_daily_provider_date_closes_at_session_close() -> None:
    service = StrategySpecService(repository=_FakeRepository())
    provider_date = {
        "symbol": "MNQ",
        "timestamp": "2026-09-08T04:00:00+00:00",
        "start": "2026-09-08T04:00:00+00:00",
        "end": "2026-09-09T04:00:00+00:00",
        "is_closed": False,
    }

    assert service._closed_workflow_bar_end(
        provider_date,
        timeframe="1d",
        now=datetime(2026, 9, 8, 22, 0, tzinfo=timezone.utc),
    ) == datetime(2026, 9, 8, 21, 0, tzinfo=timezone.utc)


def test_cme_daily_subscription_diagnostics_use_session_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 10, 1, 3, 50, tzinfo=timezone.utc)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    monkeypatch.setattr(strategy_spec_service_module, "datetime", FixedDatetime)
    binding = {
        "subscriptionId": "MNQ|bar_1d",
        "symbol": "MNQ",
        "stream": "bars",
        "timeframe": "1d",
    }
    history = {"count": 253, "lastBarAt": "2026-09-30T04:00:00+00:00"}
    service = StrategySpecService(repository=_FakeRepository())
    summaries = service._build_live_subscription_summaries(
        {
            "deployment_id": 6,
            "subscription_bindings": [binding],
            "runtime_state": {
                "lastProcessedBarTimestamps": {
                    "MNQ|bar_1d": "2026-09-30T21:00:00+00:00",
                },
            },
        },
        snapshots={
            "MNQ|bar_1d": {
                "subscription_id": "MNQ|bar_1d",
                "bar_subscribers": [{
                    "owner_id": "spec-deployment:6",
                    "stream": "bars",
                    "timeframe": "1d",
                    "pushed_at": "2026-10-01T03:35:07+00:00",
                }],
            },
        },
        history_snapshots={"MNQ|bar_1d": history},
    )

    assert not service._history_snapshot_update_due(binding, history, now=now)
    assert service._history_snapshot_update_due(
        binding, {"count": 253, "lastBarAt": "2026-09-29T04:00:00+00:00"}, now=now,
    )
    assert summaries[0]["event_name"] == "subscription.active"
    assert summaries[0]["payload"]["lastProcessedBarAt"] == "2026-09-30T21:00:00+00:00"
    assert summaries[0]["payload"]["historyUpdateDue"] is False
    assert summaries[0]["payload"]["processingLagSeconds"] == 0


@pytest.mark.asyncio
async def test_pending_cme_daily_cache_uses_session_close_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 9, 8, 22, 0, tzinfo=timezone.utc)

    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    monkeypatch.setattr("src.strategy_spec_service.service.datetime", _FixedDateTime)
    cache_key = history_cache_bar_key("MNQ", "bar_1d")
    service = StrategySpecService(
        repository=_FakeRepository(),
        redis_manager=_FakeRedisManager(
            {
                cache_key: [
                    {
                        "symbol": "MNQ",
                        "timestamp": "2026-09-08T04:00:00+00:00",
                        "start": "2026-09-08T04:00:00+00:00",
                        "end": "2026-09-09T04:00:00+00:00",
                        "is_closed": False,
                        "open": 1,
                        "high": 2,
                        "low": 1,
                        "close": 2,
                        "volume": 3,
                    }
                ]
            }
        ),
    )

    bars = await service._load_pending_closed_cached_bars(
        symbol="MNQ",
        timeframe="1d",
        processed_at=datetime(2026, 9, 5, 4, 0, tzinfo=timezone.utc),
    )

    assert bars[0]["end"] == "2026-09-08T21:00:00+00:00"
    assert bars[0]["is_closed"] is True


@pytest.mark.asyncio
async def test_emit_runtime_signal_flow_fails_closed_when_workflow_cache_is_empty() -> None:
    repository = _RuntimeTriggerRepository(
        {
            "deployment_id": 18,
            "package_id": 18,
            "version_id": 18,
            "package_key": "pkg-key",
            "package_name": "Trend Coded Signal",
            "runtime_override": {},
            "symbol_override": "MNQ",
            "runtime_state": {},
        }
    )
    service = StrategySpecService(repository=repository, redis_manager=_FakeRedisManager())  # type: ignore[arg-type]
    workflow_was_run = False

    async def _workflow_run(self, workflow, *, inputs=None, variables=None, run_id=None):
        nonlocal workflow_was_run
        workflow_was_run = True
        assert inputs == {}
        return SimpleNamespace(
            status="completed",
            error=None,
            output={"runtimeSignals": [], "summary": {"action": "HOLD"}},
            node_runs=[],
        )

    original_run = StrategyStudioWorkflowEngine.run
    StrategyStudioWorkflowEngine.run = _workflow_run  # type: ignore[method-assign]
    try:
        service._build_workflow_definition = lambda *_args, **_kwargs: SimpleNamespace(  # type: ignore[method-assign]
            workflow_id="wf-cache-empty",
            execution_profile=SimpleNamespace(symbol="MNQ", timeframe="5m"),
            nodes=[
                SimpleNamespace(
                    node_id="mnq_5m_bars",
                    type="source.market_bars",
                    enabled=True,
                    config={"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 300},
                )
            ],
        )

        await service._emit_runtime_signal_flow(
            deployment=repository.deployment,
            bundle=_bundle_stub(),
        )
    finally:
        StrategyStudioWorkflowEngine.run = original_run  # type: ignore[method-assign]

    assert workflow_was_run is False
    assert any(event.get("event_name") == "workflow.input_blocked" for event in repository.events)


@pytest.mark.asyncio
async def test_runtime_order_is_blocked_when_risk_service_rejects() -> None:
    repository = _FakeRepository()
    risk_client = _FakeRiskClient(False, "Projected position 302.00 exceeds net limit 50.00")
    orders_client = _FakeOrdersClient()
    service = StrategySpecService(
        repository=repository,
        orders_client=orders_client,
        risk_client=risk_client,
    )

    async def _workflow_run(*_args, **_kwargs):
        return SimpleNamespace(
            status="completed",
            error=None,
            output={"signals": [{"action": "buy", "symbol": "SPY", "timestamp": "2026-05-14T12:00:00Z"}]},
        )

    StrategyStudioWorkflowEngine.run = _workflow_run  # type: ignore[method-assign]
    service._build_workflow_definition = lambda *_args, **_kwargs: SimpleNamespace(  # type: ignore[method-assign]
        workflow_id="wf-1",
        execution_profile=SimpleNamespace(symbol="SPY", timeframe="1h"),
    )
    service._resolve_signal_node_id = lambda *_args, **_kwargs: "signal_node"  # type: ignore[method-assign]
    service._resolve_runtime_quantity = lambda *_args, **_kwargs: 1.0  # type: ignore[method-assign]
    service._normalize_order_type = lambda *_args, **_kwargs: "market"  # type: ignore[method-assign]
    service._extract_signal_list = lambda output: list(output.get("signals", []))  # type: ignore[method-assign]
    service._paper_runtime_parity_shadow_enabled = lambda _deployment: True  # type: ignore[method-assign]

    deployment = {
        "deployment_id": 3,
        "package_id": 3,
        "version_id": 3,
        "package_key": "pkg-key",
        "package_name": "Stock Swing Trend Breakout Research",
        "runtime_override": {},
        "symbol_override": "SPY",
    }

    await service._emit_runtime_signal_flow(deployment=deployment, bundle=_bundle_stub())

    assert len(risk_client.requests) == 1
    assert orders_client.intents == []
    assert any(event["event_name"] == "order.submit_blocked" for event in repository.events)
    parity_cycle = next(
        event
        for event in repository.events
        if event["event_name"] == "runtime.parity.cycle_completed"
    )
    assert parity_cycle["payload"]["signalTrace"][0]["action"] == "buy"
    assert parity_cycle["payload"]["riskDecisionTrace"][0]["decision"] == "BLOCK"


@pytest.mark.asyncio
async def test_runtime_order_is_blocked_when_daily_trade_limit_reached() -> None:
    repository = _FakeRepository()
    risk_client = _FakeRiskClient(True)
    orders_client = _FakeOrdersClient()
    service = StrategySpecService(
        repository=repository,
        orders_client=orders_client,
        risk_client=risk_client,
    )

    async def _workflow_run(*_args, **_kwargs):
        return SimpleNamespace(
            status="completed",
            error=None,
            output={"signals": [{"action": "buy", "symbol": "MNQ", "timestamp": "2026-06-08T14:00:00Z"}]},
        )

    async def _daily_limit_reached(**_kwargs):
        return {
            "ruleId": "daily_trade_limit.default",
            "maxTradesPerDay": 5,
            "currentTrades": 5,
            "tradingDate": "2026-06-08",
            "dayStartUtc": "2026-06-08T04:00:00+00:00",
            "dayEndUtc": "2026-06-09T04:00:00+00:00",
            "blocked": True,
            "reason": "daily trade limit reached: 5 filled entries >= max 5",
        }

    original_run = StrategyStudioWorkflowEngine.run
    StrategyStudioWorkflowEngine.run = _workflow_run  # type: ignore[method-assign]
    service._evaluate_daily_trade_limit = _daily_limit_reached  # type: ignore[method-assign]
    service._build_workflow_definition = lambda *_args, **_kwargs: SimpleNamespace(  # type: ignore[method-assign]
        workflow_id="wf-1",
        execution_profile=SimpleNamespace(symbol=None, timeframe="5m"),
    )
    service._resolve_signal_node_id = lambda *_args, **_kwargs: "signal_node"  # type: ignore[method-assign]
    service._resolve_runtime_quantity = lambda *_args, **_kwargs: 1.0  # type: ignore[method-assign]
    service._normalize_order_type = lambda *_args, **_kwargs: "market"  # type: ignore[method-assign]
    try:
        deployment = {
            "deployment_id": 8,
            "package_id": 7,
            "version_id": 17,
            "package_key": "pkg-key",
            "package_name": "TrendTracker 2.1 Pro",
            "runtime_override": {},
            "symbol_override": "MNQ",
        }

        await service._emit_runtime_signal_flow(deployment=deployment, bundle=_bundle_stub())
    finally:
        StrategyStudioWorkflowEngine.run = original_run  # type: ignore[method-assign]

    assert risk_client.requests == []
    assert orders_client.intents == []
    risk_event = next(event for event in repository.events if event["event_name"] == "risk.checked")
    assert risk_event["payload"]["riskDecision"] == "BLOCK"
    assert risk_event["payload"]["timestamp"] == "2026-06-08T14:00:00Z"
    assert risk_event["payload"]["ruleId"] == "daily_trade_limit.default"
    assert risk_event["payload"]["events"][0]["metrics"]["currentTrades"] == 5
    blocked_event = next(event for event in repository.events if event["event_name"] == "order.submit_blocked")
    assert "daily trade limit reached" in blocked_event["payload"]["reason"]


@pytest.mark.asyncio
async def test_runtime_order_does_not_use_simulation_for_live_decisions() -> None:
    repository = _FakeRepository()
    risk_client = _FakeRiskClient(True)
    orders_client = _FakeOrdersClient()
    service = StrategySpecService(
        repository=repository,
        orders_client=orders_client,
        risk_client=risk_client,
    )

    async def _workflow_run(*_args, **_kwargs):
        return SimpleNamespace(
            status="completed",
            error=None,
            output={
                "runtimeSignals": [
                    {
                        "action": "buy",
                        "symbol": "MNQ",
                        "timestamp": "2026-06-11T11:00:19Z",
                        "price": 20250.25,
                        "reason": "trendtracker entry",
                    }
                ]
            },
        )

    original_run = StrategyStudioWorkflowEngine.run
    StrategyStudioWorkflowEngine.run = _workflow_run  # type: ignore[method-assign]
    service._build_workflow_definition = lambda *_args, **_kwargs: SimpleNamespace(  # type: ignore[method-assign]
        workflow_id="wf-179d25a865",
        execution_profile=SimpleNamespace(symbol="MNQ", timeframe="5m"),
    )
    service._resolve_signal_node_id = lambda *_args, **_kwargs: "signal_node"  # type: ignore[method-assign]
    service._resolve_runtime_quantity = lambda *_args, **_kwargs: 1.0  # type: ignore[method-assign]
    service._normalize_order_type = lambda *_args, **_kwargs: "market"  # type: ignore[method-assign]
    try:
        deployment = {
            "deployment_id": 8,
            "package_id": 7,
            "version_id": 17,
            "package_key": "pkg-key",
            "package_name": "TrendTracker 2.1 Pro",
            "runtime_override": {},
            "symbol_override": "MNQ",
        }

        await service._emit_runtime_signal_flow(
            deployment=deployment,
            bundle=_bundle_with_simulation_spec(),
        )
    finally:
        StrategyStudioWorkflowEngine.run = original_run  # type: ignore[method-assign]

    assert len(orders_client.intents) == 1
    intent = orders_client.intents[0]
    metadata = intent["metadata"]
    assert len(risk_client.requests) == 1
    assert intent["quantity"] == 1.0
    assert intent["orderType"] == "market"
    for key in ("pricingPolicy", "pricingTrace", "simRunId", "execPlanId"):
        assert key not in metadata
    assert not any(event["event_name"] == "simulation.checked" for event in repository.events)


@pytest.mark.asyncio
async def test_runtime_order_uses_user_quantity_when_signal_effective_quantity_is_zero() -> None:
    repository = _FakeRepository()
    risk_client = _FakeRiskClient(True)
    orders_client = _FakeOrdersClient()
    service = StrategySpecService(
        repository=repository,
        orders_client=orders_client,
        risk_client=risk_client,
    )

    async def _workflow_run(*_args, **_kwargs):
        return SimpleNamespace(
            status="completed",
            error=None,
            output={
                "runtimeSignals": [
                    {
                        "action": "sell",
                        "symbol": "MNQ",
                        "timestamp": "2026-06-11T11:00:19Z",
                        "reason": "trend_guardrails degraded entry",
                        "quantityMultiplier": 0,
                        "effectiveQuantity": 0,
                        "preEntryRisk": {
                            "decision": "degrade",
                            "effectiveQty": 0,
                        },
                    }
                ]
            },
        )

    original_run = StrategyStudioWorkflowEngine.run
    StrategyStudioWorkflowEngine.run = _workflow_run  # type: ignore[method-assign]
    service._build_workflow_definition = lambda *_args, **_kwargs: SimpleNamespace(  # type: ignore[method-assign]
        workflow_id="wf-1",
        execution_profile=SimpleNamespace(symbol=None, timeframe="5m"),
    )
    service._resolve_signal_node_id = lambda *_args, **_kwargs: "star_filtered_signal"  # type: ignore[method-assign]
    service._normalize_order_type = lambda *_args, **_kwargs: "market"  # type: ignore[method-assign]
    try:
        deployment = {
            "deployment_id": 9,
            "package_id": 7,
            "version_id": 17,
            "package_key": "pkg-key",
            "package_name": "TrendTracker 2.1 Pro",
            "runtime_override": {
                "quantity": 1,
                "_screenerSource": {"source": "manual-result-selection"},
            },
            "symbol_override": "MNQ",
        }

        await service._emit_runtime_signal_flow(deployment=deployment, bundle=_bundle_stub())
    finally:
        StrategyStudioWorkflowEngine.run = original_run  # type: ignore[method-assign]

    assert len(risk_client.requests) == 1
    assert risk_client.requests[0].quantity == 1.0
    assert len(orders_client.intents) == 1
    assert orders_client.intents[0]["quantity"] == 1.0
    assert not [
        event for event in repository.events if event["event_name"] == "order.submit_skipped"
    ]


@pytest.mark.asyncio
async def test_emit_runtime_signal_flow_records_not_generated_reason() -> None:
    repository = _FakeRepository()
    service = StrategySpecService(repository=repository)

    async def _workflow_run(*_args, **_kwargs):
        return SimpleNamespace(
            status="completed",
            error=None,
            output={
                "signals": [],
                "runtimeSignals": [],
                "latestSignal": None,
                "summary": {
                    "action": "HOLD",
                    "reason": "direction_filter_blocked_short",
                    "symbol": "MES",
                    "ruleTrace": {
                        "rule": "generic_signal_rule_engine",
                        "reasons": ["direction_filter_blocked_short"],
                    },
                },
                "trace": {
                    "rule": "generic_signal_rule_engine",
                    "reasons": ["direction_filter_blocked_short"],
                },
            },
            node_runs=[],
        )

    original_run = StrategyStudioWorkflowEngine.run
    StrategyStudioWorkflowEngine.run = _workflow_run  # type: ignore[method-assign]
    try:
        service._build_workflow_definition = lambda *_args, **_kwargs: SimpleNamespace(  # type: ignore[method-assign]
            workflow_id="wf-hold",
            execution_profile=SimpleNamespace(symbol="MES", timeframe="5m"),
        )
        deployment = {
            "deployment_id": 11,
            "package_id": 3,
            "version_id": 9,
            "package_key": "pkg-key",
            "package_name": "Mean Reversion",
            "runtime_override": {},
            "symbol_override": "MES",
        }

        await service._emit_runtime_signal_flow(deployment=deployment, bundle=_bundle_stub())
    finally:
        StrategyStudioWorkflowEngine.run = original_run  # type: ignore[method-assign]

    event = next(item for item in repository.events if item["event_name"] == "signal.not_generated")
    assert event["payload"]["summary"]["action"] == "HOLD"
    assert event["payload"]["summary"]["reason"] == "direction_filter_blocked_short"
    assert event["payload"]["ruleTrace"]["rule"] == "generic_signal_rule_engine"
    assert event["payload"]["trace"]["reasons"] == ["direction_filter_blocked_short"]


@pytest.mark.asyncio
async def test_record_workflow_runtime_events_keeps_node_summaries() -> None:
    repository = _RuntimeLogPublishRepository({"deployment_id": 7, "status": "stopped"})
    service = StrategySpecService(repository=repository)

    await service._record_workflow_runtime_events(
        deployment={"deployment_id": 7, "package_id": 3, "version_id": 5},
        run_id="run-1",
        workflow_events=[
            {
                "nodeId": "signals",
                "nodeType": "execution.trade_signal_batch",
                "kind": "node_completed",
                "timestamp": "2026-05-25T13:10:00Z",
                "metrics": {
                    "explain": {
                        "summary": {
                            "action": "HOLD",
                            "reason": "direction_filter_blocked_short",
                            "symbol": "MES",
                        },
                        "decision": {
                            "action": "HOLD",
                            "reason": "direction_filter_blocked_short",
                        },
                    }
                },
            }
        ],
    )

    event = next(item for item in repository.events if item["event_name"] == "workflow.node_completed")
    assert event["event_type"] == "signal"
    assert event["payload"]["summary"]["reason"] == "direction_filter_blocked_short"
    assert event["payload"]["decision"]["action"] == "HOLD"

    logs = await service.get_runtime_log_groups(7, limit=4)
    assert logs.signal[0].payload["action"] == "HOLD"
    assert not logs.processing


@pytest.mark.asyncio
@pytest.mark.parametrize("compact_payload", [False, True])
async def test_legacy_custom_named_trade_signal_node_is_visible_in_signal_logs(compact_payload) -> None:
    repository = _RuntimeLogPublishRepository({"deployment_id": 43, "status": "stopped"})
    await repository.record_event(
        deployment_id=43,
        event_type="runtime",
        event_scope="runtime",
        event_name="workflow.node_completed",
        node_id="spy-trade-signals",
        severity="info",
        payload={
            "nodeType": "execution.trade_signal_batch",
            "summary": {"action": "EXIT_SHORT", "symbol": "QQQ", "signals": 1},
        },
    )
    # A decision node's vectorized history is not another current signal.
    await repository.record_event(
        deployment_id=43,
        event_type="runtime",
        event_scope="runtime",
        event_name="workflow.node_completed",
        node_id="spy-trend-decision",
        severity="info",
        payload={"nodeType": "decision.signal_rule_engine", "stats": {"signals": 5682}},
    )
    logs = await StrategySpecService(repository=repository).get_runtime_log_groups(
        43, limit=4, compact_payload=compact_payload
    )
    assert len(logs.signal) == 1
    assert logs.signal[0].payload["action"] == "EXIT_SHORT"
    assert logs.signal[0].payload["signalCount"] == 1
    assert logs.signal[0].event_name == "workflow.node_completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["EXIT_LONG", "EXIT_SHORT", "UNKNOWN"])
async def test_runtime_non_entry_signal_is_observable_without_submitting_orders(monkeypatch, action) -> None:
    repository = _FakeRepository()
    risk_client = _FakeRiskClient(permitted=True)
    orders_client = _FakeOrdersClient()
    service = StrategySpecService(
        repository=repository, risk_client=risk_client, orders_client=orders_client
    )
    signal = {"symbol": "QQQ", "action": action, "timestamp": "2026-10-15T13:45:00+00:00"}

    async def workflow_run(*_args, **_kwargs):
        return SimpleNamespace(
            status="completed", error=None, node_runs=[],
            output={"runtimeSignals": [signal], "data": {"runtimeSignals": [signal]}},
        )

    monkeypatch.setattr(StrategyStudioWorkflowEngine, "run", workflow_run)
    monkeypatch.setattr(service, "_resolve_signal_node_id", lambda _bundle: "spy-trade-signals")
    service._build_workflow_definition = lambda *_args, **_kwargs: SimpleNamespace(
        workflow_id="wf-4bf471bb3b",
        execution_profile=SimpleNamespace(symbol="QQQ", timeframe="5m"),
    )
    deployment = {
        "deployment_id": 43, "package_id": 3, "version_id": 27,
        "package_key": "qqq-noise", "runtime_override": {}, "symbol_override": "QQQ",
    }
    await service._emit_runtime_signal_flow(deployment=deployment, bundle=_bundle_stub())

    observed = [event for event in repository.events if event["event_type"] == "signal"]
    assert len(observed) == 1  # Mirrored top-level/data runtimeSignals are one observation.
    assert observed[0]["event_name"] == "signal.ignored"
    assert observed[0]["payload"]["action"] == action
    assert observed[0]["payload"]["orderSubmitted"] is False
    assert not risk_client.requests
    assert not orders_client.intents


def test_runtime_signal_extraction_deduplicates_mirrored_output_without_losing_distinct_actions() -> None:
    entry = {"symbol": "QQQ", "action": "BUY", "timestamp": "2026-10-15T14:00:00Z"}
    exit_signal = {**entry, "action": "EXIT_SHORT"}
    output = {"runtimeSignals": [entry, exit_signal], "data": {"runtimeSignals": [entry, exit_signal]}}
    assert StrategySpecService._extract_runtime_signal_list(output) == [entry, exit_signal]


@pytest.mark.asyncio
async def test_record_workflow_runtime_events_persists_only_explicit_paper_feature_trace() -> None:
    repository = _FakeRepository()
    service = StrategySpecService(repository=repository)
    feature_output = {
        "type": "feature_set",
        "data": {
            "featureRows": [
                {
                    "timestamp": "2026-08-02T00:00:00Z",
                    "symbol": "MNQ",
                    "timeframe": "1h",
                    "hma": "100.25",
                }
            ]
        },
        "meta": {"hmaLen": 21},
    }

    await service._record_workflow_runtime_events(
        deployment={
            "deployment_id": 7,
            "package_id": 3,
            "version_id": 5,
            "runtime_override": {
                "unifiedRuntimeShadow": {
                    "runManifest": {"environment": "paper"},
                    "effectiveRuntimePlan": {"environment": "paper"},
                    "expectedFeatureNodes": [
                        {
                            "nodeId": "feature-fast",
                            "nodeType": "feature.indicator_pack",
                        }
                    ],
                }
            },
        },
        run_id="run-paper-1",
        workflow_events=[
            {
                "nodeId": "feature-fast",
                "nodeType": "feature.indicator_pack",
                "kind": "node_completed",
                "timestamp": "2026-08-02T00:00:01Z",
                "metrics": {},
            }
        ],
        workflow_node_runs=[
            SimpleNamespace(node_id="feature-fast", output=feature_output)
        ],
    )

    event = next(item for item in repository.events if item["event_name"] == "workflow.node_completed")
    assert event["payload"]["featureTrace"] == {
        "nodeId": "feature-fast",
        "nodeType": "feature.indicator_pack",
        "output": feature_output,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("compact_payload", [True, False])
async def test_runtime_log_groups_only_returns_focused_signal_fields(
    compact_payload: bool,
) -> None:
    deployment = _deployment_row(deployment_id=71, status="stopped")
    repository = _RuntimeLogPublishRepository(deployment)
    shared_summary = {
        "action": "HOLD",
        "reason": "trendtracker_spacing_or_threshold_blocked",
        "symbol": "M2K",
        "confidence": 0.32,
        "entryPrice": 2973.5,
        "signals": 0,
        "decisionMeta": {
            "engine": "workflow_engine_trendtracker",
            "runtimeSignals": 0,
            "signals": 60,
        },
        "ruleTrace": {
            "acceptedSignals": [
                {"index": index, "side": "BUY"} for index in range(60)
            ],
        },
    }
    await repository.record_event(
        package_id=4,
        version_id=7,
        deployment_id=71,
        run_id="run-71",
        node_id="execution_trade_signal_batch",
        event_scope="runtime",
        event_type="runtime",
        event_name="workflow.node_completed",
        trace_type="workflow_node",
        trace_id="run-71:signal-node",
        severity="info",
        payload={
            "nodeId": "execution_trade_signal_batch",
            "nodeType": "execution.trade_signal_batch",
            "timestamp": "2026-07-31T07:45:02.044245+00:00",
            "summary": shared_summary,
            "trace": {"large": "must not be returned by the log groups API"},
        },
        occurred_at="2026-07-31T07:45:02.044245+00:00",
    )
    await repository.record_event(
        package_id=4,
        version_id=7,
        deployment_id=71,
        run_id="run-71",
        event_scope="runtime",
        event_type="signal",
        event_name="signal.not_generated",
        trace_type="signal",
        trace_id="run-71:no-signal",
        severity="info",
        payload={
            "workflowId": "wf-c8f80adbb1",
            "summary": {
                **shared_summary,
                "timestamp": "2026-07-31T07:40:00+00:00",
            },
            "ruleTrace": {"large": "must not be returned by the log groups API"},
        },
        occurred_at="2026-07-31T07:45:02.044245+00:00",
    )

    response = await StrategySpecService(repository=repository).get_runtime_log_groups(
        71,
        limit=4,
        compact_payload=compact_payload,
    )

    assert set(response.processing[0].payload) == {
        "action",
        "reason",
        "symbol",
        "confidence",
        "entryPrice",
        "signalCount",
        "nodeId",
        "nodeType",
        "timestamp",
        "decisionMeta",
    }
    assert response.processing[0].payload["signalCount"] == 0
    assert set(response.signal[0].payload) == {
        "action",
        "reason",
        "symbol",
        "confidence",
        "entryPrice",
        "signalCount",
        "workflowId",
        "timestamp",
        "decisionMeta",
    }
    assert response.signal[0].payload["workflowId"] == "wf-c8f80adbb1"
    assert response.signal[0].payload["decisionMeta"]["signals"] == 60


@pytest.mark.asyncio
async def test_record_workflow_runtime_events_writes_risk_node_log() -> None:
    repository = _FakeRepository()
    service = StrategySpecService(repository=repository)

    await service._record_workflow_runtime_events(
        deployment={"deployment_id": 8, "package_id": 3, "version_id": 5},
        run_id="run-1",
        workflow_events=[
            {
                "nodeId": "trend_guardrails",
                "nodeType": "risk.trend_guardrails",
                "kind": "node_completed",
                "timestamp": "2026-06-03T11:40:15Z",
                "metrics": {
                    "explain": {
                        "decision": {
                            "action": "HOLD",
                            "reason": "trend_guardrails blocked entry",
                            "symbol": "MNQ",
                        },
                        "stats": {"block": 1, "allow": 0, "score": 0.4},
                        "trace": {"reasons": ["1h trend conflict"]},
                        "guardrails": {
                            "preEntryRisk": {
                                "decision": "block",
                                "reasons": ["1h trend conflict"],
                            }
                        },
                    }
                },
            }
        ],
    )

    risk_event = next(item for item in repository.events if item["event_name"] == "workflow.risk_node_evaluated")
    assert risk_event["event_type"] == "risk"
    assert risk_event["node_id"] == "trend_guardrails"
    assert risk_event["payload"]["decision"]["reason"] == "trend_guardrails blocked entry"
    assert risk_event["payload"]["stats"]["block"] == 1
    assert risk_event["payload"]["guardrails"]["preEntryRisk"]["decision"] == "block"


def test_compact_risk_log_retains_global_halt_event_metrics() -> None:
    compacted = StrategySpecService._compact_runtime_event_payload(
        "risk",
        {
            "riskDecision": "BLOCK",
            "ruleId": "global_halt:daily",
            "reason": "risk_global_halt",
            "events": [
                {
                    "id": "global_halt:daily",
                    "message": "当前 Broker Adapter 的账户风控已暂停开仓/下单",
                    "metrics": {"event": "GLOBAL_TRADING_HALTED"},
                }
            ],
            "largeTrace": {"shouldNot": "be returned"},
        },
    )

    assert compacted["ruleId"] == "global_halt:daily"
    assert compacted["events"][0]["metrics"]["event"] == "GLOBAL_TRADING_HALTED"
    assert "largeTrace" not in compacted


@pytest.mark.asyncio
async def test_record_workflow_runtime_events_publishes_updated_log_groups() -> None:
    repository = _RuntimeLogPublishRepository(_deployment_row(deployment_id=8))
    publisher = _FakeEventPublisher()
    service = StrategySpecService(repository=repository, event_publisher=publisher)

    await service._record_workflow_runtime_events(
        deployment={"deployment_id": 8, "package_id": 3, "version_id": 5},
        run_id="run-1",
        workflow_events=[
            {
                "nodeId": "trend_guardrails",
                "nodeType": "risk.trend_guardrails",
                "kind": "node_completed",
                "timestamp": "2026-06-03T11:40:15Z",
                "metrics": {
                    "explain": {
                        "decision": {
                            "action": "HOLD",
                            "reason": "trend_guardrails blocked entry",
                        },
                        "summary": {"message": "risk gate evaluated"},
                    }
                },
            }
        ],
    )

    runtime_messages = [
        payload for channel, payload in publisher.messages if channel == "strategy_spec.runtime"
    ]
    assert len(runtime_messages) == 1
    payload = runtime_messages[0]
    assert payload["deploymentId"] == 8
    assert payload["reason"] == "runtime_events_recorded"
    risk_logs = payload["runtimeLogGroups"]["risk"]
    assert risk_logs[0]["eventName"] == "workflow.risk_node_evaluated"
    assert risk_logs[0]["payload"]["summary"]["message"] == "risk gate evaluated"


@pytest.mark.asyncio
async def test_record_workflow_runtime_events_trace_id_includes_timestamp_and_unique_token() -> None:
    repository = _FakeRepository()
    service = StrategySpecService(repository=repository)
    workflow_event = {
        "nodeId": "trend_guardrails",
        "nodeType": "risk.trend_guardrails",
        "kind": "node_completed",
        "timestamp": "2026-06-03T11:40:15Z",
        "metrics": {
            "explain": {
                "decision": {
                    "action": "HOLD",
                    "reason": "trend_guardrails blocked entry",
                    "symbol": "MNQ",
                },
                "stats": {"block": 1, "allow": 0, "score": 0.4},
                "guardrails": {
                    "preEntryRisk": {
                        "decision": "block",
                        "reasons": ["1h trend conflict"],
                    }
                },
            }
        },
    }

    await service._record_workflow_runtime_events(
        deployment={"deployment_id": 8, "package_id": 3, "version_id": 5},
        run_id="run-1",
        workflow_events=[workflow_event, workflow_event],
    )

    risk_trace_ids = [
        item["trace_id"]
        for item in repository.events
        if item["event_name"] == "workflow.risk_node_evaluated"
    ]
    assert len(risk_trace_ids) == 2
    assert len(set(risk_trace_ids)) == 2
    assert all("20260603T114015" in trace_id for trace_id in risk_trace_ids)


@pytest.mark.asyncio
@pytest.mark.parametrize("entries_paused,intent_type,should_submit", [
    (False, "ENTRY", True),
    (True, "ENTRY", False),
    (True, "EXIT", True),
])
async def test_runtime_order_intent_carries_strategy_name_for_display(
    monkeypatch, entries_paused: bool, intent_type: str, should_submit: bool,
) -> None:
    repository = _FakeRepository(position_group_version=3)
    risk_client = _FakeRiskClient(True)
    orders_client = _FakeOrdersClient()
    service = StrategySpecService(
        repository=repository,
        orders_client=orders_client,
        risk_client=risk_client,
    )

    async def _workflow_run(*_args, **_kwargs):
        return SimpleNamespace(
            status="completed",
            error=None,
            output={"signals": [{"action": "buy" if intent_type == "ENTRY" else "sell", "symbol": "SPY",
                "timestamp": "2026-05-14T12:00:00Z", "intentType": intent_type}]},
        )

    monkeypatch.setattr(StrategyStudioWorkflowEngine, "run", _workflow_run)
    service._build_workflow_definition = lambda *_args, **_kwargs: SimpleNamespace(  # type: ignore[method-assign]
        workflow_id="wf-1",
        nodes=[],
        execution_profile=SimpleNamespace(symbol="SPY", timeframe="1h"),
    )
    service._resolve_signal_node_id = lambda *_args, **_kwargs: "signal_node"  # type: ignore[method-assign]
    service._resolve_runtime_quantity = lambda *_args, **_kwargs: 1.0  # type: ignore[method-assign]
    service._normalize_order_type = lambda *_args, **_kwargs: "market"  # type: ignore[method-assign]
    service._extract_signal_list = lambda output: list(output.get("signals", []))  # type: ignore[method-assign]

    deployment = {
        "deployment_id": 3,
        "package_id": 3,
        "version_id": 3,
        "package_key": "pkg-key",
        "package_name": "Stock Swing Trend Breakout Research",
        "runtime_override": {},
        "symbol_override": "SPY",
        "entries_paused": entries_paused,
    }

    await service._emit_runtime_signal_flow(deployment=deployment, bundle=_bundle_stub())

    if should_submit:
        assert len(orders_client.intents) == 1
        metadata = orders_client.intents[0]["metadata"]
        assert metadata["strategyName"] == "Stock Swing Trend Breakout Research v2"
        assert metadata["intentType"] == intent_type
    else:
        assert not orders_client.intents
        assert any(event["event_name"] == "order.submit_blocked"
            and event["payload"]["reason"] == "deployment_entries_paused" for event in repository.events)


@pytest.mark.asyncio
async def test_runtime_pending_order_does_not_establish_route_owner_before_fill() -> None:
    repository = _FakeRepository()
    service = StrategySpecService(
        repository=repository,
        orders_client=_PendingOrdersClient(),
        risk_client=_FakeRiskClient(True),
    )

    async def _workflow_run(*_args, **_kwargs):
        return SimpleNamespace(
            status="completed",
            error=None,
            output={
                "signals": [
                    {
                        "action": "buy",
                        "symbol": "MNQ",
                        "timestamp": "2026-06-16T01:00:00Z",
                        "routeKey": "A",
                        "routeEpisodeId": "episode-a",
                        "producerNodeId": "branch-a",
                    }
                ]
            },
        )

    original_run = StrategyStudioWorkflowEngine.run
    StrategyStudioWorkflowEngine.run = _workflow_run  # type: ignore[method-assign]
    service._build_workflow_definition = lambda *_args, **_kwargs: SimpleNamespace(  # type: ignore[method-assign]
        workflow_id="wf-route-owner",
        execution_profile=SimpleNamespace(symbol="MNQ", timeframe="5m"),
    )
    service._resolve_signal_node_id = lambda *_args, **_kwargs: "branch-a"  # type: ignore[method-assign]
    service._resolve_runtime_quantity = lambda *_args, **_kwargs: 1.0  # type: ignore[method-assign]
    service._normalize_order_type = lambda *_args, **_kwargs: "market"  # type: ignore[method-assign]
    service._extract_signal_list = lambda output: list(output.get("signals", []))  # type: ignore[method-assign]
    try:
        await service._emit_runtime_signal_flow(
            deployment={
                "deployment_id": 3,
                "package_id": 3,
                "version_id": 3,
                "package_key": "pkg-key",
                "package_name": "Generic Routed Strategy",
                "runtime_override": {},
                "symbol_override": "MNQ",
            },
            bundle=_bundle_stub(),
        )
    finally:
        StrategyStudioWorkflowEngine.run = original_run  # type: ignore[method-assign]

    snapshot = repository.position_snapshots[-1]
    assert snapshot["status"] == "pending"
    assert snapshot["net_quantity"] == 0.0
    assert snapshot["metadata"]["ownerRouteKey"] is None
    assert snapshot["metadata"]["pendingOwnerRouteKey"] == "A"


@pytest.mark.asyncio
async def test_runtime_order_propagates_future_contract_identity() -> None:
    repository = _FakeRepository()
    risk_client = _FakeRiskClient(True)
    orders_client = _FakeOrdersClient()
    service = StrategySpecService(
        repository=repository,
        orders_client=orders_client,
        risk_client=risk_client,
    )

    async def _workflow_run(*_args, **_kwargs):
        return SimpleNamespace(
            status="completed",
            error=None,
            output={
                "signals": [
                    {
                        "action": "sell",
                        "symbol": "MNQ",
                        "timestamp": "2026-06-16T01:00:00Z",
                        "localSymbol": "MNQU6",
                        "contractId": 793356225,
                        "secType": "FUT",
                        "exchange": "CME",
                        "currency": "USD",
                        "metadata": {
                            "setupSequence": 88,
                            "setupState": "ENTRY_READY",
                            "transitionId": "fair_value_gap_ready",
                        },
                    }
                ]
            },
        )

    original_run = StrategyStudioWorkflowEngine.run
    StrategyStudioWorkflowEngine.run = _workflow_run  # type: ignore[method-assign]
    service._build_workflow_definition = lambda *_args, **_kwargs: SimpleNamespace(  # type: ignore[method-assign]
        workflow_id="wf-1",
        execution_profile=SimpleNamespace(symbol="MNQ", timeframe="5m"),
    )
    service._resolve_signal_node_id = lambda *_args, **_kwargs: "signal_node"  # type: ignore[method-assign]
    service._resolve_runtime_quantity = lambda *_args, **_kwargs: 1.0  # type: ignore[method-assign]
    service._normalize_order_type = lambda *_args, **_kwargs: "market"  # type: ignore[method-assign]
    try:
        deployment = {
            "deployment_id": 8,
            "package_id": 7,
            "version_id": 17,
            "package_key": "pkg-key",
            "package_name": "TrendTracker 2.1 Pro",
            "runtime_override": {},
            "symbol_override": "MNQ",
        }

        await service._emit_runtime_signal_flow(deployment=deployment, bundle=_bundle_stub())
    finally:
        StrategyStudioWorkflowEngine.run = original_run  # type: ignore[method-assign]

    assert len(risk_client.requests) == 1
    assert risk_client.requests[0].local_symbol == "MNQU6"
    assert risk_client.requests[0].contract_id == 793356225
    assert risk_client.requests[0].deployment_id == 8
    assert risk_client.requests[0].metadata == {
        "setupSequence": 88,
        "setupState": "ENTRY_READY",
        "transitionId": "fair_value_gap_ready",
    }
    risk_event = next(event for event in repository.events if event["event_name"] == "risk.checked")
    assert risk_event["payload"]["metadata"]["setupState"] == "ENTRY_READY"
    assert len(orders_client.intents) == 1
    intent = orders_client.intents[0]
    assert intent["localSymbol"] == "MNQU6"
    assert intent["contractId"] == 793356225
    assert intent["metadata"]["secType"] == "FUT"
    assert intent["metadata"]["localSymbol"] == "MNQU6"
    assert intent["metadata"]["contractId"] == 793356225


@pytest.mark.asyncio
@pytest.mark.parametrize(("error", "blocked", "message"), [
    (OrderServiceResponseError(400, "FUT order must provide local_symbol or last_trade_date"),
     False, "FUT order must provide local_symbol or last_trade_date"),
    (OrderServiceResponseError(500, "Unhandled server exception\nTraceback (most recent call last)"),
     False, "Orders returned HTTP 500. The original order is awaiting a broker callback."),
    (OrderServiceResponseError(503, {"code": "broker_preflight_unavailable"}),
     True, "Broker execution service is unavailable. The order was not sent."),
])
async def test_runtime_order_rejection_after_risk_pass_publishes_alert(error, blocked, message) -> None:
    repository = _FakeRepository()
    risk_client = _FakeRiskClient(True)
    orders_client = _RejectingOrdersClient(error)
    publisher = _FakeEventPublisher()
    service = StrategySpecService(
        repository=repository,
        orders_client=orders_client,
        risk_client=risk_client,
        event_publisher=publisher,
    )

    async def _workflow_run(*_args, **_kwargs):
        return SimpleNamespace(
            status="completed",
            error=None,
            output={
                "signals": [
                    {
                        "action": "buy",
                        "symbol": "MNQ",
                        "timestamp": "2026-06-16T04:20:00Z",
                        "localSymbol": "MNQU6",
                        "contractId": 793356225,
                        "secType": "FUT",
                        "exchange": "CME",
                        "currency": "USD",
                    }
                ]
            },
        )

    original_run = StrategyStudioWorkflowEngine.run
    StrategyStudioWorkflowEngine.run = _workflow_run  # type: ignore[method-assign]
    service._build_workflow_definition = lambda *_args, **_kwargs: SimpleNamespace(  # type: ignore[method-assign]
        workflow_id="wf-1",
        execution_profile=SimpleNamespace(symbol="MNQ", timeframe="5m"),
        nodes=(),
    )
    service._resolve_signal_node_id = lambda *_args, **_kwargs: "signal_node"  # type: ignore[method-assign]
    service._resolve_runtime_quantity = lambda *_args, **_kwargs: 1.0  # type: ignore[method-assign]
    service._normalize_order_type = lambda *_args, **_kwargs: "market"  # type: ignore[method-assign]
    try:
        deployment = {
            "deployment_id": 8,
            "package_id": 7,
            "version_id": 17,
            "package_key": "pkg-key",
            "package_name": "TrendTracker 2.1 Pro",
            "runtime_override": {},
            "symbol_override": "MNQ",
        }

        expectation = nullcontext() if blocked else pytest.raises(RuntimeError, match="submission_unknown")
        with expectation:
            await service._emit_runtime_signal_flow(deployment=deployment, bundle=_bundle_stub())
    finally:
        StrategyStudioWorkflowEngine.run = original_run  # type: ignore[method-assign]

    assert len(risk_client.requests) == 1
    assert len(orders_client.intents) == 1
    expected_event = "order.submit_blocked" if blocked else "order.submit_failed"
    assert any(event["event_name"] == expected_event for event in repository.events)
    notification = next(payload for channel, payload in publisher.messages if channel == "notifications")
    assert notification["level"] == "error"
    assert notification["category"] == "orders"
    assert notification["metadata"]["event"] == "strategy_spec.order_submission_rejected"
    assert notification["metadata"]["symbol"] == "MNQ"
    assert notification["metadata"]["decisionTraceId"].startswith("spec-corr-8-signal_node-")
    assert message in notification["message"]
    assert "Traceback" not in notification["message"]
    assert "Traceback" not in notification["metadata"]["reason"]
    assert [channel for channel, _payload in publisher.messages] == ["notifications"]


@pytest.mark.asyncio
async def test_runtime_global_halt_block_publishes_risk_notification() -> None:
    publisher = _FakeEventPublisher()
    service = StrategySpecService(event_publisher=publisher)
    event = RiskEventPayload(
        id="global_halt:daily:2026-09-11T13:10:02+00:00",
        symbol="MNQ",
        message="当前 Broker Adapter 的账户风控已暂停开仓/下单",
        level="critical",
        created_at=datetime.now(timezone.utc),
        metrics={
            "event": "GLOBAL_TRADING_HALTED",
            "halt_until": "2026-09-14T04:00:00+00:00",
            "trigger_loss_streak_days": 1,
            "loss_streak_days": 2,
            "consecutive_loss_days_threshold": 2,
        },
    )

    await service._publish_global_halt_risk_alert(
        deployment={
            "deployment_id": 8,
            "package_id": 7,
            "version_id": 17,
            "package_key": "pkg-key",
            "package_name": "TrendTracker New Edition",
        },
        symbol="MNQ",
        side="buy",
        quantity=1.0,
        intent_id="intent-1",
        correlation_id="corr-1",
        risk_event=event,
    )

    assert len(publisher.messages) == 1
    channel, notification = publisher.messages[0]
    assert channel == "notifications"
    assert notification["level"] == "critical"
    assert notification["metadata"]["event"] == "GLOBAL_TRADING_HALTED"
    assert notification["metadata"]["localized_content"]["en"]["title"] == "Risk Alert · daily"


@pytest.mark.asyncio
async def test_runtime_update_payload_recovers_market_data_subscription_state() -> None:
    publisher = _FakeEventPublisher()
    deployment = _deployment_row(deployment_id=8)
    service = StrategySpecService(
        repository=_RuntimeTriggerRepository(deployment), event_publisher=publisher
    )
    captured_runtime_log_kwargs: dict[str, object] = {}

    async def _get_runtime_log_groups(deployment_id: int, **kwargs):
        captured_runtime_log_kwargs.update(kwargs)
        assert deployment_id == 8
        return StrategySpecRuntimeLogGroupsResponse()

    service.get_runtime_log_groups = _get_runtime_log_groups  # type: ignore[method-assign]
    await service._publish_runtime_update(deployment, reason="test")

    assert "recover_market_data" not in captured_runtime_log_kwargs
    assert captured_runtime_log_kwargs["load_history_snapshots"] is True
    assert publisher.messages


@pytest.mark.asyncio
async def test_runtime_update_payload_uses_reloaded_deployment_after_subscription_recovery() -> None:
    initial_deployment = _deployment_row(deployment_id=8)
    repository = _RuntimeLogPublishRepository(initial_deployment)
    publisher = _FakeEventPublisher()
    service = StrategySpecService(repository=repository, event_publisher=publisher)
    binding = {
        "subscriptionId": "MNQ|bar_5m",
        "symbol": "MNQ",
        "stream": "bars",
        "timeframe": "5m",
        "historyLookback": "300 bars",
        "realtimeRequired": True,
        "metadata": {},
    }

    async def _get_runtime_log_groups(_deployment_id: int, **_kwargs):
        repository.deployment = {
            **repository.deployment,
            "subscription_bindings": [dict(binding)],
            "runtime_state": {
                **dict(repository.deployment.get("runtime_state") or {}),
                "subscriptionBindingCount": 1,
            },
        }
        return StrategySpecRuntimeLogGroupsResponse()

    service.get_runtime_log_groups = _get_runtime_log_groups  # type: ignore[method-assign]

    await service._publish_runtime_update(initial_deployment, reason="test")

    payload = publisher.messages[0][1]
    assert payload["deployment"]["subscriptionBindings"] == [binding]


@pytest.mark.asyncio
async def test_signal_rule_engine_emits_runtime_contract_identity() -> None:
    engine = StrategyStudioWorkflowEngine()
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-1",
        name="TrendTracker test",
        executionProfile={"mode": "live", "symbol": "MNQ", "timeframe": "5m"},
    )
    context = WorkflowExecutionContext(
        workflow=workflow,
        inputs={},
        variables={
            "symbol": "MNQ",
            "contractIdentity": {
                "symbol": "MNQ",
                "secType": "FUT",
                "exchange": "CME",
                "currency": "USD",
                "localSymbol": "MNQU6",
                "contractId": 793356225,
                "lastTradeDate": "202609",
            },
        },
    )
    node = StrategyStudioWorkflowNode(
        nodeId="signal",
        type="decision.signal_rule_engine",
        title="Signal",
        config={
            "version": "signal_rule_engine.dsl.v1",
            "direction": "long_only",
            "combine": "all",
            "entryRules": [
                {
                    "id": "close_above_hma",
                    "side": "long",
                    "left": {"type": "bar", "field": "close"},
                    "operator": "gt",
                    "right": {"type": "constant", "value": 0},
                }
            ],
            "exitRules": [],
            "unknownPolicy": "no_signal",
        },
    )

    result = await engine._execute_signal_rule_engine(  # noqa: SLF001
        node,
        {
            "features": {
                "data": {
                    "bars": [
                        {
                            "symbol": "MNQ",
                            "open": 30800.0,
                            "high": 30840.0,
                            "low": 30790.0,
                            "close": 30832.5,
                            "timestamp": "2026-06-16T03:55:00Z",
                        }
                    ],
                    "featureRows": [
                        {
                            "symbol": "MNQ",
                            "close": 30832.5,
                            "hma": 30800.0,
                            "rsi": 55.0,
                            "timestamp": "2026-06-16T03:55:00Z",
                        }
                    ],
                    "latest": {
                        "symbol": "MNQ",
                        "close": 30832.5,
                        "hma": 30800.0,
                        "rsi": 55.0,
                        "timestamp": "2026-06-16T03:55:00Z",
                    }
                }
            }
        },
        context,
    )

    signal = result["data"]
    assert signal["action"] == "BUY"
    assert signal["secType"] == "FUT"
    assert signal["localSymbol"] == "MNQU6"
    assert signal["contractId"] == 793356225
    assert signal["lastTradeDate"] == "202609"


@pytest.mark.asyncio
async def test_runtime_prepares_future_contract_identity_from_spec_symbol() -> None:
    repository = _FakeRepository()
    risk_client = _FakeRiskClient(True)
    orders_client = _FakeOrdersClient()
    event_publisher = _FakeEventPublisher()
    market_data_client = _SubscriptionIdentityClient([], latest_price_error=RuntimeError("boom"))
    service = StrategySpecService(
        repository=repository,
        orders_client=orders_client,
        risk_client=risk_client,
        market_data_client=market_data_client,
        event_publisher=event_publisher,
    )

    async def _workflow_run(*_args, **_kwargs):
        return SimpleNamespace(
            status="completed",
            error=None,
            output={
                "signals": [
                    {
                        "action": "buy",
                        "symbol": "MNQ",
                        "timestamp": "2026-06-16T03:55:00Z",
                    }
                ]
            },
        )

    original_run = strategy_spec_service_module.StrategyStudioWorkflowEngine.run
    strategy_spec_service_module.StrategyStudioWorkflowEngine.run = _workflow_run  # type: ignore[method-assign]
    service._build_workflow_definition = lambda *_args, **_kwargs: SimpleNamespace(  # type: ignore[method-assign]
        workflow_id="wf-1",
        execution_profile=SimpleNamespace(symbol="MNQ", timeframe="5m"),
    )
    service._resolve_signal_node_id = lambda *_args, **_kwargs: "signal_node"  # type: ignore[method-assign]
    service._resolve_runtime_quantity = lambda *_args, **_kwargs: 1.0  # type: ignore[method-assign]
    service._normalize_order_type = lambda *_args, **_kwargs: "market"  # type: ignore[method-assign]
    try:
        deployment = {
            "deployment_id": 8,
            "package_id": 7,
            "version_id": 17,
            "package_key": "pkg-key",
            "package_name": "TrendTracker 2.1 Pro",
            "runtime_override": {},
            "symbol_override": "MNQ",
        }

        await service._emit_runtime_signal_flow(deployment=deployment, bundle=_bundle_stub())
    finally:
        strategy_spec_service_module.StrategyStudioWorkflowEngine.run = original_run  # type: ignore[method-assign]

    assert market_data_client.symbols == ["MNQ"]
    assert len(risk_client.requests) == 1
    assert len(orders_client.intents) == 1
    intent = orders_client.intents[0]
    assert intent["localSymbol"].startswith("MNQ")
    assert intent["localSymbol"] != "MNQ"
    assert intent["lastTradeDate"]
    assert intent["metadata"]["secType"] == "FUT"
    assert event_publisher.messages == []


@pytest.mark.asyncio
async def test_runtime_contract_identity_uses_subscription_before_spec_symbol() -> None:
    market_data_client = _SubscriptionIdentityClient(
        [
            {
                "subscription_id": "MNQ|bar_5m",
                "symbol": "MNQ",
                "sec_type": "FUT",
                "exchange": "CME",
                "currency": "USD",
                "local_symbol": "MNQU6",
                "contract_id": 793356225,
                "last_trade_date": "20260918",
            }
        ],
        latest_price_error=RuntimeError("latest price timed out"),
    )
    service = StrategySpecService(
        repository=_FakeRepository(),
        market_data_client=market_data_client,
    )

    identity = await service._resolve_strategy_runtime_contract_identity(symbol="MNQ")

    assert market_data_client.list_kwargs == {"symbols": ["MNQ"], "cache_ttl_seconds": 2.0}
    assert market_data_client.symbols == []
    assert identity["localSymbol"] == "MNQU6"
    assert identity["contractId"] == 793356225
    assert identity["lastTradeDate"] == "20260918"
    assert service._contract_identity_token(identity) == "conid:793356225"


@pytest.mark.asyncio
async def test_runtime_strategy_signal_uses_prepared_future_contract_identity() -> None:
    repository = _FakeRepository()
    risk_client = _FakeRiskClient(True)
    orders_client = _FakeOrdersClient()
    market_data_client = _LatestPriceContractClient(
        {
            "subscription_id": "MNQ",
            "symbol": "MNQ",
            "price": 30832.5,
            "metadata": {
                "latest_price": {
                    "metadata": {
                        "symbol": "MNQ",
                        "sec_type": "FUT",
                        "exchange": "CME",
                        "currency": "USD",
                        "local_symbol": "MNQU6",
                        "contract_id": 793356225,
                        "lastTradeDateOrContractMonth": "202609",
                    }
                }
            },
        }
    )
    service = StrategySpecService(
        repository=repository,
        orders_client=orders_client,
        risk_client=risk_client,
        market_data_client=market_data_client,
    )

    async def _workflow_run(*_args, **_kwargs):
        contract_identity = dict(_kwargs["variables"]["contractIdentity"])
        return SimpleNamespace(
            status="completed",
            error=None,
            output={
                "signals": [
                    {
                        "action": "buy",
                        "symbol": "MNQ",
                        "timestamp": "2026-06-16T03:55:00Z",
                        **contract_identity,
                    }
                ]
            },
        )

    original_run = strategy_spec_service_module.StrategyStudioWorkflowEngine.run
    strategy_spec_service_module.StrategyStudioWorkflowEngine.run = _workflow_run  # type: ignore[method-assign]
    service._build_workflow_definition = lambda *_args, **_kwargs: SimpleNamespace(  # type: ignore[method-assign]
        workflow_id="wf-1",
        execution_profile=SimpleNamespace(symbol=None, timeframe="5m"),
    )
    service._resolve_signal_node_id = lambda *_args, **_kwargs: "signal_node"  # type: ignore[method-assign]
    service._resolve_runtime_quantity = lambda *_args, **_kwargs: 1.0  # type: ignore[method-assign]
    service._normalize_order_type = lambda *_args, **_kwargs: "market"  # type: ignore[method-assign]
    try:
        deployment = {
            "deployment_id": 8,
            "package_id": 7,
            "version_id": 17,
            "package_key": "pkg-key",
            "package_name": "TrendTracker 2.1 Pro",
            "runtime_override": {},
            "symbol_override": "MNQ",
        }

        await service._emit_runtime_signal_flow(deployment=deployment, bundle=_bundle_stub())
    finally:
        strategy_spec_service_module.StrategyStudioWorkflowEngine.run = original_run  # type: ignore[method-assign]

    assert market_data_client.symbols == ["MNQ"]
    assert len(risk_client.requests) == 1
    assert risk_client.requests[0].local_symbol == "MNQU6"
    assert risk_client.requests[0].contract_id == 793356225
    assert len(orders_client.intents) == 1
    intent = orders_client.intents[0]
    assert intent["localSymbol"] == "MNQU6"
    assert intent["contractId"] == 793356225
    assert intent["lastTradeDate"] == "202609"
    assert intent["metadata"]["localSymbol"] == "MNQU6"
    assert intent["metadata"]["contractId"] == 793356225


@pytest.mark.asyncio
async def test_runtime_loop_executes_only_when_new_bar_arrives(monkeypatch) -> None:
    deployment = {
        "deployment_id": 3,
        "package_id": 3,
        "version_id": 3,
        "package_key": "pkg-key",
        "package_name": "TrendTracker 2.0 Pro MNQ 5m Research Workflow",
        "runtime_profile_key": "algo-trader-local-default",
        "runtime_override": {},
        "runtime_state": {},
        "status": "running",
        "symbol_override": "MNQ",
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
                "historyLookback": "30d",
                "realtimeRequired": True,
                "metadata": {},
            }
        ],
    }
    repository = _RuntimeTriggerRepository(deployment)
    redis_manager = _FakeRedisManager(
        {
            history_cache_bar_key("MNQ", "bar_5m"): [
                {
                    "timestamp": "2026-05-19T01:00:00+00:00",
                    "time": "2026-05-19T01:00:00+00:00",
                    "end": "2026-05-19T01:05:00+00:00",
                    "is_closed": True,
                    "open": 1,
                    "high": 1,
                    "low": 1,
                    "close": 1,
                    "volume": 1,
                }
            ]
        }
    )
    service = StrategySpecService(
        repository=repository,
        redis_manager=redis_manager,  # type: ignore[arg-type]
    )

    async def _ensure_runtime_projection(current: dict):
        return current

    workflow_runs: list[dict] = []

    async def _workflow_run(*_args, **kwargs):
        workflow_runs.append(dict(kwargs.get("variables") or {}))
        return SimpleNamespace(
            status="completed",
            error=None,
            output={"signals": []},
        )

    async def _get_bundle(*_args, **_kwargs):
        return SimpleNamespace()

    service._ensure_runtime_projection = _ensure_runtime_projection  # type: ignore[method-assign]
    service._get_version_bundle_or_raise = _get_bundle  # type: ignore[method-assign]
    monkeypatch.setattr(
        strategy_spec_service_module.StrategyStudioWorkflowEngine,
        "run",
        _workflow_run,
    )
    service._build_workflow_definition = lambda *_args, **_kwargs: SimpleNamespace(  # type: ignore[method-assign]
        workflow_id="wf-1",
        execution_profile=SimpleNamespace(symbol="MNQ", timeframe="5m"),
    )

    await service._run_deployment_once(3)
    await service._run_deployment_once(3)

    assert len(workflow_runs) == 1
    assert workflow_runs[0]["timeframe"] == "5m"
    assert workflow_runs[0]["contractIdentity"]["localSymbol"].startswith("MNQ")

    redis_manager.client.lists[history_cache_bar_key("MNQ", "bar_5m")].append(
        {
            "timestamp": "2026-05-19T01:05:00+00:00",
            "time": "2026-05-19T01:05:00+00:00",
            "end": "2026-05-19T01:10:00+00:00",
            "is_closed": True,
            "open": 1,
            "high": 1,
            "low": 1,
            "close": 1,
            "volume": 1,
        }
    )
    await service._run_deployment_once(3)

    assert len(workflow_runs) == 2
    assert workflow_runs[1]["contractIdentity"]["localSymbol"].startswith("MNQ")
    assert repository.deployment["runtime_state"]["lastProcessedBarTimestamps"] == {
        "MNQ|bar_5m": "2026-05-19T01:10:00+00:00"
    }


@pytest.mark.asyncio
async def test_runtime_loop_processes_cached_bar_when_subscription_control_plane_unavailable(
    monkeypatch,
) -> None:
    deployment = {
        "deployment_id": 46,
        "package_id": 3,
        "version_id": 3,
        "package_key": "pkg-key",
        "package_name": "TrendTracker 2.0 Pro MNQ 5m Research Workflow",
        "runtime_profile_key": "algo-trader-local-default",
        "runtime_override": {},
        "runtime_state": {},
        "status": "running",
        "symbol_override": "MNQ",
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
                "historyLookback": "30d",
                "realtimeRequired": True,
                "metadata": {},
            }
        ],
    }
    repository = _RuntimeTriggerRepository(deployment)
    redis_manager = _FakeRedisManager(
        {
            history_cache_bar_key("MNQ", "bar_5m"): [
                {
                    "timestamp": "2026-05-19T01:10:00+00:00",
                    "time": "2026-05-19T01:10:00+00:00",
                    "end": "2026-05-19T01:15:00+00:00",
                    "is_closed": True,
                    "open": 1,
                    "high": 1,
                    "low": 1,
                    "close": 1,
                    "volume": 1,
                }
            ]
        }
    )
    service = StrategySpecService(
        repository=repository,
        redis_manager=redis_manager,  # type: ignore[arg-type]
    )

    async def _ensure_runtime_projection(current: dict):
        return current

    async def _ensure_market_data_subscriptions(*_args, **_kwargs):
        raise MarketDataServiceUnavailable("Market data client base URL is not configured")

    workflow_runs: list[dict] = []

    async def _workflow_run(*_args, **kwargs):
        workflow_runs.append(dict(kwargs.get("variables") or {}))
        return SimpleNamespace(
            status="completed",
            error=None,
            output={"signals": []},
        )

    async def _get_bundle(*_args, **_kwargs):
        return SimpleNamespace()

    service._ensure_runtime_projection = _ensure_runtime_projection  # type: ignore[method-assign]
    service._ensure_market_data_subscriptions = _ensure_market_data_subscriptions  # type: ignore[method-assign]
    service._get_version_bundle_or_raise = _get_bundle  # type: ignore[method-assign]
    monkeypatch.setattr(
        strategy_spec_service_module.StrategyStudioWorkflowEngine,
        "run",
        _workflow_run,
    )
    service._build_workflow_definition = lambda *_args, **_kwargs: SimpleNamespace(  # type: ignore[method-assign]
        workflow_id="wf-1",
        execution_profile=SimpleNamespace(symbol="MNQ", timeframe="5m"),
    )

    await service._run_deployment_once(46)

    assert len(workflow_runs) == 1
    assert workflow_runs[0]["timeframe"] == "5m"
    assert repository.deployment["runtime_state"]["lastProcessedBarTimestamps"] == {
        "MNQ|bar_5m": "2026-05-19T01:15:00+00:00"
    }
    assert any(
        event.get("event_name") == "strategy_spec.runtime.recoverable_error"
        for event in repository.events
    )


@pytest.mark.asyncio
async def test_runtime_loop_retries_the_same_bar_after_workflow_dependency_recovers(
    monkeypatch,
) -> None:
    deployment = {
        "deployment_id": 47,
        "package_id": 3,
        "version_id": 3,
        "package_key": "pkg-key",
        "package_name": "Invalid workflow",
        "runtime_profile_key": "algo-trader-local-default",
        "runtime_override": {},
        "runtime_state": {},
        "status": "running",
        "symbol_override": "MNQ",
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
                "historyLookback": "300 bars",
                "realtimeRequired": True,
                "metadata": {},
            }
        ],
    }
    repository = _RuntimeTriggerRepository(deployment)
    redis_manager = _FakeRedisManager(
        {
            history_cache_bar_key("MNQ", "bar_5m"): [
                {
                    "timestamp": "2026-05-19T01:10:00+00:00",
                    "time": "2026-05-19T01:10:00+00:00",
                    "end": "2026-05-19T01:15:00+00:00",
                    "is_closed": True,
                    "open": 1,
                    "high": 1,
                    "low": 1,
                    "close": 1,
                    "volume": 1,
                }
            ]
        }
    )
    publisher = _FakeEventPublisher()
    service = StrategySpecService(
        repository=repository,
        redis_manager=redis_manager,  # type: ignore[arg-type]
        event_publisher=publisher,
    )

    async def _ensure_runtime_projection(current: dict):
        return current

    workflow_should_fail = True

    async def _workflow_run(*_args, **_kwargs):
        if workflow_should_fail:
            return SimpleNamespace(
                status="failed",
                error="workflow validation failed",
                output=None,
                validation_issues=[
                    {
                        "severity": "error",
                        "path": "nodes[0].config.version",
                        "message": "missing version",
                    }
                ],
            )
        return SimpleNamespace(status="completed", error=None, output={"signals": []})

    async def _get_bundle(*_args, **_kwargs):
        return SimpleNamespace()

    service._ensure_runtime_projection = _ensure_runtime_projection  # type: ignore[method-assign]
    service._get_version_bundle_or_raise = _get_bundle  # type: ignore[method-assign]
    monkeypatch.setattr(
        strategy_spec_service_module.StrategyStudioWorkflowEngine,
        "run",
        _workflow_run,
    )
    service._build_workflow_definition = lambda *_args, **_kwargs: SimpleNamespace(  # type: ignore[method-assign]
        workflow_id="wf-invalid",
        execution_profile=SimpleNamespace(symbol="MNQ", timeframe="5m"),
    )

    async def _publish_runtime_update(*_args, **_kwargs):
        return None

    service._publish_runtime_update = _publish_runtime_update  # type: ignore[method-assign]

    await service._run_deployment_once(47)
    await service._run_deployment_once(47)

    assert repository.deployment["runtime_state"].get("lastProcessedBarTimestamps") is None
    failed_evaluations = [
        event
        for event in repository.events
        if event.get("event_name") == "workflow.evaluated"
        and event.get("severity") == "error"
    ]
    assert len(failed_evaluations) == 2
    assert repository.deployment["runtime_state"]["lastSeenBarTimestamps"] == {
        "MNQ|bar_5m": "2026-05-19T01:15:00+00:00"
    }
    assert repository.deployment["runtime_state"]["lastAttemptedBarTimestamps"] == {
        "MNQ|bar_5m": "2026-05-19T01:15:00+00:00"
    }
    blocking_error = repository.deployment["runtime_state"]["runtimeBlockingError"]
    assert blocking_error["code"] == "workflow_validation_failed"
    assert "nodes[0].config.version" in blocking_error["detail"]
    alerts = [
        payload
        for channel, payload in publisher.messages
        if channel == "notifications"
        and payload.get("metadata", {}).get("event") == "strategy_runtime_error"
    ]
    assert len(alerts) == 1

    workflow_should_fail = False
    await service._run_deployment_once(47)
    assert "runtimeBlockingError" not in repository.deployment["runtime_state"]
    assert repository.deployment["runtime_state"]["lastSucceededBarTimestamps"] == {
        "MNQ|bar_5m": "2026-05-19T01:15:00+00:00"
    }

    redis_manager.client.lists[history_cache_bar_key("MNQ", "bar_5m")].append(
        {
            "timestamp": "2026-05-19T01:15:00+00:00",
            "time": "2026-05-19T01:15:00+00:00",
            "end": "2026-05-19T01:20:00+00:00",
            "is_closed": True,
            "open": 1,
            "high": 1,
            "low": 1,
            "close": 1,
            "volume": 1,
        }
    )
    await service._run_deployment_once(47)
    assert "runtimeBlockingError" not in repository.deployment["runtime_state"]
    assert repository.deployment["runtime_state"]["lastSucceededBarTimestamps"] == {
        "MNQ|bar_5m": "2026-05-19T01:20:00+00:00"
    }


def test_subscription_recovery_is_not_queued_for_runtime_blocking_error() -> None:
    service = StrategySpecService(
        repository=_FakeRepository(),
        market_data_client=SimpleNamespace(),  # type: ignore[arg-type]
    )
    deployment = {
        "deployment_id": 47,
        "runtime_state": {
            "runtimeBlockingError": {
                "code": "workflow_validation_failed",
                "versionId": 17,
            },
        },
        "version_id": 17,
        "subscription_bindings": [{"subscriptionId": "MNQ|bar_5m"}],
    }

    assert service._queue_market_data_subscription_recovery(deployment) == "none"
    assert service._subscription_recovery_tasks == {}


@pytest.mark.asyncio
async def test_runtime_projection_preserves_existing_subscription_bindings() -> None:
    existing_binding = {
        "subscriptionId": "MNQ|bar_5m",
        "symbol": "MNQ",
        "stream": "bars",
        "timeframe": "5m",
        "historyLookback": "300 bars",
        "realtimeRequired": True,
        "metadata": {},
    }
    deployment = {
        "deployment_id": 48,
        "package_id": 3,
        "version_id": 3,
        "package_key": "pkg-key",
        "package_name": "Runtime Projection",
        "runtime_profile_key": "algo-trader-local-default",
        "runtime_override": {},
        "runtime_state": {},
        "status": "running",
        "symbol_override": "MNQ",
        "run_id": "spec-deployment-48",
        "started_at": "2026-05-19T01:00:00+00:00",
        "last_heartbeat_at": "2026-05-19T01:00:00+00:00",
        "subscription_bindings": [dict(existing_binding)],
    }
    repository = _RuntimeTriggerRepository(deployment)
    service = StrategySpecService(repository=repository)

    async def _get_bundle(*_args, **_kwargs):
        return SimpleNamespace()

    async def _ensure_events(**_kwargs):
        return None

    service._get_version_bundle_or_raise = _get_bundle  # type: ignore[method-assign]
    service._build_subscription_bindings = lambda *_args, **_kwargs: []  # type: ignore[method-assign]
    service._build_runtime_state = lambda _bundle, **kwargs: {  # type: ignore[method-assign]
        "subscriptionBindingCount": len(kwargs["subscription_bindings"]),
        "subscriptionIds": [
            item["subscriptionId"] for item in kwargs["subscription_bindings"]
        ],
    }
    service._ensure_runtime_events_for_deployment = _ensure_events  # type: ignore[method-assign]

    updated = await service._ensure_runtime_projection(deployment, force=True)

    assert repository.deployment["subscription_bindings"] == [existing_binding]
    assert updated["subscription_bindings"] == [existing_binding]
    assert repository.deployment["runtime_state"]["subscriptionBindingCount"] == 1


@pytest.mark.asyncio
async def test_mark_market_data_subscriptions_ensured_does_not_overwrite_existing_bindings() -> None:
    existing_binding = {
        "subscriptionId": "MNQ|bar_5m",
        "symbol": "MNQ",
        "stream": "bars",
        "timeframe": "5m",
        "historyLookback": "300 bars",
        "realtimeRequired": True,
        "metadata": {},
    }
    deployment = {
        "deployment_id": 49,
        "package_id": 3,
        "version_id": 3,
        "runtime_state": {},
        "subscription_bindings": [dict(existing_binding)],
    }
    repository = _RuntimeTriggerRepository(deployment)
    service = StrategySpecService(repository=repository)

    updated = await service._mark_market_data_subscriptions_ensured(
        deployment,
        subscription_bindings=[],
    )

    assert repository.deployment["subscription_bindings"] == [existing_binding]
    assert updated["subscription_bindings"] == [existing_binding]
    assert repository.deployment["runtime_state"]["subscriptionOwnerId"] == "spec-deployment:49"


@pytest.mark.asyncio
async def test_runtime_loop_uses_cached_bar_when_processed_timestamp_is_stale() -> None:
    processed_at = datetime.now(timezone.utc) - timedelta(minutes=10)
    cached_at = (datetime.now(timezone.utc) - timedelta(minutes=5)).replace(microsecond=0)
    cached_end = cached_at + timedelta(minutes=5)
    deployment = {
        "deployment_id": 35,
        "package_id": 3,
        "version_id": 3,
        "package_key": "pkg-key",
        "package_name": "TrendTracker Stale Latest Bar",
        "runtime_profile_key": "algo-trader-local-default",
        "runtime_override": {},
        "runtime_state": {
            "lastProcessedBarTimestamps": {
                "MNQ|bar_5m": processed_at.isoformat(),
            }
        },
        "status": "running",
        "symbol_override": "MNQ",
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
                "historyLookback": "30d",
                "realtimeRequired": True,
                "metadata": {},
            }
        ],
    }
    repository = _RuntimeTriggerRepository(deployment)
    redis_manager = _FakeRedisManager(
        {
            history_cache_bar_key("MNQ", "bar_5m"): [
                {
                    "timestamp": cached_at.isoformat(),
                    "time": cached_at.isoformat(),
                    "end": cached_end.isoformat(),
                    "open": 1,
                    "high": 1,
                    "low": 1,
                    "close": 1,
                    "volume": 1,
                    "is_closed": True,
                }
            ]
        }
    )
    service = StrategySpecService(
        repository=repository,
        redis_manager=redis_manager,  # type: ignore[arg-type]
    )

    async def _ensure_runtime_projection(current: dict):
        return current

    workflow_runs: list[dict] = []

    async def _workflow_run(*_args, **kwargs):
        workflow_runs.append(dict(kwargs.get("variables") or {}))
        return SimpleNamespace(
            status="completed",
            error=None,
            output={"signals": []},
        )

    async def _get_bundle(*_args, **_kwargs):
        return SimpleNamespace()

    service._ensure_runtime_projection = _ensure_runtime_projection  # type: ignore[method-assign]
    service._get_version_bundle_or_raise = _get_bundle  # type: ignore[method-assign]
    StrategyStudioWorkflowEngine.run = _workflow_run  # type: ignore[method-assign]
    service._build_workflow_definition = lambda *_args, **_kwargs: SimpleNamespace(  # type: ignore[method-assign]
        workflow_id="wf-1",
        execution_profile=SimpleNamespace(symbol="MNQ", timeframe="5m"),
    )

    await service._run_deployment_once(35)

    assert len(workflow_runs) == 1
    assert workflow_runs[0]["symbol"] == "MNQ"
    assert workflow_runs[0]["runtimeMode"] == "realtime"
    assert workflow_runs[0]["__runtimeSignalState__"] == {"signals": []}
    assert workflow_runs[0]["timeframe"] == "5m"
    assert workflow_runs[0]["eventTimestamp"] == cached_end.isoformat()
    assert workflow_runs[0]["contractIdentity"]["localSymbol"].startswith("MNQ")
    assert repository.deployment["runtime_state"]["lastProcessedBarTimestamps"] == {
        "MNQ|bar_5m": cached_end.isoformat()
    }


@pytest.mark.asyncio
async def test_runtime_records_processed_timestamps_for_loaded_workflow_timeframes() -> None:
    deployment = {
        "deployment_id": 51,
        "package_id": 3,
        "version_id": 3,
        "status": "running",
        "runtime_state": {
            "lastProcessedBarTimestamps": {
                "MNQ|bar_1h": "2026-05-19T10:00:00+00:00",
            },
        },
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
            },
            {
                "subscriptionId": "MNQ|bar_1h",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "1h",
            },
        ],
    }
    repository = _RuntimeTriggerRepository(deployment)
    redis_manager = _FakeRedisManager(
        {
            history_cache_bar_key("MNQ", "bar_5m"): [
                {
                    "timestamp": "2026-05-19T14:50:00+00:00",
                    "time": "2026-05-19T14:50:00+00:00",
                    "end": "2026-05-19T14:55:00+00:00",
                    "is_closed": True,
                }
            ],
            history_cache_bar_key("MNQ", "bar_1h"): [
                {
                    "timestamp": "2026-05-19T13:00:00+00:00",
                    "time": "2026-05-19T13:00:00+00:00",
                    "end": "2026-05-19T14:00:00+00:00",
                    "is_closed": True,
                }
            ],
        }
    )
    service = StrategySpecService(
        repository=repository,
        redis_manager=redis_manager,  # type: ignore[arg-type]
    )
    workflow = SimpleNamespace(
        execution_profile=SimpleNamespace(symbol="MNQ", timeframe="5m"),
        nodes=[
            SimpleNamespace(
                node_id="mnq_5m_bars",
                type="source.market_bars",
                config={"symbol": "MNQ", "timeframe": "5m"},
            ),
            SimpleNamespace(
                node_id="mnq_1h_bars",
                type="source.market_bars",
                config={"symbol": "MNQ", "timeframe": "1h"},
            ),
        ],
    )

    updated = await service._record_processed_workflow_bars(
        deployment,
        workflow=workflow,  # type: ignore[arg-type]
        workflow_inputs={
            "mnq_5m_bars": [
                {
                    "timestamp": "2026-05-19T14:55:00+00:00",
                    "time": "2026-05-19T14:55:00+00:00",
                    "end": "2026-05-19T15:00:00+00:00",
                    "is_closed": True,
                }
            ],
            "mnq_1h_bars": [
                {
                    "timestamp": "2026-05-19T14:00:00+00:00",
                    "time": "2026-05-19T14:00:00+00:00",
                    "end": "2026-05-19T15:00:00+00:00",
                    "is_closed": True,
                }
            ],
        },
    )

    assert updated["runtime_state"]["lastProcessedBarTimestamps"] == {
        "MNQ|bar_1h": "2026-05-19T15:00:00+00:00",
        "MNQ|bar_5m": "2026-05-19T15:00:00+00:00",
    }


def test_workflow_market_input_issues_block_missing_required_timeframe() -> None:
    deployment = {
        "deployment_id": 51,
        "symbol_override": "MNQ",
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
            },
            {
                "subscriptionId": "MNQ|bar_1h",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "1h",
            },
        ],
    }
    service = StrategySpecService()
    workflow = SimpleNamespace(
        execution_profile=SimpleNamespace(symbol="MNQ", timeframe="5m"),
        nodes=[
            SimpleNamespace(
                node_id="mnq_5m_bars",
                type="source.market_bars",
                config={"symbol": "MNQ", "timeframe": "5m"},
            ),
            SimpleNamespace(
                node_id="mnq_1h_bars",
                type="source.market_bars",
                config={"symbol": "MNQ", "timeframe": "1h"},
            ),
        ],
    )

    issues = service._workflow_market_input_issues(
        workflow=workflow,  # type: ignore[arg-type]
        deployment=deployment,
        workflow_inputs={
            "mnq_5m_bars": [
                {
                    "timestamp": "2026-05-19T14:55:00+00:00",
                    "time": "2026-05-19T14:55:00+00:00",
                    "end": "2026-05-19T15:00:00+00:00",
                    "is_closed": True,
                }
            ]
        },
        evaluation_at=datetime(2026, 5, 19, 15, 0, tzinfo=timezone.utc),
    )

    assert issues == [
        {
            "nodeId": "mnq_1h_bars",
            "symbol": "MNQ",
            "timeframe": "1h",
            "subscriptionId": "MNQ|bar_1h",
            "reason": "missing_required_market_bars",
        }
    ]


@pytest.mark.asyncio
async def test_runtime_records_processed_timestamps_from_workflow_node_outputs() -> None:
    deployment = {
        "deployment_id": 52,
        "package_id": 3,
        "version_id": 3,
        "status": "running",
        "runtime_state": {},
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_1h",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "1h",
            },
            {
                "subscriptionId": "MNQ|bar_1d",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "1d",
            },
        ],
    }
    repository = _RuntimeTriggerRepository(deployment)
    service = StrategySpecService(repository=repository)
    workflow = SimpleNamespace(
        execution_profile=SimpleNamespace(symbol="MNQ", timeframe="5m"),
        nodes=[
            SimpleNamespace(
                node_id="mnq_1h_bars",
                type="source.market_bars",
                config={"symbol": "MNQ", "timeframe": "1h"},
            ),
            SimpleNamespace(
                node_id="mnq_1d_bars",
                type="source.market_bars",
                config={"symbol": "MNQ", "timeframe": "1d"},
            ),
        ],
    )

    updated = await service._record_processed_workflow_bars(
        deployment,
        workflow=workflow,  # type: ignore[arg-type]
        workflow_inputs={},
        workflow_node_runs=[
            SimpleNamespace(
                node_id="mnq_1h_bars",
                output={
                    "data": {
                        "bars": [
                            {
                                "timestamp": "2026-05-19T14:00:00+00:00",
                                "time": "2026-05-19T14:00:00+00:00",
                            }
                        ]
                    }
                },
            ),
            SimpleNamespace(
                node_id="mnq_1d_bars",
                output={
                    "bars": [
                        {
                            "timestamp": "2026-05-19T00:00:00+00:00",
                            "time": "2026-05-19T00:00:00+00:00",
                            "end": "2026-05-20T00:00:00+00:00",
                            "is_closed": True,
                        }
                    ]
                },
            ),
        ],
    )

    assert updated["runtime_state"]["lastProcessedBarTimestamps"] == {
        "MNQ|bar_1d": "2026-05-20T00:00:00+00:00",
        "MNQ|bar_1h": "2026-05-19T15:00:00+00:00",
    }


@pytest.mark.asyncio
async def test_runtime_records_newer_node_output_over_stale_workflow_input() -> None:
    deployment = {
        "deployment_id": 53,
        "runtime_state": {},
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_1h",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "1h",
            }
        ],
    }
    repository = _RuntimeTriggerRepository(deployment)
    service = StrategySpecService(repository=repository)
    workflow = SimpleNamespace(
        execution_profile=SimpleNamespace(symbol="MNQ", timeframe="1h"),
        nodes=[
            SimpleNamespace(
                node_id="mnq_1h_bars",
                type="source.market_bars",
                config={"symbol": "MNQ", "timeframe": "1h"},
            )
        ],
    )

    updated = await service._record_processed_workflow_bars(
        deployment,
        workflow=workflow,  # type: ignore[arg-type]
        workflow_inputs={
            "mnq_1h_bars": [
                {
                    "timestamp": "2026-05-19T07:00:00+00:00",
                    "end": "2026-05-19T08:00:00+00:00",
                    "is_closed": True,
                }
            ]
        },
        workflow_node_runs=[
            SimpleNamespace(
                node_id="mnq_1h_bars",
                output={
                    "bars": [
                        {
                            "timestamp": "2026-05-19T08:00:00+00:00",
                            "end": "2026-05-19T09:00:00+00:00",
                            "is_closed": True,
                        }
                    ]
                },
            )
        ],
    )

    assert updated["runtime_state"]["lastProcessedBarTimestamps"] == {
        "MNQ|bar_1h": "2026-05-19T09:00:00+00:00",
    }


@pytest.mark.asyncio
async def test_runtime_loop_does_not_synthesize_missing_next_bar_from_previous_bar() -> None:
    deployment = {
        "deployment_id": 36,
        "package_id": 3,
        "version_id": 3,
        "status": "running",
        "run_id": "spec-deployment-36",
        "runtime_state": {
            "status": "running",
            "lastProcessedBarTimestamps": {
                "MNQ|bar_5m": "2026-05-19T01:05:00+00:00",
            },
        },
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
                "historyLookback": "30d",
                "realtimeRequired": True,
                "metadata": {},
            }
        ],
    }
    repository = _RuntimeTriggerRepository(deployment)
    # Cached timestamps are bar opens; the processed cursor is the bar close.
    redis_manager = _FakeRedisManager(
        {
            history_cache_bar_key("MNQ", "bar_5m"): [
                {
                    "timestamp": "2026-05-19T01:00:00+00:00",
                    "time": "2026-05-19T01:00:00+00:00",
                    "open": 1,
                    "high": 2,
                    "low": 1,
                    "close": 2,
                    "volume": 1,
                }
            ]
        }
    )
    service = StrategySpecService(
        repository=repository,
        redis_manager=redis_manager,  # type: ignore[arg-type]
    )

    async def _ensure_runtime_projection(current: dict):
        return current

    workflow_runs: list[dict] = []

    async def _workflow_run(*_args, **kwargs):
        workflow_runs.append(dict(kwargs.get("variables") or {}))
        return SimpleNamespace(status="completed", error=None, output={"signals": []})

    async def _get_bundle(*_args, **_kwargs):
        return SimpleNamespace()

    service._ensure_runtime_projection = _ensure_runtime_projection  # type: ignore[method-assign]
    service._get_version_bundle_or_raise = _get_bundle  # type: ignore[method-assign]
    StrategyStudioWorkflowEngine.run = _workflow_run  # type: ignore[method-assign]
    service._build_workflow_definition = lambda *_args, **_kwargs: SimpleNamespace(  # type: ignore[method-assign]
        workflow_id="wf-1",
        execution_profile=SimpleNamespace(symbol="MNQ", timeframe="5m"),
    )

    await service._run_deployment_once(36)

    assert workflow_runs == []
    assert repository.deployment["runtime_state"]["lastProcessedBarTimestamps"] == {
        "MNQ|bar_5m": "2026-05-19T01:05:00+00:00"
    }


@pytest.mark.asyncio
async def test_runtime_loop_does_not_process_latest_unclosed_bar() -> None:
    deployment = {
        "deployment_id": 37,
        "package_id": 3,
        "version_id": 3,
        "status": "running",
        "run_id": "spec-deployment-37",
        "runtime_state": {
            "status": "running",
            "lastProcessedBarTimestamps": {
                "MNQ|bar_5m": "2026-05-19T01:05:00+00:00",
            },
        },
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
                "historyLookback": "30d",
                "realtimeRequired": True,
                "metadata": {},
            }
        ],
    }
    repository = _RuntimeTriggerRepository(deployment)
    # Cached timestamps are bar opens; the processed cursor is the bar close.
    redis_manager = _FakeRedisManager(
        {
            history_cache_bar_key("MNQ", "bar_5m"): [
                {
                    "timestamp": "2026-05-19T01:00:00+00:00",
                    "time": "2026-05-19T01:00:00+00:00",
                    "open": 1,
                    "high": 2,
                    "low": 1,
                    "close": 2,
                    "volume": 1,
                    "is_closed": True,
                },
                {
                    "timestamp": "2026-05-19T01:10:00+00:00",
                    "time": "2026-05-19T01:10:00+00:00",
                    "open": 2,
                    "high": 3,
                    "low": 2,
                    "close": 3,
                    "volume": 1,
                    "is_closed": False,
                },
            ]
        }
    )
    service = StrategySpecService(
        repository=repository,
        redis_manager=redis_manager,  # type: ignore[arg-type]
    )

    async def _ensure_runtime_projection(current: dict):
        return current

    workflow_runs: list[dict] = []

    async def _workflow_run(*_args, **kwargs):
        workflow_runs.append(dict(kwargs.get("variables") or {}))
        return SimpleNamespace(status="completed", error=None, output={"signals": []})

    async def _get_bundle(*_args, **_kwargs):
        return SimpleNamespace()

    service._ensure_runtime_projection = _ensure_runtime_projection  # type: ignore[method-assign]
    service._get_version_bundle_or_raise = _get_bundle  # type: ignore[method-assign]
    StrategyStudioWorkflowEngine.run = _workflow_run  # type: ignore[method-assign]
    service._build_workflow_definition = lambda *_args, **_kwargs: SimpleNamespace(  # type: ignore[method-assign]
        workflow_id="wf-1",
        execution_profile=SimpleNamespace(symbol="MNQ", timeframe="5m"),
    )

    await service._run_deployment_once(37)

    assert workflow_runs == []
    assert repository.deployment["runtime_state"]["lastProcessedBarTimestamps"] == {
        "MNQ|bar_5m": "2026-05-19T01:05:00+00:00"
    }


@pytest.mark.asyncio
async def test_runtime_loop_retries_failed_bar_trigger_without_marking_it_processed() -> None:
    deployment = {
        "deployment_id": 4,
        "package_id": 4,
        "version_id": 4,
        "package_key": "pkg-key",
        "package_name": "Runtime Failure",
        "runtime_profile_key": "algo-trader-local-default",
        "runtime_override": {},
        "runtime_state": {},
        "status": "running",
        "symbol_override": "MNQ",
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
                "historyLookback": "30d",
                "realtimeRequired": True,
                "metadata": {},
            }
        ],
    }
    repository = _RuntimeTriggerRepository(deployment)
    redis_manager = _FakeRedisManager(
        {
            history_cache_bar_key("MNQ", "bar_5m"): [
                {
                    "timestamp": "2026-05-19T01:05:00+00:00",
                    "time": "2026-05-19T01:05:00+00:00",
                    "end": "2026-05-19T01:10:00+00:00",
                    "open": 1,
                    "high": 1,
                    "low": 1,
                    "close": 1,
                    "volume": 1,
                    "is_closed": True,
                }
            ]
        }
    )
    service = StrategySpecService(
        repository=repository,
        redis_manager=redis_manager,  # type: ignore[arg-type]
    )

    async def _ensure_runtime_projection(current: dict):
        return current

    workflow_runs: list[dict] = []

    async def _workflow_run(*_args, **kwargs):
        workflow_runs.append(dict(kwargs.get("variables") or {}))
        return SimpleNamespace(
            status="failed",
            error="Market data service request timed out: ReadTimeout",
            output=None,
        )

    async def _get_bundle(*_args, **_kwargs):
        return SimpleNamespace()

    service._ensure_runtime_projection = _ensure_runtime_projection  # type: ignore[method-assign]
    service._get_version_bundle_or_raise = _get_bundle  # type: ignore[method-assign]
    StrategyStudioWorkflowEngine.run = _workflow_run  # type: ignore[method-assign]
    service._build_workflow_definition = lambda *_args, **_kwargs: SimpleNamespace(  # type: ignore[method-assign]
        workflow_id="wf-1",
        execution_profile=SimpleNamespace(symbol="MNQ", timeframe="5m"),
    )

    await service._run_deployment_once(4)
    await service._run_deployment_once(4)

    assert len(workflow_runs) == 2
    assert "lastProcessedBarTimestamps" not in repository.deployment["runtime_state"]


@pytest.mark.asyncio
async def test_runtime_loop_fails_closed_when_market_bar_cache_has_no_closed_bar() -> None:
    deployment = {
        "deployment_id": 5,
        "package_id": 5,
        "version_id": 5,
        "package_key": "pkg-key",
        "package_name": "Runtime Waiting For Cache",
        "runtime_profile_key": "algo-trader-local-default",
        "runtime_override": {},
        "runtime_state": {},
        "status": "running",
        "symbol_override": "MNQ",
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
                "historyLookback": "30d",
                "realtimeRequired": True,
                "metadata": {},
            }
        ],
    }
    repository = _RuntimeTriggerRepository(deployment)
    redis_manager = _FakeRedisManager(
        {
            history_cache_bar_key("MNQ", "bar_5m"): [
                {
                    "timestamp": "2026-05-19T01:05:00+00:00",
                    "time": "2026-05-19T01:05:00+00:00",
                    "open": 1,
                    "high": 1,
                    "low": 1,
                    "close": 1,
                    "volume": 1,
                    "is_closed": False,
                }
            ]
        }
    )
    service = StrategySpecService(
        repository=repository,
        redis_manager=redis_manager,  # type: ignore[arg-type]
    )
    queued_recoveries: list[int] = []
    workflow_runs: list[dict] = []

    async def _ensure_runtime_projection(current: dict):
        return current

    async def _workflow_run(*_args, **kwargs):
        workflow_runs.append(dict(kwargs.get("variables") or {}))
        return SimpleNamespace(status="completed", error=None, output={"signals": []})

    async def _get_bundle(*_args, **_kwargs):
        return SimpleNamespace()

    service._ensure_runtime_projection = _ensure_runtime_projection  # type: ignore[method-assign]
    service._get_version_bundle_or_raise = _get_bundle  # type: ignore[method-assign]
    service._queue_market_data_subscription_recovery = lambda deployment_id, **_kwargs: queued_recoveries.append(deployment_id) or True  # type: ignore[method-assign]
    StrategyStudioWorkflowEngine.run = _workflow_run  # type: ignore[method-assign]
    service._build_workflow_definition = lambda *_args, **_kwargs: SimpleNamespace(  # type: ignore[method-assign]
        workflow_id="wf-1",
        execution_profile=SimpleNamespace(symbol="MNQ", timeframe="5m"),
        nodes=[
            SimpleNamespace(
                enabled=True,
                type="source.market_bars",
                node_id="bars-source",
                config={"symbol": "MNQ", "timeframe": "5m"},
            )
        ],
    )

    await service._run_deployment_once(5)

    assert workflow_runs == []
    assert [item["deployment_id"] for item in queued_recoveries] == [5]
    assert repository.deployment["runtime_state"].get("lastProcessedBarTimestamps") is None
    assert any(event.get("event_name") == "workflow.input_blocked" for event in repository.events)


@pytest.mark.asyncio
async def test_runtime_loop_skips_startup_when_latest_bar_is_not_available() -> None:
    deployment = {
        "deployment_id": 8,
        "package_id": 8,
        "version_id": 8,
        "package_key": "pkg-key",
        "package_name": "No Latest Bar Yet",
        "runtime_profile_key": "algo-trader-local-default",
        "runtime_override": {},
        "runtime_state": {},
        "status": "running",
        "symbol_override": "MNQ",
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
                "historyLookback": "30d",
                "realtimeRequired": True,
                "metadata": {},
            }
        ],
    }
    repository = _RuntimeTriggerRepository(deployment)
    service = StrategySpecService(
        repository=repository,
        market_data_client=SimpleNamespace(),
    )

    async def _ensure_runtime_projection(current: dict):
        return current

    async def _get_bundle(*_args, **_kwargs):
        return SimpleNamespace()

    async def _fetch_latest_bar(*_args, **_kwargs):
        raise MarketDataServiceResponseError(404, "No bar data available for symbol")

    workflow_runs: list[dict] = []

    async def _workflow_run(*_args, **kwargs):
        workflow_runs.append(dict(kwargs.get("variables") or {}))
        return SimpleNamespace(status="completed", error=None, output={"signals": []})

    service._ensure_runtime_projection = _ensure_runtime_projection  # type: ignore[method-assign]
    service._get_version_bundle_or_raise = _get_bundle  # type: ignore[method-assign]
    StrategyStudioWorkflowEngine.run = _workflow_run  # type: ignore[method-assign]
    service._build_workflow_definition = lambda *_args, **_kwargs: SimpleNamespace(  # type: ignore[method-assign]
        workflow_id="wf-1",
        execution_profile=SimpleNamespace(symbol="MNQ", timeframe="5m"),
    )
    service._market_data_client.fetch_latest_bar = _fetch_latest_bar  # type: ignore[attr-defined]

    await service._run_deployment_once(8)
    assert len(workflow_runs) == 1
    assert workflow_runs[0]["symbol"] == "MNQ"
    assert workflow_runs[0]["runtimeMode"] == "realtime"
    assert workflow_runs[0]["__runtimeSignalState__"] == {"signals": []}
    assert workflow_runs[0]["timeframe"] == "5m"
    assert workflow_runs[0]["contractIdentity"]["localSymbol"].startswith("MNQ")
    assert repository.deployment["runtime_state"].get("lastProcessedBarTimestamps") is None


def test_runtime_signal_extraction_does_not_fallback_to_historical_signals() -> None:
    output = {
        "signals": [
            {
                "symbol": "MNQ",
                "action": "BUY",
                "timestamp": "2026-05-25T04:20:00+00:00",
            }
        ],
        "runtimeSignals": [],
        "latestSignal": None,
    }

    assert StrategySpecService._extract_signal_list(output) == [
        {
            "symbol": "MNQ",
            "action": "BUY",
            "timestamp": "2026-05-25T04:20:00+00:00",
        }
    ]
    assert StrategySpecService._extract_runtime_signal_list(output) == []


@pytest.mark.asyncio
async def test_resume_running_deployments_continues_after_single_failure() -> None:
    repository = _ResumeRepository(
        [
            {"deployment_id": 7, "status": "running"},
            {"deployment_id": 8, "status": "running"},
            {"deployment_id": 9, "status": "stopped"},
        ]
    )
    service = StrategySpecService(repository=repository)

    resumed: list[int] = []

    async def _ensure_runtime_projection(deployment: dict):
        deployment_id = int(deployment["deployment_id"])
        if deployment_id == 7:
            raise RuntimeError("event insert failed")
        return deployment

    async def _ensure_market_data_subscriptions(deployment: dict, **_kwargs):
        resumed.append(int(deployment["deployment_id"]))

    async def _ensure_runtime_task(deployment_id: int):
        resumed.append(deployment_id * 100)

    service._ensure_runtime_projection = _ensure_runtime_projection  # type: ignore[method-assign]
    service._ensure_market_data_subscriptions = _ensure_market_data_subscriptions  # type: ignore[method-assign]
    service._ensure_runtime_task = _ensure_runtime_task  # type: ignore[method-assign]

    await service.resume_running_deployments()

    assert resumed == [8, 800]


@pytest.mark.asyncio
async def test_resume_running_deployments_recovers_active_error_deployments() -> None:
    repository = _ResumeRepository(
        [
            {
                "deployment_id": 11,
                "status": "error",
                "started_at": "2026-05-29T20:00:00+00:00",
                "stopped_at": None,
                "runtime_state": {"status": "running"},
            },
            {
                "deployment_id": 12,
                "status": "error",
                "started_at": "2026-05-29T20:00:00+00:00",
                "stopped_at": "2026-05-29T20:05:00+00:00",
                "runtime_state": {"status": "stopped"},
            },
        ]
    )
    service = StrategySpecService(repository=repository)
    resumed: list[int] = []

    async def _ensure_runtime_projection(deployment: dict):
        resumed.append(int(deployment["deployment_id"]))
        return deployment

    async def _ensure_market_data_subscriptions(deployment: dict, **_kwargs):
        resumed.append(int(deployment["deployment_id"]) * 10)
        return deployment

    async def _ensure_runtime_task(deployment_id: int):
        resumed.append(deployment_id * 100)

    service._ensure_runtime_projection = _ensure_runtime_projection  # type: ignore[method-assign]
    service._ensure_market_data_subscriptions = _ensure_market_data_subscriptions  # type: ignore[method-assign]
    service._ensure_runtime_task = _ensure_runtime_task  # type: ignore[method-assign]

    await service.resume_running_deployments()

    assert repository.status_updates == [(11, "running")]
    assert resumed == [11, 110, 1100]


@pytest.mark.asyncio
async def test_resume_running_deployments_skips_market_data_start_when_snapshot_present() -> None:
    deployment = {
        "deployment_id": 31,
        "status": "running",
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
            }
        ],
    }
    repository = _ResumeRepository([deployment])
    fresh_at = datetime.now(timezone.utc).isoformat()
    subscription_client = _SubscriptionSnapshotClient(
        [
            {
                "subscription_id": "MNQ|bar_5m",
                "bar_subscribers": [
                    {
                        "owner_id": "spec-deployment:31",
                        "subscribed_at": fresh_at,
                        "pushed_at": fresh_at,
                    }
                ],
            }
        ]
    )
    service = StrategySpecService(
        repository=repository,
        market_data_client=subscription_client,
    )
    calls: list[str] = []

    async def _ensure_runtime_projection(current: dict, **_kwargs):
        calls.append("project")
        return current

    async def _ensure_market_data_subscriptions(_current: dict, **_kwargs):
        calls.append("start")

    async def _sync_history_cache_targets(_current: dict, *_args, **_kwargs):
        calls.append("history")

    async def _ensure_runtime_task(_deployment_id: int):
        calls.append("runtime")

    async def _wake_pending(_deployment: dict, **_kwargs):
        calls.append("wake")
        return True

    service._ensure_runtime_projection = _ensure_runtime_projection  # type: ignore[method-assign]
    service._ensure_market_data_subscriptions = _ensure_market_data_subscriptions  # type: ignore[method-assign]
    service._sync_history_cache_targets = _sync_history_cache_targets  # type: ignore[method-assign]
    service._ensure_runtime_task = _ensure_runtime_task  # type: ignore[method-assign]
    service._wake_deployment_runtime_for_pending_cached_bars = _wake_pending  # type: ignore[method-assign]

    await service.resume_running_deployments()

    assert calls == ["project", "history", "runtime", "wake"]
    assert subscription_client.include_historical is False


@pytest.mark.asyncio
async def test_history_cache_target_sync_schedules_direct_market_data_warm() -> None:
    requests: list[object] = []

    class _HistoryCacheClient:
        async def sync_history_cache_targets(self, request: object) -> None:
            requests.append(request)

    service = StrategySpecService(market_data_client=_HistoryCacheClient())
    service._build_history_cache_targets = lambda *_args, **_kwargs: [  # type: ignore[method-assign]
        MarketDataHistoryCacheTarget(symbol="MNQ", timeframe="1d")
    ]

    await service._sync_history_cache_targets(
        {"deployment_id": 2, "version_id": 3},
        SimpleNamespace(),
    )

    assert len(requests) == 1
    assert requests[0].wait_for_warm is True
    assert requests[0].owner_id == "spec-deployment:2"


@pytest.mark.asyncio
async def test_start_deployment_returns_before_startup_bootstrap_completes() -> None:
    repository = _StartDeploymentRepository(
        _deployment_row(deployment_id=42, status="stopped")
    )
    service = StrategySpecService(repository=repository)
    runtime_tasks: list[int] = []
    bootstrap_calls: list[int] = []
    bootstrap_started = asyncio.Event()
    bootstrap_release = asyncio.Event()

    async def _ensure_runtime_task(deployment_id: int) -> None:
        runtime_tasks.append(deployment_id)

    async def _run_deployment_startup_bootstrap(deployment_id: int) -> None:
        bootstrap_calls.append(deployment_id)
        bootstrap_started.set()
        await bootstrap_release.wait()

    service._ensure_runtime_task = _ensure_runtime_task  # type: ignore[method-assign]
    service._run_deployment_startup_bootstrap = _run_deployment_startup_bootstrap  # type: ignore[method-assign]

    started_at = asyncio.get_running_loop().time()
    response = await service.start_deployment(42)
    elapsed = asyncio.get_running_loop().time() - started_at

    assert response.status == "running"
    assert elapsed < 0.5
    # The start command only changes state. The background bootstrap owns
    # runtime-task creation after its readiness work.
    assert runtime_tasks == []
    await asyncio.wait_for(bootstrap_started.wait(), timeout=1.0)
    task = service._deployment_startup_tasks[42]
    assert task.done() is False

    bootstrap_release.set()
    await asyncio.wait_for(task, timeout=1.0)
    repeated = await service.start_deployment(42)
    assert repeated.status == "running"
    assert bootstrap_calls == [42]
    await service.shutdown()
    assert 42 not in service._deployment_startup_tasks


@pytest.mark.asyncio
async def test_start_deployment_cannot_start_replacement_after_validating_old_version() -> None:
    class _ConcurrentCutoverRepository(_StartDeploymentRepository):
        async def get_version_bundle(self, version_id: int):
            bundle = await super().get_version_bundle(version_id)
            assert version_id == 7
            self.deployment = {**self.deployment, "version_id": 12, "deployment_version": 2}
            return bundle

    repository = _ConcurrentCutoverRepository(_deployment_row(deployment_id=42, status="stopped"))
    service = StrategySpecService(repository=repository)

    with pytest.raises(ValueError, match="^strategy_deployment_revision_conflict$"):
        await service.start_deployment(42)

    assert repository.deployment["status"] == "stopped"
    assert repository.deployment["version_id"] == 12
    assert 42 not in service._deployment_startup_tasks


@pytest.mark.asyncio
async def test_resume_starting_deployment_cannot_undo_concurrent_stop() -> None:
    class _ConcurrentStopRepository(_StartDeploymentRepository):
        async def list_deployments(self):
            return [dict(self.deployment)]

        async def get_version_bundle(self, version_id: int):
            bundle = await super().get_version_bundle(version_id)
            self.deployment["status"] = "stopped"
            return bundle

    repository = _ConcurrentStopRepository(_deployment_row(deployment_id=42, status="starting"))
    service = StrategySpecService(repository=repository)

    await service.resume_running_deployments()

    assert repository.deployment["status"] == "stopped"
    assert 42 not in service._deployment_startup_tasks


@pytest.mark.asyncio
async def test_synchronize_running_market_data_subscriptions_preserves_existing_bindings_when_snapshots_unavailable(
    _open_market_window: None,
) -> None:
    deployment = {
        "deployment_id": 31,
        "status": "running",
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
            }
        ],
    }
    repository = _ResumeRepository([deployment])
    service = StrategySpecService(
        repository=repository,
        market_data_client=_UnavailableSubscriptionSnapshotClient(),
    )
    ensured: list[int] = []

    async def _ensure_runtime_projection(current: dict, **_kwargs):
        return current

    async def _ensure_market_data_subscriptions(current: dict, **_kwargs):
        ensured.append(int(current["deployment_id"]))
        return current

    service._ensure_runtime_projection = _ensure_runtime_projection  # type: ignore[method-assign]
    service._ensure_market_data_subscriptions = _ensure_market_data_subscriptions  # type: ignore[method-assign]

    assert await service.synchronize_running_market_data_subscriptions() is False
    assert ensured == []


@pytest.mark.asyncio
async def test_synchronize_running_risk_spec_runtime_replays_running_deployments() -> None:
    deployment = _deployment_row(
        deployment_id=41,
        package_id=4,
        version_id=7,
        package_key="guest-default-context__wf-179d25a865",
        symbol_override="MNQ",
    )
    repository = _ResumeRepository([deployment])
    service = StrategySpecService(
        repository=repository,
        risk_client=_FakeRiskClient(True),
    )
    calls: list[str] = []

    async def _ensure_runtime_projection(current: dict, **_kwargs):
        calls.append("project")
        return current

    async def _get_bundle(_version_id: int):
        calls.append("bundle")
        return SimpleNamespace()

    async def _register_risk_spec_runtime(
        *,
        deployment: dict,
        bundle: object,
        record_event: bool = True,
    ):
        calls.append(f"risk:{deployment['deployment_id']}:{record_event}")

    service._ensure_runtime_projection = _ensure_runtime_projection  # type: ignore[method-assign]
    service._get_version_bundle_or_raise = _get_bundle  # type: ignore[method-assign]
    service._register_risk_spec_runtime = _register_risk_spec_runtime  # type: ignore[method-assign]

    assert await service.synchronize_running_risk_spec_runtime() is True
    assert calls == ["bundle", "risk:41:False"]


@pytest.mark.asyncio
async def test_active_risk_runtime_records_are_resolved_from_effective_ee_target() -> None:
    deployment = _deployment_row(
        deployment_id=42,
        package_id=4,
        version_id=7,
        package_key="guest-default-context__wf-179d25a865",
        symbol_override=None,
    )
    repository = _ResumeRepository([deployment])
    service = StrategySpecService(repository=repository)
    spec = StrategySpecDocument.model_validate(
        {
            "metadata": {"workflowId": "wf-179d25a865", "name": "Runtime target"},
            "exitEngineSpec": {
                "schemaVersion": "ee.v2",
                "enabled": True,
                "strategyEESpec": {
                    "scope": "strategy_position",
                    "target": {"symbols": ["MNQ", "NQ"]},
                    "layers": {"risk": [], "profit": []},
                },
                "fallbackPolicy": {},
            },
        }
    )

    async def _ensure_runtime_projection(current: dict, **_kwargs):
        raise AssertionError("Risk snapshot must not rebuild runtime state")

    async def _get_bundle(_version_id: int):
        return SimpleNamespace()

    service._ensure_runtime_projection = _ensure_runtime_projection  # type: ignore[method-assign]
    service._get_version_bundle_or_raise = _get_bundle  # type: ignore[method-assign]
    service._effective_spec_for_deployment = lambda _bundle, _deployment: spec  # type: ignore[method-assign]

    records = await service.active_risk_runtime_records_for_symbol("mnq")

    assert len(records) == 1
    assert records[0]["metadata"]["symbols"] == ["MNQ", "NQ"]
    assert await service.active_risk_runtime_records_for_symbol("ES") == []


@pytest.mark.asyncio
async def test_synchronize_running_market_data_subscriptions_does_not_force_restart_when_snapshots_unavailable(
    _open_market_window: None,
) -> None:
    deployment = {
        "deployment_id": 33,
        "status": "running",
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
            }
        ],
    }
    repository = _ResumeRepository([deployment])
    service = StrategySpecService(
        repository=repository,
        market_data_client=_UnavailableSubscriptionSnapshotClient(),
    )

    async def _ensure_runtime_projection(current: dict, **_kwargs):
        return current

    async def _ensure_market_data_subscriptions(_current: dict, **_kwargs):
        raise AssertionError("existing subscriptions must not be restarted without snapshots")

    service._ensure_runtime_projection = _ensure_runtime_projection  # type: ignore[method-assign]
    service._ensure_market_data_subscriptions = _ensure_market_data_subscriptions  # type: ignore[method-assign]

    assert await service.synchronize_running_market_data_subscriptions() is False


@pytest.mark.asyncio
async def test_synchronize_running_market_data_subscriptions_accepts_owner_snapshot() -> None:
    deployment = {
        "deployment_id": 32,
        "status": "running",
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
            }
        ],
    }
    repository = _ResumeRepository([deployment])
    fresh_at = datetime.now(timezone.utc).isoformat()
    subscription_client = _SubscriptionSnapshotClient(
        [
            {
                "subscription_id": "MNQ|bar_5m",
                "bar_subscribers": [
                    {
                        "owner_id": "spec-deployment:32",
                        "subscribed_at": fresh_at,
                        "pushed_at": fresh_at,
                    }
                ],
            }
        ]
    )
    service = StrategySpecService(
        repository=repository,
        market_data_client=subscription_client,
    )
    ensured: list[int] = []
    history_syncs: list[object] = []

    async def _ensure_runtime_projection(current: dict, **_kwargs):
        return current

    async def _ensure_market_data_subscriptions(current: dict, **_kwargs):
        ensured.append(int(current["deployment_id"]))
        return current

    async def _sync_history_cache_targets(current: dict, *_args, **_kwargs):
        history_syncs.append(current["deployment_id"])

    service._ensure_runtime_projection = _ensure_runtime_projection  # type: ignore[method-assign]
    service._ensure_market_data_subscriptions = _ensure_market_data_subscriptions  # type: ignore[method-assign]
    service._sync_history_cache_targets = _sync_history_cache_targets  # type: ignore[method-assign]

    assert await service.synchronize_running_market_data_subscriptions() is True
    assert ensured == []
    assert history_syncs == []


@pytest.mark.asyncio
async def test_subscription_snapshot_loading_uses_lightweight_market_data_list() -> None:
    subscription_client = _SubscriptionSnapshotClient(
        [
            {
                "subscription_id": "MNQ|bar_5m",
                "symbol": "MNQ",
                "bar_subscribers": [
                    {
                        "owner_id": "spec-deployment:32",
                        "subscribed_at": "2026-06-01T00:00:00+00:00",
                    }
                ],
            }
        ]
    )
    service = StrategySpecService(market_data_client=subscription_client)

    snapshots = await service._load_market_data_subscription_snapshots()

    assert "MNQ|bar_5m" in snapshots
    assert subscription_client.include_historical is False


@pytest.mark.asyncio
async def test_ensure_market_data_subscriptions_skips_start_when_snapshot_has_owner() -> None:
    deployment = {
        "deployment_id": 41,
        "package_id": 4,
        "version_id": 4,
        "runtime_state": {},
        "run_id": "spec-deployment-41",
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
    repository = _RuntimeTriggerRepository(deployment)
    subscription_client = _RecoveringSubscriptionClient()
    subscription_client.snapshots = [
        {
            "subscription_id": "MNQ|bar_5m",
            "symbol": "MNQ",
            "bar_subscribers": [
                {
                    "owner_id": "spec-deployment:41",
                    "source": "strategy_spec_runtime",
                    "stream": "bars",
                    "timeframe": "5m",
                    "subscribed_at": "2026-06-01T00:00:00+00:00",
                }
            ],
        }
    ]
    service = StrategySpecService(
        repository=repository,
        market_data_client=subscription_client,
    )

    async def _bundle(_version_id: int):
        return _bundle_stub()

    async def _sync_history_cache_targets(*_args, **_kwargs):
        raise AssertionError("history cache sync should not run for active subscriptions")

    service._get_version_bundle_or_raise = _bundle  # type: ignore[method-assign]
    service._sync_history_cache_targets = _sync_history_cache_targets  # type: ignore[method-assign]

    updated = await service._ensure_market_data_subscriptions(deployment)

    assert updated["runtime_state"]["subscriptionsEnsuredAt"]
    assert subscription_client.started == []


@pytest.mark.asyncio
async def test_ensure_market_data_subscriptions_does_not_start_when_snapshots_unavailable() -> None:
    deployment = {
        "deployment_id": 42,
        "package_id": 4,
        "version_id": 4,
        "runtime_state": {},
        "run_id": "spec-deployment-42",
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
    subscription_client = _UnavailableSubscriptionSnapshotClient()
    service = StrategySpecService(
        repository=_RuntimeTriggerRepository(deployment),
        market_data_client=subscription_client,
    )

    async def _bundle(_version_id: int):
        return _bundle_stub()

    service._get_version_bundle_or_raise = _bundle  # type: ignore[method-assign]

    updated = await service._ensure_market_data_subscriptions(deployment)

    assert updated is deployment
    assert subscription_client.started == []


@pytest.mark.asyncio
async def test_force_ensure_market_data_subscriptions_starts_when_snapshots_unavailable() -> None:
    deployment = {
        "deployment_id": 43,
        "package_id": 4,
        "version_id": 4,
        "runtime_state": {},
        "run_id": "spec-deployment-43",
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
    subscription_client = _UnavailableSubscriptionSnapshotClient()
    service = StrategySpecService(
        repository=_RuntimeTriggerRepository(deployment),
        market_data_client=subscription_client,
    )

    async def _bundle(_version_id: int):
        return _bundle_stub()

    async def _sync_history_cache_targets(*_args, **_kwargs):
        return None

    service._get_version_bundle_or_raise = _bundle  # type: ignore[method-assign]
    service._sync_history_cache_targets = _sync_history_cache_targets  # type: ignore[method-assign]

    updated = await service._ensure_market_data_subscriptions(
        deployment,
        raise_on_failure=True,
        collect_history_snapshot=False,
        force=True,
    )

    assert subscription_client.list_kwargs["subscription_ids"] == ["MNQ|bar_5m", "MNQ"]
    assert subscription_client.list_kwargs["streams"] == ["bars"]
    assert subscription_client.list_kwargs["owner_ids"] == ["spec-deployment:43"]
    assert subscription_client.list_kwargs["cache_ttl_seconds"] is None
    assert len(subscription_client.started) == 1
    request = subscription_client.started[0]
    assert request.subscription_id == "MNQ|bar_5m"
    assert request.bar_timeframe == "5m"
    assert request.force_restart is True
    assert updated["runtime_state"]["subscriptionsEnsuredAt"]


@pytest.mark.asyncio
async def test_ensure_market_data_subscriptions_normalizes_latest_price_bar_id(_open_market_window: None) -> None:
    deployment = {
        "deployment_id": 44,
        "package_id": 4,
        "version_id": 4,
        "runtime_state": {},
        "run_id": "spec-deployment-44",
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "latest_price",
                "timeframe": "5m",
                "historyLookback": None,
            }
        ],
    }
    subscription_client = _UnavailableSubscriptionSnapshotClient()
    repository = _RuntimeTriggerRepository(deployment)
    service = StrategySpecService(
        repository=repository,
        market_data_client=subscription_client,
    )

    async def _bundle(_version_id: int):
        return _bundle_stub()

    async def _sync_history_cache_targets(*_args, **_kwargs):
        return None

    service._get_version_bundle_or_raise = _bundle  # type: ignore[method-assign]
    service._sync_history_cache_targets = _sync_history_cache_targets  # type: ignore[method-assign]

    updated = await service._ensure_market_data_subscriptions(
        deployment,
        raise_on_failure=True,
        collect_history_snapshot=False,
        force=True,
    )

    assert len(subscription_client.started) == 1
    request = subscription_client.started[0]
    assert request.subscription_id == "MNQ"
    assert request.enable_latest_price is True
    assert request.enable_bars is False
    # The native request id is normalized without rewriting the stable workflow binding id.
    assert updated["subscription_bindings"][0]["subscriptionId"] == "MNQ|bar_5m"
    assert "requestedSubscriptionId" not in updated["subscription_bindings"][0]


@pytest.mark.asyncio
async def test_synchronize_running_market_data_subscriptions_rebuilds_empty_bindings(_open_market_window: None) -> None:
    deployment = {
        "deployment_id": 41,
        "package_id": 4,
        "version_id": 4,
        "runtime_state": {
            "subscriptionsEnsuredAt": datetime.now(timezone.utc).isoformat(),
        },
        "status": "running",
        "symbol_override": "MNQ",
        "run_id": "spec-deployment-empty-bindings",
        "subscription_bindings": [],
    }
    repository = _RuntimeTriggerRepository(deployment)

    async def _list_deployments():
        return [repository.deployment]

    repository.list_deployments = _list_deployments  # type: ignore[method-assign]
    market_data_client = _RecoveringSubscriptionClient()
    service = StrategySpecService(
        repository=repository,
        market_data_client=market_data_client,
    )

    async def _get_bundle(*_args, **_kwargs):
        return _bundle_stub()

    async def _sync_history_cache_targets(*_args, **_kwargs):
        return None

    binding = {
        "subscriptionId": "MNQ|bar_5m",
        "symbol": "MNQ",
        "stream": "bars",
        "timeframe": "5m",
        "historyLookback": "300 bars",
        "realtimeRequired": True,
        "metadata": {},
    }
    service._get_version_bundle_or_raise = _get_bundle  # type: ignore[method-assign]
    service._build_subscription_bindings = lambda *_args, **_kwargs: [dict(binding)]  # type: ignore[method-assign]
    service._sync_history_cache_targets = _sync_history_cache_targets  # type: ignore[method-assign]
    service._ensure_runtime_projection = AsyncMock(side_effect=lambda current, **_kwargs: current)

    synced = await service.synchronize_running_market_data_subscriptions()

    assert synced is True
    assert len(market_data_client.started) == 1
    assert market_data_client.started[0].subscription_id == "MNQ|bar_5m"
    assert repository.deployment["subscription_bindings"][0]["subscriptionId"] == "MNQ|bar_5m"
    assert repository.deployment["runtime_state"]["subscriptionBindingCount"] == 1


@pytest.mark.asyncio
async def test_runtime_log_groups_skips_history_probe_when_live_push_is_present(_open_market_window: None) -> None:
    now = datetime.now(timezone.utc)
    subscribed_at = (now - timedelta(minutes=1)).isoformat()
    pushed_at = now.isoformat()
    deployment = {
        "deployment_id": 34,
        "package_id": 4,
        "version_id": 4,
        "package_key": "pkg-key",
        "package_name": "Runtime History",
        "runtime_profile_key": "algo-trader-local-default",
        "runtime_override": {},
        "runtime_state": {},
        "status": "running",
        "symbol_override": "MNQ",
        "run_id": "spec-deployment-history",
        "last_heartbeat_at": pushed_at,
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
                "historyLookback": "300 bars",
                "realtimeRequired": True,
                "metadata": {},
            }
        ],
    }
    repository = _RuntimeTriggerRepository(deployment)
    market_data_client = _CachedHistorySubscriptionClient(
        [
            {
                "subscription_id": "MNQ|bar_5m",
                "symbol": "MNQ",
                "bar_subscribers": [
                    {
                        "owner_id": "spec-deployment:34",
                        "source": "strategy_spec_runtime",
                        "stream": "bars",
                        "timeframe": "5m",
                        "subscribed_at": subscribed_at,
                        "pushed_at": pushed_at,
                    }
                ],
            }
        ]
    )
    service = StrategySpecService(
        repository=repository,
        market_data_client=market_data_client,
    )
    queued_recoveries: list[int] = []
    service._queue_market_data_subscription_recovery = lambda deployment_id, **_kwargs: queued_recoveries.append(deployment_id) or True  # type: ignore[method-assign]

    response = await service.get_runtime_log_groups(34, limit=4)

    assert market_data_client.include_historical is False
    assert market_data_client.historical_calls == []
    assert queued_recoveries == []
    assert response.subscription[0].event_name == "subscription.active"
    assert response.subscription[0].severity == "info"
    assert response.subscription[0].payload["reason"] is None


@pytest.mark.asyncio
async def test_runtime_log_groups_preserves_all_live_subscription_rows_when_history_is_newer(_open_market_window: None) -> None:
    now = datetime.now(timezone.utc)
    deployment = {
        "deployment_id": 48,
        "package_id": 4,
        "version_id": 4,
        "package_key": "pkg-key",
        "package_name": "Runtime Multi-Timeframe",
        "runtime_profile_key": "algo-trader-local-default",
        "runtime_override": {},
        "runtime_state": {},
        "status": "running",
        "symbol_override": "MNQ",
        "run_id": "spec-deployment-multi-timeframe",
        "last_heartbeat_at": now.isoformat(),
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
                "historyLookback": "300 bars",
                "realtimeRequired": True,
                "metadata": {},
            },
            {
                "subscriptionId": "MNQ|bar_1h",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "1h",
                "historyLookback": "300 bars",
                "realtimeRequired": True,
                "metadata": {},
            },
            {
                "subscriptionId": "MNQ|bar_1d",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "1d",
                "historyLookback": "300 bars",
                "realtimeRequired": True,
                "metadata": {},
            },
        ],
    }
    repository = _RuntimeTriggerRepository(deployment)
    for index in range(4):
        await repository.record_event(
            package_id=4,
            version_id=4,
            deployment_id=48,
            run_id="spec-deployment-multi-timeframe",
            event_scope="runtime",
            event_type="subscription",
            event_name="historical.bars.loaded",
            trace_type="workflow_node",
            trace_id=f"history:{index}",
            severity="info",
            payload={"nodeId": f"history_{index}"},
            occurred_at=(now - timedelta(minutes=index)).isoformat(),
        )
    market_data_client = _SubscriptionSnapshotClient(
        [
            {
                "subscription_id": "MNQ|bar_5m",
                "symbol": "MNQ",
                "bar_subscribers": [
                    {
                        "owner_id": "spec-deployment:48",
                        "source": "strategy_spec_runtime",
                        "stream": "bars",
                        "timeframe": "5m",
                        "subscribed_at": (now - timedelta(hours=1)).isoformat(),
                        "pushed_at": (now - timedelta(minutes=1)).isoformat(),
                    }
                ],
            },
            {
                "subscription_id": "MNQ|bar_1h",
                "symbol": "MNQ",
                "bar_subscribers": [
                    {
                        "owner_id": "spec-deployment:48",
                        "source": "strategy_spec_runtime",
                        "stream": "bars",
                        "timeframe": "1h",
                        "subscribed_at": (now - timedelta(hours=1)).isoformat(),
                        "pushed_at": (now - timedelta(minutes=30)).isoformat(),
                    }
                ],
            },
            {
                "subscription_id": "MNQ|bar_1d",
                "symbol": "MNQ",
                "bar_subscribers": [
                    {
                        "owner_id": "spec-deployment:48",
                        "source": "strategy_spec_runtime",
                        "stream": "bars",
                        "timeframe": "1d",
                        "subscribed_at": (now - timedelta(hours=1)).isoformat(),
                        "pushed_at": (now - timedelta(minutes=30)).isoformat(),
                    }
                ],
            },
        ]
    )
    service = StrategySpecService(
        repository=repository,
        market_data_client=market_data_client,
    )
    service._queue_market_data_subscription_recovery = lambda _deployment, **_kwargs: False  # type: ignore[method-assign]

    response = await service.get_runtime_log_groups(48, limit=4, load_history_snapshots=False)

    live_subscription_ids = {
        event.payload.get("subscriptionId")
        for event in response.subscription
        if event.trace_type == "subscription_state"
    }
    assert live_subscription_ids == {"MNQ|bar_5m", "MNQ|bar_1h", "MNQ|bar_1d"}


@pytest.mark.asyncio
async def test_runtime_log_groups_uses_cached_history_when_live_push_is_missing(_open_market_window: None) -> None:
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    deployment = {
        "deployment_id": 35,
        "package_id": 4,
        "version_id": 4,
        "package_key": "pkg-key",
        "package_name": "Runtime History",
        "runtime_profile_key": "algo-trader-local-default",
        "runtime_override": {},
        "runtime_state": {},
        "status": "running",
        "symbol_override": "MNQ",
        "run_id": "spec-deployment-history",
        "last_heartbeat_at": now.isoformat(),
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
                "historyLookback": "300 bars",
                "realtimeRequired": True,
                "metadata": {},
            }
        ],
    }
    repository = _RuntimeTriggerRepository(deployment)
    market_data_client = _CachedHistorySubscriptionClient(
        [
            {
                "subscription_id": "MNQ|bar_5m",
                "symbol": "MNQ",
                "bar_subscribers": [
                    {
                        "owner_id": "spec-deployment:35",
                        "source": "strategy_spec_runtime",
                        "stream": "bars",
                        "timeframe": "5m",
                        "subscribed_at": (now - timedelta(minutes=10)).isoformat(),
                    }
                ],
            }
        ]
    )
    service = StrategySpecService(
        repository=repository,
        market_data_client=market_data_client,
        redis_manager=_FakeRedisManager(
            {
                history_cache_bar_key("MNQ", "bar_5m"): [
                    {
                        "timestamp": (now - timedelta(minutes=10)).isoformat(),
                        "end": (now - timedelta(minutes=5)).isoformat(),
                        "is_closed": True,
                        "open": 100.0,
                        "high": 101.0,
                        "low": 99.0,
                        "close": 100.5,
                        "volume": 10,
                    },
                    {
                        "timestamp": (now - timedelta(minutes=5)).isoformat(),
                        "end": now.isoformat(),
                        "is_closed": True,
                        "open": 100.5,
                        "high": 102.0,
                        "low": 100.0,
                        "close": 101.5,
                        "volume": 12,
                    },
                ]
            }
        ),  # type: ignore[arg-type]
    )
    queued_recoveries: list[int] = []
    service._queue_market_data_subscription_recovery = lambda deployment_id, **_kwargs: queued_recoveries.append(deployment_id) or True  # type: ignore[method-assign]

    response = await service.get_runtime_log_groups(35, limit=4)

    assert market_data_client.include_historical is False
    assert market_data_client.historical_calls == []
    assert queued_recoveries == []
    assert response.subscription[0].event_name == "historical.bars.loaded"
    assert response.subscription[0].severity == "info"
    assert response.subscription[0].payload["reason"] == (
        "5m 已加载历史 bars，但还没有新的实时 push。"
        "如果长时间保持这样，请检查 market-data bar stream 是否卡住。"
    )


@pytest.mark.asyncio
async def test_runtime_log_groups_recovers_when_subscription_snapshot_times_out(_open_market_window: None) -> None:
    deployment = {
        "deployment_id": 36,
        "package_id": 4,
        "version_id": 4,
        "package_key": "pkg-key",
        "package_name": "Runtime Snapshot Timeout",
        "runtime_profile_key": "algo-trader-local-default",
        "runtime_override": {},
        "runtime_state": {},
        "status": "running",
        "symbol_override": "MNQ",
        "run_id": "spec-deployment-timeout",
        "last_heartbeat_at": "2026-06-01T00:04:00+00:00",
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
                "historyLookback": "300 bars",
                "realtimeRequired": True,
                "metadata": {},
            }
        ],
    }
    repository = _RuntimeTriggerRepository(deployment)
    market_data_client = _UnavailableSubscriptionSnapshotClient()
    service = StrategySpecService(
        repository=repository,
        market_data_client=market_data_client,
    )
    queued_recoveries: list[int] = []

    def _queue_recovery(current: dict, **_kwargs) -> bool:
        queued_recoveries.append(int(current["deployment_id"]))
        return True

    service._queue_market_data_subscription_recovery = _queue_recovery  # type: ignore[method-assign]

    response = await service.get_runtime_log_groups(36, limit=4)

    assert queued_recoveries == []
    assert len(response.subscription) == 1
    assert response.subscription[0].event_name == "subscription.snapshot_unavailable"
    assert response.subscription[0].payload["status"] == "unknown"
    assert "未找到当前订阅" not in response.subscription[0].payload["reason"]
    assert "快照暂时不可用" in response.subscription[0].payload["reason"]
    assert market_data_client.started == []
    assert market_data_client.historical_calls == []


@pytest.mark.asyncio
async def test_runtime_log_groups_treats_downstream_bar_snapshot_as_active(_open_market_window: None) -> None:
    now = datetime.now(timezone.utc)
    deployment = {
        "deployment_id": 42,
        "package_id": 4,
        "version_id": 4,
        "package_key": "pkg-key",
        "package_name": "Runtime Active Downstream",
        "runtime_profile_key": "algo-trader-local-default",
        "runtime_override": {},
        "runtime_state": {},
        "status": "running",
        "symbol_override": "MNQ",
        "run_id": "spec-deployment-downstream",
        "last_heartbeat_at": now.isoformat(),
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_1d",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "1d",
                "historyLookback": "300 bars",
                "realtimeRequired": True,
                "metadata": {},
            }
        ],
    }
    repository = _RuntimeTriggerRepository(deployment)
    market_data_client = _SubscriptionSnapshotClient(
        [
            {
                "subscription_id": "MNQ",
                "downstream_subscription_id": "MNQ",
                "symbol": "MNQ",
                "timeframe": "bar_1d",
                "stream_type": "bars_1d",
                "enable_bars": True,
                "bar_subscribers": [
                    {
                        "owner_id": "spec-deployment:42",
                        "source": "strategy_spec_runtime",
                        "stream": "bars",
                        "timeframe": "bar_1d",
                        "subscribed_at": (now - timedelta(minutes=1)).isoformat(),
                        "pushed_at": now.isoformat(),
                    }
                ],
            }
        ]
    )
    service = StrategySpecService(
        repository=repository,
        market_data_client=market_data_client,
    )
    queued_recoveries: list[int] = []

    def _queue_recovery(current: dict, **_kwargs) -> bool:
        queued_recoveries.append(int(current["deployment_id"]))
        return True

    service._queue_market_data_subscription_recovery = _queue_recovery  # type: ignore[method-assign]

    response = await service.get_runtime_log_groups(42, limit=4)

    assert market_data_client.list_kwargs["subscription_ids"] == [
        "MNQ|bar_1d",
        "MNQ",
    ]
    assert queued_recoveries == []
    assert response.subscription[0].event_name == "subscription.active"
    assert response.subscription[0].payload["status"] == "active"
    assert response.subscription[0].payload["reason"] is None


@pytest.mark.asyncio
async def test_runtime_log_groups_suppresses_missing_when_binding_was_recently_processed(_open_market_window: None) -> None:
    now = datetime.now(timezone.utc)
    deployment = {
        "deployment_id": 43,
        "package_id": 4,
        "version_id": 4,
        "package_key": "pkg-key",
        "package_name": "Runtime Processed Binding",
        "runtime_profile_key": "algo-trader-local-default",
        "runtime_override": {},
        "runtime_state": {
            "lastProcessedBarTimestamps": {
                "MNQ|bar_1d": now.isoformat(),
            }
        },
        "status": "running",
        "symbol_override": "MNQ",
        "run_id": "spec-deployment-processed",
        "last_heartbeat_at": now.isoformat(),
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_1d",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "1d",
                "historyLookback": "300 bars",
                "realtimeRequired": True,
                "metadata": {},
            }
        ],
    }
    repository = _RuntimeTriggerRepository(deployment)
    market_data_client = _SubscriptionSnapshotClient([])
    service = StrategySpecService(
        repository=repository,
        market_data_client=market_data_client,
    )
    queued_recoveries: list[int] = []

    def _queue_recovery(current: dict, **_kwargs) -> bool:
        queued_recoveries.append(int(current["deployment_id"]))
        return True

    service._queue_market_data_subscription_recovery = _queue_recovery  # type: ignore[method-assign]

    response = await service.get_runtime_log_groups(43, limit=4, load_history_snapshots=False)

    assert queued_recoveries == []
    assert response.subscription[0].event_name == "subscription.active"
    assert response.subscription[0].severity == "info"
    assert response.subscription[0].payload["status"] == "active"
    assert response.subscription[0].payload["reason"] is None
    assert response.subscription[0].payload["lastPushedAt"] == now.isoformat()


@pytest.mark.asyncio
async def test_runtime_log_groups_clears_stale_recovery_state_when_subscription_active(_open_market_window: None) -> None:
    pushed_at = datetime.now(timezone.utc)
    deployment = {
        "deployment_id": 46,
        "package_id": 4,
        "version_id": 4,
        "package_key": "pkg-key",
        "package_name": "Runtime Active",
        "runtime_profile_key": "algo-trader-local-default",
        "runtime_override": {},
        "runtime_state": {
            "subscriptionRecovery": {
                "status": "skipped_by_cooldown",
                "reason": "recovery_cooldown_active",
                "updatedAt": "2026-06-15T02:18:28+00:00",
            },
            "lastProcessedBarTimestamps": {"MNQ|bar_5m": pushed_at.isoformat()},
        },
        "status": "running",
        "symbol_override": "MNQ",
        "run_id": "spec-deployment-active",
        "last_heartbeat_at": "2026-06-15T02:40:00+00:00",
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
                "historyLookback": "300 bars",
                "realtimeRequired": True,
                "metadata": {},
            }
        ],
    }
    repository = _RuntimeTriggerRepository(deployment)
    market_data_client = _SubscriptionSnapshotClient(
        [
            {
                "subscription_id": "MNQ|bar_5m",
                "symbol": "MNQ",
                "bar_subscribers": [
                    {
                        "owner_id": "spec-deployment:46",
                        "source": "strategy_spec_runtime",
                        "stream": "bars",
                        "timeframe": "5m",
                        "subscribed_at": "2026-06-15T01:52:44+00:00",
                        "pushed_at": pushed_at.isoformat(),
                    }
                ],
            }
        ]
    )
    service = StrategySpecService(
        repository=repository,
        market_data_client=market_data_client,
    )

    response = await service.get_runtime_log_groups(46, limit=4, load_history_snapshots=False)

    assert response.subscription[0].event_name == "subscription.active"
    assert response.subscription[0].payload["status"] == "active"
    assert response.subscription[0].payload["lastPushedAt"] == pushed_at.isoformat()
    assert response.subscription[0].payload["recoveryStatus"] == "none"
    assert response.subscription[0].payload["recoveryReason"] is None


@pytest.mark.asyncio
async def test_runtime_log_groups_does_not_wake_unprocessed_live_push(_open_market_window: None) -> None:
    now = datetime.now(timezone.utc)
    deployment = {
        "deployment_id": 47,
        "package_id": 4,
        "version_id": 4,
        "package_key": "pkg-key",
        "package_name": "Runtime Stale Processing",
        "runtime_profile_key": "algo-trader-local-default",
        "runtime_override": {},
        "runtime_state": {
            "lastProcessedBarTimestamps": {
                "MNQ|bar_5m": (now - timedelta(minutes=30)).isoformat(),
            }
        },
        "status": "running",
        "symbol_override": "MNQ",
        "run_id": "spec-deployment-stale-processing",
        "last_heartbeat_at": (now - timedelta(minutes=20)).isoformat(),
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
                "historyLookback": "300 bars",
                "realtimeRequired": True,
                "metadata": {},
            }
        ],
    }
    repository = _RuntimeTriggerRepository(deployment)
    market_data_client = _SubscriptionSnapshotClient(
        [
            {
                "subscription_id": "MNQ|bar_5m",
                "symbol": "MNQ",
                "bar_subscribers": [
                    {
                        "owner_id": "spec-deployment:47",
                        "source": "strategy_spec_runtime",
                        "timeframe": "5m",
                        "subscribed_at": (now - timedelta(hours=1)).isoformat(),
                        "pushed_at": now.isoformat(),
                    }
                ],
            }
        ]
    )
    service = StrategySpecService(
        repository=repository,
        market_data_client=market_data_client,
    )
    calls: list[int] = []

    async def _wake_unprocessed(current: dict, rows: list[dict]) -> bool:
        calls.append(int(current["deployment_id"]))
        assert rows[0]["payload"]["status"] == "stale"
        assert rows[0]["payload"]["processedUpdateDue"] is True
        return True

    service._wake_runtime_for_unprocessed_live_pushes = _wake_unprocessed  # type: ignore[method-assign]

    response = await service.get_runtime_log_groups(47, limit=4)

    assert calls == []
    assert response.subscription[0].event_name == "subscription.stale"


@pytest.mark.asyncio
async def test_deployment_detail_runtime_logs_are_read_only() -> None:
    deployment = _deployment_row(deployment_id=45, version_id=7)
    deployment["subscription_bindings"] = [
        {"subscriptionId": "MNQ|bar_5m", "symbol": "MNQ", "stream": "bars", "timeframe": "5m"}
    ]
    repository = _RuntimeTriggerRepository(deployment)
    service = StrategySpecService(repository=repository)
    captured_runtime_log_kwargs: dict[str, object] = {}

    async def _get_bundle(*_args, **_kwargs):
        return _bundle_with_exit_engine()

    async def _get_runtime_log_groups(deployment_id: int, **kwargs):
        captured_runtime_log_kwargs.update(kwargs)
        assert deployment_id == 45
        return StrategySpecRuntimeLogGroupsResponse()

    async def _build_performance_detail(**kwargs):
        return StrategySpecPerformanceDetailResponse(
            scope=str(kwargs.get("scope") or "deployment"),
            deploymentId=45,
        )

    service._get_version_bundle_or_raise = _get_bundle  # type: ignore[method-assign]
    service.get_runtime_log_groups = _get_runtime_log_groups  # type: ignore[method-assign]
    service._build_performance_detail = _build_performance_detail  # type: ignore[method-assign]

    response = await service.get_deployment_detail(45)

    assert response.deployment.deployment_id == 45
    assert "recover_market_data" not in captured_runtime_log_kwargs
    assert captured_runtime_log_kwargs["load_history_snapshots"] is True


@pytest.mark.asyncio
async def test_deployment_detail_does_not_rebuild_subscription_bindings(_open_market_window: None) -> None:
    deployment = _deployment_row(deployment_id=41, version_id=7)
    deployment["status"] = "running"
    deployment["symbol_override"] = "MNQ"
    deployment["run_id"] = "spec-deployment-empty-bindings"
    deployment["subscription_bindings"] = []
    repository = _RuntimeTriggerRepository(deployment)
    market_data_client = _RecoveringSubscriptionClient()
    service = StrategySpecService(
        repository=repository,
        market_data_client=market_data_client,
    )

    async def _get_bundle(*_args, **_kwargs):
        return _bundle_with_exit_engine()

    async def _build_performance_detail(**kwargs):
        return StrategySpecPerformanceDetailResponse(
            scope=str(kwargs.get("scope") or "deployment"),
            deploymentId=41,
        )

    async def _sync_history_cache_targets(*_args, **_kwargs):
        return None

    binding = {
        "subscriptionId": "MNQ|bar_5m",
        "symbol": "MNQ",
        "stream": "bars",
        "timeframe": "5m",
        "historyLookback": "300 bars",
        "realtimeRequired": True,
        "metadata": {},
    }
    service._get_version_bundle_or_raise = _get_bundle  # type: ignore[method-assign]
    service._build_performance_detail = _build_performance_detail  # type: ignore[method-assign]
    service._build_subscription_bindings = lambda *_args, **_kwargs: [dict(binding)]  # type: ignore[method-assign]
    service._sync_history_cache_targets = _sync_history_cache_targets  # type: ignore[method-assign]

    response = await service.get_deployment_detail(41)

    assert market_data_client.started == []
    assert response.deployment.subscription_bindings == []
    assert response.runtime_log_groups.subscription == []


@pytest.mark.asyncio
async def test_runtime_log_groups_ignores_legacy_recovery_flag(_open_market_window: None) -> None:
    deployment = {
        "deployment_id": 41,
        "package_id": 4,
        "version_id": 4,
        "package_key": "pkg-key",
        "package_name": "Runtime Recovery",
        "runtime_profile_key": "algo-trader-local-default",
        "runtime_override": {},
        "runtime_state": {
            "subscriptionsEnsuredAt": "2026-06-01T00:00:00+00:00",
        },
        "status": "running",
        "symbol_override": "MNQ",
        "run_id": "spec-deployment-recovery",
        "last_heartbeat_at": "2026-06-01T00:04:00+00:00",
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
                "historyLookback": "300 bars",
                "realtimeRequired": True,
                "metadata": {},
            }
        ],
    }
    repository = _RuntimeTriggerRepository(deployment)
    market_data_client = _RecoveringSubscriptionClient()
    service = StrategySpecService(
        repository=repository,
        market_data_client=market_data_client,
    )

    async def _get_bundle(*_args, **_kwargs):
        return SimpleNamespace()

    service._get_version_bundle_or_raise = _get_bundle  # type: ignore[method-assign]

    response = await service.get_runtime_log_groups(
        41,
        limit=4,
        recover_market_data=True,
    )

    assert market_data_client.list_kwargs["cache_ttl_seconds"] == 60.0
    assert response.subscription[0].payload["subscriptionId"] == "MNQ|bar_5m"
    assert response.subscription[0].payload["status"] in {"missing", "idle", "active", "stale"}
    assert market_data_client.started == []
    assert service._subscription_recovery_tasks == {}


@pytest.mark.asyncio
async def test_runtime_log_groups_does_not_recover_empty_subscription_bindings(_open_market_window: None) -> None:
    deployment = {
        "deployment_id": 41,
        "package_id": 4,
        "version_id": 4,
        "package_key": "pkg-key",
        "package_name": "Runtime Empty Bindings",
        "runtime_profile_key": "algo-trader-local-default",
        "runtime_override": {},
        "runtime_state": {
            "subscriptionsEnsuredAt": datetime.now(timezone.utc).isoformat(),
        },
        "status": "running",
        "symbol_override": "MNQ",
        "run_id": "spec-deployment-empty-bindings",
        "subscription_bindings": [],
    }
    repository = _RuntimeTriggerRepository(deployment)
    market_data_client = _RecoveringSubscriptionClient()
    service = StrategySpecService(
        repository=repository,
        market_data_client=market_data_client,
    )

    async def _get_bundle(*_args, **_kwargs):
        return _bundle_stub()

    async def _sync_history_cache_targets(*_args, **_kwargs):
        return None

    binding = {
        "subscriptionId": "MNQ|bar_5m",
        "symbol": "MNQ",
        "stream": "bars",
        "timeframe": "5m",
        "historyLookback": "300 bars",
        "realtimeRequired": True,
        "metadata": {},
    }
    service._get_version_bundle_or_raise = _get_bundle  # type: ignore[method-assign]
    service._build_subscription_bindings = lambda *_args, **_kwargs: [dict(binding)]  # type: ignore[method-assign]
    service._sync_history_cache_targets = _sync_history_cache_targets  # type: ignore[method-assign]

    response = await service.get_runtime_log_groups(
        41,
        limit=4,
        recover_market_data=True,
        load_history_snapshots=False,
    )

    assert market_data_client.started == []
    assert repository.deployment["subscription_bindings"] == []
    assert response.subscription == []


@pytest.mark.asyncio
async def test_runtime_log_groups_default_read_does_not_recover_market_data_subscription() -> None:
    deployment = {
        "deployment_id": 47,
        "package_id": 4,
        "version_id": 4,
        "package_key": "pkg-key",
        "package_name": "Runtime Read Only",
        "runtime_profile_key": "algo-trader-local-default",
        "runtime_override": {},
        "runtime_state": {},
        "status": "running",
        "symbol_override": "MNQ",
        "run_id": "spec-deployment-read-only",
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
                "historyLookback": "300 bars",
                "realtimeRequired": True,
            }
        ],
    }
    repository = _RuntimeTriggerRepository(deployment)
    market_data_client = _RecoveringSubscriptionClient()
    service = StrategySpecService(
        repository=repository,
        market_data_client=market_data_client,
    )

    response = await service.get_runtime_log_groups(47, limit=4)

    assert response.subscription[0].payload["subscriptionId"] == "MNQ|bar_5m"
    assert market_data_client.list_kwargs["cache_ttl_seconds"] == 60.0
    assert market_data_client.started == []
    assert service._subscription_recovery_tasks == {}


@pytest.mark.asyncio
async def test_runtime_log_groups_never_attempts_failed_subscription_recovery(_open_market_window: None) -> None:
    deployment = {
        "deployment_id": 44,
        "package_id": 4,
        "version_id": 4,
        "package_key": "pkg-key",
        "package_name": "Runtime Recovery Failure",
        "runtime_profile_key": "algo-trader-local-default",
        "runtime_override": {},
        "runtime_state": {},
        "status": "running",
        "symbol_override": "MNQ",
        "run_id": "spec-deployment-recovery-failure",
        "last_heartbeat_at": "2026-06-01T00:04:00+00:00",
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
                "historyLookback": "300 bars",
                "realtimeRequired": True,
                "metadata": {},
            }
        ],
    }
    repository = _RuntimeTriggerRepository(deployment)
    market_data_client = _FailingSubscriptionRecoveryClient()
    service = StrategySpecService(
        repository=repository,
        market_data_client=market_data_client,
    )

    async def _get_bundle(*_args, **_kwargs):
        return SimpleNamespace()

    service._get_version_bundle_or_raise = _get_bundle  # type: ignore[method-assign]

    response = await service.get_runtime_log_groups(44, limit=4, recover_market_data=True)
    assert response.subscription[0].event_name == "subscription.missing"
    assert market_data_client.started == []
    assert service._subscription_recovery_tasks == {}
    assert repository.deployment.get("runtime_state", {}).get("subscriptionRecovery") is None


@pytest.mark.asyncio
async def test_runtime_loop_keeps_running_deployment_on_market_data_error() -> None:
    deployment = {
        "deployment_id": 21,
        "package_id": 2,
        "version_id": 3,
        "status": "running",
        "run_id": "spec-deployment-21",
        "runtime_state": {"status": "running"},
    }
    repository = _RuntimeTriggerRepository(deployment)
    service = StrategySpecService(repository=repository)

    calls = 0

    async def _run_deployment_once(_deployment_id: int):
        nonlocal calls
        calls += 1
        deployment["status"] = "stopped"
        raise MarketDataServiceResponseError(503, "market closed (reason=market_closed)")

    service._run_deployment_once = _run_deployment_once  # type: ignore[method-assign]

    service._wake_deployment_runtime(21)  # noqa: SLF001
    await service._run_deployment_loop(21)

    assert calls == 1
    assert deployment["runtime_state"]["lastRuntimeRecoverableError"]["message"] == (
        "market closed (reason=market_closed) (status=503)"
    )
    assert any(
        event["event_name"] == "strategy_spec.runtime.recoverable_error"
        for event in repository.events
    )


@pytest.mark.asyncio
async def test_runtime_loop_waits_for_bar_wakeup_without_polling() -> None:
    deployment = {
        "deployment_id": 22,
        "package_id": 2,
        "version_id": 3,
        "status": "running",
        "run_id": "spec-deployment-22",
        "runtime_state": {"status": "running"},
    }
    repository = _RuntimeTriggerRepository(deployment)
    service = StrategySpecService(repository=repository)
    calls = 0

    async def _run_deployment_once(_deployment_id: int):
        nonlocal calls
        calls += 1
        deployment["status"] = "stopped"

    service._run_deployment_once = _run_deployment_once  # type: ignore[method-assign]
    task = asyncio.create_task(service._run_deployment_loop(22))  # noqa: SLF001
    await asyncio.sleep(0)

    assert calls == 0

    service._wake_deployment_runtime(22)  # noqa: SLF001
    await asyncio.wait_for(task, timeout=0.2)

    assert calls == 1


@pytest.mark.asyncio
async def test_bar_wakeup_signal_does_not_run_workflow_inline() -> None:
    deployment = {
        "deployment_id": 23,
        "status": "running",
    }
    repository = _RuntimeTriggerRepository(deployment)
    service = StrategySpecService(repository=repository)
    calls: list[tuple[str, int]] = []

    async def _ensure_runtime_task(deployment_id: int) -> None:
        calls.append(("ensure", deployment_id))

    def _wake_runtime(deployment_id: int) -> None:
        calls.append(("wake", deployment_id))

    async def _run_once(deployment_id: int) -> None:
        calls.append(("run", deployment_id))

    service._ensure_runtime_task = _ensure_runtime_task  # type: ignore[method-assign]
    service._wake_deployment_runtime = _wake_runtime  # type: ignore[method-assign]
    service._run_deployment_once = _run_once  # type: ignore[method-assign]

    await service._signal_deployment_for_bar_wakeup(23)  # noqa: SLF001

    assert calls == [("ensure", 23), ("wake", 23)]


@pytest.mark.asyncio
async def test_bar_payload_matches_running_deployment_subscription() -> None:
    deployment = {
        "deployment_id": 23,
        "package_id": 2,
        "version_id": 3,
        "status": "running",
        "run_id": "spec-deployment-23",
        "runtime_state": {"status": "running"},
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
            }
        ],
    }
    repository = _RuntimeTriggerRepository(deployment)
    service = StrategySpecService(repository=repository)

    assert await service._bar_payload_matches_running_deployment(  # noqa: SLF001
        23,
        {
            "symbol": "MNQ",
            "timeframe": "bar_5m",
            "is_closed": True,
            "bar": {
                "timestamp": "2026-06-22T01:20:00Z",
                "end": "2026-06-22T01:25:00Z",
            },
        },
    )
    # Recovery bootstraps are published as snapshots.  The listener must use
    # the latest closed record rather than wait for the next live bar update.
    assert await service._bar_payload_matches_running_deployment(  # noqa: SLF001
        23,
        {
            "symbol": "MNQ",
            "timeframe": "bar_5m",
            "is_snapshot": True,
            "bars": [
                {
                    "timestamp": "2026-06-22T01:20:00Z",
                    "end": "2026-06-22T01:25:00Z",
                },
                {
                    "timestamp": "2026-06-22T01:25:00Z",
                    "end": "2026-06-22T01:30:00Z",
                },
            ],
        },
    )
    assert not await service._bar_payload_matches_running_deployment(  # noqa: SLF001
        23,
        {
            "symbol": "MNQ",
            "timeframe": "bar_5m",
            "is_snapshot": True,
            "bars": [
                {
                    "timestamp": "2030-06-22T01:25:00Z",
                    "end": "2030-06-22T01:30:00Z",
                }
            ],
        },
    )
    assert not await service._bar_payload_matches_running_deployment(  # noqa: SLF001
        23,
        {
            "symbol": "MNQ",
            "timeframe": "bar_5m",
            "is_closed": True,
            "bar": {
                "timestamp": "2026-06-22T01:20:00Z",
                "end": "2026-06-22T01:25:00Z",
            },
        },
    )
    assert not await service._bar_payload_matches_running_deployment(  # noqa: SLF001
        23,
        {
            "symbol": "MNQ",
            "timeframe": "bar_5m",
            "is_closed": False,
            "bar": {
                "timestamp": "2026-06-22T01:25:00Z",
                "end": "2026-06-22T01:30:00Z",
            },
        },
    )
    assert not await service._bar_payload_matches_running_deployment(  # noqa: SLF001
        23,
        {
            "symbol": "MNQ",
            "timeframe": "1m",
            "is_closed": True,
            "bar": {
                "timestamp": "2026-06-22T01:34:00Z",
                "end": "2026-06-22T01:35:00Z",
            },
        },
    )


@pytest.mark.asyncio
async def test_cme_daily_close_wakes_runtime_from_provider_date_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 9, 8, 22, 0, tzinfo=timezone.utc)

    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    monkeypatch.setattr("src.strategy_spec_service.service.datetime", _FixedDateTime)
    deployment = {
        "deployment_id": 24,
        "status": "running",
        "subscription_bindings": [
            {
                "subscriptionId": "MNQ|bar_1d",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "1d",
            }
        ],
    }
    service = StrategySpecService(repository=_RuntimeTriggerRepository(deployment))

    assert await service._bar_payload_matches_running_deployment(
        24,
        {
            "symbol": "MNQ",
            "timeframe": "bar_1d",
            "is_closed": False,
            "bar": {
                "timestamp": "2026-09-08T04:00:00+00:00",
                "start": "2026-09-08T04:00:00+00:00",
                "end": "2026-09-09T04:00:00+00:00",
                "is_closed": False,
            },
        },
    )


@pytest.mark.asyncio
async def test_runtime_projection_events_emit_explicit_occurred_at() -> None:
    repository = _FakeRepository()
    service = StrategySpecService(repository=repository)

    async def _project_order_events(**_kwargs):
        return None

    service._project_order_events = _project_order_events  # type: ignore[method-assign]

    await service._ensure_runtime_events_for_deployment(
        deployment={
            "deployment_id": 7,
            "package_id": 6,
            "version_id": 6,
            "status": "running",
        },
        bundle=SimpleNamespace(),
        run_id="spec-deployment-7",
        subscription_bindings=[
            {
                "subscriptionId": "MNQ|bar_5m",
                "symbol": "MNQ",
                "stream": "bars",
                "timeframe": "5m",
            }
        ],
        heartbeat_at=datetime(2026, 5, 26, 1, 2, 3, tzinfo=timezone.utc),
    )

    assert len(repository.events) == 1
    assert all(event.get("occurred_at") == "2026-05-26T01:02:03+00:00" for event in repository.events)


@pytest.mark.asyncio
@pytest.mark.parametrize("timeframe,requested,available,warmup,ready", [
    ("5m", 720, 654, 620, True),
    ("1h", 300, 275, 165, True),
    ("1d", 300, 253, 165, True),
    ("5m", 720, 400, 620, False),
])
async def test_runtime_history_readiness_uses_required_coverage_not_requested_buffer(
    timeframe: str, requested: int, available: int, warmup: int, ready: bool
) -> None:
    from ati_shared_sdk.common.history_requirements import HistoryRequirement

    now = datetime(2026, 10, 1, 3, 35, tzinfo=timezone.utc)
    interval = StrategySpecService._timeframe_interval_delta(timeframe)
    bars = [
        {
            "timestamp": (now - interval * (available - i)).isoformat(),
            "end": (now - interval * (available - i - 1)).isoformat(),
            "is_closed": True,
            "open": 100, "high": 101, "low": 99, "close": 100, "volume": 10,
        }
        for i in range(available)
    ]
    manager = _FakeRedisManager({history_cache_bar_key("MNQ", f"bar_{timeframe}"): bars})
    service = StrategySpecService(repository=_FakeRepository(), redis_manager=manager)  # type: ignore[arg-type]
    service._workflow_required_history_for_node = lambda *_a: HistoryRequirement.bars(warmup)  # type: ignore[method-assign]
    workflow = SimpleNamespace(
        execution_profile=SimpleNamespace(symbol="MNQ", timeframe="5m"),
        nodes=[SimpleNamespace(
            node_id="bars", type="source.market_bars",
            config={"symbol": "MNQ", "timeframe": timeframe, "lookbackBars": requested},
        )],
    )
    inputs = await service._build_workflow_runtime_inputs(
        workflow=workflow, deployment={"deployment_id": 6}, end_at=now, trigger_timeframe="5m"
    )
    assert ("bars" in inputs) is ready
    if ready:
        assert len(inputs["bars"]) == available
