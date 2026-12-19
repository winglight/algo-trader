"""Private Copilot task settings and fill-based performance."""
from datetime import UTC, date, datetime, time, timedelta
import json
import hashlib

from fastapi import APIRouter, Depends, Path, Query, Request, Response

from ati_shared_sdk.common.accounting.performance import MARKET_TZ
from ati_shared_sdk.common.http_security import get_current_user
from .copilot_automation import public_task
from .copilot_automation_contract import TaskToggle, TaskWrite
from .copilot_conditional import JOURNAL, reject
from .copilot_plans import authority

router = APIRouter(prefix="/spec/copilot/automation", tags=["copilot-automation"])


def backend(request):
    instance = getattr(request.app.state.strategy_spec_service, "copilot_automation", None)
    if instance is None:
        raise reject("COPILOT_AUTOMATION_UNAVAILABLE", 503)
    return instance


@router.get("/tasks")
async def tasks(request: Request, user=Depends(get_current_user)):
    identity = await authority(request, user, write=False)
    instance = backend(request)
    try:
        scope = await instance.account(cached=True)
        account = {key: scope[key] for key in ("accountId", "environment", "adapterId", "profileId")}
    except Exception:
        account = None
    return dict(account=account, items=[public_task(row) for row in await instance.tasks(identity["owner"])])


@router.post("/tasks")
@router.put("/tasks/{task_id}")
async def save(payload: TaskWrite, request: Request, accountId: str, task_id: str | None = None,
               user=Depends(get_current_user)):
    identity = await authority(request, user, write=True)
    return await backend(request).save(identity["owner"], user.username, task_id, payload, accountId)


@router.post("/tasks/{task_id}/toggle")
async def toggle(task_id: str, payload: TaskToggle, request: Request, user=Depends(get_current_user)):
    identity = await authority(request, user, write=payload.enabled)
    instance = backend(request)
    row = await instance.row(task_id)
    if row is None or row["owner"] != identity["owner"] or row["deleted_at"] is not None:
        raise reject("COPILOT_TASK_NOT_FOUND", 404)
    return await instance.toggle(row, payload)


@router.delete("/tasks/{task_id}", status_code=204)
async def delete(request: Request, task_id: str = Path(pattern=r"^[0-9a-f]{32}$"),
                 revision: int = Query(ge=1), user=Depends(get_current_user)):
    identity = await authority(request, user, write=False)
    await backend(request).delete(identity["owner"], task_id, revision)
    return Response(status_code=204)


@router.get("/runs")
async def runs(request: Request, before: str | None = Query(None, pattern=r"^[0-9a-f]{32}$"),
               limit: int = Query(20, ge=1, le=50), user=Depends(get_current_user)):
    identity = await authority(request, user, write=False)
    instance = backend(request)
    page = await instance.turns.automation_runs(identity["owner"], before=before, limit=limit)
    await instance.attach_plan_monitors(identity["owner"], page["items"])
    return page


@router.get("/runs/{run_id}")
async def run(request: Request, run_id: str = Path(pattern=r"^[0-9a-f]{32}$"), user=Depends(get_current_user)):
    identity = await authority(request, user, write=False)
    instance = backend(request)
    item = await instance.turns.automation_run(identity["owner"], run_id)
    if item is None:
        raise reject("COPILOT_RUN_NOT_FOUND", 404)
    await instance.attach_plan_monitors(identity["owner"], [item])
    return item


