import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from src.strategy_spec_service.runtime_state import retain_runtime_cursors
from src.strategy_spec_service.repository import StrategySpecRepository


def test_recovery_snapshot_cannot_erase_or_regress_completed_clocks():
    current = {
        "lastProcessedBarTimestamps": {"MNQ|bar_5m": "2026-11-13T10:20:00+00:00"},
        "lastSucceededBarTimestamps": {"MNQ|bar_5m": "2026-11-13T10:20:00+00:00"},
    }
    recovery = {
        "lastProcessedBarTimestamps": {"MNQ|bar_5m": "2026-11-13T10:15:00+00:00"},
        "subscriptionRecovery": {"status": "recovered"},
    }
    result = retain_runtime_cursors(current, recovery)
    assert result["lastProcessedBarTimestamps"] == current["lastProcessedBarTimestamps"]
    assert result["lastSucceededBarTimestamps"] == current["lastSucceededBarTimestamps"]
    assert result["subscriptionRecovery"] == recovery["subscriptionRecovery"]
    assert recovery["lastProcessedBarTimestamps"]["MNQ|bar_5m"].endswith("10:15:00+00:00")


@pytest.mark.asyncio
async def test_repository_locks_row_until_completion_cursors_are_merged_and_committed():
    calls = []
    callbacks = []
    current = {"lastProcessedBarTimestamps": {"MNQ|bar_5m": "2026-11-13T10:20:00+00:00"}}

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def execute(self, sql, params):
            calls.append((sql, params))
            if sql.startswith("SELECT"):
                return SimpleNamespace(
                    mappings=lambda: SimpleNamespace(
                        first=lambda: {"runtime_state_json": json.dumps(current), "run_id": "run"}
                    )
                )

        def after_commit(self, callback):
            callbacks.append(callback)

        async def commit(self):
            assert len(calls) == 2
            for callback in callbacks:
                callback()

    repo = StrategySpecRepository(lambda: Session())
    repo.get_deployment = AsyncMock(return_value={"deployment_id": 7})
    await repo.update_deployment_runtime(
        7, runtime_state={"subscriptionRecovery": {"status": "recovered"}}
    )
    assert calls[0][0].endswith("FOR UPDATE")
    assert (
        json.loads(calls[1][1][0])["lastProcessedBarTimestamps"]
        == current["lastProcessedBarTimestamps"]
    )
    assert callbacks


def test_recovery_cannot_erase_an_entry_cooldown():
    current = {
        "entryCooldowns": {"MNQ": {"startedAt": "2026-11-13T10:20:00Z", "seconds": 120}},
        "lastEntrySubmittedAt": "2026-11-13T10:20:00Z",
        "lastEntrySymbol": "MNQ",
    }
    result = retain_runtime_cursors(current, {"subscriptionRecovery": {"status": "recovered"}})
    assert result["entryCooldowns"] == current["entryCooldowns"]
    assert result["lastEntrySubmittedAt"] == current["lastEntrySubmittedAt"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "old_error", ["startup_history_cache_status_unavailable:", "order_runtime_rejected",
                  "strategy_spec_runtime_reload_failed (status=503)", "Risk service is not ready"]
)
@pytest.mark.parametrize("closed", [True, False])
async def test_bootstrap_queues_the_shared_runtime_instead_of_computing_in_parallel(old_error, closed):
    from src.strategy_spec_service.service import StrategySpecService

    deployment = {
        "deployment_id": 7,
        "version_id": 24,
        "status": "running",
        "runtime_state": {"lastRuntimeRecoverableError": {"message": old_error}},
    }
    service = StrategySpecService(
        repository=SimpleNamespace(
            get_deployment=AsyncMock(return_value=deployment), update_deployment_runtime=AsyncMock()
        )
    )
    service._get_version_bundle_or_raise = AsyncMock(return_value=object())
    service._require_trading_execution_capabilities = lambda *a: None
    service._require_agent_provider_ready = AsyncMock()
    service._validate_ml_runtime_readiness = AsyncMock()
    service._register_risk_spec_runtime = AsyncMock()
    service._notify_risk_spec_runtime_reload = AsyncMock()
    service._build_subscription_bindings = lambda *a: []
    service._ensure_workflow_history_coverage = AsyncMock(return_value=True)
    service._sync_history_cache_targets = AsyncMock()
    service._start_market_data_subscriptions = AsyncMock(return_value=deployment)
    service._ensure_runtime_task = AsyncMock()
    service._wait_for_startup_history_ready = AsyncMock()
    service._startup_waits_for_next_session = AsyncMock(return_value=closed)
    service._signal_deployment_for_bar_wakeup = AsyncMock()
    service._run_deployment_once = AsyncMock(
        side_effect=AssertionError("must use serialized queue")
    )
    service._publish_runtime_update = AsyncMock()
    await service._run_deployment_startup_bootstrap(7)
    if closed:
        service._wait_for_startup_history_ready.assert_not_awaited()
        service._signal_deployment_for_bar_wakeup.assert_not_awaited()
    else:
        service._signal_deployment_for_bar_wakeup.assert_awaited_once_with(7)
    service._run_deployment_once.assert_not_awaited()

    if old_error.startswith(("startup_history_cache_", "strategy_spec_runtime_reload_failed", "Risk service is not ready")):
        service.repository.update_deployment_runtime.assert_awaited_once()
        assert (
            "lastRuntimeRecoverableError"
            not in service.repository.update_deployment_runtime.await_args.kwargs["runtime_state"]
        )
    else:
        service.repository.update_deployment_runtime.assert_awaited_once()
        assert (
            service.repository.update_deployment_runtime.await_args.kwargs["runtime_state"][
                "lastRuntimeRecoverableError"
            ]["message"]
            == old_error
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["ready", "stopped", "new_run", "replaced", "failed", "denied", "cancelled"])
async def test_startup_risk_callback_retries_only_the_same_running_revision(monkeypatch, scenario):
    from ati_shared_sdk.common.risk_api import RiskServiceResponseError
    from src.strategy_spec_service.service import StrategySpecService

    original = dict(deployment_id=7, version_id=24, deployment_version=4, run_id="a", status="running")
    current = dict(original)
    service = StrategySpecService(repository=SimpleNamespace(get_deployment=AsyncMock(return_value=current)))
    transient = RiskServiceResponseError(503, "strategy_spec_runtime_reload_failed")
    service._register_risk_spec_runtime = AsyncMock()
    callback = AsyncMock(side_effect=[transient, None])
    if scenario == "failed":
        callback.side_effect = transient
    if scenario == "denied":
        callback.side_effect = RiskServiceResponseError(503, "another_failure")
    service._notify_risk_spec_runtime_reload = callback

    async def backoff(_delay):
        if scenario == "stopped":
            current["status"] = "stopped"
        elif scenario == "new_run":
            current["run_id"] = "b"
        elif scenario == "replaced":
            current["deployment_version"] += 1
        elif scenario == "cancelled":
            raise asyncio.CancelledError()

    monkeypatch.setattr(asyncio, "sleep", backoff)
    if scenario in {"failed", "denied", "cancelled"}:
        with pytest.raises(asyncio.CancelledError if scenario == "cancelled" else RiskServiceResponseError):
            await service._reload_startup_risk_snapshot(original, object())
        assert callback.await_count == (5 if scenario == "failed" else 1)
    else:
        assert await service._reload_startup_risk_snapshot(original, object()) is (scenario == "ready")
        assert callback.await_count == (2 if scenario == "ready" else 1)
    service._register_risk_spec_runtime.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["recover", "changed", "ambiguous", "rejected", "exhausted"])
