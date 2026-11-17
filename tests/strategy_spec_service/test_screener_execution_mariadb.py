"""Dedicated execution owners on disposable InnoDB; all external I/O is mocked."""

import asyncio
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from ati_shared_sdk.database import DatabaseSettings, create_async_engine
from ati_shared_sdk.common.schemas import StrategySpecDocument
from ati_shared_sdk.common.orders_api import OrderRecordPayload
from ati_shared_sdk.common.screener_report_replay import payload_hash, CANDIDATE_ARCHIVE_VERSION
from ati_shared_sdk.common.screener_trading import ScreenerPortfolioLedger
from src.copilot_service.compiler import compile_workflow
from src.strategy_spec_service.repository import StrategySpecRepository
from src.strategy_spec_service.screener_bindings import ScreenerBindings, SaveBinding, SetEnabled
from src.strategy_spec_service.screener_execution import ScreenerExecution
from src.strategy_spec_service.screener_execution_native import NativeScreenerExecution
from src.strategy_spec_service.screener_execution_store import ExecutionStore
from tests.copilot_service.test_screener_contract import dedicated

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.getenv("SCREENER_TEST_MARIADB_URL"), reason="isolated MariaDB required"
    ),
]
OPEN = datetime(2026, 11, 17, 14, 30, tzinfo=UTC)


def bar(at, close=100.1):
    return dict(
        start=at.isoformat(),
        end=(at + timedelta(minutes=5)).isoformat(),
        open=100,
        high=max(100.3, close),
        low=99.8,
        close=close,
        volume=1000,
        is_closed=True,
    )


class Clock:
    value = OPEN + timedelta(minutes=20)

    def __call__(self):
        return self.value


class Calendar:
    async def session(self, day):
        opened = OPEN + timedelta(days=(day - OPEN.date()).days)
        return SimpleNamespace(
            session_date=day,
            session_open=opened,
            session_close=opened + timedelta(hours=6, minutes=30),
            closed=False,
        )


