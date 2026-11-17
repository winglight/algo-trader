"""Durable live Screener portfolio owner, driven by committed candidates and bars.

Binding is execution authorization. Archived bars only initialize indicators;
only a newly pushed complete bar may propose a native order. Report combinations
and legacy one-shot deployments are not execution owners here.
"""

import asyncio
import contextlib
from datetime import UTC, datetime, timedelta
import hashlib
import json
import logging
from zoneinfo import ZoneInfo

from ati_shared_sdk.common.screener_report_replay import (
    select_candidate_events,
    CANDIDATE_ARCHIVE_VERSION,
)
from ati_shared_sdk.common.screener_strategy import ScreenerPatternState, ScreenerStrategyContract
from ati_shared_sdk.common.screener_trading import ScreenerPortfolioLedger, amount, instant
from ati_shared_sdk.common.change_workers import run_change_worker
from ati_shared_sdk.redis_client.pubsub import PubSubChannel
from .combination_calendar import CashEquityCalendar
from .screener_execution_store import ExecutionStore

LOGGER = logging.getLogger(__name__)
NY = ZoneInfo("America/New_York")
TERMINAL = {"filled", "cancelled", "canceled", "rejected", "inactive", "failed", "apicancelled"}


def identity(*parts):
    return (
        "screener:"
        + hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()[:56]
    )


def integer(value):
    value = amount(value)
    if value < 0 or value != int(value):
        raise ValueError("SCREENER_INTEGER_SHARE_EVIDENCE_REQUIRED")
    return int(value)


def reconcile(ledger, intents, native):
    """Only actual canonical executions consume entries or release capacity."""
    by_order = {str(item["order"]["id"]): item for item in intents if item.get("order")}
    opening = {}
    for event in sorted(
        native["events"], key=lambda e: (instant(e["at"]), bool(e.get("entryId")), str(e["id"]))
    ):
        source = (
            by_order.get(str(event["orderId"]))
            if not event.get("entryId")
            else opening.get(event["entryId"])
        )
        if source is None:
            continue
        key = source["intent_id"]
        event_key = str(event["id"]) + ":" + str(event.get("entryId") or "open")
        if not event.get("entryId"):
            opening[event["id"]] = source
            if event_key not in ledger.processed_events:
                ledger.opening_fill(
                    event_id=event_key,
                    intent_id=key,
                    quantity=integer(event["qty"]),
                    at=event["at"],
                )
        elif event_key not in ledger.processed_events:
            entry = next(
                e for e in native["events"] if e["id"] == event["entryId"] and not e.get("entryId")
            )
            if event.get("net") is None or entry.get("fee") is None:
                raise ValueError("SCREENER_FILL_COST_EVIDENCE_REQUIRED")
            net = amount(event["net"]) - amount(entry["fee"]) * amount(event["qty"]) / amount(
                entry["qty"]
            )
            ledger.closing_fill(
                event_id=event_key,
                intent_id=key,
                quantity=integer(event["qty"]),
                net_pnl=net,
                at=event["at"],
            )
    for item in intents:
        status = str((item.get("order") or {}).get("status", "")).lower()
        if item.get("order"):
            observed = sum(
                (
                    amount(event["qty"])
                    for event in native["events"]
                    if not event.get("entryId")
                    and str(event["orderId"]) == str(item["order"]["id"])
                ),
                amount(0),
            )
            if observed != amount(item["order"].get("filled_quantity") or 0):
                raise ValueError("SCREENER_EXECUTION_FILLS_PENDING")
        if status in TERMINAL or item["state"] in {"REJECTED", "EXPIRED"}:
            ledger.cancel_unfilled(item["intent_id"])


