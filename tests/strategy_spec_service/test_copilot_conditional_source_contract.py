"""Exercise actual producer and subscription response contract without a broker."""
import ast
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any
from unittest import TestCase

from fastapi import HTTPException
from pydantic import BaseModel, Field

from ati_shared_sdk.common.market_data.api import MarketDataSubscriptionConfig
from src.strategy_spec_service.copilot_conditional import read_source


def select(path, names):
    source = Path(path).read_text()
    tree = ast.parse(source)
    return [node for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in names]


class ConditionalSourceContractTests(TestCase):
    def test_native_resolved_trade_definition_survives_real_subscription_wire(self):
        producer_path = "src/market_data/service.py"
        response_path = "src/market_data/routes/subscription.py"
        definitions = select(producer_path, {"_conditional_close_source"})
        definitions += select(response_path, {"SubscriptionSubscriber", "SubscriptionStatus",
                                              "_snapshot_to_status", "_normalise_string"})
        ns = {
            "Any": Any, "Mapping": Mapping, "BaseModel": BaseModel, "Field": Field,
            "_SubscriptionHandle": NS, "ActiveSubscriptionSnapshot": NS,
            "normalize_contract_local_symbol": lambda value: value.strip().upper() if value else None,
            "contract_descriptor": lambda native: {"conId": native.conId, "secType": native.secType},
            "_extract_snapshot_subscribers": lambda snapshot: ({}, []),
        }
        exec(compile(ast.Module(body=definitions, type_ignores=[]), "conditional_source_contract", "exec"), ns)
        runtime = NS(settings=object(), _publisher=object())
        qualified = NS(conId=42, localSymbol="MNQZ6", secType="FUT", symbol="MNQ")
        config = NS(
            symbol="MNQ", subscription_id="MNQ|bar_5m", sec_type="FUT", exchange="CME", currency="USD",
            local_symbol="MNQZ6", contract=qualified, enable_bars=True, bar_timeframe="bar_5m",
            # Caller metadata is not authority for the resolved broker request.
            metadata={"whatToShow": "TRADES"},
            resolved_bar_timeframe=lambda _: "bar_5m",
            resolved_bar_what_to_show=lambda _: "TRADES",
        )
        handle = NS(config=config, contract=qualified)

        def receivable():
            capability = ns["_conditional_close_source"](runtime, handle)
            snapshot = NS(config=config, streams={}, confirmed_conditional_close=capability)
            status = ns["_snapshot_to_status"](snapshot)
            return MarketDataSubscriptionConfig.model_validate(status.model_dump(mode="json", exclude_none=True))

        self.assertEqual(read_source([receivable()], "MNQ"), (42, "MNQZ6", "MNQ|bar_5m"))
        for value in ("MIDPOINT", "BID", "ASK"):
            config.resolved_bar_what_to_show = lambda _, mode=value: mode
            with self.subTest(mode=value), self.assertRaises(HTTPException):
                read_source([receivable()], "MNQ")
        config.resolved_bar_what_to_show = lambda _: "TRADES"
        for local, kind in (("MNQH7", "FUT"), ("MNQZ6", "STK")):
            config.local_symbol = local
            qualified.secType = kind
            with self.subTest(local=local, kind=kind), self.assertRaises(HTTPException):
                read_source([receivable()], "MNQ")
