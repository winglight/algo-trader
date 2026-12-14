from src.broker_adapters.options.ibkr.state import FlexRequestState
"""Reuse the native IB XML layout in the existing Account/Orders main flow."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from dataclasses import asdict
from hashlib import sha256
from xml.etree import ElementTree as ET

import httpx
from fastapi import FastAPI
from decimal import Decimal

from algo_trader_broker_sdk.options import BrokerOptionBinding, OptionContract, OptionContractKey, QualificationResult, OptionVerifiedAccount, ActivityQuery
from algo_trader_broker_adapter_ibkr_paper import IBKRPaperAdapter
from ati_shared_sdk.common.broker.client import BrokerRunnerClient
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.http_errors import option_error_response
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
from src.broker_runner.options_routes import router
from ati_shared_sdk.common.options.account_evidence import LifecycleEvidence
from ati_shared_sdk.common.options.account_evidence import AccountFeeEvidence
from src.account.options_projection import RunnerAccountEvidence
from src.broker_runner.options_lifecycle import OptionLifecycleArchive


async def retain_flex_fixture(archive, scope, raw, native_account, resolve_contract):
    from algo_trader_broker_adapter_ibkr_paper.options_lifecycle import parse

    store = FlexRequestState(archive.sessions, scope)

    async def retain(value):
        return await archive.retain(scope, value)

    await parse(raw, account=native_account, accounts=frozenset({native_account}),
        resolve_contract=resolve_contract, retain=retain, statement_store=store)
    return await store.receipt(sha256(raw).hexdigest())


async def assignment(target, short, sessions, observed, *, broker, contracts=1, canceled=False, expected_revision=None):
    path = Path(__file__).resolve().parents[2] / "adapters/packages/ibkr-paper/tests/test_options_reads.py"
    spec = importlib.util.spec_from_file_location("ib_flex_native_fixture", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    key = OptionContractKey(**short.contract.model_dump(mode="json", exclude={"contract_id"}))
    contract = OptionContract(short.contract.contract_id, key, None, None, None, "UNKNOWN")
    symbol = f"{key.underlying:<6}{key.expiry.replace('-', '')[2:]}{key.right}{int(Decimal(key.strike) * 1000):08d}"
    binding = BrokerOptionBinding("ibkr_paper", "0.2.0", "paper", target.account_id, contract.canonical_id,
        "1595", symbol, "SMART", observed, "explicit-qualification-fixture")
    native_account = "DU-OPTIONS-FIXTURE"
    tree = ET.fromstring(module.flex_xml(contract, binding, account=native_account))
    if contracts != 1:
        tree.find("FlexStatements/FlexStatement").set("whenGenerated", "20261007;220001")
        for element in tree.findall("FlexStatements/FlexStatement/OptionEAE/OptionEAE"):
            element.set("quantity", str(int(element.get("quantity")) * contracts))
            element.set("proceeds", str(Decimal(element.get("proceeds")) * contracts))
    if canceled:
        statement = tree.find("FlexStatements/FlexStatement")
        statement.set("whenGenerated", "20261007;220002")
        for original in statement.findall("OptionEAE/OptionEAE"):
            quantity = int(original.get("quantity"))
            ET.SubElement(statement.find("Trades"), "Trade", accountId=native_account,
                currency="USD", assetCategory=original.get("assetCategory"), levelOfDetail="EXECUTION",
                conid=original.get("conid"), symbol=original.get("symbol"), multiplier="100",
                tradeID="cancel-" + original.get("tradeID"), origTradeID=original.get("tradeID"),
                origTradeDate=original.get("date"), origTradePrice=original.get("tradePrice"),
                tradePrice=original.get("tradePrice"), quantity=str(-quantity),
                proceeds=str(-Decimal(original.get("proceeds"))), buySell="BUY" if quantity < 0 else "SELL")
    raw = ET.tostring(tree)
    scope = RunnerAccountEvidence.scope(target)
    archive = OptionLifecycleArchive(sessions)
    source_key = "f" * 64
    await FlexRequestState(archive.sessions,scope).save(source_key, "987")
    assert await FlexRequestState(sessions,scope).load(source_key) == "987"
    ib = SimpleNamespace(isConnected=lambda: True, managedAccounts=lambda: [native_account])
    async def read_options(operation): return await operation(ib)
    native = SimpleNamespace(read_options=read_options,
        connection_state_snapshot=lambda: dict(connected=True, connected_since="fixture-connection"))
    adapter = IBKRPaperAdapter({}, client=native)
    verified = OptionVerifiedAccount(scope, "IBKR", native_account)
    qualified = QualificationResult(contract.canonical_id, "EXACT", binding, contract, ())
    runtime = SimpleNamespace(current_account=AsyncMock(return_value=(adapter, verified)),
        guard=AsyncMock(return_value=(adapter, None)), normalizer=SimpleNamespace(_resolve=AsyncMock(return_value=qualified)))
    app = FastAPI()
    app.state.option_context, app.state.option_lifecycle_archive = runtime, archive
    app.state.options_service_auth = OptionServiceAuth({"account": "a" * 32})
    app.add_exception_handler(OptionDomainError, option_error_response)
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://runner") as http:
        runner = BrokerRunnerClient(object(), options_service_token="a" * 32)
        async def connected(): return http
        runner._ensure_client = connected
        async def resolve(native, contract_symbol):
            return await runtime.normalizer._resolve(target, adapter.adapter_id, native, contract_symbol)

        receipt = await retain_flex_fixture(archive, scope, raw, native_account, resolve)
        assert receipt.complete and receipt.event_count == 1
        assert receipt.from_date == receipt.to_date == "2026-10-07"
        assert await retain_flex_fixture(archive, scope, raw, native_account, resolve) == receipt
        # A fresh adapter reads the retained durable source through the ordinary port.
        page = await runner.option_lifecycle_events(ActivityQuery(**asdict(scope), since=None, cursor=None, limit=200))
        assert page.complete and len(page.events) == 1
        item = page.events[0]
        expected = expected_revision or (3 if canceled else contracts)
        assert item.revision == expected and item.signed_option_contracts_delta == (0 if expected == 3 else contracts)
        assert item.correction_of_revision == (expected - 1 if expected > 1 else None)
    async with sessions() as session:
        saved = (await session.execute("SELECT file_hash FROM broker_option_flex_day WHERE account_key=:key AND trade_date='2026-10-07'",
            {"key": scope.execution_target})).mappings().first()
        if expected_revision is None:
            assert saved["file_hash"] == sha256(raw).hexdigest()
    await FlexRequestState(archive.sessions,scope).save(source_key, None)
    assert await FlexRequestState(archive.sessions,scope).load(source_key) is None
    from algo_trader_broker_adapter_ibkr_paper.options_cash_fees import parse as parse_cash_fees
    stored_raw = await FlexRequestState(sessions,scope).source_statement()
    if expected_revision is None:
        assert stored_raw == raw
    async def retain_evidence(value): return await archive.retain(scope, value)
    native_fees, fee_reasons = await parse_cash_fees(stored_raw, account=native_account, retain=retain_evidence)
    assert not fee_reasons and [fee.fee_cash for fee in native_fees] == ["0.12", "-0.02"]
    broker.fixture_flex_fees = [AccountFeeEvidence.model_validate(asdict(fee)) for fee in native_fees]
    return LifecycleEvidence(source=item.source, activity_id=item.event_id, revision=item.revision, kind=item.kind,
        contract_id=item.canonical_id, signed_option_contracts_delta=item.signed_option_contracts_delta,
        underlying=item.underlying, delivered_shares=item.delivered_shares, cash_delta=item.cash_delta,
        currency=item.currency, effective_at=item.effective_at, correction_of_revision=item.correction_of_revision,
        raw_ref=item.raw_ref, effective_date=item.effective_date)
