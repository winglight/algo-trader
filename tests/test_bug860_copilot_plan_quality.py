"""Reject the reported low-RR proposal without manufacturing better prices."""
from copy import deepcopy
import json

import pytest

from src.copilot_service.chat import answer_chat, validate_answer
from src.copilot_service.repository import CopilotError
from src.copilot_service.trade_plans import prepare_existing_plans, resolve_plans
from src.copilot_service.facts import resolve_facts


def proposal(*, side="sell", entry="27283.25", stop="27316.5", targets=("27274.25", "27265.25")):
    ref = "market.bars:" + "b" * 64
    data = {"entry": {"close": entry}, "stop": {"high": stop}}
    for index, target in enumerate(targets):
        data[f"target{index}"] = {"close": target}
    context = dict(scope=dict(instrument="MNQ", timeframe="5m"),
        parts=[dict(id=ref, data=data)], evidenceRefs=[ref], missingInputs=[])
    keys = ["entry", "stop", *[f"target{i}" for i in range(len(targets))]]
    facts = [dict(id=key, label="target" if key.startswith("target") else key, operation="value", sources=[dict(evidenceRef=ref,
        pointer=f"/{key}/{'high' if key == 'stop' else 'close'}")]) for key in keys]
    answer = dict(answer="SELL {{fact:entry}}, SL {{fact:stop}}, TP " + " / ".join(
        "{{fact:" + key + "}}" for key in keys[2:]), evidenceRefs=[ref], facts=facts,
        recommendation="CONDITIONAL", tradePlans=[dict(id="setup", side=side,
            trigger="close_break_retest", entryFact="entry", stopFact="stop", targetFacts=keys[2:])])
    return answer, context


def test_original_reported_risk_thirty_three_points_target_nine_is_rejected():
    answer, context = proposal()
    before = deepcopy(context)
    with pytest.raises(CopilotError, match="COPILOT_OUTPUT_PLAN_QUALITY"):
        resolve_plans(answer["tradePlans"], resolve_facts(answer, context)["facts"], context)
    assert context == before


@pytest.mark.parametrize("side,entry,stop,target", [
    ("sell", "100", "102", "96"), ("buy", "100", "98", "104"),
    ("buy", "100.125", "98.25", "104.875"),
])
def test_adequate_rr_is_calculated_from_exact_frozen_prices(side, entry, stop, target):
    answer, context = proposal(side=side, entry=entry, stop=stop, targets=(target,))
    result = resolve_plans(answer["tradePlans"], resolve_facts(answer, context)["facts"], context)
    assert result[0]["entryPrice"] == entry


def test_one_distant_target_cannot_hide_an_unattractive_selectable_first_target():
    answer, context = proposal(entry="100", stop="110", targets=("99", "70"))
    with pytest.raises(CopilotError, match="COPILOT_OUTPUT_PLAN_QUALITY"):
        resolve_plans(answer["tradePlans"], resolve_facts(answer, context)["facts"], context)


@pytest.mark.parametrize("side,stop,target", [("sell", "102", "97"), ("buy", "98", "103.999")])
def test_user_selected_two_to_one_minimum_rejects_positive_but_insufficient_reward(side, stop, target):
    answer, context = proposal(side=side, entry="100", stop=stop, targets=(target,))
    with pytest.raises(CopilotError, match="COPILOT_OUTPUT_PLAN_QUALITY"):
        resolve_plans(answer["tradePlans"], resolve_facts(answer, context)["facts"], context)


def test_missing_conditional_is_not_an_executable_recommendation():
    answer, context = proposal(entry="100", stop="110", targets=("80",))
    answer.update(tradePlans=[])
    with pytest.raises(CopilotError, match="COPILOT_OUTPUT_PLAN_INVALID"):
        validate_answer(answer, context)


