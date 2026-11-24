"""Exercise actual SDK/authoring decisions without an AI provider or broker."""
import ast
from decimal import Decimal
import json
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock
from datetime import datetime, timedelta, timezone

import re
from fastapi import HTTPException

from ati_shared_sdk.common.copilot.contracts import CopilotError
from ati_shared_sdk.common.copilot.facts import resolve_facts
from ati_shared_sdk.common.copilot.trade_plans import (
    CONDITIONAL_TRIGGERS, PlanProposal, prepare_existing_plans, resolve_plans,
)
from src.copilot_service.conditional_advice import POLICY, near_term, stamp
from src.copilot_service.hold_rationale import closed_bar_explanation
from src.copilot_service.market_research import EASTERN, is_market_explanation
from src.strategy_spec_service.copilot_plans import owned_plan, execution_disposition


def producer():
    path = Path(__file__).resolve().parents[2] / "src" / "copilot_service" / "chat.py"
    tree = ast.parse(path.read_text())
    methods = {"response_schema","validate_answer","_observation_only_hold","_historical_observation","_observation_request","_causal_observation"}
    modules = {"_INDICATOR", "_NEUTRAL_CONCEPT", "_NEUTRAL_DATA", "_RECOMMENDATION_HEADING"}
    tree.body = [node for node in tree.body if (isinstance(node,ast.FunctionDef) and node.name in methods)
                 or (isinstance(node,ast.Assign) and isinstance(node.targets[0],ast.Name)
                     and node.targets[0].id in modules)]
    scope = {"CopilotError":CopilotError,"PlanProposal":PlanProposal,"resolve_plans":resolve_plans,
             "is_market_explanation":is_market_explanation,
             "resolve_facts":resolve_facts,"CONDITIONAL_TRIGGERS":CONDITIONAL_TRIGGERS,
             "POLICY":POLICY, "EASTERN":EASTERN, "stamp":stamp, "near_term":near_term, "closed_bar_explanation":closed_bar_explanation,
             "MINIMUM_RECOMMENDATION_REWARD_RISK":Decimal('2'),
             "re":re,"_NEWS_CITATION":re.compile(r"\{\{source:(news_[a-z])\}\}")}
    exec(compile(tree,str(path),"exec"),scope)
    return SimpleNamespace(**{name:scope[name] for name in methods})


class AuthoritativePlanDispositionTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.context = {
            "contextHash":"frozen",
            "scope":{"instrument":"MNQ","timeframe":"5m"},"evidenceRefs":["native","bars"],"missingInputs":[],
            "parts":[
                {"id":"native","kind":"market.price","source":"market-data","nativePath":"/market/price/latest",
                 "data":{"symbol":"MNQ","price":100,"timestamp":"2026-11-23T14:40:00Z","sourceAgeSeconds":2}},
                {"id":"bars","kind":"market.bars","data":{"low":90,"high":125,"close":100}},
            ],
        }
        self.result = {"answer":"Evidence-backed setup.", "recommendation":"IMMEDIATE", "contingencyPlans":[],
                       "tradePlans":[{"id":"p","side":"buy","trigger":"immediate",
                                      "entryFact":"entry","stopFact":"stop","targetFacts":["target"]}],
                       "facts":[{"id":name,"label":name,"operation":"value",
                                 "sources":[{"evidenceRef":ref,"pointer":pointer}]}
                                for name,ref,pointer in (
                                    ("entry","native","/price"),("stop","bars","/low"),("target","bars","/high")
                                )]}
        self.producer = producer()

    def test_schema_and_producer_require_grounded_explicit_immediate(self):
        schema = self.producer.response_schema(self.context)["properties"]
        self.assertIn("IMMEDIATE",schema["recommendation"]["enum"])
        self.assertIn("immediate",schema["tradePlans"]["items"]["properties"]["trigger"]["enum"])
        self.assertEqual(schema["contingencyPlans"]["maxItems"], 0)
        result = self.producer.validate_answer(self.result,self.context)
        self.assertEqual(result["recommendation"],"IMMEDIATE")
        self.assertEqual(result["tradePlans"][0]["entryPrice"],"100")
        self.assertEqual(execution_disposition(result["tradePlans"][0]),"immediate")

    def test_stale_native_or_historical_close_cannot_author_immediate(self):
        self.context["parts"][0]["data"]["sourceAgeSeconds"] = 31
        with self.assertRaisesRegex(CopilotError,"COPILOT_OUTPUT_PLAN_INVALID"):
            self.producer.validate_answer(self.result,self.context)
        self.context["parts"][0]["data"]["sourceAgeSeconds"] = 1
        self.result["facts"][0]["sources"] = [{"evidenceRef":"bars","pointer":"/close"}]
        with self.assertRaisesRegex(CopilotError,"COPILOT_OUTPUT_PLAN_INVALID"):
            self.producer.validate_answer(self.result,self.context)

    def test_hold_drops_both_arrays_and_complete_prose_even_when_valid(self):
        self.result["recommendation"] = "HOLD"
        self.result["contingencyPlans"] = list(self.result["tradePlans"])
        self.result["answer"] = "Sell at 25805.50, stop 25873.75, take profit 25669.50."
        result = self.producer.validate_answer(self.result, self.context, user="现在入场吗")
        self.assertEqual(result["recommendation"], "HOLD")
        self.assertEqual(result["tradePlans"], [])
        self.assertEqual(result["contingencyPlans"], [])
        self.assertNotIn("25805", result["answer"])
        self.assertNotIn("25669", result["answer"])

    def window(self, *, distance=113, side="sell", trigger="close_break", now=None):
        now = now or datetime(2026, 11, 23, 15, 1, tzinfo=timezone.utc)
        slot = now.replace(minute=(now.minute // 5)*5, second=0, microsecond=0)
        quote = 25918.50
        sign = -1 if side == "sell" else 1
        entry, stop, target = quote + sign*distance, quote + sign*(distance - 5), quote + sign*(distance + 10)
        rows = []
        for past in range(7, 0, -1):
            at = slot - timedelta(minutes=5*past)
            rows.append(dict(timestamp=at.isoformat(), end=(at + timedelta(minutes=5)).isoformat(),
                             is_closed=True, open=quote, high=quote+10, low=quote-10, close=quote))
        # Ground each level in the same instrument/chart/window. An older
        # observed level can be real yet too far from today's fresh trade.
        rows.insert(0, dict(timestamp=(slot-timedelta(hours=1)).isoformat(), is_closed=True,
                            high=max(entry,stop,target), low=min(entry,stop,target), close=entry))
        self.context["capturedAt"] = now.isoformat()
        self.context["parts"][0]["data"].update(price=quote, price_source="last", timestamp=(now-timedelta(seconds=2)).isoformat())
        self.context["parts"][1].update(source="market-data", nativePath="/market/historical",
                                       data=dict(symbol="MNQ", timeframe="5m", windowEnd=now.isoformat(), items=rows))
        self.result.update(recommendation="CONDITIONAL", answer="Await the close.")
        self.result["tradePlans"][0].update(side=side, trigger=trigger)
        keys = ["close", "high" if side == "sell" else "low", "low" if side == "sell" else "high"]
        for fact, key in zip(self.result["facts"], keys):
            fact["sources"] = [{"evidenceRef":"bars", "pointer":f"/items/0/{key}"}]
        return now

    def test_exact_113_futures_points_is_hold_not_replaced_with_nearer_trade(self):
        now = self.window()
        rendered = self.producer.validate_answer(self.result, self.context, now=now)
        self.assertEqual(rendered["adviceReason"], "COPILOT_ADVICE_TRIGGER_TOO_FAR")
        self.assertEqual(rendered["recommendation"], "HOLD")
        self.assertEqual((rendered["tradePlans"], rendered["contingencyPlans"]), ([], []))
        self.assertNotIn("25805.50", rendered["answer"])
        self.assertIn("113.00 points", rendered["answer"])
        self.assertIn("40.00-point", rendered["answer"])

    def test_reported_hold_without_prior_bars_explains_close_without_recipe(self):
        now = self.window(distance=18)
        bars = self.context["parts"][1]["data"]
        bars["items"] = [dict(bars["items"][-1], high=26104, low=26071, close=26082.75)]
        self.result.update(recommendation="HOLD", answer="Sell at 26071; stop 26104; take profit 26000.")
        rendered = self.producer.validate_answer(self.result, self.context, now=now)
        self.assertIn("Latest completed close 26082.75", rendered["answer"])
        self.assertIn("Too few recent completed bars to assess trend, support and resistance", rendered["answer"])
        self.assertNotIn("26000", rendered["answer"])
        self.assertEqual((rendered["tradePlans"], rendered["contingencyPlans"]), ([], []))

    def test_legacy_reference_lens_does_not_replace_multi_bar_structure(self):
        now = self.window(distance=18)
        bars = self.context["parts"][1]["data"]["items"]
        bars[-1].update(high=26104, low=26071, close=26082.75)
        for bar in bars[:-1]:
            bar.update(high=26110, low=26070, close=26075)
        self.result.update(recommendation="HOLD", answer="Already broke support; sell now",
                           holdRationale=dict(kind="latest_closed_bar", evidenceRef="untrusted"))
        result = self.producer.validate_answer(self.result, self.context, now=now)
        self.assertIn("still inside the preceding observed range", result["answer"])
        self.assertIn("26070.00 to 26110.00", result["answer"])
        self.assertIn("Mixed structure", result["answer"])
        self.assertIn("The sampled bars contain time gaps", result["answer"])
        self.assertNotIn("sell now", result["answer"])
        self.result["holdRationale"]["evidenceRef"] = "bars"
        self.assertEqual(self.producer.validate_answer(self.result, self.context, now=now), result)
        self.result.pop("holdRationale")
        bars[-1].update(high=26120, close=26115)
        result = self.producer.validate_answer(self.result, self.context, now=now)
        self.assertIn("outside the upper edge", result["answer"])
        self.assertIn("Watch later completed bars for follow-through", result["answer"])

    def test_stale_or_unclosed_latest_never_reports_an_observed_break(self):
        now = self.window(distance=18)
        self.result.update(recommendation="HOLD", answer="Unsupported move.")
        self.context["parts"][1]["data"]["items"][-1]["is_closed"] = False
        result = self.producer.validate_answer(self.result, self.context, now=now)
        self.assertIn("Recent completed bars could not be verified", result["answer"])
        self.assertEqual(result["facts"], [])

    def test_nearby_conditional_waits_short_horizon_both_sides(self):
        for side in ("buy", "sell"):
            now = self.window(distance=18, side=side, trigger="close_break_retest")
            rendered = self.producer.validate_answer(self.result, self.context, now=now)
            self.assertEqual(rendered["recommendation"], "CONDITIONAL")
            self.assertEqual(rendered["contingencyPlans"], [])
            self.assertEqual(len(rendered["tradePlans"]), 1)
            self.assertEqual(rendered["tradePlans"][0]["adviceValidUntil"], (now+timedelta(minutes=15)).timestamp())

    def test_stale_missing_gapped_or_wrong_instrument_flatten_to_hold(self):
        for variant in ("stale", "missing", "gap", "wrong_instrument", "bar_substitute"):
            now = self.window(distance=18)
            quote, bars = [part["data"] for part in self.context["parts"]]
            if variant == "stale":
                quote["timestamp"] = (now-timedelta(seconds=31)).isoformat()
            elif variant == "missing":
                del quote["timestamp"]
            elif variant == "gap":
                del bars["items"][-3]
            elif variant == "wrong_instrument":
                bars["symbol"] = "ES"
            else:
                quote["price_source"] = "bar_close_5s"
            rendered = self.producer.validate_answer(self.result, self.context, now=now)
            self.assertEqual(rendered["adviceReason"], "COPILOT_ADVICE_MARKET_EVIDENCE_UNAVAILABLE", variant)
            self.assertEqual(rendered["tradePlans"], [], variant)

    def test_near_intrabar_trade_does_not_count_as_an_already_confirmed_break(self):
        for side, sign in (("buy", 1), ("sell", -1)):
            now = self.window(distance=10.25, side=side)
            source_quote, bars = [part["data"] for part in self.context["parts"]]
            quote = source_quote["price"]
            last = bars["items"][-1]
            last["close"] = quote + 7*sign  # BUY: 25925.50 is below threshold 25928.75.
            self.result["answer"] = "The candle already closed beyond the trigger."
            result = self.producer.validate_answer(self.result, self.context, now=now)
            self.assertEqual(result["recommendation"], "CONDITIONAL")
            self.assertNotIn("already closed beyond", result["answer"])
            self.assertIn("Not triggered", result["answer"])
            # Intrabar last actually crosses, but the existing close has not.
            source_quote["price"] = quote + 12*sign
            result = self.producer.validate_answer(self.result, self.context, now=now)
            self.assertEqual(result["recommendation"], "CONDITIONAL")
            self.assertIn("Not triggered", result["answer"])
            # Only the completed close can prove a prior cross. Re-arm needs
            # fresh advice; this pending proposal must not be replayed.
            last["close"] = source_quote["price"]
            last["high"] = max(last["high"], last["close"])
            last["low"] = min(last["low"], last["close"])
            result = self.producer.validate_answer(self.result, self.context, now=now)
            self.assertEqual(result["adviceReason"], "COPILOT_ADVICE_TRIGGER_ALREADY_PASSED")
            self.assertEqual(result["tradePlans"], [])

    def test_premarket_sunday_evening_and_prior_date_levels_use_only_market_evidence(self):
        for moment in ("2026-11-23T12:28:00Z", "2026-11-22T23:31:00Z", "2026-11-23T05:01:00Z",
                       "2026-11-23T16:28:00Z"):
            with self.subTest(moment=moment):
                now = self.window(distance=18, now=stamp(moment))
                result = self.producer.validate_answer(self.result, self.context, now=now)
                self.assertEqual(result["recommendation"], "CONDITIONAL")
                self.assertIn("Review the plan now", result["answer"])
                next_slot = now.replace(minute=(now.minute // 5)*5, second=0) + timedelta(minutes=5)
                self.assertEqual(result["tradePlans"][0]["adviceValidUntil"],
                                 (next_slot + timedelta(minutes=11)).timestamp())

    def test_observation_only_for_typed_neutral_questions(self):
        for user in ("ATR 是什么？", "现在成交价是多少？", "What is ATR?", "What's the latest trade price?"):
            self.assertIn("OBSERVATION", self.producer.response_schema(self.context,user=user)["properties"]["recommendation"]["enum"])
            self.assertEqual(self.producer.validate_answer({"answer":"Observed facts only.", "recommendation":"OBSERVATION"},
                self.context, user=user)["answer"], "Observed facts only.")
            restored = self.producer.validate_answer(self.result, self.context, user=user)
            self.assertEqual(restored["tradePlans"], [])
            self.assertEqual(restored["contingencyPlans"], [])
            self.assertEqual(restored["recommendation"], "HOLD")
        self.assertNotIn("OBSERVATION", self.producer.response_schema(self.context,user="ATR是什么，再给我一个买点")["properties"]["recommendation"]["enum"])

    def test_past_session_cannot_emit_immediate_even_with_fresh_valid_proposal(self):
        self.context["capturedAt"] = "2026-11-23T14:40:02Z"
        self.context["parts"].append(dict(kind="market.research_window", id="historic", source="analysis-request",
            data=dict(date="2026-11-19", end_time="2026-11-20T05:00:00Z")))
        result = self.producer.validate_answer(self.result,self.context,user="复盘十一月十九日")
        self.assertEqual(result["recommendation"], "HOLD")
        self.assertEqual(result["tradePlans"], [])
        self.assertNotIn("Evidence-backed setup", result["answer"])

    async def test_archived_extraction_cannot_manufacture_immediate_from_answer(self):
        rendered = self.producer.validate_answer(self.result,self.context)
        archived = {"id":"source","input":{"text":"Explain the setup."},"result":rendered}
        provider = AsyncMock(return_value={"tradePlans":self.result["tradePlans"]})
        with self.assertRaisesRegex(CopilotError,"COPILOT_OUTPUT_PLAN_INVALID"):
            await prepare_existing_plans(provider,archived,self.context,request_id="fixture")
        schema = provider.await_args.kwargs["response_schema"]
        self.assertNotIn("immediate",schema["properties"]["tradePlans"]["items"]["properties"]["trigger"]["enum"])

    async def test_archived_hold_cannot_admit_new_plan_even_with_typed_receipt(self):
        now = self.window(distance=18)
        rendered = self.producer.validate_answer(self.result, self.context, now=now)
        rendered["contextHash"] = "frozen"
        rendered["recommendation"] = "HOLD"
        rendered["contingencyPlans"] = rendered.pop("tradePlans")
        row = {"feature":"chat","session_id":"fixture","input_json":"{}",
               "result_json":json.dumps(rendered),"payload_json":json.dumps(self.context)}
        repository = SimpleNamespace(fetch_one=AsyncMock(return_value=row))
        with self.assertRaises(HTTPException) as error:
            await owned_plan(repository,"owner","1"*32,"p")
        self.assertEqual(error.exception.detail["code"],"COPILOT_AUTHORED_DISPOSITION_UNAVAILABLE")

    async def test_owner_resolves_only_exact_persisted_original_advice(self):
        rendered = self.producer.validate_answer(self.result,self.context)
        rendered["contextHash"] = "frozen"
        row = {"feature":"chat","session_id":"fixture","input_json":"{}",
               "result_json":json.dumps(rendered),"payload_json":json.dumps(self.context)}
        repository = SimpleNamespace(fetch_one=AsyncMock(return_value=row))
        plan, _ = await owned_plan(repository,"owner","1"*32,"p")
        self.assertEqual(execution_disposition(plan),"immediate")
        rendered["recommendation"] = "HOLD"
        row["result_json"] = json.dumps(rendered)
        with self.assertRaises(HTTPException) as error:
            await owned_plan(repository,"owner","1"*32,"p")
        self.assertEqual(error.exception.detail["code"],"COPILOT_AUTHORED_DISPOSITION_UNAVAILABLE")
        self.assertEqual(execution_disposition({}),"unavailable")

    async def test_owner_revalidates_against_the_turns_saved_reward_risk(self):
        self.context["parts"][1]["data"]["high"] = 114
        rendered = self.producer.validate_answer(self.result, self.context, minimum_reward_risk=Decimal('1.4'))
        rendered["contextHash"] = "frozen"
        row = {"feature":"chat","session_id":"fixture","input_json":json.dumps({"_minimumRewardRisk":"1.4"}),
               "result_json":json.dumps(rendered),"payload_json":json.dumps(self.context)}
        repository = SimpleNamespace(fetch_one=AsyncMock(return_value=row))
        plan, _ = await owned_plan(repository,"owner","1"*32,"p")
        self.assertEqual(plan["takeProfitPrices"], ["114"])
        row["input_json"] = "{}"
        with self.assertRaises(HTTPException) as error:
            await owned_plan(repository,"owner","1"*32,"p")
        self.assertEqual(error.exception.detail["code"], "COPILOT_PLAN_REVALIDATION_FAILED")
