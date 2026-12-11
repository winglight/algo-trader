"""Copilot-owned clocks and observation state. Orders remain native Copilot plans."""
import asyncio
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import hashlib
import json
import logging
from uuid import uuid4

from ati_shared_sdk.common.change_signals import RESYNC_TOPIC
from ati_shared_sdk.common.change_workers import run_change_worker
from ati_shared_sdk.common.copilot.authorization import ProductAuthority
from ati_shared_sdk.common.copilot.contracts import canonical
from ati_shared_sdk.common.session_risk import session_calendar
from ati_shared_sdk.common.pricing_defaults import resolve_min_price_increment
from src.broker_session_calendar import BrokerSessionCalendar
from src.copilot_conditional_events import RUN_CHANGED, automation_run_identity
from src.copilot_entry_protection import TOUCH_REVIEW
from src.copilot_repository import CopilotRepository
from .copilot_automation_contract import REVIEW_GRACE, TASKS, TaskConfig, first_review, review_interval, schedule, windows
from .copilot_conditional import (
    JOURNAL, MAX_FINAL_EVENT_AGE, first_eligible_bar, locked, make_plan, notify,
    read_row, read_source, reject, verify_arming_price,
)
from .copilot_conditional_state import ACTIVE, BAR, MAX_LIVE_TRADE_AGE, cap_allows_trigger, entry_cap, first_target, next_touch_review
from .copilot_plans import SCHEMA, conditional_rollout_enabled, operation_id, owned_plan

LOGGER = logging.getLogger(__name__)
TASK_STATUS_FIELDS = ("status", "nextAt", "decision", "planState", "planExpiresAt")
MONITOR_BLOCKS_ANALYSIS = ACTIVE | {"outcome_unknown"}
SETUP_ENDED_WITHOUT_ENTRY = {"expired", "invalidated", "cancelled"}


def setup_key(plan, *, include_protection=False):
    prices = [plan["breakoutPrice"]]
    if include_protection:
        prices.extend((plan["stopLossPrice"], first_target(plan)))
    return [plan["contract"]["id"], plan["side"], *(str(Decimal(price).normalize()) for price in prices)]


def crossed(watch, previous, current):
    price = Decimal(watch["price"])
    above = watch["direction"] == "above"
    inside = current >= price if above else current <= price
    if watch["condition"] == "touch":
        return inside
    return inside and previous is not None and (previous < price if above else previous > price)