@pytest.mark.parametrize("side,entry,stop,target", [("buy", "105", "103", "110"), ("sell", "100", "102", "95")])
@pytest.mark.asyncio
async def test_hold_drops_pending_trade_plan_without_offering_execution(side, entry, stop, target):
    answer, context = proposal(side=side, entry=entry, stop=stop, targets=(target,))
    answer.update(answer="HOLD. Wait for a completed candle and retest.", recommendation="HOLD",
                  contingencyPlans=answer.pop("tradePlans"))

    async def complete(**kwargs):
        assert "contingencyPlans" in kwargs["response_schema"]["required"]
        return answer

    result = await answer_chat(complete, request_id="waiting", user="Give me a trading plan for the next breakout",
                               messages=[], constraints={}, context=context)
    assert result["recommendation"] == "HOLD" and result["tradePlans"] == []
    assert result["executionAuthority"] is False
    assert result["contingencyPlans"] == []
    assert "completed candle and retest" not in result["answer"]


def test_hold_suppresses_low_quality_legacy_contingency_without_repair():
    answer, context = proposal()
    answer.update(recommendation="HOLD", contingencyPlans=answer.pop("tradePlans"))
    result = validate_answer(answer, context)
    assert result["tradePlans"] == result["contingencyPlans"] == []


@pytest.mark.asyncio
async def test_conditional_without_native_atr_evidence_returns_hold_without_retry_or_execution():
    original, context = proposal()
    calls = []
    async def complete(**kwargs):
        calls.append(kwargs)
        return deepcopy(original) if len(calls) == 1 else dict(answer="**HOLD** — 等待更合适的机会。",
            recommendation="HOLD", tradePlans=[], facts=[], evidenceRefs=context["evidenceRefs"])
    result = await answer_chat(complete, request_id="quality", user="分析图表给出交易建议",
        messages=[], constraints={}, context=context)
    assert result["recommendation"] == "HOLD" and result["tradePlans"] == []
    assert result["executionAuthority"] is False
    assert len(calls) == 1
    assert result["adviceReason"] == "COPILOT_ADVICE_MARKET_EVIDENCE_UNAVAILABLE"
    prompt = json.loads(calls[0]["prompt"])
    assert prompt["evidenceSnapshot"] == context
    assert any("HOLD" in rule and "contingencyPlans" in rule for rule in prompt["rules"])
    assert "SELL" not in result["answer"] and "27283" not in result["answer"]


@pytest.mark.asyncio
async def test_low_rr_uses_closed_bar_as_neutral_observation_not_trade_trigger():
    original, context = proposal()
    ref = context["evidenceRefs"][0]
    context["capturedAt"] = "2026-11-23T15:01:00Z"
    context["parts"][0].update(kind="market.bars", source="market-data", nativePath="/market/historical")
    context["parts"][0]["data"].update(symbol="MNQ", timeframe="5m", windowEnd=context["capturedAt"],
        items=[dict(high="27310.5", low="27275.75", close="27291.25", timestamp="2026-11-23T14:55:00Z")])

    async def complete(**kwargs):
        return deepcopy(original)

    result = await answer_chat(complete, request_id="scenarios", user="Analyze the current chart",
                               messages=[], constraints={}, context=context)
    assert "Latest completed close 27291.25" in result["answer"]
    assert "Too few recent completed bars to assess trend, support and resistance" in result["answer"]
    assert "closes above" not in result["answer"] and "closes below" not in result["answer"]
    assert result["recommendation"] == "HOLD" and result["tradePlans"] == []
    assert result["executionAuthority"] is False
    assert result["evidenceRefs"] == [ref]
    assert [fact["sources"][0]["pointer"] for fact in result["facts"]] == ["/timeframe", "/items/0/close"]


@pytest.mark.asyncio
async def test_archived_low_rr_answer_cannot_be_prepared_as_an_executable_plan():
    answer, context = proposal()
    from src.copilot_service.facts import resolve_facts
    original = dict(answer, **resolve_facts(answer, context))
    source = dict(id="old-turn", input={"text": "分析图表"}, result=original)
    before = deepcopy(source)
    async def complete(**kwargs):
        return {"tradePlans": answer["tradePlans"]}
    result = await prepare_existing_plans(complete, source, context, request_id="prepare")
    assert source == before
    assert result["preparedFrom"] == "old-turn"
    assert result["recommendation"] == "HOLD" and result["tradePlans"] == []
    assert result["executionAuthority"] is False
