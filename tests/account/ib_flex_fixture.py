"""Reuse the native IB XML layout in the existing Account/Orders main flow."""

import importlib.util
from pathlib import Path
from decimal import Decimal

from algo_trader_broker_sdk.options import BrokerOptionBinding, OptionContract, OptionContractKey, QualificationResult
from algo_trader_broker_adapter_ibkr_paper.options_lifecycle import parse
from ati_shared_sdk.common.options.account_evidence import LifecycleEvidence
from src.account.options_projection import RunnerAccountEvidence
from src.broker_runner.options_lifecycle import OptionLifecycleArchive


async def assignment(target, short, sessions, observed):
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
    raw = module.flex_xml(contract, binding, account=native_account)
    scope = RunnerAccountEvidence.scope(target)
    archive = OptionLifecycleArchive(sessions)
    source_key = "f" * 64
    await archive.flex_state(scope).save(source_key, "987")
    assert await OptionLifecycleArchive(sessions).flex_state(scope).load(source_key) == "987"
    async def retain(raw): return await archive.retain(scope, raw)
    async def resolve(native, symbol):
        assert (native, symbol) == (binding.broker_contract_id, binding.local_symbol)
        return QualificationResult(contract.canonical_id, "EXACT", binding, contract, ())
    page = await parse(raw, account=native_account, accounts={native_account}, resolve_contract=resolve, retain=retain)
    assert page.complete and len(page.events) == 1
    item = page.events[0]
    assert (await parse(raw, account=native_account, accounts={native_account}, resolve_contract=resolve, retain=retain)).events[0].raw_ref == item.raw_ref
    await archive.flex_state(scope).save(source_key, None)
    assert await archive.flex_state(scope).load(source_key) is None
    return LifecycleEvidence(source=item.source, activity_id=item.event_id, revision=item.revision, kind=item.kind,
        contract_id=item.canonical_id, signed_option_contracts_delta=item.signed_option_contracts_delta,
        underlying=item.underlying, delivered_shares=item.delivered_shares, cash_delta=item.cash_delta,
        currency=item.currency, effective_at=item.effective_at, correction_of_revision=item.correction_of_revision,
        raw_ref=item.raw_ref, effective_date=item.effective_date)
