"""Report evidence and optimization control, with Studio-owned scientific gates.

This service never recalculates strategy algorithms or edits combination snapshots.
Native commands and failures are retained; no caller-provided metric grants a pass.
"""

from __future__ import annotations
import asyncio
import copy
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from decimal import Decimal
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field
from fastapi.encoders import jsonable_encoder
from ati_shared_sdk.common.accounting.performance import period_bounds
from .combination_jobs import input_digest
from ati_shared_sdk.common.accounting.performance import count_realized_trades
from .performance import load_performance_ledger
from .report_studio_client import ReportStudioClient


def optimization_trade_counts(task):
    """Read-only projection from frozen canonical facts; never rewrite evidence."""
    ledger = task['evidence']['ledger']
    metrics = ledger['metrics']
    events = ledger.get('events')
    return {
        'realized': count_realized_trades(events) if isinstance(events, list) else metrics.get('realizedTradeCount'),
        'completed': metrics.get('completedTradeCount', metrics.get('tradeCount')),
    }


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AssessmentPreview(Strict):
    packageId: int = Field(gt=0)
    grain: Literal["day", "week", "month", "year"] = "month"
    anchorDate: date


class Mutation(Strict):
    expectedRevision: int = Field(gt=0)
    requestId: str = Field(min_length=16, max_length=64, pattern=r"^[a-zA-Z0-9-]+$")


class CommitAssessment(Mutation):
    previewHash: str = Field(pattern=r"^[a-f0-9]{64}$")


class Plan(Mutation):
    objective: str = Field(min_length=1, max_length=4000)
    axis: Literal["EE", "PARAMETERS", "STRUCTURE"]
    economicTolerance: float = Field(ge=0, allow_inf_nan=False)
    reviewMonths: int = Field(ge=1, le=120)
    maxCandidates: int | None = Field(None, gt=0)
    stopCondition: str = Field(min_length=1, max_length=4000)


class NativeCommand(Mutation):
    tool: str = Field(min_length=1, max_length=100)
    arguments: dict


class BindStudy(Mutation):
    studyId: str = Field(min_length=1, max_length=191)


class Decision(Mutation):
    outcome: Literal["KEEP", "REJECT", "NEEDS_MORE_EVIDENCE"]
    rationale: str = Field(min_length=1, max_length=4000)


MODELS = {
    "commit_assessment": CommitAssessment,
    "commit_plan": Plan,
    "studio": NativeCommand,
    "bind_study": BindStudy,
    "decision": Decision,
    "cancel": Mutation,
    "resume": Mutation,
}
READ_NATIVE = {
    "get_session_context",
    "research_get_capabilities",
    "research_data_catalog",
    "research_get_instructions",
    "research_campaign_resolve",
    "research_audit_studies",
    "research_campaign_get",
    "research_campaign_list",
    "research_campaign_items",
    "research_item_get",
    "research_registry_search",
    "research_study_wait",
    "research_study_export_candidate",
    "research_study_get",
    "research_study_items",
    "research_study_execution_contract",
    "research_study_exit_contract",
}
WORKSPACE_NATIVE = {
    "research_campaign_preview",
    "research_campaign_create",
    "research_intake_preview",
    "research_intake_apply",
    "research_study_preview_plan",
    "research_study_commit_plan",
    "research_study_start",
    "research_study_refresh",
    "research_study_review_health",
    "research_study_review_ee",
    "research_study_preview_ee_batch",
    "research_study_commit_ee_batch",
    "research_study_replay_long",
    "research_study_freeze",
    "research_study_start_validation",
    "research_study_start_simulation",
    "research_study_qualify",
    "research_study_recheck_health",
    "research_study_recheck_development",
    "research_study_recheck_frozen",
    "research_study_preview_health_revision",
    "research_study_commit_health_revision",
    "research_study_materialize_audit",
}


def now():
    return datetime.now(UTC).isoformat()


def native_data(value):
    for _ in range(5):
        if not isinstance(value, dict) or not isinstance(value.get("data"), dict):
            return value
        value = value["data"]
    return value


