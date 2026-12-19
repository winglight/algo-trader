import asyncio
import json
import sqlite3
import time
from datetime import datetime, UTC
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.copilot_service.prompt_research import (
    Action,
    Plan,
    advance,
    authorize,
    create,
    digest,
    CopilotError,
)
from src.copilot_repository import SCHEMA


class Repository:
    def __init__(self):
        self.db = db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.create_function("JSON_UNQUOTE", 1, str)
        db.execute(SCHEMA[0].replace(", INDEX prompt_owner(owner,created_at)", ""))
        db.execute(
            "CREATE TABLE copilot_trading_tasks (id,owner,revision,config_json,binding_json,deleted_at)"
        )
        db.execute("CREATE TABLE copilot_sessions (id,owner,scope_json)")
        db.execute(
            "CREATE TABLE copilot_turns (id,session_id,input_json,created_at,state,request_id)"
        )
        db.execute(
            "CREATE TABLE copilot_context_snapshots (id,session_id,created_at,payload_json,context_hash)"
        )

    async def execute(self, sql, params):
        return self.db.execute(sql, params)

    async def fetch_one(self, sql, params):
        return self.db.execute(sql, params).fetchone()

    async def fetch_all(self, sql, params):
        return self.db.execute(sql, params).fetchall()


user = SimpleNamespace(username="tester", roles=["admin"])
identity = dict(owner="owner", binding={}, revision="active")
config = dict(prompt="base", mode="scheduled", name="Momentum", symbol="MNQ")
binding = dict(accountId="paper", environment="PAPER")
plan = Plan(
    requestId="b" * 32,
    taskId="a" * 32,
    revision=1,
    entry="enter",
    exit="exit",
    objective="evaluate",
    samples=1,
)


def snapshot(db, at, key, **changes):
    packet = dict(
        scope=dict(instrument="MNQ"),
        capturedAt=datetime.fromtimestamp(at, UTC).isoformat(),
        parts=[dict(id="f", kind="market.bars", data=dict(bars=[]))],
    )
    packet["contextHash"] = digest(packet)
    origin = dict(configuration=config, taskId=plan.taskId, revision=1, scheduledAt=at, **binding)
    origin.update(changes)
    payload = dict(_automation=origin, text="base", _minimumRewardRisk="2")
    db.execute(
        "INSERT INTO copilot_turns VALUES (?,1,?,?,'completed','auto:key')",
        (key, json.dumps(payload), at),
    )
    db.execute(
        "INSERT INTO copilot_context_snapshots VALUES (?,1,?,?,?)",
        (key, at, json.dumps(packet), packet["contextHash"]),
    )


def service():
    repo = Repository()
    db = repo.db
    db.execute(
        "INSERT INTO copilot_trading_tasks VALUES (?,'owner',1,?,?,NULL)",
        (plan.taskId, json.dumps(config), json.dumps(binding)),
    )
    db.execute(
        "INSERT INTO copilot_sessions VALUES (1,'owner',?)",
        (json.dumps({"automationTask": plan.taskId}),),
    )
    snapshot(db, time.time() - 200, "train")
    snapshot(db, time.time() - 100, "validate")
    snapshot(db, time.time() - 50, "other", accountId="another")
    ai = AsyncMock(
        return_value=dict(
            output=dict(candidate=None, reason="wait"), model="local", usage=dict(total_tokens=10)
        )
    )
    return SimpleNamespace(
        repository=repo,
        ai=SimpleNamespace(complete_with_receipt=ai),
        authority=SimpleNamespace(authorize=AsyncMock(return_value=identity)),
    )


def run(s, rev, action="pair", reason=""):
    return asyncio.run(
        advance(
            s, user, identity, plan.requestId, Action(revision=rev, action=action, reason=reason)
        )
    )


def freeze(s, p=plan):
    return asyncio.run(create(s.repository, "owner", p))


