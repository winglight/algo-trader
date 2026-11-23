"""Exercise actual SDK/authoring decisions without an AI provider or broker."""
import ast
import json
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

import re
from fastapi import HTTPException

from ati_shared_sdk.common.copilot.contracts import CopilotError
from ati_shared_sdk.common.copilot.facts import resolve_facts
from ati_shared_sdk.common.copilot.trade_plans import (
    CONDITIONAL_TRIGGERS, PlanProposal, prepare_existing_plans, resolve_plans,
)
from src.strategy_spec_service.copilot_plans import owned_plan, execution_disposition


def producer():
    path = Path(__file__).resolve().parents[2] / "src" / "copilot_service" / "chat.py"
    tree = ast.parse(path.read_text())
    methods = {"response_schema","validate_answer"}
    tree.body = [node for node in tree.body if isinstance(node,ast.FunctionDef) and node.name in methods]
    scope = {"CopilotError":CopilotError,"PlanProposal":PlanProposal,"resolve_plans":resolve_plans,
             "resolve_facts":resolve_facts,"CONDITIONAL_TRIGGERS":CONDITIONAL_TRIGGERS,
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
        self.assertNotIn("immediate",schema["contingencyPlans"]["items"]["properties"]["trigger"]["enum"])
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

    def test_hold_prohibits_immediate_but_can_preserve_typed_pending_contingency(self):
        proposed = self.result["tradePlans"].pop()
        self.result["recommendation"] = "HOLD"
        self.result["contingencyPlans"] = [proposed]
        with self.assertRaisesRegex(CopilotError,"COPILOT_OUTPUT_PLAN_INVALID"):
            self.producer.validate_answer(self.result,self.context)
        proposed["trigger"] = "close_break_retest"
        result = self.producer.validate_answer(self.result,self.context)
        self.assertEqual(result["recommendation"],"HOLD")
        self.assertEqual(execution_disposition(result["contingencyPlans"][0]),"conditional")

    async def test_archived_extraction_cannot_manufacture_immediate_from_answer(self):
        rendered = self.producer.validate_answer(self.result,self.context)
        archived = {"id":"source","input":{"text":"Explain the setup."},"result":rendered}
        provider = AsyncMock(return_value={"tradePlans":self.result["tradePlans"]})
        with self.assertRaisesRegex(CopilotError,"COPILOT_OUTPUT_PLAN_INVALID"):
            await prepare_existing_plans(provider,archived,self.context,request_id="fixture")
        schema = provider.await_args.kwargs["response_schema"]
        self.assertNotIn("immediate",schema["properties"]["tradePlans"]["items"]["properties"]["trigger"]["enum"])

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
