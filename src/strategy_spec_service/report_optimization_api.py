"""HTTP and stateless MCP adapters for the same report application commands."""

from __future__ import annotations
import json
from datetime import date
from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.responses import JSONResponse
from .report_optimization import AssessmentPreview, MODELS, READ_NATIVE, WORKSPACE_NATIVE, optimization_trade_counts

from .report_optimization_loop import LOOP_MODELS
from .report_audit import AUDIT_MODELS, status, deployment_contract
MODELS.update(AUDIT_MODELS)
from .report_solutions import LocalSelection, installed, manual_task, candidates
MODELS.update(LOOP_MODELS)

router = APIRouter(prefix="/spec/reports/v2", tags=["report-optimization"])


def service(request):
    value = getattr(request.app.state, "report_optimization_service", None)
    if value is None:
        raise HTTPException(503, detail="REPORT_OPTIMIZATION_UNAVAILABLE")
    return value


def headers(request):
    return {
        k.lower(): v
        for k, v in request.headers.items()
        if k.lower()
        in {
            "authorization",
            "x-ati-cloud-authorization",
            "x-ati-cloud-session-token",
            "x-ati-cloud-session-cookie-name",
            "x-ati-studio-authorization",
        }
    }


def failure(exc):
    if isinstance(exc, HTTPException):
        raise exc
    if isinstance(exc, ValidationError):
        raise HTTPException(422, detail=json.loads(exc.json(include_input=False))) from exc
    raise HTTPException(
        404 if isinstance(exc, KeyError) else 409, detail=str(exc).strip("'")
    ) from exc


@router.get("/optimization")
async def list_optimizations(request: Request):
    def summary(task):
        # Source bars, complete candidate definitions, command receipts and
        # per-session trades are fetched only when a detail is opened.
        value={k:task[k] for k in ("id","kind","name","packageId","revision","state","evidenceHash","createdAt","plan","studyId","decision","route","audit") if k in task}
        evidence=task['evidence']
        value['tradeCounts']=optimization_trade_counts(task)
        value['evidence']={k:evidence.get(k) for k in ('scope','latestVersionId','specHash','configurations')}
        value['evidence']['ledger']={k:evidence['ledger'].get(k) for k in ('metrics','quality','ledgerRevision','reportingScope')}
        return value
    return {"items":[summary(t) for t in await service(request).repo.list_tasks()]}


@router.get("/optimization/strategies")
async def optimization_strategies(request: Request):
    return {
        "items": [
            {"packageId": p["id"], "name": p["name"]}
            for p in await service(request).spec_repo.list_packages()
        ]
    }


@router.post("/optimization/assessment/preview")
async def preview_assessment(payload: AssessmentPreview, request: Request):
    try:
        return await service(request).preview_assessment(payload)
    except (KeyError, ValueError) as exc:
        failure(exc)


@router.get("/optimization/studio/context")
async def studio_context(request: Request):
    value = service(request)
    client = value.studio_factory(value.spec, headers(request))
    try:
        context = await client.call("get_session_context", {})
        instructions = await client.call("research_get_instructions", {})
        capabilities = await client.call("research_get_capabilities", {})
        catalog = await client.catalog()
        return {
            "context": context,
            "instructions": instructions,
            "capabilities": capabilities,
            "tools": [t for t in catalog["tools"] if t["name"] in READ_NATIVE | WORKSPACE_NATIVE],
        }
    except ValueError as exc:
        failure(exc)


@router.get("/optimization/local/catalog")
async def local_catalog(request: Request):
    return await installed(service(request))


@router.post("/optimization/local/select")
async def local_select(payload: LocalSelection, request: Request):
    try:
        return await manual_task(service(request), payload)
    except (KeyError, ValueError) as exc:
        failure(exc)


