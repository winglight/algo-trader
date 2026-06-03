from __future__ import annotations

import asyncio

from starlette.requests import Request

from src.audit_service import api as audit_api
from src.audit_service.application import create_app


def _request() -> Request:
    app = create_app()
    app.state.audit_api_service_url = "http://audit.test"
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/audit/tools/run",
            "headers": [],
            "app": app,
        }
    )


def test_extract_subscription_targets_prefers_runtime_market_data_targets() -> None:
    payload = {
        "runtime": {
            "market_data": {
                "targets": [
                    {
                        "symbol": "MNQ",
                        "timeframe": "bar_1m",
                        "streams": ["bar"],
                    },
                    {
                        "symbol": "NVDA",
                        "timeframe": "bar_1m",
                        "streams": ["bar"],
                    },
                ]
            }
        }
    }

    targets = audit_api._extract_subscription_targets(payload)

    assert len(targets) == 2
    assert {entry["symbol"] for entry in targets} == {"MNQ", "NVDA"}
    assert {entry["stream"] for entry in targets} == {"bar"}


def test_strategy_subscription_runtime_check_skips_screener_and_uses_targets(
    monkeypatch,
) -> None:
    strategies_payload = {
        "strategies": [
            {
                "id": 12,
                "name": "TopGap",
                "strategy_type": "screener",
                "active": True,
                "enabled": True,
            },
            {
                "id": 13,
                "name": "PairMnqNvda",
                "strategy_type": "pair_trading",
                "active": True,
                "enabled": True,
            },
        ]
    }
    runtime_payloads = {
        "12": {
            "runtime": {
                "market_data": {
                    "targets": [],
                }
            }
        },
        "13": {
            "runtime": {
                "market_data": {
                    "targets": [
                        {
                            "symbol": "MNQ",
                            "timeframe": "bar_1m",
                            "streams": ["bar"],
                        },
                        {
                            "symbol": "NVDA",
                            "timeframe": "bar_1m",
                            "streams": ["bar"],
                        },
                    ]
                }
            }
        },
    }

    def _fake_fetch_json_request(
        url: str,
        *,
        timeout_seconds: float,
        method: str = "GET",
        headers: dict[str, str] | None = None,
    ) -> dict[str, object]:
        assert timeout_seconds > 0
        assert method == "GET"
        assert headers == {}
        if url.endswith("/strategies"):
            return strategies_payload
        if url.endswith("/strategies/12/runtime"):
            return runtime_payloads["12"]
        if url.endswith("/strategies/13/runtime"):
            return runtime_payloads["13"]
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(audit_api, "_fetch_json_request", _fake_fetch_json_request)

    success, _summary, _output, details = asyncio.run(
        audit_api._run_strategy_subscription_runtime_check(_request(), {})
    )

    assert success is True
    assert details["findings"] == []
