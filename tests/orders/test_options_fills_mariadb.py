"""Exact financial facts in actual MariaDB; all broker executions are fixtures."""

import asyncio
from contextlib import asynccontextmanager
from decimal import Decimal
import os
from pathlib import Path
import re
from urllib.parse import urlparse
from uuid import uuid4

import pytest

from algo_trader_broker_sdk.metadata import empty_adapter_metadata
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget, FeeRevision, Fill
from ati_shared_sdk.database import DatabaseSettings, create_async_engine
from src.orders.models import OrderFillRecord
from src.orders.options_fills import OptionFillRepository

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = "opt_" + "a" * 64
TIME = "2026-10-05T14:00:00.123456Z"
pytestmark = pytest.mark.integration


def fill(**overrides):
    return Fill(**{**dict(fill_id="fill-1", broker_execution_id="native.01.01", revision=1, order_group_id="group",
        leg_id="long", contract_id=CONTRACT, side="BUY", contracts=2, price="1.123456789012", multiplier=100,
        effective_at=TIME, source="ALPACA", is_bust=False), **overrides})


def fee(**overrides):
    return FeeRevision(**{**dict(fill_id="fill-1", revision=1, fee_cash="0.650000000001", currency="USD", status="FINAL", effective_at=TIME), **overrides})


async def row(sessions, sql, params):
    async with sessions() as session:
        result = await session.execute(sql, params)
        value = result.mappings().first()
        return dict(value) if value is not None else None


async def order(sessions, target, **overrides):
    values = {**dict(group="group", leg="long", contract=CONTRACT, side="BUY", sec_type="OPT"), **overrides}
    metadata = empty_adapter_metadata()
    metadata["extensions"]["options_v9"] = {"order_group_id": values["group"], "leg_id": values["leg"], "multiplier": 100}
    async with sessions() as session:
        result = await session.execute("""INSERT INTO orders (adapter_id,adapter_metadata,instrument_id,asset_class,
            execution_target_id,account,symbol,sec_type,side,status)
            VALUES ('alpaca_paper',:metadata,:contract,'US_OPTION',:key,:account,'SPY',:type,:side,'Submitted')""",
            {"metadata": canonical_bytes(metadata).decode(), "contract": values["contract"], "key": account_key(target),
             "account": target.account_id, "type": values["sec_type"], "side": values["side"]})
        return result.lastrowid


@asynccontextmanager
async def database():
    url = os.getenv("ATI_OPTIONS_TEST_DB_URL")
    if not url: pytest.skip("Explicit isolated MariaDB URL required")
    assert urlparse(url).path.lstrip("/").startswith("ati_options_test")
    engine = create_async_engine(DatabaseSettings(url))
    sessions = engine.session_factory()
    targets = [ExecutionTarget(account_id="test-" + str(uuid4()), broker="ALPACA", environment="PAPER",
        profile_id="profile", expected_generation=1) for _ in range(2)]
    sql = (ROOT / "data/algo_trader.sql").read_text()
    block = sql.split("-- ATI_OPTIONS_V9_ORDERS_FILLS_BEGIN", 1)[1].split("-- ATI_OPTIONS_V9_ORDERS_FILLS_END", 1)[0]
    for suffix in ("WRITER_LEASES", "ORDER_GROUPS", "ORDER_INBOX"):
        block += sql.split(f"-- ATI_OPTIONS_V9_{suffix}_BEGIN", 1)[1].split(f"-- ATI_OPTIONS_V9_{suffix}_END", 1)[0]
    block = "\n".join(line for line in block.splitlines() if not line.lstrip().startswith("--"))
    installed = False
    try:
        async with sessions() as session:
            for table in ("orders", "order_fills"):
                await session.execute(re.search(r"CREATE TABLE IF NOT EXISTS " + table + r" \([\s\S]*?\n\);", sql).group())
            for statement in block.split(";"):
                if statement.strip(): await session.execute(statement)
        installed = True
        yield OptionFillRepository(sessions), sessions, targets
    finally:
        try:
            if installed:
                async with sessions() as session:
                    for target in targets:
                        params = {"key": account_key(target)}
                        for table in ("option_fill_outbox", "option_fee_component_source", "option_fee_revision", "option_execution_identity"):
                            await session.execute(f"DELETE FROM {table} WHERE account_key=:key", params)
                        await session.execute("DELETE FROM order_fills WHERE order_id IN (SELECT id FROM orders WHERE execution_target_id=:key)", params)
                        await session.execute("DELETE FROM orders WHERE execution_target_id=:key", params)
                        await session.execute("DELETE FROM option_order_account WHERE account_key=:key", params)
        finally:
            await engine.dispose()


