"""Real transactional commands with synthetic facts; never start research or orders."""

import asyncio
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
import json
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from src.strategy_spec_service.report_optimization import (
    ReportOptimizationService,
    AssessmentPreview,
    CommitAssessment,
    Plan,
    NativeCommand,
    BindStudy,
    Decision,
    Mutation,
)
from src.strategy_spec_service.repository import StrategySpecRepository
from src.strategy_spec_service.report_optimization_repository import OptimizationRepository
from src.strategy_spec_service.report_optimization_api import router
from tests.strategy_spec_service.test_combination_jobs import Database, Session


def setup():
    db = Database()
    db.conn.executescript("""CREATE TABLE report_optimization_entities(entity_id TEXT PRIMARY KEY,kind TEXT,
        revision INTEGER,state TEXT,document_json TEXT,updated_at TEXT);
        CREATE TABLE report_optimization_commands(entity_id TEXT,request_id TEXT,command_hash TEXT,
        result_json TEXT,PRIMARY KEY(entity_id,request_id));""")
    repo = OptimizationRepository(lambda: Session(db))
    snapshot = {
        "ledgerRevision": "facts-1",
        "metrics": {"netRealizedPnl": "7.50", "tradeCount": 1, "currency": "USD"},
        "quality": {"status": "COMPLETE", "issues": []},
        "events": [
            {"at": datetime(2026, 10, 16, tzinfo=timezone.utc), "fee": Decimal(".123456789")}
        ],
        "rounds": [],
    }
    ledger = SimpleNamespace(revision="facts-1", reporting_policy="STRICT",
                             events=snapshot["events"], issues=[], snapshot=lambda **_: snapshot)
    specs = SimpleNamespace(
        get_version=AsyncMock(return_value={"version_label":"Momentum stable"}),
        get_package=AsyncMock(
            return_value={"name": "Momentum", "latest_version_id": 4, "latest_spec_hash": "spec-4"}
        ),
        get_version_bundle_payload=AsyncMock(
            return_value={"normalizedSpec": {"specHash": "spec-4"}}
        ),
        list_deployments=AsyncMock(),
    )
    # Exercise the actual repository projection, not a test-invented row shape.
    specs.list_deployments.return_value = [
        StrategySpecRepository(lambda: None)._hydrate_deployment_row(
            {
                "id": 8,
                "package_id": 1,
                "version_id": 4,
                "deployment_version": 2,
                "package_key": "momentum",
                "package_name": "Momentum",
                "version_no": 4,
                "version_label": "v4",
                "runtime_profile_key": "fixture",
                "status": "RUNNING",
                "run_id": "run-1",
                "runtime_override_json": json.dumps({"risk": "frozen"}),
            }
        )
    ]
    native = SimpleNamespace(
        catalog=AsyncMock(
            return_value={
                "tools": [{"name": "research_study_refresh"}, {"name": "research_study_get"}]
            }
        ),
        call=AsyncMock(
            return_value={
                "ok": True,
                "data": {"study": {"id": "study-1", "state": "PLANNED", "version": 1}},
            }
        ),
    )
    svc = ReportOptimizationService(
        repo,
        specs,
        None,
        SimpleNamespace(get_performance_ledger=AsyncMock(return_value=ledger)),
        studio_factory=lambda *args: native,
    )
    return db, repo, svc, native


async def task(svc):
    preview = await svc.preview_assessment(
        AssessmentPreview(packageId=1, anchorDate=date(2026, 10, 16))
    )
    payload = CommitAssessment(
        previewHash=preview["previewHash"], expectedRevision=1, requestId="commit-assessment-0001"
    )
    value = await svc.command(preview["id"], "commit_assessment", payload)
    return value, preview, payload


async def plan(svc, value, request_id="commit-plan-request-0001"):
    return await svc.command(
        value["id"],
        "commit_plan",
        Plan(
            expectedRevision=value["revision"],
            requestId=request_id,
            objective="Improve exits with fixed costs",
            axis="EE",
            economicTolerance=0,
            reviewMonths=1,
            stopCondition="No meaningful improvement",
        ),
    )


@pytest.mark.asyncio
async def test_evidence_uses_canonical_facts_and_exact_decimal_and_idempotent_commit():
    db, repo, svc, native = setup()
    value, preview, payload = await task(svc)
    assert preview["evidence"]["ledger"]["events"][0]["fee"] == ".123456789".replace(".", "0.", 1)
    assert value["evidenceHash"] == preview["evidenceHash"]
    assert preview["evidence"]["versionArtifacts"][0]["bundleHash"]
    assert "bundle" not in preview["evidence"]["versionArtifacts"][0]
    retry = await svc.command(value["id"], "commit_assessment", payload)
    assert value == retry
    assert value["evidence"]["configurations"][0]["deploymentVersion"] == 2
    native.call.assert_not_awaited()
    assert len(await repo.list_tasks()) == 1
    assert not db.conn.execute("SELECT * FROM report_combination_jobs").fetchall()