class ReportOptimizationService:
    def __init__(
        self,
        repository,
        spec_repository,
        spec_service,
        orders_client,
        *,
        studio_factory=ReportStudioClient,
    ):
        self.repo = repository
        self.spec_repo = spec_repository
        self.spec = spec_service
        self.orders = orders_client
        self.studio_factory = studio_factory
        from .report_optimization_loop import OptimizationLoop
        self.loop = OptimizationLoop(self)

    async def preview_assessment(self, payload: AssessmentPreview):
        start, end = period_bounds(payload.grain, payload.anchorDate)
        as_of=datetime.now(UTC)
        if start>=as_of:
            raise ValueError("ASSESSMENT_PERIOD_HAS_NOT_STARTED")
        fact_end=min(end,as_of)
        package, deployments, ledger = await asyncio.gather(
            self.spec_repo.get_package(payload.packageId),
            self.spec_repo.list_deployments(),
            load_performance_ledger(getattr(self.spec,"_orders_client",None) or self.orders, matched_reporting=True),
        )
        if package is None:
            raise KeyError("STRATEGY_NOT_FOUND")
        snapshot = jsonable_encoder(
            ledger.snapshot(start=start, end=fact_end, package_id=payload.packageId),
            custom_encoder={Decimal: str},
        )
        configurations = [
            {
                "deploymentId": d["deployment_id"],
                "versionId": d["version_id"],
                "deploymentVersion": d["deployment_version"],
                "runtimeOverride": d.get("runtime_override", {}),
                "status": d["status"],
            }
            for d in deployments
            if d["package_id"] == payload.packageId
        ]
        version_ids = {c["versionId"] for c in configurations}
        version_ids.update(
            c["versionId"]
            for c in snapshot.get("contributions", [])
            if c.get("versionId") is not None
        )
        if package.get("latest_version_id"):
            version_ids.add(package["latest_version_id"])
        artifacts = []
        for version_id in sorted(version_ids):
            bundle = await self.spec_repo.get_version_bundle_payload(version_id)
            artifacts.append(
                {
                    "versionId": version_id,
                    "specHash": (bundle or {}).get("normalizedSpec", {}).get("specHash"),
                    "bundleHash": input_digest(bundle) if bundle else None,
                    "reason": None if bundle else "FROZEN_VERSION_UNAVAILABLE",
                }
            )
        # Hash the same canonical facts used by cards, detail, PnL and account.
        evidence = {
            "schemaVersion": "report-optimization-evidence.v1",
            "packageId": payload.packageId,
            "scope": {
                "grain": payload.grain,
                "anchorDate": payload.anchorDate.isoformat(),
                "from": start.isoformat(),
                "toExclusive": end.isoformat(),
                "asOf": fact_end.isoformat(),
            },
            "ledger": snapshot,
            "configurations": configurations,
            "versionArtifacts": artifacts,
            "latestVersionId": package.get("latest_version_id"),
            "specHash": package.get("latest_spec_hash"),
        }
        document = {
            "kind": "PREVIEW",
            "state": "PREVIEW",
            "name": package["name"],
            "packageId": payload.packageId,
            "evidence": evidence,
            "evidenceHash": input_digest(evidence),
            "createdAt": now(),
            "expiresAt": (datetime.now(UTC) + timedelta(minutes=15)).isoformat(),
        }
        document["previewHash"] = input_digest(document)
        return await self.repo.put_preview(document)

    async def get(self, identity, *, reconcile=False, request_headers=None):
        task = await self.repo.get(identity)
        if reconcile and task.get("studyId"):
            # Read current authoritative state without converting a scientific
            # terminal state into local qualification or deployment approval.
            task = {
                **task,
                "nativeReadAt": now(),
                "nativeStudy": await self.studio_factory(self.spec, request_headers or {}).call(
                    "research_study_get", {"studyId": task["studyId"]}
                ),
            }
        task["allowedActions"]=self.loop.allowed_actions(task)
        return {**task, 'tradeCounts': optimization_trade_counts(task)}

    async def wait(self, identity, after_revision, max_wait_seconds=25):
        deadline = asyncio.get_running_loop().time() + min(max_wait_seconds, 25)
        while True:
            task = await self.repo.get(identity)
            if task["revision"] != after_revision or asyncio.get_running_loop().time() >= deadline:
                return {**task,"allowedActions":self.loop.allowed_actions(task)}
            await asyncio.sleep(0.5)

    async def command(self, identity, command, payload, *, request_headers=None):
        from .report_optimization_loop import LOOP_MODELS
        from .report_audit import AUDIT_MODELS, run_command
        if command in AUDIT_MODELS:
            return await run_command(self, identity, command, payload, request_headers or {})
        if command in LOOP_MODELS:
            return await self.loop.command(identity,command,payload,request_headers or {})
        if command != "commit_assessment" and (await self.repo.get(identity)).get("route") == "local":
            raise ValueError("LOCAL_OPERATION_NOT_AVAILABLE")
        if command in {"studio","bind_study"} and (await self.repo.get(identity)).get("audit"):
            raise ValueError("AUDIT_BINDING_IMMUTABLE")
        if command == "studio":
            return await self.native_command(identity, payload, request_headers or {})
        if command == "bind_study":
            native = await self.studio_factory(self.spec, request_headers or {}).call(
                "research_study_get", {"studyId": payload.studyId}
            )
            data = native_data(native)
            if (
                not isinstance(data, dict)
                or not isinstance(data.get("study"), dict)
                or data["study"].get("id") != payload.studyId
            ):
                raise ValueError("STUDIO_STUDY_NOT_VERIFIED")
        else:
            native = None

        def transform(current):
            task = copy.deepcopy(current)
            events = task.setdefault("timeline", [])
            if command == "commit_assessment":
                if task.get("kind") != "PREVIEW" or payload.previewHash != task["previewHash"]:
                    raise ValueError("ASSESSMENT_PREVIEW_MISMATCH")
                if datetime.fromisoformat(task["expiresAt"]) < datetime.now(UTC):
                    raise ValueError("ASSESSMENT_PREVIEW_EXPIRED")
                task.update(
                    kind="TASK",
                    state="ASSESSMENT_READY",
                    allowedActions=["commit_plan", "decision", "cancel"],
                )
            else:
                if task.get("kind") != "TASK":
                    raise ValueError("ASSESSMENT_COMMIT_REQUIRED")
                if task["state"] in {"KEEP", "REJECT"}:
                    raise ValueError("OPTIMIZATION_DECISION_FINAL")
                if task["state"] == "CANCELLED" and command != "resume":
                    raise ValueError("OPTIMIZATION_CANCELLED")
                if task.get("pendingNative") or task.get("loopIntent"):
                    raise ValueError("NATIVE_COMMAND_RECONCILIATION_REQUIRED")
                if command == "commit_plan":
                    if task.get("plan"):
                        raise ValueError("OPTIMIZATION_PLAN_FROZEN")
                    plan = payload.model_dump(exclude={"expectedRevision", "requestId"})
                    task.update(
                        plan=plan,
                        planHash=input_digest(plan),
                        state="WAITING_AGENT",
                        allowedActions=["studio", "bind_study", "decision", "cancel"],
                    )
                elif command == "bind_study":
                    if not task.get("plan"):
                        raise ValueError("OPTIMIZATION_PLAN_REQUIRED")
                    if task.get("studyId") not in (None, payload.studyId):
                        raise ValueError("STUDY_BINDING_IMMUTABLE")
                    task.update(studyId=payload.studyId, nativeStudy=native, state="STUDY_BOUND")
                elif command == "decision":
                    if task.get("application"):
                        raise ValueError("USE_EFFECT_REVIEW_DECISION_AFTER_APPLICATION")
                    if payload.outcome != "NEEDS_MORE_EVIDENCE" and task.get("forward"):
                        task["forward"]={**task["forward"],"state":"STOPPED","stoppedAt":now()}
                    if (
                        task.get("decision")
                        and task["decision"]["outcome"] != "NEEDS_MORE_EVIDENCE"
                    ):
                        raise ValueError("OPTIMIZATION_DECISION_FINAL")
                    task.update(
                        decision={
                            "outcome": payload.outcome,
                            "rationale": payload.rationale,
                            "evidenceHash": task["evidenceHash"],
                            "at": now(),
                        },
                        state="WAITING_AGENT"
                        if payload.outcome == "NEEDS_MORE_EVIDENCE"
                        else payload.outcome,
                        allowedActions=["studio", "bind_study", "decision", "cancel"]
                        if payload.outcome == "NEEDS_MORE_EVIDENCE"
                        else [],
                    )
                elif command == "cancel":
                    task.update(
                        previousState=task["state"], state="CANCELLED", allowedActions=["resume"]
                    )
                elif command == "resume":
                    if task["state"] != "CANCELLED":
                        raise ValueError("OPTIMIZATION_NOT_CANCELLED")
                    task.update(
                        state=task.get("previousState", "WAITING_AGENT"),
                        allowedActions=["studio", "bind_study", "decision", "cancel"],
                    )
            events.append(
                {
                    "event": command,
                    "at": now(),
                    "requestId": payload.requestId,
                    "evidenceHash": task["evidenceHash"],
                    "details": payload.model_dump(
                        mode="json", exclude={"expectedRevision", "requestId"}
                    ),
                }
            )
            return task

        return await self.repo.command(
            identity,
            request_id=payload.requestId,
            expected_revision=payload.expectedRevision,
            payload={"command": command, **payload.model_dump(mode="json")},
            transform=transform,
        )

    async def native_command(self, identity, payload, headers):
        client = self.studio_factory(self.spec, headers)
        catalog = await client.catalog()
        if payload.tool not in READ_NATIVE | WORKSPACE_NATIVE or payload.tool not in {
            t["name"] for t in catalog["tools"]
        }:
            raise ValueError("NATIVE_STUDIO_TOOL_NOT_AVAILABLE")
        arguments = payload.arguments
        if payload.tool not in READ_NATIVE:
            native_key = arguments.get("idempotencyKey")
            if not isinstance(native_key, str) or len(native_key) < 8:
                raise ValueError("NATIVE_IDEMPOTENCY_KEY_REQUIRED")
        current = await self.repo.get(identity)
        limit = current.get("plan", {}).get("maxCandidates")
        if (
            limit is not None
            and payload.tool == "research_campaign_create"
            and arguments.get("limits", {}).get("maxCandidates") != limit
        ):
            raise ValueError("EXPLICIT_CANDIDATE_LIMIT_REQUIRED_IN_NATIVE_CAMPAIGN")
        if current.get("studyId") and arguments.get("studyId") not in (None, current["studyId"]):
            raise ValueError("NATIVE_STUDY_IDENTITY_MISMATCH")
        envelope = {"command": "studio", "tool": payload.tool, "arguments": arguments}
        command_hash = input_digest(envelope)

        # A retried uncertain operation uses the original native envelope and key.
        # Once reserved, other mutations cannot interleave until reconciliation.
        def reserve(task):
            if task.get("kind") != "TASK" or not task.get("plan"):
                raise ValueError("OPTIMIZATION_PLAN_REQUIRED")
            if task["state"] in {"CANCELLED", "KEEP", "REJECT"}:
                raise ValueError("OPTIMIZATION_TERMINAL")
            if task.get("pendingNative") or task.get("loopIntent"):
                raise ValueError("NATIVE_COMMAND_RECONCILIATION_REQUIRED")
            return {
                **task,
                "pendingNative": {
                    "requestId": payload.requestId,
                    "commandHash": command_hash,
                    "tool": payload.tool,
                    "arguments": arguments,
                },
                "state": "NATIVE_PENDING",
            }

        reserved = await self.repo.command(
            identity,
            request_id=payload.requestId,
            expected_revision=payload.expectedRevision,
            payload=envelope,
            transform=reserve,
        )
        # Completed command retries never submit a second native mutation.
        latest = await self.repo.get(identity)
        prior = next(
            (
                event
                for event in latest.get("timeline", [])
                if event.get("nativeRequestId") == payload.requestId
            ),
            None,
        )
        if prior:
            return latest
        if (
            not latest.get("pendingNative")
            or latest["pendingNative"]["commandHash"] != command_hash
        ):
            raise ValueError("NATIVE_COMMAND_RECONCILIATION_REQUIRED")
        try:
            result = await client.call(payload.tool, arguments)
        except Exception:
            # The durable pending intent survives disconnect/restart. Only an
            # exact retry may reconcile it; never hide an uncertain outcome.
            raise

        def finish(task):
            if task.get("pendingNative", {}).get("commandHash") != command_hash:
                raise ValueError("NATIVE_COMMAND_CHANGED")
            timeline = [
                *task.get("timeline", []),
                {
                    "event": "studio",
                    "at": now(),
                    "tool": payload.tool,
                    "nativeRequestId": payload.requestId,
                    "argumentsHash": input_digest(arguments),
                    "result": result,
                    "resultHash": input_digest(result),
                },
            ]
            return {
                **task,
                "pendingNative": None,
                "state": "WAITING_AGENT",
                "timeline": timeline,
                "lastNativeResult": result,
                "allowedActions": ["studio", "bind_study", "decision", "cancel"],
            }

        return await self.repo.command(
            identity,
            request_id="done-" + sha256(payload.requestId.encode()).hexdigest()[:56],
            expected_revision=reserved["revision"],
            payload={"commandHash": command_hash, "resultHash": input_digest(result)},
            transform=finish,
        )
