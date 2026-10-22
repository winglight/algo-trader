"""Exercise the real HTTP, callback and admin flows without broker/network access."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from ati_shared_sdk.common.broker.dto import AccountSummaryItem
from src.broker_adapters.sim import create_adapter
from src.broker_runner import application
from src.broker_runner.account_security import account_ref_hash
from src.broker_runner.settings import BrokerRunnerSettings


def _rows(account="PAPER-TEST", *, tag="NetLiquidation", value="1000"):
    return [AccountSummaryItem(account=account, tag=tag, value=value, currency="USD")]


@pytest.fixture
def runtime(monkeypatch):
    profile = SimpleNamespace(
        id="profile-row", profile_id="ibkr_paper", adapter_type="ibkr_paper",
        enabled=True, config={}, current_broker_account_id="logical-paper",
    )
    state = SimpleNamespace(
        rows=_rows(), events=[], persisted=[], account_reads=0, profile=profile,
        accounts={}, rebinds=0, profile_reads=0,
        binding_error=None, binding_profile_error=None, persist_error=None,
    )

    def bind(account_id, real_account):
        state.profile.current_broker_account_id = account_id
        state.accounts[account_id] = {
            "id": account_id, "profile_id": "profile-row", "status": "verified",
            "broker_account_ref_hash": account_ref_hash("ibkr_paper", real_account),
            "broker_account_ref": real_account,
        }

    state.bind = bind
    bind("logical-paper", "PAPER-TEST")

    class Repository:
        async def ensure_account_storage(self):
            pass

        async def get_profile(self, profile_id):
            state.profile_reads += 1
            if state.binding_profile_error is not None and state.profile_reads > 1:
                raise state.binding_profile_error
            return state.profile if profile_id == profile.profile_id else None

        async def get_adapter_type(self, adapter_type):
            return SimpleNamespace(available=True)

        async def get_profile_secrets(self, profile_uuid):
            return None

        async def account_view(self, account_id):
            state.account_reads += 1
            if state.binding_error is not None:
                raise state.binding_error
            return state.accounts.get(account_id)

    class ProfileService:
        def __init__(self, repository, *_args, **_kwargs):
            self.repository = repository
        async def ensure_account_binding(self, profile_id, rows, *, expected_revision=None):
            recover = getattr(state, "binding_recovery", None)
            return await recover(profile_id, rows, expected_revision=expected_revision) if recover else None

        async def record_active_account_summary(self, profile_id, rows):
            if state.persist_error is not None:
                raise state.persist_error
            state.persisted.append((profile_id, rows))

        async def replace_deployment_account(self, profile_id, rows, *, actor):
            state.rebinds += 1
            bind("logical-live", rows[0].account)
            return {"profile_id": profile_id, "current_broker_account_id": "logical-live"}

    adapter = create_adapter({"account": "PAPER-TEST"})
    adapter.adapter_id = "ibkr_paper"

    async def get_summary(account=None):
        return list(state.rows)

    adapter.get_account_summary = get_summary
    state.adapter = adapter

    class Factory:
        def __init__(self, **kwargs):
            pass

        def load(self, *args):
            return adapter

    class Manager:
        def __init__(self, settings):
            pass

        async def init_pool(self):
            pass

        async def close(self):
            pass

    class Publisher:
        def __init__(self, manager):
            pass

        async def publish(self, channel, payload):
            state.events.append((channel, payload))

    class Selection:
        def __init__(self, *args):
            pass

        async def read_active_profile_id(self):
            return profile.profile_id

    class Modes:
        def __init__(self, *args):
            pass

        async def read_execution_mode(self, profile_id):
            return None

    class Engine:
        async def dispose(self):
            pass

    monkeypatch.setattr(application, "RedisClientManager", Manager)
    monkeypatch.setattr(application, "PubSubChannel", Publisher)
    monkeypatch.setattr(application, "RedisActiveAdapterSelectionStore", Selection)
    monkeypatch.setattr(application, "BrokerSwitchStore", Modes)
    monkeypatch.setattr(application, "DatabaseProfileAdapterFactory", Factory)
    monkeypatch.setattr(application, "DatabaseSettings", SimpleNamespace(from_env=lambda **kw: None))
    monkeypatch.setattr(application, "create_async_engine", lambda _: Engine())
    monkeypatch.setattr(application, "create_session_factory", lambda _: None)
    monkeypatch.setattr(application, "BrokerAccountRepository", lambda _: Repository())
    monkeypatch.setattr(application, "BrokerAccountProfileService", ProfileService)

    state.app = application.create_app(BrokerRunnerSettings(
        database_profile_registry_enabled=True, profile_registry_enabled=True,
        redis_url="redis://unused.invalid:6379/0", service_registry_enabled=False,
        inactive_profile_fund_collection_enabled=False, admin_api_token="test-admin",
    ))
    return state


def _tags(response):
    assert response.status_code == 200, response.text
    return {row["tag"]: row["value"] for row in response.json()}


def _account_events(runtime):
    return [payload for channel, payload in runtime.events if channel.endswith(".account_summaries")]


def _assert_raw_without_logical_identity(payload, rows):
    raw = [row for row in payload if not row["tag"].startswith("Broker")]
    assert raw == [
        {"account": row.account, "tag": row.tag, "value": row.value, "currency": row.currency}
        for row in rows if not row.tag.startswith("Broker")
    ]
    tags = {row["tag"] for row in payload}
    assert "BrokerAdapterId" in tags
    assert "BrokerAccountId" not in tags
    assert "BrokerAccountIdentityVerified" not in tags


def test_http_and_incremental_callbacks_verify_binding_before_publication(runtime):
    with TestClient(runtime.app) as client:
        assert _tags(client.get("/broker/account/summary"))["BrokerAccountId"] == "logical-paper"
        reads = runtime.account_reads
        runtime.events.clear()
        client.portal.call(runtime.adapter._account_update_handler, _rows(tag="BuyingPower"))
        assert _account_events(runtime)[0]["summary"][-1]["value"] == "logical-paper"
        assert runtime.account_reads == reads  # No per-field database round trip.
        assert runtime.persisted == []  # Partial callbacks need no fund snapshot.


def test_changed_gateway_account_keeps_raw_http_and_callback_data(runtime, caplog):
    with TestClient(runtime.app) as client:
        runtime.rows = _rows("LIVE-TEST", value="100")
        response = client.get("/broker/account/summary")
        assert response.status_code == 200
        _assert_raw_without_logical_identity(response.json(), runtime.rows)
        runtime.events.clear()
        client.portal.call(runtime.adapter._account_update_handler, runtime.rows)
        _assert_raw_without_logical_identity(_account_events(runtime)[0]["summary"], runtime.rows)
        assert len(runtime.persisted) == 1
        assert any(getattr(record, "event", None) == "broker.account.identity_unavailable" for record in caplog.records)
        assert "LIVE-TEST" not in caplog.text
        # A valid subsequent sample is not permanently suppressed.
        client.portal.call(runtime.adapter._account_update_handler, _rows())
        assert len(_account_events(runtime)) == 2
        assert _account_events(runtime)[1]["summary"][-1]["value"] == "logical-paper"
        assert len(runtime.persisted) == 2


@pytest.mark.parametrize("rows", [[], _rows(""), _rows() + _rows("LIVE-TEST"), _rows() + _rows("")])
def test_unknown_or_mixed_real_accounts_cannot_inherit_logical_identity(runtime, rows):
    with TestClient(runtime.app) as client:
        runtime.rows = rows
        response = client.get("/broker/account/summary?account=PAPER-TEST")
        assert response.status_code == 200
        _assert_raw_without_logical_identity(response.json(), rows)
        runtime.events.clear()
        client.portal.call(runtime.adapter._account_update_handler, rows)
        _assert_raw_without_logical_identity(_account_events(runtime)[0]["summary"], rows)


def test_first_binding_can_arrive_after_startup_without_restart(runtime):
    runtime.profile.current_broker_account_id = None
    with TestClient(runtime.app) as client:
        response = client.get("/broker/account/summary")
        assert response.status_code == 200
        _assert_raw_without_logical_identity(response.json(), runtime.rows)
        runtime.bind("first-account", "PAPER-TEST")
        assert _tags(client.get("/broker/account/summary"))["BrokerAccountId"] == "first-account"
        runtime.events.clear()
        client.portal.call(runtime.adapter._account_update_handler, _rows(tag="BuyingPower"))
        assert _account_events(runtime)[0]["summary"][-1]["value"] == "first-account"


def test_rebind_refreshes_running_http_and_callback_identity(runtime):
    with TestClient(runtime.app) as client:
        runtime.rows = _rows("LIVE-TEST", value="100")
        _assert_raw_without_logical_identity(client.get("/broker/account/summary").json(), runtime.rows)
        response = client.post(
            "/broker/admin/bootstrap/import",
            json={"operation": "rebind_active_deployment_account", "profile_id": "ibkr_paper", "expected_account": "LIVE-TEST"},
            headers={"X-Broker-Admin-Token": "test-admin"},
        )
        assert response.status_code == 200
        assert runtime.app.state.active_broker_account_id == "logical-live"
        assert _tags(client.get("/broker/account/summary"))["BrokerAccountId"] == "logical-live"
        runtime.events.clear()
        client.portal.call(runtime.adapter._account_update_handler, runtime.rows)
        assert _account_events(runtime)[0]["summary"][-1]["value"] == "logical-live"
        # A late old-account callback cannot borrow the new logical ID.
        client.portal.call(runtime.adapter._account_update_handler, _rows())
        assert len(_account_events(runtime)) == 2
        _assert_raw_without_logical_identity(_account_events(runtime)[1]["summary"], _rows())


@pytest.mark.parametrize("change", ["missing_account", "wrong_profile", "deleted"])
def test_unverified_database_binding_does_not_block_raw_data(runtime, change):
    row = runtime.accounts["logical-paper"]
    if change == "missing_account":
        row["broker_account_ref"] = ""
    elif change == "wrong_profile":
        row["profile_id"] = "other-profile"
    else:
        row["deleted_at"] = "deleted"
    with TestClient(runtime.app) as client:
        response = client.get("/broker/account/summary")
        assert response.status_code == 200
        _assert_raw_without_logical_identity(response.json(), runtime.rows)
        runtime.events.clear()
        client.portal.call(runtime.adapter._account_update_handler, runtime.rows)
        _assert_raw_without_logical_identity(_account_events(runtime)[0]["summary"], runtime.rows)


def test_legacy_runtime_keeps_real_account_and_adapter_without_claiming_logical_binding():
    with TestClient(application.create_app(BrokerRunnerSettings(
        redis_url=None, service_registry_enabled=False,
    ))) as client:
        tags = _tags(client.get("/broker/account/summary"))
        assert tags["BrokerAdapterId"] == "sim"
        assert "BrokerAccountId" not in tags


@pytest.mark.parametrize("expected, rows", [
    (None, _rows()), ("", _rows()), ("LIVE-TEST", _rows()),
    ("LIVE-TEST", []), ("LIVE-TEST", _rows("")),
    ("LIVE-TEST", _rows("LIVE-TEST") + _rows()),
])
def test_rebind_rejects_unexpected_missing_or_mixed_accounts_before_mutation(runtime, expected, rows):
    with TestClient(runtime.app) as client:
        runtime.rows = rows
        response = client.post(
            "/broker/admin/bootstrap/import",
            json={"operation": "rebind_active_deployment_account", "profile_id": "ibkr_paper", "expected_account": expected},
            headers={"X-Broker-Admin-Token": "test-admin"},
        )
        assert response.status_code in {409, 422}
        assert runtime.rebinds == 0
        assert runtime.profile.current_broker_account_id == "logical-paper"
        assert runtime.app.state.active_broker_account_id == "logical-paper"
        assert "PAPER-TEST" not in response.text and "LIVE-TEST" not in response.text


def test_only_runner_can_attest_binding_identity(runtime):
    with TestClient(runtime.app) as client:
        runtime.rows = _rows() + _rows(tag="BrokerAccountId", value="injected") + _rows(tag="BrokerAccountIdentityVerified", value="false")
        tags = _tags(client.get("/broker/account/summary"))
        assert tags["BrokerAccountId"] == "logical-paper"
        assert "BrokerAccountIdentityVerified" not in tags
        runtime.rows = _rows("LIVE-TEST") + _rows("LIVE-TEST", tag="BrokerAccountIdentityVerified", value="true")
        response = client.get("/broker/account/summary")
        assert response.status_code == 200
        _assert_raw_without_logical_identity(response.json(), runtime.rows)


def test_maintenance_script_sends_expected_identity_without_public_unbound_summary():
    from pathlib import Path
    script = (Path(__file__).parents[2] / "scripts/maintenance/reconfigure_ib_account.sh").read_text()
    assert '"expected_account": expected' in script
    assert script.count('"expected_account": expected') == 2
    assert 'http://broker-runner-service:8115/broker/account/summary' not in script
    assert 'if not expected:' in script


def test_explicit_legacy_admin_rebind_without_expected_field_remains_compatible(runtime):
    with TestClient(runtime.app) as client:
        runtime.rows = _rows("LIVE-TEST")
        response = client.post(
            "/broker/admin/bootstrap/import",
            json={"operation": "rebind_active_deployment_account", "profile_id": "ibkr_paper"},
            headers={"X-Broker-Admin-Token": "test-admin"},
        )
        assert response.status_code == 200
        assert runtime.rebinds == 1
        assert _tags(client.get("/broker/account/summary"))["BrokerAccountId"] == "logical-live"


@pytest.mark.parametrize("failure", ["binding_error", "binding_profile_error"])
def test_failed_binding_lookup_keeps_startup_http_and_callback_available(runtime, caplog, failure):
    setattr(runtime, failure, RuntimeError("lookup failed for PAPER-TEST"))
    with TestClient(runtime.app) as client:
        response = client.get("/broker/account/summary")
        assert response.status_code == 200
        _assert_raw_without_logical_identity(response.json(), runtime.rows)
        runtime.events.clear()
        client.portal.call(runtime.adapter._account_update_handler, _rows(tag="BuyingPower"))
        _assert_raw_without_logical_identity(
            _account_events(runtime)[0]["summary"], _rows(tag="BuyingPower")
        )
        assert runtime.app.state.active_account_binding is None
        assert runtime.app.state.active_broker_account_id == ""
        assert "PAPER-TEST" not in caplog.text
        assert any(getattr(record, "event", None) == "broker.account.identity_lookup_failed" for record in caplog.records)
        setattr(runtime, failure, None)
        tags = _tags(client.get("/broker/account/summary"))
        assert tags["BrokerAccountId"] == "logical-paper"
        assert "BrokerAccountIdentityVerified" not in tags


def test_failed_binding_refresh_discards_cached_proof_but_not_raw_data(runtime, caplog):
    with TestClient(runtime.app) as client:
        assert "BrokerAccountIdentityVerified" not in _tags(client.get("/broker/account/summary"))
        runtime.binding_error = RuntimeError("lookup failed for PAPER-TEST")
        client.portal.call(runtime.app.state.refresh_active_account_binding)
        response = client.get("/broker/account/summary")
        assert response.status_code == 200
        _assert_raw_without_logical_identity(response.json(), runtime.rows)
        runtime.events.clear()
        client.portal.call(runtime.adapter._account_update_handler, runtime.rows)
        _assert_raw_without_logical_identity(_account_events(runtime)[0]["summary"], runtime.rows)
        assert "PAPER-TEST" not in caplog.text


def test_auxiliary_persistence_failure_cannot_drop_raw_callback_or_log_account(runtime, caplog):
    with TestClient(runtime.app) as client:
        runtime.rows = _rows("LIVE-TEST")
        runtime.persist_error = RuntimeError("snapshot failed for LIVE-TEST")
        runtime.events.clear()
        client.portal.call(runtime.adapter._account_update_handler, runtime.rows)
        _assert_raw_without_logical_identity(_account_events(runtime)[0]["summary"], runtime.rows)
        assert "LIVE-TEST" not in caplog.text
        assert any(getattr(record, "event", None) == "broker.account.snapshot_persist_failed" for record in caplog.records)


@pytest.mark.parametrize("headers", [{}, {"X-Broker-Admin-Token": "wrong"}])
def test_raw_summary_availability_does_not_bypass_admin_authentication(runtime, headers):
    with TestClient(runtime.app) as client:
        runtime.rows = _rows("LIVE-TEST")
        assert client.get("/broker/account/summary").status_code == 200
        response = client.post(
            "/broker/admin/bootstrap/import",
            json={"operation": "rebind_active_deployment_account", "profile_id": "ibkr_paper", "expected_account": "LIVE-TEST"},
            headers=headers,
        )
        assert response.status_code == 401
        assert runtime.rebinds == 0
        assert runtime.profile.current_broker_account_id == "logical-paper"


@pytest.mark.parametrize("status", [None, "unverified", "pending", "active", "verified"])
def test_runtime_binding_needs_no_verification_status(runtime, status):
    runtime.accounts["logical-paper"]["status"] = status
    with TestClient(runtime.app) as client:
        tags = _tags(client.get("/broker/account/summary"))
        assert tags["BrokerAccountId"] == "logical-paper"
        assert "BrokerAccountIdentityVerified" not in tags


@pytest.mark.parametrize("path", [
    "/broker/profiles/ibkr_paper/validate",
    "/broker/admin/profiles/ibkr_paper/validate",
])
def test_account_validation_endpoints_are_removed(runtime, path):
    with TestClient(runtime.app, headers={"X-Broker-Admin-Token": "test-admin"}) as client:
        assert client.post(path).status_code == 404


def test_initial_snapshot_recovers_legacy_account_without_update_callbacks(runtime):
    import asyncio
    import threading
    import time
    from unittest.mock import AsyncMock

    runtime.profile.revision = 2
    runtime.accounts["logical-paper"].pop("broker_account_ref")
    runtime.accounts["logical-paper"]["broker_account_ref_enc"] = b"unreadable-legacy-ciphertext"
    read_started = threading.Event()
    release = asyncio.Event()

    async def snapshot(_):
        read_started.set()
        await release.wait()
        return _rows()

    async def bind(profile_id, rows, *, expected_revision):
        assert profile_id == "ibkr_paper" and expected_revision == 2
        assert rows[0].account == "PAPER-TEST"
        runtime.bind("discovered-paper", rows[0].account)
        runtime.profile.revision = 3
        return "discovered-paper"

    runtime.binding_recovery = AsyncMock(side_effect=bind)
    runtime.adapter.get_account_summary = AsyncMock(side_effect=snapshot)
    with TestClient(runtime.app, headers={"X-Broker-Admin-Token": "test-admin"}) as client:
        assert read_started.wait(2), "startup must read the initial snapshot without a broker callback"
        # A slow broker read in the recovery worker must not block reporting GETs.
        response = client.get("/broker/account/performance-scope")
        assert response.status_code == 503
        assert response.json()["reason"] == "ACCOUNT_VALUE_INVALID"
        client.portal.call(release.set)
        deadline = time.monotonic() + 2
        while True:
            response = client.get("/broker/account/performance-scope")
            if response.status_code == 200 or time.monotonic() >= deadline:
                break
            time.sleep(0.01)
        assert response.status_code == 200, response.text
        assert response.json()["brokerAccountId"] == "discovered-paper"
        assert response.json()["profileRevision"] == 3
        runtime.binding_recovery.assert_awaited_once()
        assert client.get("/broker/account/performance-scope").status_code == 200
        runtime.adapter.get_account_summary.assert_awaited_once_with(None)
        assert runtime.accounts["logical-paper"]["broker_account_ref_enc"] == b"unreadable-legacy-ciphertext"
        assert runtime.persisted
    assert runtime.app.state.account_binding_recovery_task.done()