async def test_startup_retries_only_before_risk_request_was_sent(monkeypatch, scenario):
    from ati_shared_sdk.common.risk_api import RiskServiceResponseError, RiskServiceUnavailable
    from src.strategy_spec_service.service import StrategySpecService

    original = dict(deployment_id=43, version_id=1, deployment_version=2, run_id="a", status="running")
    row = dict(original)
    service = StrategySpecService(repository=SimpleNamespace(get_deployment=AsyncMock(return_value=row)))
    not_ready = RiskServiceUnavailable("Risk service is not ready")
    failures = {
        "ambiguous": RiskServiceUnavailable("Risk service request failed"),
        "rejected": RiskServiceResponseError(503, "strategy_spec_runtime_reload_failed"),
        "exhausted": not_ready,
    }
    register = service._register_risk_spec_runtime = AsyncMock(side_effect=failures.get(scenario, [not_ready, None]))
    reload = service._notify_risk_spec_runtime_reload = AsyncMock(side_effect=[not_ready, None])

    async def backoff(_delay):
        if scenario == "changed":
            row["run_id"] = "b"

    monkeypatch.setattr(asyncio, "sleep", backoff)
    if scenario in failures:
        with pytest.raises(type(failures[scenario])):
            await service._reload_startup_risk_snapshot(original, object())
        assert register.await_count == (5 if scenario == "exhausted" else 1)
        reload.assert_not_awaited()
    else:
        assert await service._reload_startup_risk_snapshot(original, object()) is (scenario == "recover")
        assert register.await_count == (2 if scenario == "recover" else 1)
        assert reload.await_count == (2 if scenario == "recover" else 0)


@pytest.mark.parametrize("message", ["strategy_spec_runtime_reload_failed (status=503)", "Risk service is not ready"])
def test_only_a_later_startup_admission_retires_a_persisted_risk_callback_failure(message):
    error = {"message": message,
             "recordedAt": "2026-12-19T13:14:38Z"}
    failed = {"lastRuntimeRecoverableError": error}
    later = {"startupHistoryReadyAt": "2026-12-19T13:23:17Z"}
    for current, incoming in [(failed, later), (later, failed)]:
        assert "lastRuntimeRecoverableError" not in retain_runtime_cursors(current, incoming)
    for other in [{"lastRuntimeSuccessfulAt": "2026-12-19T13:23:17Z"},
                  {"startupHistoryReadyAt": "2026-12-19T13:13:00Z"}]:
        assert retain_runtime_cursors(failed, other)["lastRuntimeRecoverableError"] == error


def test_completed_admission_cannot_be_overwritten_by_stale_wait_or_startup_error():
    stamp = "2026-11-13T11:20:00+00:00"
    current = {
        "lastProcessedBarTimestamps": {"MNQ|bar_5m": stamp},
        "lastRuntimeSuccessfulAt": "2026-11-13T11:20:30+00:00",
    }
    stale = {
        "inputAlignmentWait": {"trigger": {"subscriptionId": "MNQ|bar_5m", "timestamp": stamp}},
        "lastRuntimeRecoverableError": {
            "message": "startup_history_cache_warm_timeout",
            "recordedAt": "2026-11-13T11:19:00+00:00",
        },
    }
    result = retain_runtime_cursors(current, stale)
    assert "inputAlignmentWait" not in result
    assert "lastRuntimeRecoverableError" not in result
    stale["inputAlignmentWait"]["trigger"]["timestamp"] = "2026-11-13T11:25:00+00:00"
    stale["lastRuntimeRecoverableError"]["message"] = "order_runtime_rejected"
    result = retain_runtime_cursors(current, stale)
    assert result["inputAlignmentWait"] == stale["inputAlignmentWait"]
    assert result["lastRuntimeRecoverableError"] == stale["lastRuntimeRecoverableError"]
