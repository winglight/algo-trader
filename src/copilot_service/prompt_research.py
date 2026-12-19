"""Paired read-only experiments. No automation turns, watches or executable artifacts."""

import asyncio
from datetime import datetime, UTC
import hashlib
import json
import time

from fastapi import Depends
from pydantic import BaseModel, ConfigDict, Field
from typing import Literal

from ati_shared_sdk.common.http_security import get_current_user
from ati_shared_sdk.common.copilot.contracts import canonical, CopilotError
from .automatic_analysis import analyze
from .lab_prompt import OPEN, CLOSE


class Source(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    taskId: str = Field(pattern="^[a-f0-9]{32}$")
    revision: int = Field(ge=1)


class Plan(Source):
    requestId: str = Field(pattern="^[a-f0-9]{32}$")
    objective: str = Field(min_length=1, max_length=500)
    entry: str = Field(max_length=2500)
    exit: str = Field(max_length=2500)
    samples: int = Field(ge=1, le=5)


class Action(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    revision: int = Field(ge=1)
    action: Literal["pair", "keep", "shortlist"]
    reason: str = Field(default="", max_length=500)


def compose(prompt, plan):
    additions = [
        title + "\n" + text
        for title, text in (("[Entry / 开仓]", plan.entry), ("[Exit / 平仓]", plan.exit))
        if text
    ]
    candidate = "\n\n".join([prompt, *additions])
    if any(tag in candidate for tag in (OPEN, CLOSE)):
        raise CopilotError("PROMPT_STRUCTURED", 422)
    if not additions or len(candidate) > 6000:
        raise CopilotError("PROMPT_INVALID", 422)
    return candidate


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


async def source(repo, owner, plan):
    row = await repo.fetch_one(
        """SELECT revision,config_json,binding_json FROM copilot_trading_tasks
        WHERE id=? AND owner=? AND deleted_at IS NULL""",
        (plan.taskId, owner),
    )
    if not row or row["revision"] != plan.revision:
        raise CopilotError("PROMPT_CHANGED")
    config = json.loads(row["config_json"])
    if config["mode"] not in ("scheduled", "hybrid"):
        raise CopilotError("PROMPT_CHANGED")
    return config, json.loads(row["binding_json"])


# Time splits are assigned before any model output is read. No user-selected turns.
async def snapshots(repo, owner, plan, binding, after, before, count, *, forward=False):
    order = "ASC" if forward else "DESC"
    rows = await repo.fetch_all(
        f"""SELECT t.id,c.context_hash,c.created_at FROM copilot_sessions s
        JOIN copilot_turns t ON t.session_id=s.id JOIN copilot_context_snapshots c
        ON c.id=t.id AND c.session_id=s.id WHERE s.owner=? AND t.state='completed'
        AND t.request_id LIKE 'auto:%' AND t.created_at>? AND c.created_at>? AND c.created_at<=?
        AND JSON_UNQUOTE(JSON_EXTRACT(s.scope_json,'$.automationTask'))=?
        AND JSON_UNQUOTE(JSON_EXTRACT(t.input_json,'$._automation.revision'))=?
        AND JSON_UNQUOTE(JSON_EXTRACT(t.input_json,'$._automation.accountId'))=?
        AND JSON_UNQUOTE(JSON_EXTRACT(t.input_json,'$._automation.environment'))=?
        AND JSON_EXTRACT(t.input_json,'$._automation.scheduledAt') IS NOT NULL
        ORDER BY c.created_at {order}, t.id {order} LIMIT ?""",
        (
            owner,
            after,
            after,
            before,
            plan.taskId,
            str(plan.revision),
            str(binding["accountId"]),
            binding["environment"],
            count,
        ),
    )
    return [dict(turn=r["id"], hash=r["context_hash"], at=r["created_at"]) for r in rows]


def phase(packet):
    index = len(packet["pairs"]) // packet["plan"]["samples"]
    return ("development", "validation", "forward", "decision")[index]


def view(row):
    p = json.loads(row["packet"])
    return dict(
        id=row["id"],
        revision=row["revision"],
        created=row["created_at"],
        phase=phase(p),
        **{
            k: p.get(k)
            for k in (
                "plan",
                "name",
                "prompt",
                "candidate",
                "pairs",
                "decision",
                "failure",
                "running",
                "model",
            )
        },
    )


async def read(repo, owner, study):
    row = await repo.fetch_one(
        "SELECT * FROM copilot_prompt_studies WHERE id=? AND owner=?", (study, owner)
    )
    if not row:
        raise CopilotError("COPILOT_NOT_FOUND", 404)
    return row


async def save(repo, row, packet):
    result = await repo.execute(
        """UPDATE copilot_prompt_studies SET packet=?,revision=revision+1
        WHERE id=? AND owner=? AND revision=?""",
        (canonical(packet), row["id"], row["owner"], row["revision"]),
    )
    if result.rowcount != 1:
        raise CopilotError("PROMPT_STALE")
    return dict(row, revision=row["revision"] + 1, packet=canonical(packet))


async def create(repo, owner, plan):
    prior = await repo.fetch_one(
        "SELECT * FROM copilot_prompt_studies WHERE id=? AND owner=?", (plan.requestId, owner)
    )
    if prior:
        if json.loads(prior["packet"])["plan"] != plan.model_dump():
            raise CopilotError("PROMPT_STALE")
        return view(prior)
    config, binding = await source(repo, owner, plan)
    candidate = compose(config["prompt"], plan)
    now = time.time()
    history = await snapshots(repo, owner, plan, binding, 0, now, 2 * plan.samples)
    if len(history) != 2 * plan.samples:
        raise CopilotError("PROMPT_HISTORY")
    packet = dict(
        plan=plan.model_dump(),
        name=config["name"],
        prompt=config["prompt"],
        candidate=candidate,
        source=digest([config, binding]),
        samples=history[::-1],
        pairs=[],
    )
    await repo.execute(
        """INSERT INTO copilot_prompt_studies (id,owner,revision,created_at,packet)
        VALUES (?,?,1,?,?)""",
        (plan.requestId, owner, now, canonical(packet)),
    )
    return view(await read(repo, owner, plan.requestId))


async def evidence(repo, owner, sample, plan, config, binding):
    row = await repo.fetch_one(
        """SELECT t.input_json,c.payload_json FROM copilot_turns t
        JOIN copilot_sessions s ON s.id=t.session_id JOIN copilot_context_snapshots c
        ON t.id=c.id AND t.session_id=c.session_id WHERE s.owner=? AND t.id=?
        AND t.request_id LIKE 'auto:%' AND t.state='completed'""",
        (owner, sample["turn"]),
    )
    if not row:
        raise CopilotError("PROMPT_CHANGED")
    payload, context = json.loads(row["input_json"]), json.loads(row["payload_json"])
    origin = payload["_automation"]
    if (
        origin["taskId"] != plan.taskId
        or origin["revision"] != plan.revision
        or origin["accountId"] != binding["accountId"]
        or origin["environment"] != binding["environment"]
        or payload["text"] != config["prompt"]
        or origin["configuration"] != config
        or context["contextHash"] != sample["hash"]
        or digest({k: v for k, v in context.items() if k != "contextHash"}) != sample["hash"]
    ):
        raise CopilotError("PROMPT_CHANGED")
    return payload, context


async def replay(service, user, identity, packet, sample, payload, context):
    stamp = datetime.fromisoformat(context["capturedAt"])
    if stamp.tzinfo is None or stamp.timestamp() > sample["at"] + 1:
        raise CopilotError("PROMPT_CHANGED")
    pair = dict(at=stamp.timestamp(), phase=phase(packet), threshold=payload["_minimumRewardRisk"])
    for arm in ("prompt", "candidate"):
        receipts = []

        async def complete(**kwargs):
            current = await authorize(service, user, True)
            if current["revision"] != identity["revision"]:
                raise CopilotError("PROMPT_CHANGED")
            receipt = await service.ai.complete_with_receipt(
                **kwargs, expected_binding=current["binding"]
            )
            receipts.append(receipt)
            return receipt["output"]

        key = "research:" + digest([packet["plan"]["requestId"], sample["turn"], arm])
        result = await analyze(
            {"request_id": key},
            dict(payload, text=packet[arm]),
            context,
            complete,
            replay_at=stamp.astimezone(UTC),
        )
        if not receipts:
            raise CopilotError("PROMPT_EMPTY")
        receipt = receipts[0]
        engine = [receipt.get(k) for k in ("model", "providerVersion", "providerRevision")]
        if not engine[0] or packet.setdefault("model", engine) != engine:
            raise CopilotError("PROMPT_MODEL")
        usage = receipt.get("usage") or {}
        plans = result.get("tradePlans", [])
        proposal = plans[0] if plans else {}
        # Never expose executable plan identifiers, turn credentials or evidence pointers.
        pair[arm] = dict(
            signal=result["recommendation"],
            notes=bool(result.get("analysisNotes")),
            exceedsStop=bool(
                proposal
                and abs(float(proposal["entryPrice"]) - float(proposal["stopLossPrice"]))
                > payload["_automation"]["configuration"].get("maxInitialStopPoints", 100)
            ),
            watches=len(result.get("watches", [])),
            answer=result["answer"][:600],
            tokens=usage.get("total_tokens"),
            cost=usage.get("costUsd"),
            **{
                k: proposal.get(k)
                for k in ("side", "trigger", "entryPrice", "stopLossPrice", "takeProfitPrices")
            },
        )
    return pair


async def authorize(service, user, write):
    if "admin" not in user.roles:
        raise CopilotError("COPILOT_PLAN_ADMIN_REQUIRED", 403)
    return await service.authority.authorize(user.username, write=write)


async def advance(service, user, identity, study, action):
    repo, owner = service.repository, identity["owner"]
    row = await read(repo, owner, study)
    p = json.loads(row["packet"])
    if row["revision"] != action.revision or p.get("decision"):
        raise CopilotError("PROMPT_STALE")
    if p.get("running"):
        if time.time() - p["running"] < 100:
            raise CopilotError("PROMPT_BUSY")
        p.update(running=None, failure="PROMPT_UNKNOWN")
    plan = Plan(**p["plan"])
    if action.action != "pair":
        if not action.reason or (
            action.action == "shortlist" and (phase(p) != "decision" or p.get("failure"))
        ):
            raise CopilotError("PROMPT_INCOMPLETE")
        if action.action == "shortlist" and digest(await source(repo, owner, plan)) != p["source"]:
            raise CopilotError("PROMPT_CHANGED")
        p["decision"] = dict(action=action.action, reason=action.reason, at=time.time())
        return view(await save(repo, row, p))
    if p.get("failure") or phase(p) == "decision":
        raise CopilotError("PROMPT_STALE")
    config, binding = await source(repo, owner, plan)
    if digest([config, binding]) != p["source"]:
        raise CopilotError("PROMPT_CHANGED")
    if phase(p) == "forward":
        future = await snapshots(
            repo, owner, plan, binding, p["forwardAfter"], time.time(), plan.samples, forward=True
        )
        index = len(p["pairs"]) - 2 * plan.samples
        if len(future) <= index:
            raise CopilotError("PROMPT_WAIT")
        sample = future[index]
        if sample["turn"] in {s["turn"] for s in p["samples"]}:
            raise CopilotError("PROMPT_CHANGED")
        p["samples"].append(sample)
    else:
        sample = p["samples"][len(p["pairs"])]
    payload, context = await evidence(repo, owner, sample, plan, config, binding)
    p["running"] = time.time()
    row = await save(repo, row, p)  # CAS before either paid inference
    try:
        async with asyncio.timeout(90):
            pair = await replay(service, user, identity, p, sample, payload, context)
            if digest(await source(repo, owner, plan)) != p["source"]:
                raise CopilotError("PROMPT_CHANGED")
            p["pairs"].append(pair)
            if len(p["pairs"]) == 2 * plan.samples:
                p["forwardAfter"] = time.time()
    except CopilotError as error:
        p["failure"] = error.code
    except (Exception, asyncio.CancelledError):
        p["failure"] = "PROMPT_UNKNOWN"
    p["running"] = None
    return view(await save(repo, row, p))


def install(app, service):
    path = "/copilot/prompt-studies"

    @app.get(path)
    async def studies(user=Depends(get_current_user)):
        identity = await authorize(service, user, False)
        rows = await service.repository.fetch_all(
            """SELECT * FROM copilot_prompt_studies
            WHERE owner=? ORDER BY created_at DESC LIMIT 50""",
            (identity["owner"],),
        )
        return dict(items=[view(r) for r in rows])

    @app.get(path + "/availability")
    async def availability(ref: Source = Depends(), user=Depends(get_current_user)):
        identity = await authorize(service, user, False)
        owner = identity["owner"]
        _, binding = await source(service.repository, owner, ref)
        rows = await snapshots(service.repository, owner, ref, binding, 0, time.time(), 10)
        return dict(available=len(rows), lastAt=rows[0]["at"] if rows else None)

    @app.post(path)
    async def freeze(plan: Plan, user=Depends(get_current_user)):
        identity = await authorize(service, user, True)
        return await create(service.repository, identity["owner"], plan)

    @app.post(path + "/{study}")
    async def run(study: str, action: Action, user=Depends(get_current_user)):
        identity = await authorize(service, user, True)
        return await advance(service, user, identity, study, action)
