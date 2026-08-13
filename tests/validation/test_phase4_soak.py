from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime
from typing import Any

import pytest

from scripts.validation.phase4_read_only_gate import GateFailure
from scripts.validation.phase4_soak import SoakStats, _parse_args, _sample


NOW = datetime(2026, 8, 10, 10, 0, tzinfo=UTC)
TARGET = "okx-spot-demo-paper-1"


def _row(**values: Any) -> dict[str, Any]:
    return {"executionTargetId": TARGET, **values}


def _order_update(**values: Any) -> dict[str, Any]:
    return {"identity": {"executionTargetId": TARGET}, **values}


def _fill(**values: Any) -> dict[str, Any]:
    return {"orderIdentity": {"executionTargetId": TARGET}, **values}


def _responses() -> dict[str, Any]:
    native = {
        "exchangeId": "okx",
        "paperOnly": True,
        "executionTargetId": TARGET,
        "allowedSymbols": ["BTC/USDT", "ETH/USDT"],
    }
    return {
        "/healthz": {"status": "ok"},
        "/broker/manifest": {
            "adapter_id": "ccxt_crypto",
            "environment": "PAPER",
            "capabilities": {"native": native},
        },
        "/broker/connection": {
            "connected": True,
            "state": "trading_ready",
            "diagnostics": {
                "generation": 3,
                "sandbox": True,
                "live": False,
                "simulatedTradingHeader": True,
            },
        },
        "/broker/v2/market-metadata": [
            {"instrumentId": "crypto-spot:BTC-USDT:OKX", "metadataHash": "btc"},
            {"instrumentId": "crypto-spot:ETH-USDT:OKX", "metadataHash": "eth"},
        ],
        "/broker/orders/open": [],
        "/broker/orders/completed": [_row(status="FILLED", brokerOrderId="one")],
        "/broker/orders/executions": [_row(status="FILLED", executionId="fill-one")],
        "/broker/v2/reconciliation": {
            "executionTargetId": TARGET,
            "orderUpdates": [_order_update(status="FILLED", brokerOrderId="one")],
            "fills": [_fill(status="FILLED", executionId="fill-one")],
            "positions": [
                _row(
                    accountId="redacted-account",
                    instrumentId="crypto-spot:BTC-USDT:OKX",
                    positionGroupId="external-asset-baseline",
                    quantityDecimal="0.01",
                    settlementCurrency="USDT",
                )
            ],
            "balances": [
                _row(
                    accountId="redacted-account",
                    currency="USDT",
                    balanceType="CASH",
                    amountDecimal="5000",
                )
            ],
        },
    }


class FakeClient:
    def __init__(self, responses: dict[str, Any]) -> None:
        self.responses = responses

    def request(self, path: str, payload: dict[str, Any] | None = None) -> Any:
        if path == "/broker/market/snapshot":
            return {"last": "100", "timestamp": NOW.isoformat()}
        if path == "/broker/market/historical-bars":
            return [{"time": NOW.isoformat(), "close": "100"}]
        return deepcopy(self.responses[path])


def test_soak_sample_accepts_stable_gate_f_baseline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("scripts.validation.phase4_soak._utc_now", lambda: NOW)
    client = FakeClient(_responses())
    stats = SoakStats(started_at_utc=NOW.isoformat())

    first = _sample(client, stats)
    second = _sample(client, stats)

    assert first["state"] == "trading_ready"
    assert first["counts"] == {
        "openOrders": 0,
        "completedOrders": 1,
        "executions": 1,
        "orderUpdates": 1,
        "fills": 1,
        "positions": 1,
        "balances": 1,
    }
    assert second["baselineHashes"] == first["baselineHashes"]
    assert stats.metadata_hashes
    assert stats.baseline_hashes


def test_soak_sample_rejects_account_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("scripts.validation.phase4_soak._utc_now", lambda: NOW)
    responses = _responses()
    client = FakeClient(responses)
    stats = SoakStats(started_at_utc=NOW.isoformat())
    _sample(client, stats)
    responses["/broker/v2/reconciliation"]["balances"][0]["amountDecimal"] = "4999"

    with pytest.raises(GateFailure, match="baseline drifted"):
        _sample(client, stats)


def test_soak_sample_ignores_reconciliation_observation_time_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("scripts.validation.phase4_soak._utc_now", lambda: NOW)
    responses = _responses()
    client = FakeClient(responses)
    stats = SoakStats(started_at_utc=NOW.isoformat())
    first = _sample(client, stats)

    reconciliation = responses["/broker/v2/reconciliation"]
    for collection in ("orderUpdates", "fills", "positions", "balances"):
        for row in reconciliation[collection]:
            row["availableAt"] = "2026-08-10T10:01:00Z"
    for collection in ("positions", "balances"):
        for row in reconciliation[collection]:
            row["eventTime"] = "2026-08-10T10:01:00Z"

    second = _sample(client, stats)
    assert second["baselineHashes"] == first["baselineHashes"]


def test_soak_sample_rejects_position_cost_basis_drift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("scripts.validation.phase4_soak._utc_now", lambda: NOW)
    responses = _responses()
    responses["/broker/v2/reconciliation"]["positions"][0]["averagePriceDecimal"] = "100"
    client = FakeClient(responses)
    stats = SoakStats(started_at_utc=NOW.isoformat())
    _sample(client, stats)
    responses["/broker/v2/reconciliation"]["positions"][0]["averagePriceDecimal"] = "101"

    with pytest.raises(GateFailure, match="baseline drifted"):
        _sample(client, stats)


def test_soak_sample_rejects_unknown_order(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("scripts.validation.phase4_soak._utc_now", lambda: NOW)
    responses = _responses()
    responses["/broker/orders/completed"][0]["status"] = "UNKNOWN"

    with pytest.raises(GateFailure, match="UNKNOWN order"):
        _sample(FakeClient(responses), SoakStats(started_at_utc=NOW.isoformat()))


def test_soak_rejects_removed_phase_feature_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("scripts.validation.phase4_soak._utc_now", lambda: NOW)
    responses = _responses()
    responses["/broker/manifest"]["capabilities"]["native"]["marketOrderEnabled"] = True

    with pytest.raises(GateFailure, match="feature flags reappeared"):
        _sample(FakeClient(responses), SoakStats(started_at_utc=NOW.isoformat()))


def test_soak_cli_defaults_to_48_hours() -> None:
    args = _parse_args(["--run-id", "phase4-soak-test"])

    assert args.duration_seconds == 48 * 60 * 60
    assert args.interval_seconds == 60


def test_soak_cli_rejects_non_loopback_url() -> None:
    with pytest.raises(SystemExit):
        _parse_args(
            [
                "--run-id",
                "phase4-soak-test",
                "--base-url",
                "https://example.invalid",
            ]
        )