@pytest_asyncio.fixture
async def runtime():
    dsn = os.environ["SCREENER_TEST_MARIADB_URL"]
    parsed = urlsplit(dsn)
    assert parsed.hostname in {"127.0.0.1", "localhost"} and parsed.path.startswith(
        "/screener_test_bug865_"
    )
    engine = create_async_engine(DatabaseSettings(dsn=dsn))
    repo = StrategySpecRepository(engine.session_factory())
    schema = (Path(__file__).resolve().parents[2] / "data/algo_trader.sql").read_text()
    for name in ("strategy_packages", "strategy_package_versions"):
        statement = re.search(
            r"CREATE TABLE IF NOT EXISTS " + name + r" \(.*?\n\);", schema, re.S
        ).group()
        await repo.execute(statement)
    await ScreenerBindings(repo).ensure_schema()
    store = ExecutionStore(repo)
    await store.ensure_schema()
    key = uuid4().hex
    package = await repo.execute(
        "INSERT INTO strategy_packages(package_key,name) VALUES (?,?)", (key, "Fixture ORB")
    )
    package_id = int(package.lastrowid)
    value = dedicated()
    value["parameters"].update(entryEnd="15:30", stopAtrBuffer="0")
    value["risk"]["maxStopAtr"] = "3"
    spec = StrategySpecDocument.model_validate(compile_workflow(value)["normalizedSpec"])
    version = await repo.execute(
        """INSERT INTO strategy_package_versions
        (package_id,version_no,version_label,package_manifest_json,normalized_spec_json,release_metadata_json,spec_hash,import_bundle_hash)
        VALUES (?,1,'v1','{}',?,'{}',?,'fixture')""",
        (package_id, spec.model_dump_json(by_alias=True), spec.spec_hash),
    )
    version_id = int(version.lastrowid)
    repo.get_version_bundle = AsyncMock(return_value=SimpleNamespace(normalized_spec=spec))
    clock = Clock()
    calendar = Calendar()
    orders, submitted, events = {}, [], []

    async def list_orders(params):
        return SimpleNamespace(
            items=[orders[params["command_id"]]] if params["command_id"] in orders else []
        )

    async def submit(payload):
        if payload["intentId"] in orders:
            return SimpleNamespace(order=orders[payload["intentId"]])
        order = OrderRecordPayload(
            id=len(orders) + 1,
            adapter_id="fixture",
            symbol=payload["symbol"],
            side=payload["side"].upper(),
            status="Submitted",
            order_type=payload["orderType"],
            quantity=payload["quantity"],
            filled_quantity=0,
        )
        orders[payload["intentId"]] = order
        submitted.append(payload)
        return SimpleNamespace(order=order)

    async def cancel(order_id, **kwargs):
        for order in orders.values():
            if order.id == order_id:
                order.status = "Cancelled"

    order_client = SimpleNamespace(
        list_orders=AsyncMock(side_effect=list_orders),
        submit_order_intent=AsyncMock(side_effect=submit),
        cancel_order=AsyncMock(side_effect=cancel),
        get_current_strategy_positions=AsyncMock(
            return_value={"schemaVersion": "strategy-positions.v1", "positions": []}
        ),
        get_performance_ledger=AsyncMock(
            return_value=SimpleNamespace(
                snapshot=lambda **kwargs: {"quality": {"status": "COMPLETE"}, "events": events}
            )
        ),
    )
    svc = SimpleNamespace(
        repository=repo,
        _orders_client=order_client,
        _risk_client=SimpleNamespace(
            register_spec_runtime=AsyncMock(),
            evaluate_order=AsyncMock(return_value=SimpleNamespace(permitted=True)),
        ),
        _resolve_strategy_runtime_contract_identity=AsyncMock(
            return_value={"contract_id": 1, "local_symbol": "AAA"}
        ),
    )
    market = SimpleNamespace(
        fetch_latest_ticker=AsyncMock(
            side_effect=lambda symbol: SimpleNamespace(
                symbol=symbol, status="ok", timestamp=clock(), ask=101
            )
        )
    )
    svc._ensure_market_data_client = AsyncMock(return_value=market)
    broker = SimpleNamespace(
        get_account_summary=AsyncMock(
            return_value=[SimpleNamespace(tag="AvailableFunds", currency="USD", value="10000")]
        ),
        get_account_pnl=AsyncMock(return_value={"dailyPnL": 0}),
    )
    definition = {"definition_hash": "a" * 64}
    rows = []
    for i in range(3):
        stamp = OPEN + timedelta(minutes=i * 5)
        event = dict(
            eventId=i + 1,
            cycleId=f"cycle-{i}",
            cycleAt=stamp.isoformat(),
            availableAt=stamp.isoformat(),
            rank=1,
            instrumentId="conid:1",
            symbol="AAA",
            summaryVisible=True,
            status="PENDING_FIELDS",
            fields={},
            contract={"conId": 1, "secType": "STK", "currency": "USD", "symbol": "AAA"},
        )
        event["contentHash"] = payload_hash(event)
        rows.append(event)
    archive = dict(
        archiveVersion=CANDIDATE_ARCHIVE_VERSION,
        screenerId=key,
        definitionHash="a" * 64,
        sessionDate=OPEN.date().isoformat(),
        events=rows,
    )
    screeners = SimpleNamespace(
        get_definition=AsyncMock(side_effect=lambda _: dict(definition)),
        request=AsyncMock(side_effect=lambda *args, **kwargs: httpx.Response(200, json=archive)),
    )
    native = NativeScreenerExecution(
        svc, screeners, broker, fee_profile_id="fee_profile.ibkr_default.v2", calendar=calendar
    )
    warmup = [
        bar(OPEN - timedelta(days=1) + timedelta(hours=5, minutes=15 + i * 5)) for i in range(15)
    ]

    async def history(symbol, day, until):
        current = [
            bar(OPEN + timedelta(minutes=i * 5))
            for i in range(int((until - OPEN).total_seconds() // 300))
        ]
        return warmup + current

    native.history = AsyncMock(side_effect=history)
    native.close_failed_pattern = AsyncMock()
    signals = SimpleNamespace(notify=lambda *args: None)
    worker = ScreenerExecution(
        repo, native, signals=signals, calendar=calendar, clock=clock, store=store
    )
    worker.require_available = lambda: None

    async def listen(*args):
        await asyncio.Event().wait()

    worker.listen = listen
    bindings = ScreenerBindings(repo, worker)
    payload = SaveBinding(screenerId=key, packageId=package_id, versionId=version_id)
    await bindings.save(payload, definition=definition)
    binding_id = (await bindings.list(key))[0]["bindingId"]
    await repo.execute(
        "UPDATE screener_strategy_bindings SET enabled_at=? WHERE binding_id=?",
        (OPEN.replace(tzinfo=None) + timedelta(minutes=1), binding_id),
    )
    yield SimpleNamespace(
        repo=repo,
        store=store,
        worker=worker,
        native=native,
        svc=svc,
        bindings=bindings,
        payload=payload,
        binding_id=binding_id,
        clock=clock,
        archive=archive,
        definition=definition,
        submitted=submitted,
        orders=orders,
        events=events,
        broker=broker,
    )
    await worker.close()
    await repo.execute("DELETE FROM screener_strategy_intents WHERE binding_id=?", (binding_id,))
    await repo.execute("DELETE FROM screener_strategy_execution WHERE binding_id=?", (binding_id,))
    await repo.execute("DELETE FROM screener_strategy_bindings WHERE screener_id=?", (key,))
    await engine.dispose()


async def fresh(r):
    await r.worker.tick(r.binding_id)
    r.clock.value = OPEN + timedelta(minutes=25)
    await r.worker.tick(r.binding_id, fresh=("conid:1", bar(OPEN + timedelta(minutes=20), 101)))


async def test_binding_arms_and_native_entry_is_once_under_duplicate_bars(runtime):
    r = runtime
    await r.worker.tick(r.binding_id)
    assert r.submitted == []
    r.clock.value = OPEN + timedelta(minutes=25)
    await asyncio.gather(
        *(
            r.worker.tick(r.binding_id, fresh=("conid:1", bar(OPEN + timedelta(minutes=20), 101)))
            for _ in range(2)
        )
    )
    assert len(r.submitted) == 1
    intent = r.submitted[0]
    assert intent["orderType"] == "limit" and intent["limitPrice"] == 101
    assert intent["metadata"]["packageVersionId"] == r.payload.versionId
    assert intent["metadata"]["positionEffect"] == "OPEN"
    assert intent["metadata"]["metricsOwnerId"] == "screener-binding:" + r.binding_id
    assert set(intent["metadata"]["entrySignal"]["referenceLevels"]) == {
        "screenerStop",
        "screenerTarget",
    }
    r.svc._risk_client.evaluate_order.assert_awaited_once()
    r.svc._risk_client.register_spec_runtime.assert_awaited_once()
    assert not await r.repo.fetch_all("SHOW TABLES LIKE ?", ("report_combinations",))


async def test_lost_native_reply_recovers_without_resubmitting(runtime):
    r = runtime
    original = r.svc._orders_client.submit_order_intent.side_effect

    async def lost(payload):
        await original(payload)
        raise RuntimeError("unknown native receipt")

    r.svc._orders_client.submit_order_intent.side_effect = lost
    with pytest.raises(RuntimeError, match="unknown native"):
        await fresh(r)
    assert (await r.store.intents(r.binding_id))[0]["state"] == "PREPARED"
    await r.worker.dispatch(r.binding_id)
    assert (await r.store.intents(r.binding_id))[0]["state"] == "SUBMITTED"
    assert len(r.submitted) == 1
    r.svc._orders_client.submit_order_intent.assert_awaited_once()


async def test_native_risk_rejection_does_not_create_an_order(runtime):
    r = runtime
    r.svc._risk_client.evaluate_order.return_value = SimpleNamespace(
        permitted=False, reason="global risk rejected"
    )
    await fresh(r)
    assert r.submitted == []
    assert (await r.store.intents(r.binding_id))[0]["state"] == "REJECTED"
    await r.worker.tick(r.binding_id)
    state = await r.repo.fetch_one(
        "SELECT state_json FROM screener_strategy_execution WHERE binding_id=?", (r.binding_id,)
    )
    ledger = ScreenerPortfolioLedger.restore(json.loads(state["state_json"])["ledger"])
    assert ledger.entries == 0 and not ledger.positions and not ledger.reservations


async def test_expired_native_limit_is_cancelled_without_inventing_a_fill(runtime):
    r = runtime
    await fresh(r)
    r.clock.value += timedelta(seconds=31)
    await r.worker.dispatch(r.binding_id)
    r.svc._orders_client.cancel_order.assert_awaited_once()
    await r.worker.tick(r.binding_id)
    assert (await r.store.intents(r.binding_id))[0]["state"] == "SETTLED"
    assert not r.events


@pytest.mark.parametrize(
    "change", ["definition", "spec", "paused", "late", "future", "early_enabled"]
)
async def test_wrong_scope_or_time_never_dispatches(runtime, change):
    r = runtime
    if change == "early_enabled":
        await r.repo.execute(
            "UPDATE screener_strategy_bindings SET enabled_at=? WHERE binding_id=?",
            ((OPEN + timedelta(minutes=21)).replace(tzinfo=None), r.binding_id),
        )
    await r.worker.tick(r.binding_id)
    if change == "definition":
        r.definition["definition_hash"] = "b" * 64
    if change == "spec":
        r.repo.get_version_bundle.return_value.normalized_spec.spec_hash = "b" * 64
    if change == "paused":
        await r.bindings.set_enabled(r.binding_id, SetEnabled(enabled=False, expectedRevision=1))
    r.clock.value = OPEN + timedelta(
        minutes=26 if change == "late" else 24 if change == "future" else 25
    )
    try:
        await r.worker.tick(r.binding_id, fresh=("conid:1", bar(OPEN + timedelta(minutes=20), 101)))
    except ValueError:
        pass
    assert r.submitted == []


async def test_resaving_binding_is_idempotent_and_pause_requires_revision(runtime):
    r = runtime
    rows = await asyncio.gather(
        *(r.bindings.save(r.payload, definition=r.definition) for _ in range(2))
    )
    assert len(rows[0]["items"]) == len(rows[1]["items"]) == 1
    assert rows[0]["items"][0]["revision"] == 1 and rows[0]["executionEnabled"]
    with pytest.raises(ValueError, match="REVISION"):
        await r.bindings.set_enabled(r.binding_id, SetEnabled(enabled=False, expectedRevision=99))
    paused = await r.bindings.set_enabled(
        r.binding_id, SetEnabled(enabled=False, expectedRevision=1)
    )
    assert paused["items"][0]["enabled"] is False
    restored = await r.bindings.save(r.payload, definition=r.definition)
    assert restored["items"][0]["enabled"] and restored["items"][0]["revision"] == 3


@pytest.mark.parametrize("change", ["definition", "spec", "paused", "expired"])
async def test_prepared_intent_rechecks_scope_and_pause_before_native_dispatch(runtime, change):
    r = runtime
    dispatch = r.worker._dispatch
    r.worker._dispatch = AsyncMock()
    await fresh(r)
    assert len(await r.store.intents(r.binding_id)) == 1 and r.submitted == []
    r.worker._dispatch = dispatch
    if change == "definition":
        r.definition["definition_hash"] = "c" * 64
    elif change == "spec":
        r.repo.get_version_bundle.return_value.normalized_spec.spec_hash = "c" * 64
    elif change == "paused":
        await r.bindings.set_enabled(r.binding_id, SetEnabled(enabled=False, expectedRevision=1))
    else:
        r.clock.value += timedelta(minutes=1)
    await dispatch(r.binding_id)
    assert r.submitted == []
    assert (await r.store.intents(r.binding_id))[0]["state"] in {"REJECTED", "EXPIRED"}


async def test_pending_cross_symbol_reservation_uses_one_shared_position_capacity(runtime):
    r = runtime
    originals = list(r.archive["events"])
    for i, old in enumerate(originals):
        row = {
            **old,
            "eventId": i + 101,
            "rank": 2,
            "instrumentId": "conid:2",
            "symbol": "BBB",
            "contract": {"conId": 2, "secType": "STK", "currency": "USD", "symbol": "BBB"},
        }
        row.pop("contentHash")
        row["contentHash"] = payload_hash(row)
        r.archive["events"].append(row)
    r.svc._resolve_strategy_runtime_contract_identity.side_effect = lambda **kwargs: {
        "contract_id": 1 if kwargs["symbol"] == "AAA" else 2,
        "local_symbol": kwargs["symbol"],
    }
    await r.worker.tick(r.binding_id)
    r.clock.value = OPEN + timedelta(minutes=25)
    await asyncio.gather(
        *(
            r.worker.tick(r.binding_id, fresh=(key, bar(OPEN + timedelta(minutes=20), 101)))
            for key in ("conid:1", "conid:2")
        )
    )
    assert len(r.submitted) == 1
    state = json.loads(
        (
            await r.repo.fetch_one(
                "SELECT state_json FROM screener_strategy_execution WHERE binding_id=?",
                (r.binding_id,),
            )
        )["state_json"]
    )
    assert len(state["ledger"]["reservations"]) == 1
    assert any(
        item.get("lastDecision", {}).get("reason") == "PORTFOLIO_POSITION_CAPACITY"
        for item in state["instances"].values()
    )


async def test_restart_reuses_native_history_and_no_fresh_bar_means_no_trade(runtime):
    r = runtime
    await fresh(r)
    worker = ScreenerExecution(
        r.repo,
        r.native,
        signals=r.worker.signals,
        calendar=r.worker.calendar,
        clock=r.clock,
        store=r.store,
    )
    worker.listen = r.worker.listen
    try:
        await worker.dispatch(r.binding_id)
        await worker.tick(r.binding_id)
        await worker.tick(r.binding_id, fresh=("conid:1", bar(OPEN + timedelta(minutes=20), 101)))
        assert len(r.submitted) == 1
    finally:
        await worker.close()


async def test_native_result_db_failure_retains_prepared_and_recovers_once(runtime, monkeypatch):
    r = runtime
    original = r.store.result

    async def fail(*args, **kwargs):
        raise RuntimeError("receipt commit failed")

    monkeypatch.setattr(r.store, "result", fail)
    with pytest.raises(RuntimeError, match="receipt commit"):
        await fresh(r)
    monkeypatch.setattr(r.store, "result", original)
    assert len(r.submitted) == 1
    await r.worker.dispatch(r.binding_id)
    assert (
        len(r.submitted) == 1 and (await r.store.intents(r.binding_id))[0]["state"] == "SUBMITTED"
    )


async def test_actual_partial_fills_and_cancellation_count_one_entry(runtime):
    r = runtime
    await fresh(r)
    intent = r.submitted[0]
    order = r.orders[intent["intentId"]]
    at = r.clock().isoformat()
    r.events.extend(
        [
            dict(id="fill1", orderId=order.id, at=at, qty="1", entryId=None, fee="1", net="-1"),
            dict(id="fill2", orderId=order.id, at=at, qty="1", entryId=None, fee="0", net="0"),
        ]
    )
    order.filled_quantity = 2
    order.status = "Cancelled"
    await r.worker.tick(r.binding_id)
    await r.worker.tick(r.binding_id)
    state = json.loads(
        (
            await r.repo.fetch_one(
                "SELECT state_json FROM screener_strategy_execution WHERE binding_id=?",
                (r.binding_id,),
            )
        )["state_json"]
    )
    ledger = ScreenerPortfolioLedger.restore(state["ledger"])
    assert ledger.entries == 1 and len(ledger.positions) == 1
    assert (
        ledger.positions[intent["intentId"]]["remainingQuantity"] == 2 and not ledger.reservations
    )
    r.events.extend(
        [
            dict(id="exit1", orderId=90, at=at, qty="1", entryId="fill1", fee="1", net="-2"),
            dict(id="exit2", orderId=90, at=at, qty="1", entryId="fill2", fee="0", net="-1"),
        ]
    )
    await r.worker.tick(r.binding_id)
    state = json.loads(
        (
            await r.repo.fetch_one(
                "SELECT state_json FROM screener_strategy_execution WHERE binding_id=?",
                (r.binding_id,),
            )
        )["state_json"]
    )
    ledger = ScreenerPortfolioLedger.restore(state["ledger"])
    assert not ledger.positions and ledger.losses == 1 and ledger.cooldown_until
    assert len(r.submitted) == 1


async def test_pause_cancels_only_its_unfilled_entry_and_keeps_real_fills(runtime):
    r = runtime
    await fresh(r)
    await r.bindings.set_enabled(r.binding_id, SetEnabled(enabled=False, expectedRevision=1))
    await r.worker.process(None)
    r.svc._orders_client.cancel_order.assert_awaited_once_with(
        1, reason="SCREENER_ENTRY_WINDOW_ENDED_OR_PAUSED"
    )
    assert len(r.submitted) == 1


async def test_arming_more_than_twenty_strategy_versions_has_no_binding_quota(runtime):
    r = runtime
    current = await r.repo.get_version(r.payload.versionId)
    for number in range(2, 23):
        result = await r.repo.execute(
            """INSERT INTO strategy_package_versions
            (package_id,version_no,version_label,package_manifest_json,normalized_spec_json,release_metadata_json,spec_hash,import_bundle_hash)
            VALUES (?,?,?,'{}',?,'{}',?,'fixture')""",
            (
                r.payload.packageId,
                number,
                "v" + str(number),
                r.repo.get_version_bundle.return_value.normalized_spec.model_dump_json(
                    by_alias=True
                ),
                current["spec_hash"],
            ),
        )
        await r.bindings.save(
            r.payload.model_copy(update={"versionId": int(result.lastrowid)}),
            definition=r.definition,
        )
    assert len(await r.bindings.list(r.payload.screenerId)) == 22


async def test_opening_checkpoint_can_initialize_before_orb_range_is_complete(runtime):
    r = runtime
    for index, event in enumerate(r.archive["events"]):
        stamp = OPEN - timedelta(minutes=15 - index * 5)
        event.update(cycleAt=stamp.isoformat(), availableAt=stamp.isoformat())
        event.pop("contentHash")
        event["contentHash"] = payload_hash(event)
    await r.repo.execute(
        "UPDATE screener_strategy_bindings SET enabled_at=? WHERE binding_id=?",
        ((OPEN - timedelta(minutes=20)).replace(tzinfo=None), r.binding_id),
    )
    r.clock.value = OPEN
    await r.worker.tick(r.binding_id)
    r.clock.value = OPEN + timedelta(minutes=5)
    await r.worker.tick(r.binding_id, fresh=("conid:1", bar(OPEN)))
    state = json.loads(
        (
            await r.repo.fetch_one(
                "SELECT state_json FROM screener_strategy_execution WHERE binding_id=?",
                (r.binding_id,),
            )
        )["state_json"]
    )
    assert state["instances"]["conid:1"]["pattern"]["opening_bars"] == 1 and not r.submitted


async def test_cancellation_waits_for_all_native_fills_before_releasing_capacity(runtime):
    r = runtime
    await fresh(r)
    order = r.orders[r.submitted[0]["intentId"]]
    order.filled_quantity = 2
    order.status = "Cancelled"
    at = r.clock().isoformat()
    r.events.append(
        dict(id="one", orderId=order.id, at=at, qty="1", entryId=None, fee="1", net="-1")
    )
    with pytest.raises(ValueError, match="FILLS_PENDING"):
        await r.worker.tick(r.binding_id)
    state = json.loads(
        (
            await r.repo.fetch_one(
                "SELECT state_json FROM screener_strategy_execution WHERE binding_id=?",
                (r.binding_id,),
            )
        )["state_json"]
    )
    assert state["ledger"]["reservations"] and not state["ledger"]["positions"]
    r.events.append(
        dict(id="two", orderId=order.id, at=at, qty="1", entryId=None, fee="0", net="0")
    )
    await r.worker.tick(r.binding_id)
    assert len(r.submitted) == 1


async def test_native_account_daily_loss_closes_only_binding_inventory_once(runtime):
    r = runtime
    await fresh(r)
    first = r.submitted[0]
    order = r.orders[first["intentId"]]
    order.filled_quantity = 2
    order.status = "Cancelled"
    at = r.clock().isoformat()
    r.events.append(
        dict(id="opened", orderId=order.id, at=at, qty="2", entryId=None, fee="1", net="-1")
    )
    own = dict(
        positionId="p",
        deploymentId=None,
        openedAt="2026-11-17T14:55:00Z",
        ownerId="screener-binding:" + r.binding_id,
        workflowId=first["metadata"]["workflowId"],
        specHash=first["metadata"]["specHash"],
        strategyName="ORB",
        contractId=1,
        localSymbol="AAA",
        quantity="2",
        side="LONG",
        entryLinks=[{"order_id": str(order.id), "quantity": "2"}],
        issues=[],
    )
    r.svc._orders_client.get_current_strategy_positions.return_value = {
        "schemaVersion": "strategy-positions.v1",
        "positions": [own, {**own, "ownerId": "foreign"}],
    }
    r.broker.get_account_pnl.return_value = {"dailyPnL": -201}
    await r.worker.tick(r.binding_id)
    await r.worker.tick(r.binding_id)
    assert len(r.submitted) == 2 and r.submitted[1]["metadata"]["positionEffect"] == "CLOSE"
    assert r.submitted[1]["quantity"] == 2


async def test_next_session_starts_a_new_ledger_without_replaying_prior_settled_orders(runtime):
    r = runtime
    await fresh(r)
    r.clock.value += timedelta(seconds=31)
    await r.worker.dispatch(r.binding_id)
    await r.worker.tick(r.binding_id)
    r.clock.value = OPEN + timedelta(days=1, minutes=20)
    r.archive.update(sessionDate=r.clock().date().isoformat(), events=[])
    await r.worker.tick(r.binding_id)
    state = json.loads(
        (
            await r.repo.fetch_one(
                "SELECT state_json FROM screener_strategy_execution WHERE binding_id=?",
                (r.binding_id,),
            )
        )["state_json"]
    )
    assert state["day"] == "2026-11-18" and state["ledger"]["entries"] == 0
    assert state["ledger"]["processed_events"] == {} and state["instances"] == {}
    assert len(r.submitted) == 1


async def test_prior_session_native_inventory_prevents_a_new_session_entry(runtime):
    r = runtime
    await fresh(r)
    r.clock.value = OPEN + timedelta(days=1, minutes=20)
    r.archive.update(sessionDate=r.clock().date().isoformat(), events=[])
    r.svc._orders_client.get_current_strategy_positions.return_value = {
        "schemaVersion": "strategy-positions.v1",
        "positions": [{"ownerId": "screener-binding:" + r.binding_id, "issues": []}],
    }
    with pytest.raises(ValueError, match="PRIOR_SESSION_EXPOSURE"):
        await r.worker.tick(r.binding_id)
    assert len(r.submitted) == 1