@router.post("/optimization/{identity}/revision")
async def derive_plan(identity: str, request: Request):
    from .combination_jobs import input_digest
    from .report_optimization import now
    svc = service(request)
    try:
        parent = await svc.repo.get(identity)
        if (not parent.get("plan") or parent.get("route")=="local" or parent.get("studyId")
                or parent.get("audit") or parent.get("pendingNative") or parent.get("loopIntent")
                or parent['state']!='WAITING_AGENT'):
            raise ValueError("OPTIMIZATION_PLAN_REVISION_UNAVAILABLE")
        source = input_digest([identity,parent['planHash']])
        child = 'plan-'+source[:48]
        await svc.repo.create_review_task(child,dict(
            state='ASSESSMENT_READY', name=parent['name'],packageId=parent['packageId'],
            evidence=parent['evidence'],evidenceHash=parent['evidenceHash'],createdAt=now(),
            parentTaskId=identity,sourceReviewId=source,planDraft=parent['plan']))
        return await svc.get(child)
    except (ValueError,KeyError) as exc:
        failure(exc)


@router.get("/optimization/{identity}/handoff")
async def research_handoff(identity: str, deploymentId: int, request: Request):
    svc = service(request)
    try:
        task = await svc.repo.get(identity)
        if not task.get('plan') or task.get('route') == 'local':
            raise ValueError('OPTIMIZATION_PLAN_REQUIRED')
        contract = await deployment_contract(svc,task,deploymentId)
        return dict(taskId=identity, name=task['name'], revision=task['revision'],
                    plan=task['plan'], planHash=task['planHash'], evidenceHash=task['evidenceHash'],
                    scope=task['evidence']['scope'], contract=contract)
    except (KeyError, ValueError) as exc:
        failure(exc)


@router.get("/optimization/studio/catalog")
async def studio_catalog(request: Request):
    svc = service(request)
    try:
        data = await svc.studio_factory(svc.spec, headers(request)).audit('projects')
        return {'items':[{k:p[k] for k in ('projectId','title','status')} for p in data['items']
                         if p.get('activeBranchId') and not p.get('readOnly')]}
    except (ValueError, KeyError) as exc:
        failure(exc)


@router.get("/optimization/{identity}/audit")
async def audit_status(identity: str, request: Request):
    svc = service(request)
    try:
        task = await svc.repo.get(identity)
        return await status(svc.studio_factory(svc.spec,headers(request)), task['audit'])
    except (ValueError,KeyError) as exc:
        failure(exc)


@router.get("/optimization/{identity}/candidates")
async def qualified_candidates(identity: str, request: Request):
    svc = service(request)
    try:
        task = await svc.repo.get(identity)
        if task.get('audit'):
            from urllib.parse import quote
            audit = task['audit']
            from .report_audit import candidate_scopes
            client = svc.studio_factory(svc.spec,headers(request))
            scopes = await candidate_scopes(client, audit)
            data = await client.audit(
                'projects/'+quote(audit['projectId'],safe='')+'/candidates')
            return {'items':[{**{k:c[k] for k in ('candidateId','label','status','branchId')},
                              'branchTitle':scopes[c['branchId']].get('branchTitle')} for c in data['items']
                    if c['branchId'] in scopes and c.get('registrationKind')=='STAGE'
                    and (c['branchId']==audit['branchId'] or (c.get('sourceStageRunId') or '').startswith(scopes[c['branchId']]['runId']+':'))]}
        if not task.get('studyId'):
            raise ValueError('NATIVE_STUDY_REQUIRED')
        return await candidates(svc.studio_factory(svc.spec,headers(request)), task['studyId'])
    except (ValueError, KeyError) as exc:
        failure(exc)


async def display_versions(svc, task):
    # Keep presentation fields out of the frozen evidence and command receipts.
    keys = {d['versionId'] for d in task.get('evidence',{}).get('configurations', [])}
    preview = task.get('applyPreview') or {}
    keys.update([preview.get('targetVersionId'), preview.get('currentVersionId'),
                 (task.get('application') or {}).get('versionId')])
    keys.update(item['application'].get('versionId') for item in task.get('applicationHistory', []))
    labels = {}
    for key in keys:
        if key:
            version = await svc.spec_repo.get_version(key)
            if version and isinstance(version.get('version_label'), str):
                labels[str(key)] = version['version_label']
    return {**task, 'versionLabels':labels}


