"""Offline server-side capability gates and reports API dependency wiring."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from src.strategy_spec_service.combination_refresh import CombinationRefreshService, ReportReplayCapability
from src.strategy_spec_service.combination_reports import CombinationReports
from src.strategy_spec_service.reports_api import router


class Bundle:
    def __init__(self, identity):
        self.identity = identity
        self.normalized_spec = SimpleNamespace(spec_hash=f"spec-{identity}")
        self.release_metadata = SimpleNamespace(spec_hash=f"spec-{identity}")
        self.manifest = SimpleNamespace(package_type="STRATEGY_PACKAGE")

    def model_dump(self, **_):
        return {"bundleIdentity": self.identity}


@dataclass
class Encoded:
    storage_mode: str
    payload_json: str


class Repository:
    def __init__(self):
        self.packages = [
            {"id": 1, "name": "Verified strategy", "latest_version_id": 11, "latest_version_label": "v1"},
            {"id": 2, "name": "Unsupported strategy", "latest_version_id": 22, "latest_version_label": "v2"},
            {"id": 3, "name": "Draft only", "latest_version_id": None, "latest_version_label": None},
        ]
        self.bundles = {11: Bundle("verified"), 22: Bundle("unsupported")}
        self.loaded_versions = []
        self.row = None
        self.days = []
        self.writes = []
        self.read_transactions = []
        self._bundle_storage_codec = SimpleNamespace(encode_json_for_storage=AsyncMock(
            return_value=Encoded("plaintext", '{"frozen":true}')))
        self._bundle_encryption_settings_provider = SimpleNamespace(current=AsyncMock(return_value=object()))
        self.session_factory = self.offline_session

    def offline_session(self):
        repo = self
        statements = []

        class Session:
            async def __aenter__(self):
                repo.read_transactions.append(statements)
                return self

            async def __aexit__(self, *_):
                return False

            async def execute(self, sql, parameters=()):
                assert sql.lstrip().startswith("SELECT"), "Read-only adapter must not hide a write"
                statements.append((sql, parameters))
                if "report_combination_days" in sql:
                    values = await repo.fetch_all(sql, parameters)
                else:
                    row = await repo.fetch_one(sql, parameters)
                    values = [row] if row is not None else []
                return SimpleNamespace(mappings=lambda: SimpleNamespace(
                    first=lambda: values[0] if values else None, all=lambda: values))

        return Session()

    async def list_packages(self):
        return self.packages

    async def get_package(self, identity):
        return next((item for item in self.packages if item["id"] == identity), None)

    async def get_version_bundle(self, identity):
        self.loaded_versions.append(identity)
        return self.bundles.get(identity)

    async def fetch_one(self, sql, parameters=()):
        if self.row is None:
            return None
        if "SELECT combo_id" in sql:
            assert parameters == (self.row["screener_id"], self.row["package_id"])
            return {"combo_id": self.row["combo_id"]}
        assert "SELECT * FROM report_combinations" in sql
        return dict(self.row) if parameters == (self.row["combo_id"],) else None

    async def fetch_all(self, sql, parameters=()):
        assert "report_combination_days" in sql
        return [dict(day) for day in self.days]

    async def execute(self, sql, parameters=()):
        self.writes.append((sql, parameters))
        if "INSERT INTO report_combinations" in sql:
            (identity, screener, package, version, screener_name, strategy_name,
             version_label, snapshot_hash, snapshot, storage, auto_update) = parameters
            self.row = {"combo_id": identity, "screener_id": screener, "package_id": package,
                        "version_id": version, "screener_name": screener_name,
                        "strategy_name": strategy_name, "version_label": version_label,
                        "snapshot_hash": snapshot_hash, "snapshot_json": snapshot,
                        "bundle_storage_json": storage, "auto_update": auto_update,
                        "revision": 1, "history_start": None, "updated_at": "2026-10-16 21:00:00"}
            return SimpleNamespace(rowcount=1)
        assert "UPDATE report_combinations SET auto_update=" in sql
        enabled, identity, expected_revision = parameters
        if self.row is None or self.row["combo_id"] != identity or self.row["revision"] != expected_revision:
            return SimpleNamespace(rowcount=0)
        self.row.update(auto_update=enabled, revision=expected_revision+1)
        return SimpleNamespace(rowcount=1)


class Screeners:
    def __init__(self):
        self.calls = []

    async def list_definitions(self, *, headers):
        self.calls.append(("list", headers))
        return [{"screener_id": "screener-one", "name": "Morning scan"}]

    async def get_definition(self, identity, *, headers):
        assert identity == "screener-one"
        self.calls.append(("get", headers))
        return {"name": "Morning scan", "revision": 7, "definition_hash": "d" * 64}


class RefreshCapabilities:
    def __init__(self, *, available=True):
        self.engine = object()
        self.available = available
        self.calls = []
        self.wakes = 0

    async def capability(self, bundle):
        self.calls.append(("bundle", bundle))
        available = self.available and bundle is not None and bundle.identity == "verified"
        reason = "REPORT_FROZEN_BUNDLE_UNAVAILABLE" if bundle is None else "REPORT_REPLAY_UNSUPPORTED"
        return ReportReplayCapability(available, None if available else reason,
                                      "verified-engine" if available else None)

    async def capability_for_combination(self, row):
        self.calls.append(("combination", row))
        return ReportReplayCapability(self.available, None if self.available else "REPORT_REPLAY_UNSUPPORTED",
                                      "verified-engine" if self.available else None)

    def wake(self):
        self.wakes += 1


def services(refresh=None):
    repo, screeners = Repository(), Screeners()
    service = SimpleNamespace(_agent_signal_nodes=lambda bundle: [])
    reports = CombinationReports(repo, service, screeners_client=screeners, refresh_service=refresh)
    return reports, repo, screeners, service


def app_for(repo, screeners, service, refresh=None):
    app = FastAPI()
    app.state.strategy_spec_repository = repo
    app.state.strategy_spec_service = service
    app.state.screeners_client = screeners
    app.state.combination_refresh_service = refresh
    app.include_router(router)
    return app


@pytest.mark.asyncio
async def test_options_capability_is_per_published_strategy_not_global():
    refresh = RefreshCapabilities()
    reports, repo, _, _ = services(refresh)
    result = await reports.options()
    assert result["screeners"] == [{"screenerId": "screener-one", "name": "Morning scan"}]
    assert [item["packageId"] for item in result["strategies"]] == [1, 2]
    assert [item["autoUpdateAvailable"] for item in result["strategies"]] == [True, False]
    assert result["strategies"][0]["autoUpdateUnavailableReason"] is None
    assert result["strategies"][1]["autoUpdateUnavailableReason"] == "REPORT_REPLAY_UNSUPPORTED"
    assert repo.loaded_versions == [11, 22]
    assert [call[1].identity for call in refresh.calls] == ["verified", "unsupported"]
    assert repo.writes == []


@pytest.mark.asyncio
async def test_options_missing_one_bundle_fails_closed_only_for_that_strategy():
    refresh = RefreshCapabilities()
    reports, repo, _, _ = services(refresh)
    del repo.bundles[22]
    result = await reports.options()
    assert result["strategies"][0]["autoUpdateAvailable"] is True
    assert result["strategies"][1]["autoUpdateAvailable"] is False
    assert result["strategies"][1]["autoUpdateUnavailableReason"] == "REPORT_FROZEN_BUNDLE_UNAVAILABLE"


@pytest.mark.asyncio
@pytest.mark.parametrize("configured_refresh", [False, True])
async def test_missing_engine_fails_closed_without_loading_bundles_or_starting_work(configured_refresh):
    reports, repo, _, _ = services()
    refresh = CombinationRefreshService(repo, screeners_client=None, engine=None)
    if configured_refresh:
        reports._refresh_service = refresh
    result = await reports.options()
    assert all(not item["autoUpdateAvailable"] for item in result["strategies"])
    assert {item["autoUpdateUnavailableReason"] for item in result["strategies"]} == {
        "REPORT_HISTORICAL_ENGINE_UNAVAILABLE"}
    assert repo.loaded_versions == []
    assert not (await refresh.capability(Bundle("verified"))).available
    refresh.start()
    assert refresh._tasks == []
    assert repo.writes == []
    await refresh.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,expected", [
    ("missing_digest", "REPORT_ENGINE_PROVENANCE_MISSING"),
    ("raise", "REPORT_CAPABILITY_CHECK_FAILED"),
])
async def test_engine_claim_requires_provenance_and_exceptions_fail_closed(failure, expected):
    _, repo, _, _ = services()
    class Engine:
        def capability(self, bundle, execution):
            assert execution["flattenAtEnd"] is True
            if failure == "raise":
                raise RuntimeError("offline unsupported compiler")
            return ReportReplayCapability(True)
    refresh = CombinationRefreshService(repo, screeners_client=None, engine=Engine())
    result = await refresh.capability(Bundle("verified"))
    assert result.available is False
    assert result.reason == expected
    assert refresh._tasks == []


@pytest.mark.asyncio
async def test_non_flattening_execution_is_rejected_before_engine_calls():
    _, repo, _, _ = services()
    engine = SimpleNamespace(capability=lambda *_: pytest.fail("unsupported execution reached engine"))
    refresh = CombinationRefreshService(repo, screeners_client=None, engine=engine)
    result = await refresh.capability(Bundle("verified"), {"flattenAtEnd": False})
    assert result.reason == "REPORT_CONTINUOUS_POSITION_UNSUPPORTED"


@pytest.mark.asyncio
async def test_create_without_engine_can_freeze_identity_but_cannot_enable_auto_update():
    reports, repo, _, _ = services()
    _, token, _ = await reports.preview("screener-one", 1)
    with pytest.raises(ValueError, match="AUTO_UPDATE_UNAVAILABLE"):
        await reports.create("screener-one", 1, token, auto_update=True)
    assert repo.row is None
    assert repo.writes == []
    repo._bundle_storage_codec.encode_json_for_storage.assert_not_called()
    result, created = await reports.create("screener-one", 1, token, auto_update=False)
    assert created
    assert result["autoUpdate"] is False
    assert result["autoUpdateAvailable"] is False
    assert result["netRealizedPnl"] is None
    assert result["completeDays"] == 0
    assert result["snapshot"]["definitionHash"] == "d"*64
    assert json.loads(repo.row["bundle_storage_json"])["storage_mode"] == "plaintext"


@pytest.mark.asyncio
async def test_create_checked_capability_enables_and_wakes_once_but_duplicate_cannot_override_flag():
    refresh = RefreshCapabilities()
    reports, repo, _, _ = services(refresh)
    _, token, _ = await reports.preview("screener-one", 1)
    result, created = await reports.create("screener-one", 1, token, auto_update=True)
    assert created and result["autoUpdate"] and result["autoUpdateAvailable"]
    assert refresh.wakes == 1
    writes = len(repo.writes)
    duplicate, created = await reports.create("screener-one", 1, token, auto_update=False)
    assert not created and duplicate["autoUpdate"] is True
    assert len(repo.writes) == writes
    assert refresh.wakes == 1


@pytest.mark.asyncio
async def test_options_api_passes_refresh_dependency_and_only_authorized_headers():
    refresh = RefreshCapabilities()
    _, repo, screeners, service = services(refresh)
    app = app_for(repo, screeners, service, refresh)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://offline") as client:
        response = await client.get("/spec/reports/v2/options", headers={
            "Authorization": "test-bearer-placeholder", "X-Request-Id": "request-one", "X-Private": "not-forwarded"})
    assert response.status_code == 200
    assert [item["autoUpdateAvailable"] for item in response.json()["strategies"]] == [True, False]
    assert screeners.calls == [("list", {"authorization": "test-bearer-placeholder", "x-request-id": "request-one"})]
    assert len(refresh.calls) == 2


@pytest.mark.asyncio
async def test_create_api_rechecks_server_capability_instead_of_client_available_flag():
    refresh = RefreshCapabilities(available=False)
    reports, repo, screeners, service = services(refresh)
    _, token, _ = await reports.preview("screener-one", 1)
    app = app_for(repo, screeners, service, refresh)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://offline") as client:
        response = await client.post("/spec/reports/v2/combinations", json={
            "screenerId": "screener-one", "packageId": 1, "snapshotToken": token,
            "autoUpdate": True, "autoUpdateAvailable": True})
    assert response.status_code == 409
    assert response.json()["detail"] == "AUTO_UPDATE_UNAVAILABLE"
    assert repo.row is None
    assert repo.writes == []
    assert refresh.wakes == 0


@pytest.mark.asyncio
async def test_patch_can_turn_off_previously_true_when_capability_is_now_unavailable_but_not_enable():
    refresh = RefreshCapabilities()
    reports, repo, screeners, service = services(refresh)
    _, token, _ = await reports.preview("screener-one", 1)
    created, _ = await reports.create("screener-one", 1, token, auto_update=True)
    refresh.available = False
    app = app_for(repo, screeners, service, refresh)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://offline") as client:
        url = f"/spec/reports/v2/combinations/{created['comboId']}"
        disabled = await client.patch(url, json={"autoUpdate": False, "expectedRevision": 1})
        assert disabled.status_code == 200
        assert disabled.json()["autoUpdate"] is False
        assert disabled.json()["autoUpdateAvailable"] is False
        assert disabled.json()["revision"] == 2
        writes = len(repo.writes)
        rejected = await client.patch(url, json={"autoUpdate": True, "expectedRevision": 2})
        assert rejected.status_code == 409
        assert rejected.json()["detail"] == "AUTO_UPDATE_UNAVAILABLE"
        assert len(repo.writes) == writes
        assert repo.row["auto_update"] is False and repo.row["revision"] == 2
        assert refresh.wakes == 1
        stale = await client.patch(url, json={"autoUpdate": False, "expectedRevision": 1})
        assert stale.status_code == 409
        assert stale.json()["detail"] == "OPERATION_CONFLICT"
        assert repo.row["revision"] == 2


def report_day(day, *, state="COMPLETE", net="9.80", gross="10.10", fees="0.30", trades=2,
               price_view=None):
    return {"session_date": date(2026, 10, day), "state": state, "reason": None,
            "net_pnl": Decimal(net) if net is not None else None,
            "gross_pnl": Decimal(gross) if gross is not None else None,
            "fees": Decimal(fees) if fees is not None else None,
            "trade_count": trades, "active_revision": 3, "price_view": price_view}


async def frozen_report():
    reports, repo, _, _ = services()
    _, token, _ = await reports.preview("screener-one", 1)
    identity, _ = await reports.create("screener-one", 1, token, auto_update=False)
    repo.read_transactions.clear()
    return reports, repo, identity["comboId"]


@pytest.mark.asyncio
async def test_get_reads_revision_and_active_result_join_in_one_offline_transaction():
    reports, repo, identity = await frozen_report()
    repo.days = [report_day(12)]
    await reports.get(identity)
    assert len(repo.read_transactions) == 1
    statements = repo.read_transactions[0]
    assert len(statements) == 3
    assert "report_combinations" in statements[0][0]
    assert "FOR UPDATE" in statements[0][0]
    assert "LEFT JOIN report_combination_day_results" in statements[1][0]
    assert "active_revision" in statements[1][0]
    assert statements[0][1] == statements[1][1] == statements[2][1] == (identity,)
    assert "DESC LIMIT 10" in statements[2][0]


@pytest.mark.asyncio
async def test_aggregation_sums_verified_complete_active_gross_fees_with_decimal_precision():
    reports, repo, identity = await frozen_report()
    repo.days = [
        report_day(12),
        report_day(13, net="-2.30", gross="-2.01", fees="0.29", trades=1),
        report_day(14, state="COMPLETE_NO_TRADES", net="0", gross="0", fees="0", trades=0),
        report_day(15, state="WAITING_DATA", net="999", gross="1000", fees="1", trades=99),
        report_day(16, state="FAILED", net="999", gross="1000", fees="1", trades=99),
    ]
    result = await reports.get(identity)
    assert Decimal(result["netRealizedPnl"]) == Decimal("7.50")
    assert Decimal(result["grossRealizedPnl"]) == Decimal("8.09")
    assert Decimal(result["fees"]) == Decimal("0.59")
    assert Decimal(result["grossRealizedPnl"]) - Decimal(result["fees"]) == Decimal(result["netRealizedPnl"])
    assert result["tradeCount"] == 3
    assert result["completeDays"] == result["lifetimeBacktestDays"] == 3
    assert result["targetDays"] == 5
    assert result["dataState"] == "WAITING_DATA"


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["COMPLETE_NO_TRADES", "COMPLETE_NO_SELECTION"])
async def test_completed_empty_day_has_verified_zero_gross_fees_not_unknown(state):
    reports, repo, identity = await frozen_report()
    repo.days = [report_day(12, state=state, net="0", gross="0", fees="0", trades=0)]
    result = await reports.get(identity)
    assert result["dataState"] == "COMPLETE"
    for key in ("netRealizedPnl", "grossRealizedPnl", "fees"):
        assert Decimal(result[key]) == Decimal(0)
    assert result["tradeCount"] == 0
    assert result["completeDays"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("days", [[], [report_day(12, state="WAITING_DATA")]])
async def test_no_verified_day_keeps_all_financial_totals_unknown(days):
    reports, repo, identity = await frozen_report()
    repo.days = days
    result = await reports.get(identity)
    assert result["netRealizedPnl"] is None
    assert result["grossRealizedPnl"] is None
    assert result["fees"] is None
    assert result["completeDays"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("unknown_field,result_field,known_field,known_total", [
    ("gross_pnl", "grossRealizedPnl", "fees", "0.59"),
    ("fees", "fees", "grossRealizedPnl", "8.09"),
])
async def test_missing_active_revision_component_does_not_turn_into_partial_sum_or_zero(
    unknown_field, result_field, known_field, known_total,
):
    reports, repo, identity = await frozen_report()
    first = report_day(12)
    second = report_day(13, net="-2.30", gross="-2.01", fees="0.29", trades=1)
    second[unknown_field] = None
    repo.days = [first, second]
    result = await reports.get(identity)
    assert result[result_field] is None
    assert Decimal(result[known_field]) == Decimal(known_total)
    assert Decimal(result["netRealizedPnl"]) == Decimal("7.50")
    assert result["completeDays"] == 2


@pytest.mark.asyncio
async def test_price_view_uses_only_completed_priced_days_and_ignores_no_selection():
    reports, repo, identity = await frozen_report()
    repo.days = [
        report_day(12, price_view="provider-unspecified"),
        report_day(13, state="COMPLETE_NO_TRADES", net="0", gross="0", fees="0",
                   trades=0, price_view="provider-unspecified"),
        report_day(14, state="COMPLETE_NO_SELECTION", net="0", gross="0", fees="0", trades=0),
        report_day(15, state="WAITING_DATA"),
        report_day(16, state="FAILED", price_view="unverified-provider"),
    ]
    result = await reports.get(identity)
    assert result["priceView"] == "provider-unspecified"


@pytest.mark.asyncio
@pytest.mark.parametrize("unknown_view", [None, "unverified-provider"])
async def test_price_view_stays_unknown_if_any_completed_priced_day_is_unverified(unknown_view):
    reports, repo, identity = await frozen_report()
    repo.days = [
        report_day(12, price_view="provider-unspecified"),
        report_day(13, state="COMPLETE_NO_TRADES", net="0", gross="0", fees="0",
                   trades=0, price_view=unknown_view),
    ]
    assert (await reports.get(identity))["priceView"] is None


@pytest.mark.asyncio
async def test_only_no_selection_days_do_not_claim_any_price_view():
    reports, repo, identity = await frozen_report()
    repo.days = [report_day(12, state="COMPLETE_NO_SELECTION", net="0", gross="0", fees="0",
                            trades=0, price_view="provider-unspecified")]
    assert (await reports.get(identity))["priceView"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("request_id,reused", [
    ("7e268ca5-28c4-4fd1-b13b-878bbd91a505", False),
    ("a" * 16, True),
    ("a" * 64, True),
])
async def test_replan_api_passes_typed_date_revision_and_request_id_to_refresh(request_id, reused):
    _, repo, screeners, service = services()
    result = {"jobId": "offline-job", "state": "QUEUED", "reused": reused,
              "comboId": "combo-one", "sessionDate": "2026-10-16"}
    refresh = SimpleNamespace(request_replan=AsyncMock(return_value=result))
    app = app_for(repo, screeners, service, refresh)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://offline") as client:
        response = await client.post("/spec/reports/v2/combinations/combo-one/days/2026-10-16/replan",
                                     json={"expectedRevision": 7, "requestId": request_id})
    assert response.status_code == 200
    assert response.json() == result
    refresh.request_replan.assert_awaited_once_with(
        "combo-one", date(2026, 10, 16), expected_revision=7, request_id=request_id)
    assert repo.writes == repo.read_transactions == []


@pytest.mark.asyncio
@pytest.mark.parametrize("session_date,payload", [
    ("not-a-date", {"expectedRevision": 7, "requestId": "a" * 16}),
    ("2026-02-30", {"expectedRevision": 7, "requestId": "a" * 16}),
    ("2026-10-16", {}),
    ("2026-10-16", {"requestId": "a" * 16}),
    ("2026-10-16", {"expectedRevision": 7}),
    ("2026-10-16", {"expectedRevision": 0, "requestId": "a" * 16}),
    ("2026-10-16", {"expectedRevision": -1, "requestId": "a" * 16}),
    ("2026-10-16", {"expectedRevision": 7, "requestId": "a" * 15}),
    ("2026-10-16", {"expectedRevision": 7, "requestId": "a" * 65}),
    ("2026-10-16", {"expectedRevision": 7, "requestId": "a" * 15 + "_"}),
    ("2026-10-16", {"expectedRevision": 7, "requestId": "a" * 15 + " "}),
])
async def test_replan_api_rejects_invalid_date_or_body_before_service_call(session_date, payload):
    _, repo, screeners, service = services()
    refresh = SimpleNamespace(request_replan=AsyncMock())
    app = app_for(repo, screeners, service, refresh)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://offline") as client:
        response = await client.post(f"/spec/reports/v2/combinations/combo-one/days/{session_date}/replan",
                                     json=payload)
    assert response.status_code == 422
    refresh.request_replan.assert_not_awaited()
    assert repo.writes == repo.read_transactions == []


@pytest.mark.asyncio
@pytest.mark.parametrize("error,status", [
    (KeyError("Combination not found"), 404),
    (ValueError("OPERATION_CONFLICT"), 409),
    (ValueError("REPORT_SESSION_NOT_FINAL"), 409),
])
async def test_replan_api_maps_missing_or_conflicting_service_errors(error, status):
    _, repo, screeners, service = services()
    refresh = SimpleNamespace(request_replan=AsyncMock(side_effect=error))
    app = app_for(repo, screeners, service, refresh)
    request_id = "7e268ca5-28c4-4fd1-b13b-878bbd91a505"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://offline") as client:
        response = await client.post("/spec/reports/v2/combinations/combo-one/days/2026-10-16/replan",
                                     json={"expectedRevision": 7, "requestId": request_id})
    assert response.status_code == status
    assert response.json()["detail"] == str(error)
    refresh.request_replan.assert_awaited_once_with(
        "combo-one", date(2026, 10, 16), expected_revision=7, request_id=request_id)
    assert repo.writes == repo.read_transactions == []


@pytest.mark.asyncio
async def test_replan_api_without_refresh_service_fails_closed():
    _, repo, screeners, service = services()
    app = app_for(repo, screeners, service)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://offline") as client:
        response = await client.post("/spec/reports/v2/combinations/combo-one/days/2026-10-16/replan",
                                     json={"expectedRevision": 7, "requestId": "a" * 16})
    assert response.status_code == 409
    assert response.json()["detail"] == "REPORT_HISTORICAL_ENGINE_UNAVAILABLE"
    assert repo.writes == repo.read_transactions == []