@router.get("/performance")
async def performance(request: Request, start: date, end: date, taskId: str | None = None,
                      revision: int | None = Query(None, ge=1), cause: str | None = None,
                      execution: str | None = None, symbol: str | None = None, user=Depends(get_current_user),
                      matchedReporting: bool = False):
    identity = await authority(request, user, write=False)
    instance = backend(request)
    if end < start or (end-start).days > 366 or end == date.max:
        raise reject("COPILOT_PERFORMANCE_INVALID_RANGE", 422)
    account = await instance.account()
    left = datetime.combine(start, time.min, MARKET_TZ)
    right = datetime.combine(end + timedelta(days=1), time.min, MARKET_TZ)
    from ati_shared_sdk.common.accounting.performance import PerformanceLedger
    packet = await instance.trader._orders_client._request(
        "GET", "/orders/performance/v2/ledger",
        params={"include_account_scope": "true", **({"matched_reporting": "true"} if matchedReporting else {})},
        retry_attempts=0,
    )
    native = packet.get("accountScope", {})
    if (native.get("adapterId") != account["adapterId"]
            or native.get("fingerprint") != hashlib.sha256(account["nativeAccount"].encode()).hexdigest()):
        raise reject("COPILOT_ACCOUNT_CHANGED")
    ledger = PerformanceLedger.from_read_model(packet)
    rows = await instance.repo.fetch_all(f"""SELECT p.operation_id,p.receipt_json,p.turn_id,p.plan_id,t.input_json
        FROM {JOURNAL} p LEFT JOIN copilot_turns t ON t.id=p.turn_id WHERE p.owner=?""", (identity["owner"],))
    owners = set()
    details = {}
    for row in rows:
        receipt = json.loads(row["receipt_json"] or "{}")
        origin = json.loads(row["input_json"] or "{}").get("_automation") or {}
        context = receipt.get("_provenance") or receipt.get("context") or {}
        automatic = bool(context.get("automation"))
        if ((taskId and origin.get("taskId") != taskId) or (revision and origin.get("revision") != revision)
                or (cause and origin.get("cause", "manual" if row["input_json"] else "unknown") != cause)
                or (execution and ("automatic" if automatic else "manual") != execution)):
            continue
        owner = "copilot-plan:" + row["operation_id"]
        owners.add(owner)
        details[owner] = dict(operationId=row["operation_id"], turnId=row["turn_id"], planId=row["plan_id"],
                              taskId=origin.get("taskId"), revision=origin.get("revision"),
                              cause=origin.get("cause", "manual" if row["input_json"] else "unknown"),
                              execution="automatic" if automatic else "manual")
    # None selects the complete account. A deliberate empty owner set must
    # remain empty when filters do not match any Copilot execution.
    filters = dict(start=left, end=right, owners=owners or {"copilot-no-matches"}, symbol=symbol)
    report = ledger.snapshot(**filters)
    fills = ledger.snapshot(reporting_policy="strict", **filters)["events"] if ledger.reporting_policy else report["events"]
    events = [
        dict(id=event["id"], at=event["at"].isoformat(), symbol=event["symbol"], orderId=event["orderId"],
             qty=str(event["qty"]), price=str(event["price"]), net=str(event["net"]) if event["net"] is not None else None,
             attribution=details[event["owner"]]) for event in fills
    ]
    activity = dict(submitted=0, filled=0, partial=0, rejected=0, cancelled=0)
    retained_orders = await instance.repo.fetch_all("""SELECT id,command_id,symbol,status,quantity,filled_quantity
        FROM orders WHERE adapter_id=? AND account=? AND order_source='copilot'
        AND created_at>=? AND created_at<?""", (account["adapterId"], account["nativeAccount"], left.astimezone(UTC), right.astimezone(UTC)))
    order_ids = set()
    for order in retained_orders:
        if order["command_id"] not in owners or symbol and order["symbol"] != symbol:
            continue
        order_ids.add(str(order["id"]))
        status = order["status"]
        activity["submitted"] += 1
        activity["filled"] += status == "Filled"
        activity["partial"] += 0 < (order["filled_quantity"] or 0) < (order["quantity"] or 0)
        activity["rejected"] += status in {"Rejected", "Inactive", "Failed", "Error"}
        activity["cancelled"] += status in {"Cancelled", "ApiCancelled"}
    open_rounds = [cycle for cycle in ledger.rounds.values() if cycle.owner in owners and cycle.closed_at is None
                   and (symbol is None or cycle.symbol == symbol)]

    turns = await instance.repo.fetch_all("""SELECT t.input_json,t.result_json,t.state,t.error_code
        FROM copilot_turns t JOIN copilot_sessions s ON s.id=t.session_id
        WHERE s.owner=? AND t.created_at>=? AND t.created_at<? AND
        JSON_EXTRACT(t.input_json,'$._automation') IS NOT NULL""",
        (identity["owner"], left.timestamp(), right.timestamp()))
    usage = dict(analyses=0, plans=0, watchesHit=0, measured=0, billedTokens=0, inputTokens=0,
                 outputTokens=0, cachedReadTokens=0, cachedWriteTokens=0, durationMs=0, cost=None)
    costs = []
    calls = 0
    assessments = {}
    if order_ids:
        try:
            rows = await instance.repo.fetch_all("""SELECT s.event_type,s.subject_id,s.payload_json,a.result_json
                FROM copilot_assessments a JOIN native_copilot_subjects s ON s.event_id=a.event_id
                WHERE a.state='COMPLETED' AND s.source_role='orders' AND a.created_at>=? AND a.created_at<?""",
                (left.timestamp(), right.timestamp()))
            for assessment in rows:
                subject = json.loads(assessment["payload_json"] or "{}")
                if str(subject.get("orderId")) not in order_ids and subject.get("orderReference") not in owners:
                    continue
                receipt = json.loads(assessment["result_json"] or "{}").get("inference")
                if not receipt:
                    continue
                lane = assessment["event_type"]
                row = assessments.setdefault(lane, dict(calls=0, tokens=0, durationMs=0))
                row["calls"] += 1
                row["tokens"] += (receipt.get("usage") or {}).get("total_tokens") or 0
                row["durationMs"] += receipt.get("durationMs") or 0
                calls += 1
                costs.append((receipt.get("usage") or {}).get("costUsd"))
        except Exception:
            assessments = None
    for turn in turns:
        origin = json.loads(turn["input_json"])["_automation"]
        config = origin["configuration"]
        if ((taskId and origin["taskId"] != taskId) or (revision and origin["revision"] != revision)
                or (symbol and config["symbol"] != symbol) or (cause and origin["cause"] != cause)
                or (execution and execution != ("automatic" if config["autoExecute"] else "manual"))
                or origin.get("accountId") != account["accountId"] or origin.get("environment") != account["environment"]):
            continue
        result = json.loads(turn["result_json"] or "{}")
        usage["analyses"] += 1
        usage["watchesHit"] += origin["cause"] == "watch_hit"
        usage["plans"] += len(result.get("tradePlans", []))
        for call in result.get("inference", []):
            meter = call.get("usage") or {}
            calls += 1
            costs.append(meter.get("costUsd"))
            details = meter.get("prompt_tokens_details") or {}
            for field, amount in (
                ("inputTokens", meter.get("prompt_tokens")), ("outputTokens", meter.get("completion_tokens")),
                ("cachedReadTokens", details.get("cached_tokens")), ("cachedWriteTokens", details.get("cache_write_tokens")),
            ):
                if type(amount) is int and amount >= 0:
                    usage[field] += amount
            if isinstance(meter.get("total_tokens"), int):
                usage["measured"] += 1
                usage["billedTokens"] += meter["total_tokens"]
            usage["durationMs"] += call.get("durationMs") or 0
    from decimal import Decimal
    if calls and len(costs) == calls and all(type(value) in (int, float) and 0 <= value < float("inf") for value in costs):
        usage["cost"] = str(sum(Decimal(str(value)) for value in costs))
    net = report["metrics"]["netRealizedPnl"]
    net_after_ai = (str(Decimal(net)-Decimal(usage["cost"]))
                    if net is not None and usage["cost"] is not None and report["metrics"]["currency"] == "USD" else None)
    return dict(metrics=report["metrics"], byDay=report["byDay"], quality=report["quality"],
                scope={key: account[key] for key in ("accountId", "environment")}, usage=usage,
                netAfterAi=net_after_ai, activity=activity, assessments=assessments,
                openQuantity=str(sum(cycle.quantity for cycle in open_rounds)), fills=events[-200:])