@pytest.mark.asyncio
async def test_compare_and_swap_rejects_other_browser_and_never_replaces_plan():
    _, _, svc, _ = setup()
    value, _, _ = await task(svc)
    planned = await plan(svc, value)
    assert planned["plan"]["maxCandidates"] is None
    assert planned["state"] == "WAITING_AGENT"
    with pytest.raises(ValueError, match="OPERATION_CONFLICT"):
        await svc.command(
            value["id"],
            "decision",
            Decision(
                expectedRevision=value["revision"],
                requestId="stale-decision-request-001",
                outcome="KEEP",
                rationale="No change needed",
            ),
        )
    with pytest.raises(ValueError, match="PLAN_FROZEN"):
        await plan(svc, planned, request_id="new-plan-request-0001")


@pytest.mark.asyncio
async def test_uncertain_native_attempt_survives_restart_and_exact_retry_reconciles():
    _, repo, svc, native = setup()
    value, _, _ = await task(svc)
    value = await plan(svc, value)
    args = {"studyId": "study-1", "idempotencyKey": "native-operation-0001"}
    payload = NativeCommand(
        expectedRevision=value["revision"],
        requestId="native-refresh-request-001",
        tool="research_study_refresh",
        arguments=args,
    )
    native.call.side_effect = TimeoutError("lost reply")
    with pytest.raises(TimeoutError):
        await svc.command(value["id"], "studio", payload)
    persisted = await repo.get(value["id"])
    assert (
        persisted["state"] == "NATIVE_PENDING" and persisted["pendingNative"]["arguments"] == args
    )
    native.call.side_effect = None
    completed = await svc.command(value["id"], "studio", payload)
    assert completed["state"] == "WAITING_AGENT" and completed["pendingNative"] is None
    assert completed["timeline"][-1]["result"] == native.call.return_value
    calls = native.call.await_count
    retry = await svc.command(value["id"], "studio", payload)
    assert retry == completed and native.call.await_count == calls
    assert "APPLIED" not in completed["state"]


@pytest.mark.asyncio
async def test_invalid_native_intent_does_not_lock_task_or_run_and_bind_does_not_qualify():
    _, repo, svc, native = setup()
    value, _, _ = await task(svc)
    value = await plan(svc, value)
    with pytest.raises(ValueError, match="IDEMPOTENCY_KEY_REQUIRED"):
        await svc.command(
            value["id"],
            "studio",
            NativeCommand(
                expectedRevision=value["revision"],
                requestId="invalid-native-intent-001",
                tool="research_study_refresh",
                arguments={"studyId": "study-1"},
            ),
        )
    assert (await repo.get(value["id"]))["revision"] == value["revision"]
    bound = await svc.command(
        value["id"],
        "bind_study",
        BindStudy(
            expectedRevision=value["revision"], requestId="bind-study-intent-001", studyId="study-1"
        ),
    )
    assert bound["state"] == "STUDY_BOUND" and not bound.get("qualified")
    with pytest.raises(ValueError, match="IDENTITY_MISMATCH"):
        await svc.command(
            value["id"],
            "studio",
            NativeCommand(
                expectedRevision=bound["revision"],
                requestId="other-native-intent-001",
                tool="research_study_get",
                arguments={"studyId": "other"},
            ),
        )


@pytest.mark.asyncio
async def test_cancellation_blocks_late_decisions_and_resume_preserves_evidence():
    _, repo, svc, _ = setup()
    value, _, _ = await task(svc)
    value = await plan(svc, value)
    cancelled = await svc.command(
        value["id"],
        "cancel",
        Mutation(expectedRevision=value["revision"], requestId="cancel-local-intent-001"),
    )
    with pytest.raises(ValueError, match="CANCELLED"):
        await svc.command(
            value["id"],
            "decision",
            Decision(
                expectedRevision=cancelled["revision"],
                requestId="late-decision-intent-001",
                outcome="KEEP",
                rationale="Late callback",
            ),
        )
    resumed = await svc.command(
        value["id"],
        "resume",
        Mutation(expectedRevision=cancelled["revision"], requestId="resume-local-intent-001"),
    )
    assert resumed["evidenceHash"] == value["evidenceHash"] and resumed["plan"] == value["plan"]
    decision = await svc.command(
        value["id"],
        "decision",
        Decision(
            expectedRevision=resumed["revision"],
            requestId="keep-config-intent-001",
            outcome="KEEP",
            rationale="Insufficient improvement",
        ),
    )
    assert decision["decision"]["outcome"] == "KEEP"
    assert not decision.get("applyOperation")