def test_concurrent_duplicate_native_fill_has_one_existing_financial_row_and_one_outbox():
    async def scenario():
        async with database() as (repo, sessions, targets):
            target = targets[0]
            order_id = await order(sessions, target)
            results = await asyncio.gather(*(repo.record_fill(target, order_id=order_id, fill=fill(), raw_ref="raw-fill") for _ in range(8)))
            assert len({value["order_fill_id"] for value in results}) == 1
            stored = await row(sessions, "SELECT * FROM order_fills WHERE id=:id", {"id": results[0]["order_fill_id"]})
            assert stored["price_decimal"] == Decimal("1.123456789012")
            assert stored["quantity_decimal"] == Decimal(2) and stored["price_multiplier_decimal"] == Decimal(100)
            assert stored["quantity"] is None and stored["price"] is None and stored["commission_decimal"] is None
            assert OrderFillRecord.from_row(stored).price_decimal == "1.123456789012"
            events = await row(sessions, "SELECT COUNT(*) AS n FROM option_fill_outbox WHERE account_key=:key", {"key": account_key(target)})
            assert events["n"] == 1
            restored = await OptionFillRepository(sessions).get_fill(target, "fill-1")
            assert restored == results[0] and restored["fill"]["effective_at"] == TIME
    asyncio.run(scenario())


def test_native_id_is_distinct_per_account_and_contract_but_stable_across_profiles_and_generations():
    async def scenario():
        async with database() as (repo, sessions, targets):
            ids = []
            for target in targets:
                for character in "ab":
                    contract = "opt_" + character * 64
                    order_id = await order(sessions, target, contract=contract, leg=character)
                    value = fill(fill_id="fill-" + character, leg_id=character, contract_id=contract)
                    result = await repo.record_fill(target, order_id=order_id, fill=value, raw_ref="raw")
                    ids.append(result["adapter_execution_id"])
                    changed = ExecutionTarget.model_validate({**target.model_dump(), "profile_id": "new", "expected_generation": 9})
                    assert await repo.record_fill(changed, order_id=order_id, fill=value, raw_ref="backfill") == result
            assert len(set(ids)) == 4
    asyncio.run(scenario())


def test_out_of_order_corrections_and_bust_restate_same_fill_without_losing_actual_fees():
    async def scenario():
        async with database() as (repo, sessions, targets):
            target = targets[0]
            order_id = await order(sessions, target)
            first = await repo.record_fill(target, order_id=order_id, fill=fill(), raw_ref="original")
            await repo.record_fee(target, fee=fee(), raw_ref="commission")
            busted = await repo.record_fill(target, order_id=order_id, fill=fill(revision=3, is_bust=True), raw_ref="bust")
            assert busted["order_fill_id"] == first["order_fill_id"] and busted["quantity_decimal"] == "0"
            assert busted["commission_decimal"] == "0.650000000001"
            late = await repo.record_fill(target, order_id=order_id, fill=fill(revision=2, contracts=1, price="1.2"), raw_ref="late-correction")
            assert late == busted
            restored = await repo.record_fill(target, order_id=order_id, fill=fill(revision=4, contracts=1, price="1.3"), raw_ref="restore")
            assert restored["quantity_decimal"] == "1" and restored["price_decimal"] == "1.3"
            with pytest.raises(OptionDomainError, match="FILL_REVISION_CONFLICT"):
                await repo.record_fill(target, order_id=order_id, fill=fill(revision=4, price="9"), raw_ref="conflict")
            assert await repo.get_fill(target, "fill-1") == restored
            counts = await row(sessions, "SELECT COUNT(*) AS n FROM option_execution_identity WHERE account_key=:key", {"key": account_key(target)})
            assert counts["n"] == 4
    asyncio.run(scenario())


def test_commission_before_execution_stays_unlinked_and_never_creates_a_synthetic_fill():
    async def scenario():
        async with database() as (repo, sessions, targets):
            target = targets[0]
            order_id = await order(sessions, target)
            result = await repo.record_fee(target, fee=fee(revision=3, fee_cash="-0.1"), raw_ref="rebate")
            assert result["linked"] is False and await repo.get_fill(target, "fill-1") is None
            before = await row(sessions, "SELECT COUNT(*) AS n FROM order_fills WHERE order_id=:id", {"id": order_id})
            assert before["n"] == 0
            await repo.record_fee(target, fee=fee(), raw_ref="late-original")
            received = await repo.record_fill(target, order_id=order_id, fill=fill(), raw_ref="execution")
            assert received["commission_decimal"] == "-0.1" and received["fee"]["revision"] == 3
            repeated = await repo.record_fee(target, fee=fee(revision=3, fee_cash="-0.1"), raw_ref="replayed-rebate")
            assert repeated["linked"] and repeated["order_fill_id"] == received["order_fill_id"]
            with pytest.raises(OptionDomainError, match="FEE_REVISION_CONFLICT"):
                await repo.record_fee(target, fee=fee(revision=3, fee_cash="0"), raw_ref="conflicting-rebate")
            assert (await repo.get_fill(target, "fill-1"))["quantity_decimal"] == "2"
    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["parent-bag", "wrong-side", "wrong-leg", "wrong-account", "synthetic-source", "wrong-multiplier"])