@router.post("/prompt-studies/{study}/draft")
async def prompt_draft(request: Request, study: str = Path(pattern=r"^[0-9a-f]{32}$"),
                       user=Depends(get_current_user)):
    """Only a reviewed comparison can hand off a disabled, manual-review copy."""
    from ati_shared_sdk.common.copilot.contracts import canonical
    identity = await authority(request, user, write=True)
    instance = backend(request)
    owner = identity["owner"]
    record = await instance.repo.fetch_one(
        "SELECT packet FROM copilot_prompt_studies WHERE id=? AND owner=?", (study, owner))
    if not record:
        raise reject("COPILOT_TASK_NOT_FOUND", 404)
    packet = json.loads(record["packet"])
    plan = packet["plan"]
    if ((packet.get("decision") or {}).get("action") != "shortlist" or packet.get("failure")
            or len(packet["pairs"]) != 3 * plan["samples"]):
        raise reject("PROMPT_INCOMPLETE")
    row = await instance.row(plan["taskId"])
    if (not row or row["owner"] != owner or row["deleted_at"] is not None or row["revision"] != plan["revision"]):
        raise reject("PROMPT_CHANGED")
    config, binding = json.loads(row["config_json"]), json.loads(row["binding_json"])
    if (hashlib.sha256(canonical([config, binding]).encode()).hexdigest() != packet["source"]
            or binding != await instance.account()):
        raise reject("PROMPT_CHANGED")
    config.update(prompt=packet["candidate"], name=config["name"][:85] + " · Review", autoExecute=False)
    key = hashlib.sha256(canonical(["prompt-draft", owner, study]).encode()).hexdigest()[:32]
    payload = TaskWrite(config=config, revision=0, enabled=False, requestId=key)
    return await instance.save(owner, user.username, None, payload, binding["accountId"])