class ScreenerExecution:
    def __init__(self, repo, native, *, signals, calendar=None, clock=None, store=None):
        self.repo, self.native, self.signals = repo, native, signals
        self.calendar = calendar or CashEquityCalendar()
        self.clock = clock or (lambda: datetime.now(UTC))
        self.store = store or ExecutionStore(repo)
        self.tasks = []
        self.listeners = {}
        self.wake = asyncio.Event()
        self.next_check = None
        self._serial = asyncio.Lock()

    def require_available(self):
        if self.signals is None or not self.tasks or any(t.done() for t in self.tasks):
            raise ValueError("SCREENER_EXECUTION_UNAVAILABLE")

    def start(self):
        if self.tasks or self.signals is None:
            return
        self.tasks = [
            asyncio.create_task(
                run_change_worker(
                    self.signals,
                    self.process,
                    topics={
                        "screeners.report.archive",
                        "screener.bindings",
                        "orders.cash.record",
                        "orders.cash.native",
                        "market.history",
                    },
                    registry_services={"screeners", "market-data", "orders", "risk"},
                    logger=LOGGER,
                ),
                name="screener-binding-worker",
            ),
            asyncio.create_task(self.schedule(), name="screener-selection-clock"),
        ]

    async def close(self):
        tasks = [*self.tasks, *self.listeners.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.tasks = []
        self.listeners.clear()

    async def schedule(self):
        while True:
            self.wake.clear()
            delay = (
                max(0, (self.next_check - self.clock()).total_seconds())
                if self.next_check
                else None
            )
            try:
                if delay is None:
                    await self.wake.wait()
                else:
                    await asyncio.wait_for(self.wake.wait(), delay)
            except TimeoutError:
                await self.process(None)

    async def process(self, _subjects):
        now = self.clock()
        session = await self.calendar.session(now.astimezone(NY).date())
        tomorrow = datetime.combine(
            now.astimezone(NY).date() + timedelta(days=1), datetime.min.time(), NY
        ).astimezone(UTC)
        deadline = tomorrow
        if not session.closed:
            if now < session.session_open:
                deadline = session.session_open
            elif now < session.session_close:
                elapsed = (now - session.session_open).total_seconds()
                deadline = min(
                    session.session_close,
                    session.session_open + timedelta(minutes=20 * (int(elapsed // 1200) + 1)),
                )
                flatten = session.session_close - timedelta(minutes=5)
                if now < flatten:
                    deadline = min(deadline, flatten)
        self.next_check = deadline
        self.wake.set()
        enabled = await self.store.enabled()
        active = {b["binding_id"] for b in enabled if b["enabled"]}
        for key, task in list(self.listeners.items()):
            if (
                key[0] not in active
                or key[2] != now.astimezone(NY).date().isoformat()
                or session.closed
                or now >= session.session_close
            ):
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                self.listeners.pop(key, None)
        for binding in enabled:
            try:
                await self.dispatch(binding["binding_id"])
                await self.tick(binding["binding_id"])
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await self.store.error(binding["binding_id"], exc)
                LOGGER.exception(
                    "Screener binding awaits valid source evidence",
                    extra={"binding_id": binding["binding_id"]},
                )

    async def tick(self, binding_id, *, fresh=None):
        async with self._serial:
            return await self._tick(binding_id, fresh=fresh)

    async def _tick(self, binding_id, *, fresh=None):
        subscriptions = []
        async with self.store.locked(binding_id) as (session, binding, state):
            now = self.clock()
            bundle = await self.repo.get_version_bundle(binding["version_id"])
            spec = bundle.normalized_spec if bundle else None
            if (
                spec is None
                or spec.spec_hash != binding["spec_hash"]
                or getattr(spec.metadata, "usage", None) != "SCREENER"
            ):
                raise ValueError("SCREENER_BOUND_VERSION_CHANGED")
            contract = ScreenerStrategyContract.model_validate(spec.screener_strategy_spec)
            day = await self.calendar.session(now.astimezone(NY).date())
            if day.closed or now < day.session_open:
                return
            records = await self.store.intents(
                binding_id, session, day=state.get("day", day.session_date.isoformat())
            )
            if now >= day.session_close - timedelta(minutes=5):
                for item in state.get("instances", {}).values():
                    await self.native.close_symbol(
                        binding,
                        item["symbol"],
                        "SESSION_FLATTEN",
                        (day.session_close - timedelta(minutes=5)).isoformat(),
                    )
            if state.get("instances") and await self.native.enforce_daily_loss(
                binding, contract, state["instances"], records, day, now
            ):
                state["ledger"]["stopped"] = True
                state["ledger"]["stop_reason"] = "ACCOUNT_DAILY_LOSS_STOP"
            observations = await self.native.observe(binding, records)
            for item in records:
                item["order"] = observations["orders"].get(item["intent_id"])
            if state and state["day"] != day.session_date.isoformat():
                if not await self.native.previous_session_flat(
                    binding, state, records, observations["ledger"], day, now
                ):
                    raise ValueError("SCREENER_PRIOR_SESSION_EXPOSURE_UNRESOLVED")
                for item in records:
                    if str(item["session_date"]) != day.session_date.isoformat() and item[
                        "state"
                    ] in {"PREPARED", "SUBMITTED"}:
                        await self.store.result(
                            session, item["intent_id"], "SETTLED", {"order": item["order"]}
                        )
                state.clear()
                records = await self.store.intents(
                    binding_id, session, day=day.session_date.isoformat()
                )
                observations = await self.native.observe(binding, records)
                for item in records:
                    item["order"] = observations["orders"].get(item["intent_id"])
            if state:
                ledger = ScreenerPortfolioLedger.restore(state["ledger"])
                reconcile(ledger, records, observations["ledger"])
                state["ledger"] = ledger.snapshot()
                if state["day"] != day.session_date.isoformat() and (
                    ledger.positions or ledger.reservations
                ):
                    raise ValueError("SCREENER_PRIOR_SESSION_EXPOSURE_UNRESOLVED")
            if not state or state["day"] != day.session_date.isoformat():
                state.clear()
                ledger = ScreenerPortfolioLedger(
                    contract.risk.policy(), day.session_date.isoformat()
                )
                state.update(
                    day=day.session_date.isoformat(), ledger=ledger.snapshot(), instances={}
                )
            else:
                ledger = ScreenerPortfolioLedger.restore(state["ledger"])
            for item in records:
                if item["intent_id"] in ledger.terminal_intents and item["state"] in {
                    "PREPARED",
                    "SUBMITTED",
                }:
                    await self.store.result(
                        session, item["intent_id"], "SETTLED", {"order": item["order"]}
                    )
            if not binding["enabled"]:
                return
            if now >= day.session_close:
                state["ledger"] = ledger.snapshot()
                return
            # Existing positions keep their frozen protection even if this
            # definition changes. New selection is held at the changed boundary.
            definition = await self.native.definition(binding["screener_id"])
            if definition["definition_hash"] != binding["definition_hash"]:
                raise ValueError("SCREENER_BOUND_DEFINITION_CHANGED")
            archive = await self.native.candidates(binding, day.session_date)
            if (
                archive.get("archiveVersion") != CANDIDATE_ARCHIVE_VERSION
                or archive.get("screenerId") != binding["screener_id"]
                or archive.get("definitionHash") != binding["definition_hash"]
                or archive.get("sessionDate") != state["day"]
            ):
                raise ValueError("SCREENER_CANDIDATE_SCOPE_CHANGED")
            events = [e for e in archive["events"] if instant(e["availableAt"]) <= now]
            selected = select_candidate_events(
                events=events, session_open=day.session_open, session_close=day.session_close
            )
            enabled_stamp = binding["enabled_at"]
            if enabled_stamp is None:
                raise ValueError("SCREENER_BINDING_AUTHORIZATION_TIME_REQUIRED")
            if isinstance(enabled_stamp, datetime) and enabled_stamp.tzinfo is None:
                enabled_stamp = enabled_stamp.replace(tzinfo=UTC)
            enabled_at = instant(enabled_stamp)
            for selection in selected.selections:
                if selection.selected_at > now or selection.selected_at < enabled_at:
                    continue
                key = selection.instrument_id
                if key not in state["instances"]:
                    pattern = ScreenerPatternState(
                        contract, selection.selected_at, day.session_open, day.session_close
                    )
                    history = await self.native.history(
                        selection.symbol, day, selection.selected_at
                    )
                    for bar in history:
                        pattern.on_closed_bar(bar)
                    expected_opening = min(
                        3, int((selection.selected_at - day.session_open).total_seconds() // 300)
                    )
                    if pattern.atr is None or pattern.opening_bars != expected_opening:
                        raise ValueError("SCREENER_INDICATOR_CONTEXT_INCOMPLETE")
                    state["instances"][key] = dict(
                        symbol=selection.symbol,
                        selectedAt=selection.selected_at.isoformat(),
                        pattern=pattern.snapshot(),
                        contract=json.loads(selection.contract_json),
                    )
            for key, item in state["instances"].items():
                subscriptions.append((key, item["symbol"], state["day"]))
                if fresh is None or fresh[0] != key:
                    continue
                bar = fresh[1]
                if (
                    bar.get("symbol", item["symbol"]) != item["symbol"]
                    or bar.get("timeframe", "5m") != "5m"
                ):
                    raise ValueError("SCREENER_BAR_IDENTITY_CHANGED")
                pattern = ScreenerPatternState.restore(item["pattern"])
                end, start = instant(bar["end"]), instant(bar["start"])
                if pattern.last_end and end <= pattern.last_end:
                    continue
                if (
                    end > now
                    or now - end > timedelta(seconds=30)
                    or end - start != timedelta(minutes=5)
                    or bar.get("is_closed") is not True
                    or not day.session_open <= start < end <= day.session_close
                ):
                    raise ValueError("SCREENER_FRESH_BAR_REQUIRED")
                if pattern.last_end and start != pattern.last_end and start != day.session_open:
                    # Catch up features with real history; never execute a missed
                    # historical proposal or invent a bar across a gap.
                    for previous in await self.native.history(item["symbol"], day, start):
                        if pattern.last_end is None or instant(previous["end"]) > pattern.last_end:
                            pattern.on_closed_bar(previous)
                    if pattern.last_end != start:
                        raise ValueError("SCREENER_BAR_GAP")
                proposal = pattern.on_closed_bar(bar)
                item["pattern"] = pattern.snapshot()
                await self.native.close_failed_pattern(binding, item, pattern, bar, now, day)
                if proposal is None or now >= day.session_close - timedelta(minutes=5):
                    continue
                intent_id = identity(binding_id, state["day"], key, "ENTRY")
                if any(i["intent_id"] == intent_id for i in records):
                    continue
                price, cash, pnl = await self.native.capital(item["symbol"], now=now)
                cost = self.native.cost(item["symbol"], price, amount(proposal["stopPrice"]))
                reservation = ledger.reserve(
                    intent_id=intent_id,
                    instrument_id=key,
                    at=now.isoformat(),
                    entry_price=price,
                    stop_price=proposal["stopPrice"],
                    atr=proposal["atr"],
                    confirmation_close=proposal["confirmationClose"],
                    available_cash=cash,
                    account_net_pnl=pnl,
                    round_trip_cost=cost,
                )
                if not reservation["accepted"]:
                    item["lastDecision"] = reservation
                    continue
                from .screener_execution_protection import build

                protection = build(binding, contract, item["symbol"])
                quantity = reservation["reservation"]["quantity"]
                intent = await self.native.prepare(
                    binding, contract, item, intent_id, quantity, proposal, price, protection, now
                )
                await self.store.prepare(
                    session,
                    identity=intent_id,
                    binding=binding_id,
                    day=state["day"],
                    instrument=key,
                    intent=intent,
                    protection=protection,
                    expires=end + timedelta(seconds=30),
                )
                expires = end + timedelta(seconds=30)
                self.next_check = min(self.next_check, expires) if self.next_check else expires
                self.wake.set()
            state["ledger"] = ledger.snapshot()
        for instrument, symbol, day in subscriptions:
            key = (binding_id, instrument, day)
            for old, task in list(self.listeners.items()):
                if old[:2] == key[:2] and old != key:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    self.listeners.pop(old, None)
            if key not in self.listeners or self.listeners[key].done():
                self.listeners[key] = asyncio.create_task(
                    self.listen(binding_id, instrument, symbol), name="screener-binding-bars"
                )
        await self._dispatch(binding_id)

    async def dispatch(self, binding_id):
        async with self._serial:
            return await self._dispatch(binding_id)

    async def _dispatch(self, binding_id):
        # PREPARED was committed separately, before any external mutation.
        # The same frozen command ID survives a lost reply or process failure.
        async with self.store.locked(binding_id) as (session, binding, _state):
            for item in await self.store.intents(binding_id, session, active_only=True):
                expiry = instant(
                    item["expires_at"].replace(tzinfo=UTC)
                    if isinstance(item["expires_at"], datetime)
                    and item["expires_at"].tzinfo is None
                    else item["expires_at"]
                )
                if expiry > self.clock() and item["state"] in {"PREPARED", "SUBMITTED"}:
                    self.next_check = min(self.next_check, expiry) if self.next_check else expiry
                    self.wake.set()
                if item["state"] == "SUBMITTED" and (
                    not binding["enabled"] or expiry <= self.clock()
                ):
                    await self.native.cancel_unfilled(item["intent_id"])
                if item["state"] != "PREPARED":
                    continue
                retained = await self.native.retained(item["intent_id"])
                if retained is not None:
                    await self.store.result(
                        session, item["intent_id"], "SUBMITTED", {"order": retained}
                    )
                    continue
                if not binding["enabled"] or expiry <= self.clock():
                    await self.store.result(
                        session, item["intent_id"], "EXPIRED", {"reason": "ENTRY_WINDOW_ENDED"}
                    )
                    continue
                definition = await self.native.definition(binding["screener_id"])
                bundle = await self.repo.get_version_bundle(binding["version_id"])
                if (
                    definition["definition_hash"] != binding["definition_hash"]
                    or bundle.normalized_spec.spec_hash != binding["spec_hash"]
                ):
                    await self.store.result(
                        session, item["intent_id"], "REJECTED", {"reason": "BOUND_IDENTITY_CHANGED"}
                    )
                    continue
                result = await self.native.submit(
                    json.loads(item["request_json"]), json.loads(item["protection_json"])
                )
                await self.store.result(
                    session,
                    item["intent_id"],
                    "REJECTED" if result.get("rejected") else "SUBMITTED",
                    result,
                )

    async def listen(self, binding_id, instrument, symbol):
        manager = self.native.spec._redis_manager
        channel = PubSubChannel(manager, heartbeat_interval=0.0)
        from ati_shared_sdk.common.event_consumers import consume_events

        async def handle(payload):
            if not isinstance(payload, dict) or not isinstance(payload.get("bar"), dict):
                return
            bar = payload["bar"]
            if bar.get("is_closed", payload.get("is_closed")) is not True:
                return
            row = {**bar, "is_closed": True}
            if "start" not in row or "end" not in row:
                raise ValueError("SCREENER_BAR_BOUNDARIES_REQUIRED")
            try:
                await self.tick(binding_id, fresh=(instrument, row))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await self.store.error(binding_id, exc)
                LOGGER.exception("Screener fresh bar held", extra={"binding_id": binding_id})

        owner = "screener-binding:" + binding_id + ":" + instrument
        native = self.native

        class ReadyChannel:
            async def listen(self, topic):
                listener = await channel.listen(topic)
                try:
                    await native.subscribe(owner, symbol)
                except BaseException:
                    await listener.aclose()
                    raise
                return listener

        try:
            await consume_events(ReadyChannel(), f"market.bar-{symbol}-5m", handle, logger=LOGGER)
        finally:
            with contextlib.suppress(Exception):
                await self.native.unsubscribe(owner, symbol)
