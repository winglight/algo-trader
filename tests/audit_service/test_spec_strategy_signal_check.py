from __future__ import annotations

import asyncio

from starlette.requests import Request

from src.audit_service import api as audit_api
from src.audit_service.application import create_app


def test_spec_strategy_signal_check_reports_node_reasons(monkeypatch) -> None:
    app = create_app()
    app.state.audit_api_service_url = "http://api.test"
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/audit/tools/run",
            "headers": [(b"authorization", b"Bearer user-token")],
            "app": app,
        }
    )

    def _fake_fetch_json_request(
        url: str,
        *,
        timeout_seconds: float,
        method: str = "GET",
        payload: dict[str, object] | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, object]:
        assert headers == {"Authorization": "Bearer user-token"}
        if url == "http://api.test/specs/deployments":
            return {
                "items": [
                    {
                        "deploymentId": 7,
                        "packageName": "Spec Momentum",
                        "status": "running",
                    }
                ]
            }
        if url == "http://api.test/specs/deployments/7/runtime-log-groups?limit=20":
            return {
                "subscription": [
                    {"eventName": "subscription.active", "eventType": "subscription", "payload": {"status": "active"}}
                ],
                "processing": [
                    {"eventName": "workflow.node_completed", "eventType": "runtime", "nodeId": "bar"}
                ],
                "signal": [
                    {
                        "eventName": "signal.not_generated",
                        "eventType": "signal",
                        "nodeId": "entry_signal",
                        "payload": {
                            "reasons": [
                                "RSI 未突破阈值",
                                {"reason": "成交量过滤未通过"},
                            ]
                        },
                    }
                ],
                "risk": [],
                "order": [],
            }
        if url == "http://api.test/specs/deployments/7/performance?orders_page=1&orders_page_size=20":
            return {"filledOrderCount": 0, "tradeCount": 0}
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(audit_api, "_fetch_json_request", _fake_fetch_json_request)

    success, summary, output, details = asyncio.run(
        audit_api._run_spec_strategy_signal_check(request, {})
    )

    assert success is False
    assert "SPEC 信号链路问题" in summary
    assert any("信号节点未生成交易信号 node=entry_signal" in item for item in details["findings"])
    assert any("RSI 未突破阈值" in line and "成交量过滤未通过" in line for line in output)


def test_spec_strategy_signal_check_does_not_flag_normal_no_signal_ticks_when_trading(
    monkeypatch,
) -> None:
    app = create_app()
    app.state.audit_api_service_url = "http://api.test"
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/audit/tools/run",
            "headers": [],
            "app": app,
        }
    )

    def _fake_fetch_json_request(
        url: str,
        *,
        timeout_seconds: float,
        method: str = "GET",
        payload: dict[str, object] | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, object]:
        if url == "http://api.test/specs/deployments":
            return {"items": [{"deploymentId": 4, "packageName": "Trading Spec", "status": "running"}]}
        if url == "http://api.test/specs/deployments/4/runtime-log-groups?limit=20":
            return {
                "subscription": [
                    {"eventName": "subscription.attached", "eventType": "subscription", "payload": {"status": "attached"}}
                ],
                "processing": [{"eventName": "workflow.node_completed", "eventType": "runtime"}],
                "signal": [
                    {"eventName": "signal.not_generated", "eventType": "signal", "nodeId": "entry_signal", "payload": {}}
                ],
                "risk": [{"eventName": "risk.allow", "eventType": "risk", "payload": {"riskDecision": "allow"}}],
                "order": [{"eventName": "order.filled", "eventType": "order", "payload": {"status": "filled"}}],
            }
        if url == "http://api.test/specs/deployments/4/performance?orders_page=1&orders_page_size=20":
            return {"filledOrderCount": 3, "tradeCount": 3}
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(audit_api, "_fetch_json_request", _fake_fetch_json_request)

    success, _summary, _output, details = asyncio.run(
        audit_api._run_spec_strategy_signal_check(request, {})
    )

    assert success is True
    assert details["issues"] == []