@router.get("/optimization/{identity}")
async def get_optimization(identity: str, request: Request, reconcile: bool = False):
    try:
        svc = service(request)
        return await display_versions(svc, await svc.get(
            identity, reconcile=reconcile, request_headers=headers(request)
        ))
    except (KeyError, ValueError) as exc:
        failure(exc)


@router.get("/optimization/{identity}/wait")
async def wait_optimization(
    identity: str,
    request: Request,
    after_revision: int = Query(alias="afterRevision", ge=1),
    max_wait_seconds: int = Query(25, alias="maxWaitSeconds", ge=0, le=25),
):
    try:
        return await service(request).wait(identity, after_revision, max_wait_seconds)
    except (KeyError, ValueError) as exc:
        failure(exc)


@router.post("/optimization/{identity}/commands/{command}")
async def optimization_command(identity: str, command: str, payload: dict, request: Request):
    if command not in MODELS:
        raise HTTPException(404, detail="OPTIMIZATION_COMMAND_NOT_FOUND")
    try:
        model = MODELS[command].model_validate(payload)
        value=await service(request).command(identity, command, model, request_headers=headers(request))
        return await display_versions(service(request), {**value,"allowedActions":service(request).loop.allowed_actions(value),"tradeCounts":optimization_trade_counts(value)})
    except (KeyError, ValueError, HTTPException) as exc:
        failure(exc)