@pytest.mark.asyncio
async def test_http_and_mcp_share_state_and_protocol_errors_are_structured():
    _, repo, svc, _ = setup()
    app = FastAPI()
    app.state.report_optimization_service = svc
    app.include_router(router)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://report-test"
    ) as client:
        result = await client.post(
            "/spec/reports/v2/optimization/assessment/preview",
            json={"packageId": 1, "anchorDate": "2026-10-16"},
        )
        preview = result.json()
        assert result.status_code == 200
        args = {
            "taskId": preview["id"],
            "expectedRevision": 1,
            "requestId": "mcp-assessment-commit-001",
            "previewHash": preview["previewHash"],
        }
        response = await client.post(
            "/spec/reports/v2/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "reports_optimization_commit_assessment", "arguments": args},
            },
        )
        assert not response.json()["result"]["isError"]
        http = await client.get("/spec/reports/v2/optimization")
        assert http.json()["items"][0]["id"] == preview["id"]
        tools = (
            await client.post(
                "/spec/reports/v2/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
            )
        ).json()["result"]["tools"]
        assert any(t["name"] == "reports_calculate_combination" for t in tools)
        assert any(t["name"] == "reports_get_studio_context" for t in tools)
        unknown = await client.post(
            "/spec/reports/v2/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "not-a-tool"},
            },
        )
        assert unknown.json()["result"]["isError"]


@pytest.mark.asyncio
async def test_native_transport_uses_user_authorization_and_preserves_server_rejection():
    import httpx
    from src.strategy_spec_service.report_studio_client import ReportStudioClient, StudioMCPError

    spec = SimpleNamespace(
        _cloud_authorization_headers_for_request=lambda _: {
            "cookie": "ati_cloud_session=fixture-session"
        },
        _require_cloud_base_url=lambda: "https://fixture-gateway.invalid",
    )
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": "1",
                "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": "native gate rejected"}],
                },
            },
        )

    client = ReportStudioClient(
        spec,
        {"x-ati-studio-authorization": "Bearer mcp_fixture_access"},
        transport=httpx.MockTransport(handler),
    )
    result = await client.call(
        "research_study_start", {"studyId": "s", "idempotencyKey": "native-start-001"}
    )
    assert result["ok"] is False
    assert requests[0].url.path == "/strategy-studio/mcp"
    assert requests[0].headers["authorization"] == "Bearer mcp_fixture_access"
    assert "cookie" not in requests[0].headers
    assert not any("secret" in header.lower() for header in requests[0].headers)
    with pytest.raises(StudioMCPError, match="RESOURCE_TOKEN_REQUIRED"):
        ReportStudioClient(spec, {"x-ati-studio-authorization": "Bearer mcp_refresh_fixture"})
    denied = ReportStudioClient(
        spec,
        {},
        transport=httpx.MockTransport(
            lambda request: httpx.Response(403, json={"private": "do not expose"})
        ),
    )
    with pytest.raises(StudioMCPError, match="USER_AUTHORIZATION_REQUIRED"):
        await denied.catalog()


@pytest.mark.asyncio
async def test_owned_handoff_uses_existing_user_login_and_same_native_controller_without_second_token():
    import httpx
    from src.strategy_spec_service.report_studio_client import ReportStudioClient, StudioMCPError
    requests=[]
    spec=SimpleNamespace(_cloud_authorization_headers_for_request=lambda _: {'cookie':'ati_cloud_session=fixture-session'},
        _require_cloud_base_url=lambda:'https://fixture-gateway.invalid')
    def handler(request):
        requests.append(request)
        return httpx.Response(200,json={'protocolVersion':'ati-research.v1','studyId':'owned-study','configurationHash':'c'*64})
    client=ReportStudioClient(spec,{},transport=httpx.MockTransport(handler))
    result=await client.call('research_study_export_candidate',{'studyId':'owned-study','configurationHash':'c'*64})
    assert result['studyId']=='owned-study'
    assert requests[0].method=='GET'
    assert requests[0].url.path=='/strategy-studio/research/workspace/study/export/candidate'
    assert requests[0].headers['cookie']=='ati_cloud_session=fixture-session'
    assert 'x-cloud-user-id' not in requests[0].headers
    assert not any('secret' in key for key in requests[0].headers)
    denied=ReportStudioClient(spec,{},transport=httpx.MockTransport(lambda _:httpx.Response(403,json={'private':'not returned'})))
    with pytest.raises(StudioMCPError,match='USER_AUTHORIZATION_REQUIRED'):
        await denied.call('research_study_export_candidate',{'studyId':'other','configurationHash':'c'*64})


def test_frozen_partial_realizations_have_counts_without_changing_evidence():
    from copy import deepcopy
    from src.strategy_spec_service.report_optimization import optimization_trade_counts
    task = {'evidence': {'ledger': {'metrics': {'tradeCount': 0}, 'events': [
        {'roundId':'cycle-1','entryId':'entry-1','gross':'0.25'},
        {'roundId':'cycle-1','entryId':'entry-2','gross':'0.5'},
        {'roundId':None,'entryId':None,'gross':'0'},
    ]}}}
    original = deepcopy(task)
    assert optimization_trade_counts(task) == {'realized':1,'completed':0}
    assert task == original
    task['evidence']['ledger']['events'].append({'roundId':'cycle-2','entryId':'entry-3','gross':'-0.1'})
    assert optimization_trade_counts(task)['realized'] == 2