class Automation:
    def __init__(self, trader, broker, ready, *, authority=None, signals=None):
        self.trader, self.broker, self.ready = trader, broker, ready
        self.repo = trader.repository
        self.turns = CopilotRepository(self.repo.session_factory, signals=signals)
        self.signals = signals
        self.waiting_turns = set()
        self.calendar = BrokerSessionCalendar(broker)
        self.authority = authority
        self.active = {}
        self.events = {}
        self.event_sequence = 0
        self.cached_account = None

    async def on_run_changes(self, subjects):
        if subjects is None:
            self.waiting_turns.clear()
            return
        for subject in subjects:
            identity = automation_run_identity(subject)
            if identity is not None:
                self.waiting_turns.discard(identity[0])

    async def listen_run_changes(self):
        self.signals.notify(RESYNC_TOPIC)
        await run_change_worker(self.signals, self.on_run_changes, topics={RUN_CHANGED}, logger=LOGGER)

    async def authorize(self, principal):
        if self.authority is None:
            self.authority = ProductAuthority()
        return await self.authority.authorize(principal, write=True)

    async def account(self, *, cached=False):
        now = datetime.now(UTC).timestamp()
        if cached and self.cached_account and self.cached_account[0] > now:
            return self.cached_account[1]
        summary, manifest = await asyncio.gather(self.broker.get_account_summary(), self.broker.get_manifest())

        def one(values):
            group = {str(value).strip() for value in values if value}
            if len(group) != 1:
                raise reject("COPILOT_ACCOUNT_UNAVAILABLE", 503)
            return group.pop()

        environment = str(manifest.get("environment", "")).upper()
        if environment not in {"PAPER", "LIVE"}:
            raise reject("COPILOT_ACCOUNT_UNAVAILABLE", 503)
        binding = dict(environment=environment, nativeAccount=one(row.account for row in summary),
                    profileId=one(row.value for row in summary if row.tag == "BrokerProfileId"),
                    accountId=one(row.value for row in summary if row.tag == "BrokerAccountId"),
                    adapterId=one(row.value for row in summary if row.tag == "BrokerAdapterId"))
        if binding["adapterId"] != manifest.get("adapter_id"):
            raise reject("COPILOT_ACCOUNT_CHANGED")
        self.cached_account = now + 10, binding
        return binding

    async def instrument(self, config):
        qualified = await self.broker.qualify_contract({"symbol": config.symbol})
        if not qualified.get("conId") or not qualified.get("localSymbol") or qualified.get("symbol") != config.symbol:
            raise reject("COPILOT_CONTRACT_UNAVAILABLE", 503)
        if config.autoExecute and qualified.get("secType") != "FUT":
            raise reject("COPILOT_AUTOMATION_CONTRACT_UNSUPPORTED", 422)
        return qualified

    async def tasks(self, owner):
        return await self.repo.fetch_all(
            "SELECT * FROM copilot_trading_tasks WHERE owner=? AND deleted_at IS NULL ORDER BY id", (owner,))

    async def attach_plan_monitors(self, owner, runs):
        by_operation = {
            operation_id(owner, run["id"], run["tradePlans"][0]["id"]): run
            for run in runs if run.get("tradePlans")
        }
        if not by_operation:
            return
        placeholders = ",".join("?" for _ in by_operation)
        rows = await self.repo.fetch_all(f"""SELECT operation_id,receipt_json FROM {JOURNAL}
            WHERE operation_id IN ({placeholders}) AND owner=?""", (*by_operation, owner))
        for row in rows:
            receipt = json.loads(row["receipt_json"] or "{}")
            if receipt.get("_provenance", {}).get("automation") and receipt.get("status"):
                monitor = {
                    key: receipt[key] for key in ("status", "reason", "expiresAt", "lastBarEnd", "revision", "touchAt", "reviewAt")
                    if key in receipt
                }
                if monitor.get("reason") == "COPILOT_CONDITIONAL_EXPIRED" and not receipt.get("setupConfirmed"):
                    monitor["reason"] = ("COPILOT_CONDITIONAL_RETEST_TIMEOUT" if receipt.get("breakoutBarEnd")
                                         else "COPILOT_AUTOMATION_BREAKOUT_EXPIRED")
                by_operation[row["operation_id"]]["planMonitor"] = monitor

    async def save(self, owner, principal, task_id, payload, expected_account):
        current = await self.account()
        if current["accountId"] != expected_account:
            raise reject("COPILOT_ACCOUNT_CHANGED")
        config = payload.config
        config_json = canonical(config.model_dump())
        if not task_id:
            if payload.revision != 0:
                raise reject("COPILOT_TASK_REVISION_CHANGED")
            task_id = payload.requestId or uuid4().hex
            existing = await self.row(task_id)
            if existing:
                if (existing["owner"] != owner or existing["deleted_at"] is not None or existing["revision"] != 1
                        or existing["binding_json"] != canonical(current) or existing["config_json"] != config_json
                        or bool(existing["enabled"]) != payload.enabled):
                    raise reject("COPILOT_TASK_REVISION_CHANGED")
                return public_task(existing)
            if payload.enabled:
                await self.instrument(config)
            await self.repo.execute("""INSERT INTO copilot_trading_tasks
                (id,owner,principal,revision,enabled,config_json,binding_json,runtime_json)
                VALUES (?,?,?,1,?,?,?,'{}')""", (task_id, owner, principal, payload.enabled, config_json, canonical(current)))
        else:
            if payload.enabled:
                await self.instrument(config)
            saved = await self.repo.execute("""UPDATE copilot_trading_tasks
                SET config_json=?,enabled=?,revision=revision+1
                WHERE id=? AND owner=? AND revision=? AND binding_json=? AND deleted_at IS NULL""",
                (config_json, payload.enabled, task_id, owner, payload.revision, canonical(current)))
            if saved.rowcount != 1:
                raise reject("COPILOT_TASK_REVISION_CHANGED")
        await self.push(principal, task_id)
        return public_task(await self.row(task_id))

    async def row(self, identity):
        return await self.repo.fetch_one("SELECT * FROM copilot_trading_tasks WHERE id=?", (identity,))

    async def toggle(self, row, payload):
        if payload.enabled:
            if await self.account() != json.loads(row["binding_json"]):
                raise reject("COPILOT_ACCOUNT_CHANGED")
            await self.instrument(TaskConfig.model_validate_json(row["config_json"]))
        saved = await self.repo.execute("""UPDATE copilot_trading_tasks SET enabled=?,revision=revision+1
            WHERE id=? AND owner=? AND revision=? AND deleted_at IS NULL""",
            (payload.enabled, row["id"], row["owner"], payload.revision))
        if saved.rowcount != 1:
            raise reject("COPILOT_TASK_REVISION_CHANGED")
        await self.push(row["principal"], row["id"])
        return public_task(await self.row(row["id"]))

    async def delete(self, owner, task_id, revision):
        async with locked(self.repo, "task:" + task_id):
            row = await self.row(task_id)
            if row is None or row["owner"] != owner:
                raise reject("COPILOT_TASK_NOT_FOUND", 404)
            if row["deleted_at"] is None:
                saved = await self.repo.execute("""UPDATE copilot_trading_tasks
                    SET deleted_at=?,enabled=0,revision=revision+1
                    WHERE id=? AND owner=? AND revision=? AND deleted_at IS NULL""",
                    (datetime.now(UTC).timestamp(), task_id, owner, revision))
                if saved.rowcount != 1:
                    raise reject("COPILOT_TASK_REVISION_CHANGED")
        await self.push(row["principal"], task_id)

    async def push(self, principal, identity, **change):
        publisher = self.trader._event_publisher
        if publisher is not None:
            with suppress(Exception):
                from src.copilot_conditional_events import STATUS_TOPIC
                await publisher.publish(STATUS_TOPIC, {
                    "username": principal, "operationId": identity, "automation": True,
                    **(change or {"taskChanged": True}),
                })

    async def update(self, row, runtime):
        text = canonical(runtime)
        if text == row["runtime_json"]:
            return
        previous = json.loads(row["runtime_json"])
        result = await self.repo.execute("""UPDATE copilot_trading_tasks SET runtime_json=?
            WHERE id=? AND revision=? AND runtime_json=?""", (text, row["id"], row["revision"], row["runtime_json"]))
        if result.rowcount:
            row["runtime_json"] = text
            if any(previous.get(key) != runtime.get(key) for key in TASK_STATUS_FIELDS):
                await self.push(row["principal"], row["id"], revision=row["revision"],
                                runtime={key: runtime.get(key) for key in TASK_STATUS_FIELDS})

    async def record_plan_error(self, row, turn_id, code):
        await self.turns.record_automation_plan_error(turn_id, code)
        await self.push(row["principal"], row["id"], runId=turn_id)

    async def pause_analysis_for_monitor(self, row, runtime):
        operation = runtime.get("operation")
        if not operation:
            return False
        from .copilot_conditional import reconcile_standard_outcome
        native = await reconcile_standard_outcome(self.trader, await read_row(self.repo, operation))
        receipt = json.loads(native["receipt_json"]) if native and native.get("receipt_json") else {}
        state = receipt.get("status")
        plan = receipt.get("conditionalPlan")
        blocking = not state or state in MONITOR_BLOCKS_ANALYSIS
        if plan and not blocking:
            setups = runtime.setdefault("setups", [])
            key = setup_key(plan)
            if (plan["trigger"] != "immediate" and state in SETUP_ENDED_WITHOUT_ENTRY
                    and not receipt.get("brokerSubmitted")):
                # Older runs marked the trigger while monitoring. A later review
                # can revisit a setup that ended before submission using different protection.
                if key in setups:
                    setups.remove(key)
                key = setup_key(plan, include_protection=True)
            if key not in setups:
                setups.append(key)
        if runtime.get("turn") and (blocking or (
            runtime.get("planState") in MONITOR_BLOCKS_ANALYSIS and runtime.get("lastStart", 0) >= receipt["armedAt"]
        )):
            # Retain any analysis started by an older scheduler for history only.
            runtime["ignoreTurn"] = runtime["turn"]
        runtime.update(planState=state, planExpiresAt=receipt.get("expiresAt") if state in ACTIVE else None)
        if not blocking:
            return False
        runtime.update(status="monitoring_plan" if state in ACTIVE else "waiting_plan_outcome",
                       nextAt=None, watches=[])
        if plan:
            runtime["decision"] = "IMMEDIATE" if plan["trigger"] == "immediate" else "CONDITIONAL"
        await self.update(row, runtime)
        return True

    async def run(self):
        await self.repo.execute(TASKS)
        await self.repo.execute("ALTER TABLE copilot_trading_tasks ADD COLUMN IF NOT EXISTS deleted_at DOUBLE NULL")
        await self.repo.execute(SCHEMA)
        try:
            while True:
                try:
                    rows = await self.repo.fetch_all("""SELECT * FROM copilot_trading_tasks
                        WHERE enabled=1 OR (runtime_json<>'{}' AND
                            (COALESCE(JSON_UNQUOTE(JSON_EXTRACT(runtime_json,'$.status')),'')<>'paused'
                             OR JSON_EXTRACT(runtime_json,'$.revision')<>revision))""")
                    self.active = {key: task for key, task in self.active.items() if not task.done()}
                    wanted = set()
                    current_contracts = set()
                    for row in rows:
                        identity = row["id"]
                        task = self.active.get(identity)
                        if task is None or task.done():
                            self.active[identity] = asyncio.create_task(self.process(row))
                        runtime = json.loads(row["runtime_json"])
                        if row["enabled"] and runtime.get("revision") == row["revision"] and runtime.get("contract"):
                            contract = runtime["contract"]
                            current_contracts.add(contract["conId"])
                            needs_ticks = contract["secType"] == "FUT" or any(
                                watch["source"] == "last" for watch in runtime.get("watches", []))
                            if needs_ticks and runtime.get("windowEnd", 0) > datetime.now(UTC).timestamp():
                                wanted.add((contract["symbol"], contract["conId"], contract["localSymbol"]))
                    self.events = {key: value for key, value in self.events.items() if key[0] in current_contracts}
                    self.trader.copilot_live_entry.track(wanted)
                except Exception as exc:
                    LOGGER.warning("Copilot automation scheduler unavailable (%s)", type(exc).__name__)
                await asyncio.sleep(1 - datetime.now(UTC).microsecond / 1_000_000)
        finally:
            pending = list(self.active.values())
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    def observed_trade(self, identity, previous, trade):
        _, contract_id, local = identity
        if previous is None:
            self.events.pop((contract_id, "last"), None)
        self.add_event(contract_id, "last", trade.time, previous.price if previous else None, trade.price, local)

    def add_event(self, cid, kind, when, previous, price, local_symbol, subscription=None):
        # Keep the full crossing order for a short freshness horizon. If the
        # bounded window overruns, discard it and establish a new baseline.
        key = cid, kind
        events = self.events.setdefault(key, [])
        if len(events) >= 2048:
            events.clear()
            previous = None
        self.event_sequence += 1
        events.append((when, previous, price, local_symbol, subscription, self.event_sequence))
        cutoff = when - timedelta(seconds=6 if kind == "last" else 65)
        while events and events[0][0] < cutoff:
            events.pop(0)

    async def bar(self, bar):
        key = bar.contract_id, "close"
        prior = self.events.get(key, [])
        if prior and bar.end <= prior[-1][0]:
            return
        previous = prior[-1][2] if prior and bar.end - prior[-1][0] == timedelta(minutes=5) else None
        self.add_event(bar.contract_id, "close", bar.end, previous, bar.close, bar.local_symbol, bar.subscription_id)

    async def process(self, row):
        try:
            async with locked(self.repo, 'task:' + row["id"], require=False) as acquired:
                if acquired:
                    await self.advance(await self.row(row["id"]))
        except Exception as exc:
            from fastapi import HTTPException
            detail = exc.detail if isinstance(exc, HTTPException) else None
            code = detail.get("code") if isinstance(detail, dict) else "COPILOT_TASK_UNAVAILABLE"
            runtime = json.loads(row["runtime_json"])
            runtime["status"] = code
            with suppress(Exception):
                await self.update(row, runtime)
            LOGGER.debug("Copilot task unavailable (%s)", type(exc).__name__)

    async def advance(self, row):
        now = datetime.now(UTC)
        runtime = json.loads(row["runtime_json"])
        if runtime.get("revision") != row["revision"] or not row["enabled"]:
            if runtime.get("status") != "paused" or runtime.get("revision") != row["revision"]:
                await self.cleanup(row, runtime, now)
                runtime = dict(revision=row["revision"], status="waiting_session" if row["enabled"] else "paused")
                await self.update(row, runtime)
        if not row["enabled"]:
            return
        config = TaskConfig.model_validate_json(row["config_json"])
        if await self.account(cached=True) != json.loads(row["binding_json"]):
            raise reject("COPILOT_ACCOUNT_CHANGED")
        identity = await self.authorize(row["principal"])
        if identity["owner"] != row["owner"]:
            raise reject("COPILOT_AUTHORIZATION_CHANGED", 403)
        refresh_at = runtime.get("qualifyAt", 0)
        if now.timestamp() >= refresh_at:
            contract = await self.instrument(config)
            if runtime.get("contract", {}).get("conId") != contract["conId"]:
                await self.cleanup(row, runtime, now)
                runtime = dict(revision=row["revision"])
            runtime.update(contract=contract, qualifyAt=now.timestamp()+60)
        contract = runtime["contract"]
        rows = await self.calendar({"metadata": {"sessionCalendarSources": [
            dict(symbol=config.symbol, session=config.session, contractIdentity=contract),
        ]}}, config.symbol, now)
        now = datetime.now(UTC)
        periods = list(windows(config, session_calendar(rows, symbol=config.symbol)))
        opened = next((window for window in periods if window.start <= now < window.end), None)
        if not opened:
            await self.cleanup(row, runtime, now)
            future = min((slot for window in periods if window.start > now
                          and (slot := first_review(config, window)) is not None), default=None)
            await self.update(row, dict(revision=row["revision"], status="waiting_session",
                                        nextAt=future.timestamp() if future else None,
                                        contract=contract, qualifyAt=runtime["qualifyAt"]))
            return
        start, end = opened.start, opened.end
        runtime["windowEnd"] = end.timestamp()
        if await self.pause_analysis_for_monitor(row, runtime):
            return
        turn_id = runtime.get("turn")
        if turn_id:
            if turn_id in self.waiting_turns:
                await self.update(row, runtime)
                return
            # Mark before reading so a commit arriving during the read still wakes this task.
            if self.signals is not None:
                self.waiting_turns.add(turn_id)
            try:
                turn = await self.repo.fetch_one("SELECT * FROM copilot_turns WHERE id=?", (turn_id,))
            except Exception:
                self.waiting_turns.discard(turn_id)
                raise
            if turn and turn["state"] in {"queued", "running"}:
                runtime.update(status="analyzing", nextAt=None)
                await self.update(row, runtime)
                return
            self.waiting_turns.discard(turn_id)
            runtime["turn"] = None
            ignored = runtime.pop("ignoreTurn", None)
            if turn and turn["id"] == ignored:
                if turn["state"] == "completed" and json.loads(turn["result_json"]).get("tradePlans"):
                    await self.record_plan_error(row, turn["id"], "COPILOT_AUTOMATION_MONITOR_ACTIVE")
            elif turn and turn["state"] == "completed":
                result = json.loads(turn["result_json"])
                provenance = json.loads(turn["input_json"])["_automation"]
                if provenance["revision"] != row["revision"] or provenance["contractId"] != contract["conId"]:
                    await self.update(row, runtime)
                    return
                runtime["decision"] = result.get("recommendation")
                runtime["reason"] = result.get("answer", "")[:240]
                runtime["watches"] = [watch for watch in result.get("watches", [])
                                      if (watch["source"] != "close" or config.timeframe == "5m")
                                      and provenance["deadline"] > now.timestamp()]
                signatures = {canonical({key: value for key, value in watch.items() if key != "until"})
                              for watch in runtime["watches"]}
                runtime["latchedWatches"] = sorted(signatures.intersection(runtime.get("latchedWatches", [])))
                runtime["watchFrom"] = now.timestamp()
                if config.autoExecute and result.get("tradePlans"):
                    try:
                        operation = await self.arm(row, identity, config, contract, turn, result, now, end, runtime, window=opened)
                    except Exception as exc:
                        from fastapi import HTTPException
                        detail = exc.detail if isinstance(exc, HTTPException) else {}
                        runtime["reason"] = detail.get("code", "COPILOT_PLAN_NOT_ARMED") if isinstance(detail, dict) else "COPILOT_PLAN_NOT_ARMED"
                        await self.record_plan_error(row, turn["id"], runtime["reason"])
                        operation = None
                    if operation:
                        if operation not in runtime.get("operations", []):
                            runtime["operations"] = [*runtime.get("operations", []), operation]
                        runtime["operation"] = operation
                        if await self.pause_analysis_for_monitor(row, runtime):
                            return
            elif turn:
                runtime["reason"] = turn["error_code"]
        cause, slot, upcoming = schedule(config, opened, now, runtime)
        event = self.match(runtime, contract, now)
        if config.mode == "scheduled":
            event = None
        elif event:
            cause = event["cause"]
            slot = None
        runtime.update(status="observing", nextAt=upcoming.timestamp() if upcoming else None)
        if cause:
            await self.launch(row, identity, config, runtime, end, start, cause, event, slot=slot)
        await self.update(row, runtime)

    def match(self, runtime, contract, now):
        latched = set(runtime.get("latchedWatches", []))
        watches = [watch for watch in runtime.get("watches", []) if watch["until"] > now.timestamp()]
        events = [(wire, source) for source in {watch["source"] for watch in watches}
                  for wire in self.events.get((contract["conId"], source), [])]
        for (stamp, previous, price, local, stream, _), source in sorted(events, key=lambda row: row[0][-1]):
            freshness = MAX_LIVE_TRADE_AGE if source == "last" else MAX_FINAL_EVENT_AGE
            if (stamp.timestamp() <= runtime.get("watchFrom", 0) or local != contract["localSymbol"]
                    or not timedelta(0) <= now - stamp <= freshness
                    or source == "close" and stream != runtime.get("barSource")):
                continue
            for watch in watches:
                if watch["source"] != source:
                    continue
                signature = canonical({key: value for key, value in watch.items() if key != "until"})
                threshold = watch["invalidation"]
                above = watch["direction"] == "above"
                invalidated = threshold is not None and (price <= Decimal(threshold) if above else price >= Decimal(threshold))
                at_trigger = price >= Decimal(watch["price"]) if above else price <= Decimal(watch["price"])
                if not at_trigger and not invalidated:
                    latched.discard(signature)
                elif signature not in latched and (invalidated or crossed(watch, previous, price)):
                    latched.add(signature)
                    runtime["latchedWatches"] = sorted(latched)
                    return dict(cause="watch_invalidated" if invalidated else "watch_hit", price=str(price),
                                observedAt=stamp.isoformat(), condition=watch, contractId=contract["conId"])
        runtime["latchedWatches"] = sorted(latched)
        return None

    async def launch(self, row, identity, config, runtime, end, start, cause, event, *, slot):
        try:
            market = await self.trader._ensure_market_data_client()
            if runtime.get("subscribedTo") != runtime["contract"]["conId"]:
                from ati_shared_sdk.common.market_data.api import MarketDataSubscriptionStartRequest
                contract = runtime["contract"]
                subscription = await market.start_subscription(MarketDataSubscriptionStartRequest(
                    owner_id="copilot-task:" + row["id"], source="copilot",
                    symbol=config.symbol, sec_type=contract["secType"], exchange=contract.get("exchange"),
                    currency=contract.get("currency"), local_symbol=contract["localSymbol"], contract=contract,
                    enable_dom=False, enable_ticker=False,
                    enable_bars=True, enable_latest_price=True, bar_timeframe=config.timeframe,
                    bar_size=config.timeframe, bar_use_rth=False,
                ))
                runtime["subscribedTo"] = contract["conId"]
                runtime["marketSubscription"] = subscription.subscription_id
            if config.timeframe == "5m":
                rows = await market.list_subscriptions(include_historical=False, symbols=[config.symbol],
                                                       streams=["bars"], cache_ttl_seconds=0.0)
                cid, local, stream = read_source(rows, config.symbol)
                if (cid, local) == (runtime["contract"]["conId"], runtime["contract"]["localSymbol"]):
                    runtime["barSource"] = stream
        except Exception:
            runtime.pop("barSource", None)
        parent = await self.turns.resolve(identity["owner"], dict(domain="chart", instrument=config.symbol,
                                          timeframe=config.timeframe, automationTask=row["id"]))
        if parent["activeTurn"]:
            runtime["turn"] = parent["activeTurn"]
            return
        now = datetime.now(UTC)
        if now >= end or (slot is not None and not slot <= now < slot + REVIEW_GRACE):
            return
        if slot is not None:
            trigger = ["scheduled", slot.isoformat()]
        else:
            trigger = [start.isoformat(), cause, canonical(event) if event else str(runtime.get("lastStart", 0))]
        request_id = "auto:" + hashlib.sha256(canonical(
            [row["id"], row["revision"], *trigger]).encode()).hexdigest()
        scope = json.loads(row["binding_json"])
        receipt = await self.turns.begin(identity["owner"], parent["id"], request_id, dict(
            feature="chat", text=config.prompt, _principal=row["principal"], _principalRoles=["admin"],
            _authorizationRevision=identity["revision"], _productBinding=identity["binding"],
            _automation=dict(taskId=row["id"], revision=row["revision"], cause=cause, event=event,
                             **({"scheduledAt": slot.timestamp()} if slot is not None else {}),
                             deadline=min(end.timestamp(), now.timestamp()+45), configuration=config.model_dump(),
                             contractId=runtime["contract"]["conId"], accountId=scope["accountId"],
                             environment=scope["environment"])))
        runtime.update(turn=receipt["id"], lastStart=now.timestamp(), watches=[], status="analyzing")

    async def arm(self, row, identity, config, contract, turn, result, now, end, runtime, *, window=None):
        if runtime.get("planState") in MONITOR_BLOCKS_ANALYSIS:
            raise reject("COPILOT_AUTOMATION_MONITOR_ACTIVE")
        plan_id = result["tradePlans"][0]["id"]
        operation = operation_id(identity["owner"], turn["id"], plan_id)
        # The native row can commit before the task runtime is updated.
        if await read_row(self.repo, operation):
            return operation
        origin = json.loads(turn["input_json"])["_automation"]
        if origin["deadline"] <= now.timestamp():
            raise reject("COPILOT_AUTOMATION_PLAN_TOO_LATE")
        if not conditional_rollout_enabled(self.trader):
            raise reject("COPILOT_CONDITIONAL_ROLLOUT_DISABLED", 503)
        if not self.ready.is_set() or await self.account() != json.loads(row["binding_json"]):
            raise reject("COPILOT_ACCOUNT_OR_DATA_UNAVAILABLE")
        evidence, provenance = await owned_plan(self.repo, identity["owner"], turn["id"], plan_id)
        if evidence["symbol"] != config.symbol or evidence["timeframe"] != config.timeframe:
            raise reject("COPILOT_PLAN_SCOPE_CHANGED")
        snapshot = await self.turns.context(identity["owner"], turn["id"])
        for part in snapshot.get("parts", []):
            if part.get("kind") not in {"market.price", "market.bars", "market.current_bar"}:
                continue
            data = part.get("data") or {}
            source_contract = data.get("contractId", data.get("contract_id"))
            if source_contract is not None and str(source_contract) != str(contract["conId"]):
                raise reject("COPILOT_CONTRACT_CHANGED")
        immediate = evidence["trigger"] == "immediate"
        touch_review = result.get("automaticRelease") == TOUCH_REVIEW and not immediate and evidence["side"] == "sell"
        if immediate:
            plan = dict(symbol=config.symbol, timeframe=config.timeframe, side=evidence["side"],
                        trigger="immediate", breakoutPrice=evidence["entryPrice"],
                        entryPriceBoundary=evidence["entryPrice"], stopLossPrice=evidence["stopLossPrice"],
                        takeProfitPrice=evidence["takeProfitPrices"][0], targetIndex=0,
                        tickSize=str(resolve_min_price_increment(config.symbol, "FUT")),
                        contract=dict(id=contract["conId"], localSymbol=contract["localSymbol"]))
            entry_cap(plan)
        else:
            plan = await make_plan(self.trader, evidence, now)
            if not cap_allows_trigger(plan):
                raise reject("COPILOT_CONDITIONAL_ENTRY_CAP_REQUIRES_REVIEW")
        if (plan["contract"]["id"], plan["contract"]["localSymbol"]) != (contract["conId"], contract["localSymbol"]):
            raise reject("COPILOT_CONTRACT_CHANGED")
        # A submitted trigger or the same failed protection is already accounted for.
        previous = runtime.get("setups", [])
        if setup_key(plan) in previous or setup_key(plan, include_protection=True) in previous:
            raise reject("COPILOT_AUTOMATION_SETUP_ALREADY_MONITORED")
        if not immediate:
            await verify_arming_price(self.trader, plan)
        armed = datetime.now(UTC)
        if armed.timestamp() >= min(origin["deadline"], end.timestamp()):
            raise reject("COPILOT_AUTOMATION_PLAN_TOO_LATE")
        first_start = first_eligible_bar(armed)
        deadline = min(end.timestamp(), (first_start + timedelta(minutes=30)).timestamp())
        last = result.get("automaticRelease") == "last"
        review_policy = {}
        if immediate:
            deadline = min(deadline, armed.timestamp() + 10)
        elif touch_review:
            from src.copilot_service.conditional_advice import atr_risk_distance
            from .copilot_conditional_state import amount
            first = first_review(config, window) if window is not None else None
            interval = review_interval(config).total_seconds()
            if first is None or next_touch_review(first.timestamp(), interval, armed.timestamp()) >= deadline:
                raise reject("COPILOT_CONDITIONAL_TOUCH_REVIEW_EXPIRED")
            if not plan.get("minimumGrossRewardRisk") or not evidence.get("atr"):
                raise reject("COPILOT_CONDITIONAL_PRICE_BOUNDARY_UNAVAILABLE")
            distance = atr_risk_distance(amount(evidence["atr"]), amount(plan["tickSize"]))
            plan.update(priceEvidence=TOUCH_REVIEW, fillRiskDistance=str(distance), fillAtr=evidence["atr"])
            review_policy = dict(reviewAnchorAt=first.timestamp(), reviewIntervalSeconds=interval)
        elif not last:
            bars = 2 if plan["trigger"] == "close_break_retest" else 1
            if (first_start + bars * BAR).timestamp() >= deadline:
                raise reject("COPILOT_CONDITIONAL_EXPIRY_TOO_SOON")
        if immediate or last:
            plan["priceEvidence"] = "live_trade_after_close"
        plan["quantity"] = config.quantity
        provenance["automation"] = origin
        provenance["executionAccount"] = json.loads(row["binding_json"])
        status = "waiting_touch" if touch_review else "waiting_entry" if last or immediate else "waiting_breakout"
        receipt = dict(status=status, executionMode="conditional",
            operationId=operation, dispatchMode="standard", brokerSubmitted=False, barsWaited=0, revision=1,
            conditionalPlan=plan, armedAt=armed.timestamp(), expiresAt=deadline,
            firstEligibleBarStart=first_start.isoformat(), setupConfirmed=last or immediate,
            liveEntrySince=armed.isoformat(), _username=row["principal"], _provenance=provenance,
            _requireCross=last, **review_policy)
        encoded = canonical(receipt)
        live_row = await self.row(row["id"])
        if not live_row["enabled"] or live_row["revision"] != row["revision"]:
            raise reject("COPILOT_TASK_AUTHORIZATION_CHANGED")
        await self.repo.execute(f"""INSERT IGNORE INTO {JOURNAL}
            (operation_id,owner,turn_id,plan_id,request_hash,request_json,armed_at,expires_at,state,receipt_json,created_at)
            VALUES (?,?,?,?,?,?,?,?,'conditional',?,?)""",
            (operation, identity["owner"], turn["id"], plan_id, operation, "{}", armed.timestamp(), deadline, encoded, armed.timestamp()))
        await notify(self.trader, receipt)
        return operation

    async def authorize_entry(self, provenance, plan):
        reference = provenance["automation"]
        row = await self.row(reference["taskId"])
        if not row or not row["enabled"] or row["revision"] != reference["revision"]:
            raise reject("COPILOT_TASK_AUTHORIZATION_CHANGED")
        identity = await self.authorize(row["principal"])
        if identity["owner"] != row["owner"]:
            raise reject("COPILOT_TASK_AUTHORIZATION_CHANGED")
        scope = provenance["executionAccount"]
        config = TaskConfig.model_validate_json(row["config_json"])
        if not config.autoExecute or scope != json.loads(row["binding_json"]):
            raise reject("COPILOT_TASK_AUTHORIZATION_CHANGED")
        contract = json.loads(row["runtime_json"]).get("contract", {})
        if not self.ready.is_set() or (contract.get("conId"), contract.get("localSymbol")) != (
                plan["contract"]["id"], plan["contract"]["localSymbol"]):
            raise reject("COPILOT_ACCOUNT_OR_CONTRACT_CHANGED")

    async def cleanup(self, row, runtime, now):
        operations = set(runtime.get("operations", []))
        if runtime.get("turn"):
            self.waiting_turns.discard(runtime["turn"])
            retained = await self.repo.fetch_all(f"""SELECT operation_id FROM {JOURNAL} WHERE turn_id=? AND
                JSON_UNQUOTE(JSON_EXTRACT(receipt_json,'$._provenance.automation.taskId'))=?""",
                (runtime["turn"], row["id"]))
            operations.update(item["operation_id"] for item in retained)
        for operation in operations:
            async with locked(self.repo, operation, require=False) as acquired:
                if not acquired:
                    raise reject("COPILOT_TASK_CLEANUP_PENDING")
                native = await read_row(self.repo, operation)
                if not native:
                    continue
                receipt = json.loads(native["receipt_json"]) if native.get("receipt_json") else {}
                if receipt.get("status") in ACTIVE:
                    from .copilot_conditional import persist
                    receipt.update(status="cancelled", reason="COPILOT_TASK_WINDOW_CLOSED", revision=receipt["revision"]+1)
                    await persist(self.repo, receipt)
                    await notify(self.trader, receipt)
                if receipt.get("status") in {"submitted", "outcome_unknown"}:
                    if await self.account() != json.loads(row["binding_json"]):
                        raise reject("COPILOT_TASK_CLEANUP_PENDING")
                    orders = await self.trader._orders_client.list_orders({"command_id": f"copilot-plan:{operation}", "page_size": 2})
                    if not orders.items and receipt["status"] == "outcome_unknown":
                        raise reject("COPILOT_TASK_CLEANUP_PENDING")
                    for order in orders.items:
                        if order.status in {"PendingSubmit", "PreSubmitted", "Submitted", "PartiallyFilled"}:
                            await self.trader._orders_client.cancel_order(order.id, reason="Copilot task window closed")
        if runtime.get("marketSubscription"):
            market = await self.trader._ensure_market_data_client()
            if market is not None:
                await market.stop_subscription(runtime["marketSubscription"], owner_id="copilot-task:" + row["id"],
                                               source="copilot", symbol=runtime["contract"]["symbol"])


def public_task(row):
    binding = json.loads(row["binding_json"])
    runtime = json.loads(row["runtime_json"])
    enabled = bool(row["enabled"])
    if runtime.get("revision") != row["revision"]:
        runtime = {}
    if not enabled or runtime.get("status") in (None, "paused"):
        runtime["status"] = "waiting_session" if enabled else "paused"
    return dict(id=row["id"], revision=row["revision"], enabled=enabled,
                config=json.loads(row["config_json"]), accountId=binding["accountId"],
                environment=binding["environment"],
                **{key: runtime.get(key) for key in (*TASK_STATUS_FIELDS, "reason", "watches")})