class Empty(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Identity(Empty):
    taskId: str = Field(min_length=1, max_length=64)
    reconcile: bool = False


class StrategyContract(Empty):
    deploymentId: int = Field(gt=0)


class Wait(Empty):
    taskId: str = Field(min_length=1, max_length=64)
    afterRevision: int = Field(ge=1)
    maxWaitSeconds: int = Field(25, ge=0, le=25)


TOOLS = {
    "reports_get_strategy_contract":(StrategyContract,"Read the current effective executable strategy graph, Risk/EE, version and deployment CAS for native Studio intake; starts no computation."),
    "reports_get_context": (
        Empty,
        "Read report contracts and native Studio availability; no research starts.",
    ),
    "reports_get_studio_context": (
        Empty,
        "Read native Studio identity, instructions, capabilities and exact admitted tool schemas.",
    ),
    "reports_get_account": (None, "Read the same canonical account snapshot as the Report page."),
    "reports_list_combinations": (
        Empty,
        "Read independent frozen Screener × strategy combinations.",
    ),
    "reports_calculate_combination": (
        None,
        "Discover complete archived days and queue independent replay; no research Study.",
    ),
    "reports_list_optimizations": (Empty, "Read persisted optimization tasks."),
    "reports_preview_assessment": (
        AssessmentPreview,
        "Freeze a preview of canonical strategy facts and effective configuration identities.",
    ),
    "reports_get_optimization": (
        Identity,
        "Read task, immutable evidence, plan, native attempts and decisions.",
    ),
    "reports_wait_optimization": (
        Wait,
        "Wait for a task revision; no browser interaction required.",
    ),
}
for name, model in MODELS.items():
    TOOLS["reports_optimization_" + name] = (
        model,
        {
            "studio": "Execute an admitted native Studio tool with its exact schema and current user permissions. Requires a committed plan. Retains uncertain outcomes for exact retry.",
            "commit_assessment": "Commit the exact assessment preview without starting research.",
            "commit_plan": "Freeze objective, axis, economics, explicit user limits and stopping rules; await agent research.",
            "link_audit": "Create an original Audit in a Campaign or bind an existing owned project. Requires the assessed deployment and committed plan.",
            "save_audit_draft": "Save the unchanged effective strategy as the first R02 draft for the linked report-created Audit. Does not run it.",
            "start_audit": "Start the exact frozen original Audit plan after authorization. Stages remain controlled by Studio.",
            "adopt_audit": "Read one exact R12-approved candidate from the bound original Audit for local comparison.",
            "bind_study": "Bind an accessible native Study immutably; this does not certify baseline equality or qualification.",
            "decision": "Record KEEP, REJECT or NEEDS_MORE_EVIDENCE with rationale; never changes a deployment.",
            "cancel": "Cancel local optimization follow-up. Already admitted native jobs remain Studio-owned.",
            "resume": "Resume a cancelled report task using its persisted evidence and native references.",
            "adopt_candidate":"Read native qualified frozen candidate and prove its C0 matches the assessed effective deployment.",
            "compare":"Queue full B and C replay over the same immutable data, fees, sizing and engine. A−B is diagnostic; C−B is incremental.",
            "start_forward":"Preregister gates and start isolated new-market forward sessions; never send broker orders.",
            "restart_forward":"Retain failed attempt and start another new-feed attempt with the identical protocol.",
            "stop_forward":"Stop new observations while retaining all sessions and failed evidence.",
            "preview_apply":"Freeze current deployment CAS and target configuration for application or rollback.",
            "apply_configuration":"Explicitly authorize the exact preview; wait for flat positions and no pending orders before applying.",
            "refresh_effect":"Reconcile activation from canonical new entry fills and compute scoped effects.",
            "review_effect":"Create the due review from actual activation plus calendar months, preserving frozen facts and ancestry.",
            "review_decision":"Record due-review disposition; RESEARCH opens an independent next assessment, ROLLBACK still requires explicit apply authorization.",
            "abort_operation":"Cancel a reserved local operation before deployment commit; retains failure and request identity.",
        }.get(name, "Execute a versioned durable Report lifecycle command."),
    )


def tool_catalog():
    from .reports_api import ReplanDayRequest

    class Account(Empty):
        grain: str = Field("month", pattern="^(day|week|month|year)$")
        anchorDate: date | None = None

    class Calculate(ReplanDayRequest):
        comboId: str = Field(min_length=1, max_length=64)

    catalog = []
    for name, (model, description) in TOOLS.items():
        model = (
            Account
            if name == "reports_get_account"
            else Calculate
            if name == "reports_calculate_combination"
            else model
        )
        schema = model.model_json_schema()
        if name.startswith("reports_optimization_"):
            schema["properties"]["taskId"] = {"type": "string", "minLength": 1, "maxLength": 64}
            schema["required"] = [*schema.get("required", []), "taskId"]
        catalog.append(
            {
                "name": name,
                "description": description,
                "inputSchema": schema,
                "annotations": {
                    "readOnlyHint": name
                    in {
                        "reports_get_context",
                        "reports_get_strategy_contract",
                        "reports_get_studio_context",
                        "reports_get_account",
                        "reports_list_combinations",
                        "reports_get_optimization",
                        "reports_list_optimizations",
                        "reports_wait_optimization",
                    }
                },
            }
        )
    return catalog


async def call_tool(name, args, request):
    from .reports_api import (
        account_report,
        combination_list,
        combination_calculate,
        ReplanDayRequest,
    )

    if name not in TOOLS:
        raise HTTPException(404, detail="REPORT_TOOL_NOT_FOUND")
    if name == "reports_get_strategy_contract":
        value=StrategyContract.model_validate(args)
        return await service(request).loop.strategy_contract(value.deploymentId)
    if name == "reports_get_context":
        Empty.model_validate(args)
        return {
            "schemaVersion": "report-optimization.v1",
            "scope": "adapter+account",
            "mcpPath": "/spec/reports/v2/mcp",
            "combinationIndependent": True,
            "forwardPaperAvailable": True,
            "forwardRuntime": "SHARED_SDK_NEW_MARKET_JOURNAL",
            "forwardReadiness": {"runnerReady": service(request).loop.worker is not None,
                "feedReady": getattr(service(request).spec,"_redis_manager",None) is not None
                             and getattr(service(request).spec,"_market_data_client",None) is not None},
            "lifecycle": ["link_audit","save_audit_draft","start_audit","adopt_audit","compare","start_forward","preview_apply",
                          "apply_configuration","refresh_effect","review_effect","review_decision"],
            "nativeStudioContextTool": "reports_get_studio_context",
            "nativeResearchTransport":"CONNECTED_STUDIO_MCP_OR_OPTIONAL_RESOURCE_DELEGATION",
            "candidateHandoffAuthorization":"CURRENT_USER_GATEWAY_LOGIN",
            "nativeResearchInstructions":"Use the connected ATI Strategy Studio MCP with its current instructions and the linked original Audit project and branch. Verify the R02 draft, preview and freeze the execution contract and plan, then start the authorized run once and follow allowedActions. Legacy Study references are read-only.",
            "instructions": "Freeze report evidence and a plan before native research. Respect Studio gates. New research and deployment require user authorization. Binding is not approval. Never treat historical simulation as forward evidence.",
            "tools": tool_catalog(),
        }
    if name == "reports_get_account":
        # Validate using the exact advertised schema before query dispatch.
        allowed = {"grain", "anchorDate"}
        if set(args) - allowed or args.get("grain", "month") not in {
            "day",
            "week",
            "month",
            "year",
        }:
            raise ValueError("REPORT_ACCOUNT_SCOPE_INVALID")
        return await account_report(
            request,
            grain=args.get("grain", "month"),
            anchor_date=date.fromisoformat(args["anchorDate"]) if args.get("anchorDate") else None,
        )
    if name == "reports_get_studio_context":
        Empty.model_validate(args)
        return await studio_context(request)
    if name == "reports_list_combinations":
        Empty.model_validate(args)
        return await combination_list(request)
    if name == "reports_calculate_combination":
        args = dict(args)
        identity = args.pop("comboId")
        return await combination_calculate(identity, ReplanDayRequest.model_validate(args), request)
    if name == "reports_list_optimizations":
        Empty.model_validate(args)
        return await list_optimizations(request)
    if name == "reports_preview_assessment":
        return await preview_assessment(AssessmentPreview.model_validate(args), request)
    if name == "reports_get_optimization":
        value = Identity.model_validate(args)
        return await get_optimization(value.taskId, request, reconcile=value.reconcile)
    if name == "reports_wait_optimization":
        value = Wait.model_validate(args)
        return await wait_optimization(
            value.taskId, request, value.afterRevision, value.maxWaitSeconds
        )
    args = dict(args)
    identity = args.pop("taskId")
    return await optimization_command(
        identity, name.removeprefix("reports_optimization_"), args, request
    )


@router.get("/mcp")
async def mcp_stream():
    return Response(status_code=405, headers={"Allow": "POST, DELETE"})


@router.delete("/mcp")
async def mcp_delete():
    return Response(status_code=204)


@router.post("/mcp")
async def mcp(request: Request):
    """Stateless Streamable HTTP JSON transport, matching native Studio's contract."""
    try:
        payload = await request.json()
    except (ValueError, UnicodeDecodeError):
        return JSONResponse(
            {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        )
    identity = payload.get("id") if isinstance(payload, dict) else None

    def response(result=None, error=None):
        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "id": identity,
                **({"error": error} if error else {"result": result}),
            }
        )

    if (
        not isinstance(payload, dict)
        or payload.get("jsonrpc") != "2.0"
        or not isinstance(payload.get("method"), str)
    ):
        return response(error={"code": -32600, "message": "Invalid Request"})
    method = payload["method"]
    params = payload.get("params") or {}
    if not isinstance(params, dict):
        return response(error={"code": -32602, "message": "Invalid params"})
    if identity is None:
        return Response(status_code=202)
    if method == "initialize":
        version = params.get("protocolVersion")
        return response(
            {
                "protocolVersion": version
                if version in {"2025-11-25", "2025-06-18", "2025-03-26"}
                else "2025-06-18",
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "ati-reports", "version": "1.0.0"},
            }
        )
    if method == "ping":
        return response({})
    if method == "tools/list":
        return response({"tools": tool_catalog()})
    if method != "tools/call":
        return response(error={"code": -32601, "message": "Method not found"})
    if not isinstance(params.get("name"), str) or not isinstance(params.get("arguments", {}), dict):
        return response(
            error={"code": -32602, "message": "Tool name and object arguments are required"}
        )
    try:
        result = await call_tool(params.get("name"), params.get("arguments") or {}, request)
        result = json.loads(canonical(result))
        return response(
            {
                "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                "structuredContent": result,
                "isError": False,
            }
        )
    except (KeyError, ValueError, HTTPException) as exc:
        detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
        return response(
            {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps({"error": detail}, ensure_ascii=False, default=str),
                    }
                ],
                "isError": True,
            }
        )


from .combination_jobs import canonical