def test_chronological_pairs_and_fresh_forward_only():
    s = service()
    assert freeze(s) == freeze(s)
    ai = s.ai.complete_with_receipt
    assert not ai.called
    with pytest.raises(CopilotError, match="INCOMPLETE"):
        run(s, 1, "shortlist", "too early")
    first = run(s, 1)
    assert first["phase"] == "validation", first
    a, b = [json.loads(c.kwargs["prompt"]) for c in ai.call_args_list]
    assert a.pop("prompt") == "base" and b.pop("prompt") == first["candidate"] and a == b
    assert ai.call_args_list[0].kwargs["request_id"] != ai.call_args_list[1].kwargs["request_id"]
    with pytest.raises(CopilotError, match="STALE"):
        run(s, 1)
    second = run(s, 3)
    assert second["phase"] == "forward" and second["pairs"][0]["at"] < second["pairs"][1]["at"]
    with pytest.raises(CopilotError, match="WAIT"):
        run(s, 5)
    snapshot(s.repository.db, time.time(), "future")
    assert run(s, 5)["phase"] == "decision"
    assert run(s, 7, "shortlist", "review")["decision"]["action"] == "shortlist"
    assert ai.call_count == 6
    assert s.repository.db.execute("SELECT revision FROM copilot_trading_tasks").fetchone()[0] == 1
    assert s.repository.db.execute("SELECT COUNT(*) FROM copilot_turns").fetchone()[0] == 4


@pytest.mark.parametrize(
    "mutation",
    [
        "UPDATE copilot_trading_tasks SET revision=2",
        "UPDATE copilot_trading_tasks SET owner='x'",
        "UPDATE copilot_sessions SET owner='x'",
        "UPDATE copilot_context_snapshots SET payload_json=replace(payload_json,'MNQ','MES')",
    ],
)
def test_fail_closed(mutation):
    s = service()
    freeze(s)
    s.repository.db.execute(mutation)
    with pytest.raises(CopilotError, match="CHANGED"):
        run(s, 1)
    assert not s.ai.complete_with_receipt.called


def test_model_switch_and_partial_inference_never_qualify():
    s = service()
    freeze(s)
    ai = s.ai.complete_with_receipt
    ai.side_effect = [ai.return_value, dict(ai.return_value, model="other")]
    result = run(s, 1)
    assert result["failure"] == "PROMPT_MODEL" and not result["pairs"]
    with pytest.raises(CopilotError, match="STALE"):
        run(s, 3)
    assert run(s, 3, "keep", "insufficient")["decision"]["action"] == "keep"
    assert ai.call_count == 2


def test_no_access_no_data_and_invalid_prompts():
    s = service()
    with pytest.raises(CopilotError, match="ADMIN"):
        asyncio.run(authorize(s, SimpleNamespace(roles=[]), True))
    for change, code in [
        ({"entry": "", "exit": ""}, "INVALID"),
        ({"samples": 2}, "HISTORY"),
        ({"entry": "<ATI_TRADING_PROMPT>"}, "STRUCTURED"),
    ]:
        with pytest.raises(CopilotError, match=code):
            freeze(s, plan.model_copy(update=change))
    assert not s.ai.complete_with_receipt.called


def test_handoff_uses_frozen_config_and_disables_scheduling_and_orders(monkeypatch):
    from src.strategy_spec_service import copilot_automation_api as api
    from fastapi import HTTPException

    task = dict(
        config,
        timeframe="5m",
        session="RTH",
        timezone="America/New_York",
        interval=5,
        autoExecute=True,
    )
    row = dict(
        owner="owner",
        revision=1,
        deleted_at=None,
        config_json=json.dumps(task),
        binding_json=json.dumps(binding),
    )
    packet = dict(
        plan=plan.model_dump(), pairs=[{}, {}, {}], source=digest([task, binding]), candidate="new"
    )
    repo = SimpleNamespace(
        fetch_one=AsyncMock(side_effect=lambda *_: dict(packet=json.dumps(packet)))
    )
    instance = SimpleNamespace(
        row=AsyncMock(return_value=row),
        repo=repo,
        save=AsyncMock(),
        account=AsyncMock(return_value=binding),
    )
    monkeypatch.setattr(api, "backend", lambda _: instance)
    monkeypatch.setattr(api, "authority", AsyncMock(return_value=identity))

    def save():
        asyncio.run(api.prompt_draft(None, plan.requestId, user))
        return instance.save.call_args.args[3]

    with pytest.raises(HTTPException):
        save()
    packet["decision"] = dict(action="shortlist")
    copy = save()
    assert not copy.enabled and not copy.config.autoExecute and copy.config.prompt == "new"
    assert copy.requestId == save().requestId and instance.save.call_args.args[2] is None
    row["revision"] = 2
    with pytest.raises(HTTPException):
        save()