def test_uncorrelated_or_parent_events_cannot_become_financial_fills(case):
    async def scenario():
        async with database() as (repo, sessions, targets):
            target = targets[0]
            order_id = await order(sessions, target, sec_type="BAG" if case == "parent-bag" else "OPT")
            changes = {"wrong-side": {"side": "SELL"}, "wrong-leg": {"leg_id": "short"},
                "synthetic-source": {"source": "SYNTHETIC"}, "wrong-multiplier": {"multiplier": 10}}.get(case, {})
            with pytest.raises(OptionDomainError):
                await repo.record_fill(targets[1] if case == "wrong-account" else target, order_id=order_id, fill=fill(**changes), raw_ref="raw")
            assert (await row(sessions, "SELECT COUNT(*) AS n FROM order_fills WHERE order_id=:id", {"id": order_id}))["n"] == 0
    asyncio.run(scenario())


def test_native_execution_and_fill_id_cannot_move_to_another_owner():
    async def scenario():
        async with database() as (repo, sessions, targets):
            target = targets[0]
            first = await order(sessions, target)
            other = await order(sessions, target, group="other-group")
            await repo.record_fill(target, order_id=first, fill=fill(), raw_ref="raw")
            for owner, value in [(other, fill(order_group_id="other-group")),
                                 (first, fill(fill_id="different-fill")), (first, fill(broker_execution_id="different-native"))]:
                with pytest.raises(OptionDomainError, match="FILL_IDENTITY_CONFLICT"):
                    await repo.record_fill(target, order_id=owner, fill=value, raw_ref="bad-link")
    asyncio.run(scenario())


def test_outbox_failure_rolls_back_exact_fill_revision_and_fee_effects():
    async def scenario():
        async with database() as (repo, sessions, targets):
            target = targets[0]
            order_id = await order(sessions, target)
            async def fail(*args): raise RuntimeError("fixture outbox failure")
            repo._outbox = fail
            with pytest.raises(RuntimeError, match="outbox"):
                await repo.record_fill(target, order_id=order_id, fill=fill(), raw_ref="raw")
            assert await repo.get_fill(target, "fill-1") is None
            assert (await row(sessions, "SELECT COUNT(*) AS n FROM order_fills WHERE order_id=:id", {"id": order_id}))["n"] == 0
            with pytest.raises(RuntimeError, match="outbox"):
                await repo.record_fee(target, fee=fee(), raw_ref="raw-fee")
            assert (await row(sessions, "SELECT COUNT(*) AS n FROM option_fee_revision WHERE account_key=:key", {"key": account_key(target)}))["n"] == 0
    asyncio.run(scenario())


def test_installer_has_identical_exact_fill_expansion():
    def block(path):
        return path.read_text().split("-- ATI_OPTIONS_V9_ORDERS_FILLS_BEGIN", 1)[1].split("-- ATI_OPTIONS_V9_ORDERS_FILLS_END", 1)[0]
    assert block(ROOT / "data/algo_trader.sql") == block(ROOT.parent / "algo-trader-ib/algo_trader.sql")


def test_failed_revision_publication_preserves_previously_committed_fill_and_fee():
    async def scenario():
        async with database() as (repo, sessions, targets):
            target = targets[0]
            order_id = await order(sessions, target)
            await repo.record_fill(target, order_id=order_id, fill=fill(), raw_ref="original")
            await repo.record_fee(target, fee=fee(), raw_ref="original-fee")
            before = await repo.get_fill(target, "fill-1")
            async def fail(*args): raise RuntimeError("outbox unavailable")
            repo._outbox = fail
            with pytest.raises(RuntimeError):
                await repo.record_fill(target, order_id=order_id, fill=fill(revision=2, contracts=1, price="9"), raw_ref="correction")
            with pytest.raises(RuntimeError):
                await repo.record_fee(target, fee=fee(revision=2, fee_cash="20"), raw_ref="fee-correction")
            assert await OptionFillRepository(sessions).get_fill(target, "fill-1") == before
            state = await row(sessions, "SELECT account_sequence FROM option_order_account WHERE account_key=:key", {"key": account_key(target)})
            assert state["account_sequence"] == 2
    asyncio.run(scenario())


def test_inconsistent_current_projection_cannot_be_reported_as_verified_financial_evidence():
    async def scenario():
        async with database() as (repo, sessions, targets):
            target = targets[0]
            order_id = await order(sessions, target)
            recorded = await repo.record_fill(target, order_id=order_id, fill=fill(), raw_ref="raw")
            async with sessions() as session:
                await session.execute("UPDATE order_fills SET price_decimal=99 WHERE id=:id", {"id": recorded["order_fill_id"]})
            with pytest.raises(OptionDomainError, match="FILL_AUTHORITY_CONFLICT"):
                await repo.get_fill(target, "fill-1")
    asyncio.run(scenario())
