"""Reject the reported low-RR proposal without manufacturing better prices."""
from copy import deepcopy
import json

import pytest

from src.copilot_service.chat import answer_chat, validate_answer
from src.copilot_service.repository import CopilotError
from src.copilot_service.trade_plans import prepare_existing_plans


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
        validate_answer(answer, context)
    assert context == before


@pytest.mark.parametrize("side,entry,stop,target", [
    ("sell", "100", "102", "96"), ("buy", "100", "98", "104"),
    ("buy", "100.125", "98.25", "104.875"),
])
def test_adequate_rr_is_calculated_from_exact_frozen_prices(side, entry, stop, target):
    answer, context = proposal(side=side, entry=entry, stop=stop, targets=(target,))
    result = validate_answer(answer, context)
    assert result["tradePlans"][0]["entryPrice"] == entry
    assert result["recommendation"] == "CONDITIONAL"


def test_one_distant_target_cannot_hide_an_unattractive_selectable_first_target():
    answer, context = proposal(entry="100", stop="110", targets=("99", "70"))
    with pytest.raises(CopilotError, match="COPILOT_OUTPUT_PLAN_QUALITY"):
        validate_answer(answer, context)


@pytest.mark.parametrize("side,stop,target", [("sell", "102", "97"), ("buy", "98", "103.999")])
def test_user_selected_two_to_one_minimum_rejects_positive_but_insufficient_reward(side, stop, target):
    answer, context = proposal(side=side, entry="100", stop=stop, targets=(target,))
    with pytest.raises(CopilotError, match="COPILOT_OUTPUT_PLAN_QUALITY"):
        validate_answer(answer, context)


@pytest.mark.parametrize("change", [
    lambda answer: answer.update(recommendation="HOLD"),
    lambda answer: answer.update(tradePlans=[]),
])
def test_structured_recommendation_cannot_contradict_executable_plans(change):
    answer, context = proposal(entry="100", stop="110", targets=("80",))
    change(answer)
    with pytest.raises(CopilotError, match="COPILOT_OUTPUT_PLAN_INVALID"):
        validate_answer(answer, context)


@pytest.mark.parametrize("side,entry,stop,target", [("buy", "105", "103", "110"), ("sell", "100", "102", "95")])
@pytest.mark.asyncio
async def test_hold_preserves_pending_trade_plan_without_offering_execution(side, entry, stop, target):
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
    plan, = result["contingencyPlans"]
    assert (plan["side"], plan["trigger"]) == (side, "close_break_retest")
    assert (plan["entryPrice"], plan["stopLossPrice"], plan["takeProfitPrices"]) == (entry, stop, [target])


def test_contingency_plan_is_subject_to_same_reward_risk_check():
    answer, context = proposal()
    answer.update(recommendation="HOLD", contingencyPlans=answer.pop("tradePlans"))
    with pytest.raises(CopilotError, match="COPILOT_OUTPUT_PLAN_QUALITY"):
        validate_answer(answer, context)


@pytest.mark.asyncio
async def test_low_rr_repair_can_return_hold_without_prices_or_execution_action():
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
    assert len(calls) == 2
    prompts = [json.loads(call["prompt"]) for call in calls]
    assert prompts[0]["evidenceSnapshot"] == prompts[1]["evidenceSnapshot"] == context
    assert prompts[1]["validationFeedback"]["code"] == "COPILOT_OUTPUT_PLAN_QUALITY"
    assert any("HOLD" in rule and "contingencyPlans" in rule for rule in prompts[0]["rules"])
    assert "Retain qualifying pending setups in contingencyPlans" in prompts[1]["validationFeedback"]["instruction"]


@pytest.mark.asyncio
async def test_repeated_low_rr_yields_explicit_hold_without_reusing_invalid_sell_prose():
    original, context = proposal()
    calls = []
    async def complete(**kwargs):
        calls.append(kwargs)
        return deepcopy(original)
    result = await answer_chat(complete, request_id="quality", user="分析图表给出交易建议",
        messages=[], constraints={}, context=context)
    assert result["recommendation"] == "HOLD"
    assert result["tradePlans"] == [] and result["facts"] == []
    assert "SELL" not in result["answer"] and "27283" not in result["answer"]
    assert all(scenario in result["answer"] for scenario in ("向上突破", "向下跌破", "区间内"))
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_repeated_low_rr_uses_closed_bar_scenario_levels_without_creating_a_plan():
    original, context = proposal()
    ref = context["evidenceRefs"][0]
    context["parts"][0]["kind"] = "market.bars"
    context["parts"][0]["data"]["items"] = [{"high": "27316.25", "low": "27283.25"},
                                            {"high": "27310.5", "low": "27275.75"}]

    async def complete(**kwargs):
        return deepcopy(original)

    result = await answer_chat(complete, request_id="scenarios", user="Analyze the current chart",
                               messages=[], constraints={}, context=context)
    assert "closes above 27310.50" in result["answer"]
    assert "closes below 27275.75" in result["answer"]
    assert "Inside the range" in result["answer"]
    assert result["recommendation"] == "HOLD" and result["tradePlans"] == []
    assert result["executionAuthority"] is False
    assert result["evidenceRefs"] == [ref]
    assert [fact["sources"][0]["pointer"] for fact in result["facts"]] == ["/items/1/high", "/items/1/low"]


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
