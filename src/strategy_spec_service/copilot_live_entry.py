"""Share the broker's native Last stream among confirmed plans for a contract."""
import asyncio
import logging
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import timedelta

from src.copilot_entry_protection import TOUCH_REVIEW
from .copilot_conditional_state import LIVE_STATES, MAX_LIVE_TRADE_AGE, TOUCH_STATES, LiveTrade, amount, live_release_price, observe_touch_review

LOGGER = logging.getLogger(__name__)
ADMISSION_TRADE_WAIT_SECONDS = 3


@dataclass
class ContractWatch:
    operations: dict = field(default_factory=dict)
    latest: LiveTrade | None = None
    admission_waiters: set[asyncio.Future[LiveTrade | None]] = field(default_factory=set)
    task: asyncio.Task | None = None


class LiveEntryMonitor:
    def __init__(self, broker, clock, on_trade, on_unavailable):
        self.broker = broker
        self.clock = clock
        self.on_trade = on_trade
        self.on_unavailable = on_unavailable
        self.watches = {}
        self.tasks = set()
        self.observations = set()
        self.on_observation = None
        self.closing = False

    def track(self, identities):
        before, self.observations = self.observations, set(identities)
        for identity in self.observations:
            self.ensure_stream(identity)
        for identity in before - self.observations:
            self.release_idle(identity)

    def ensure_stream(self, identity):
        watch = self.watches.get(identity)
        if watch is None:
            watch = self.watches[identity] = ContractWatch()
            watch.task = asyncio.create_task(self._read(identity, watch), name="copilot-live-entry")
            self.tasks.add(watch.task)
            watch.task.add_done_callback(self.tasks.discard)
        return watch

    def release_idle(self, identity):
        watch = self.watches.get(identity)
        if (watch is not None and not watch.operations and not watch.admission_waiters
                and identity not in self.observations):
            self.watches.pop(identity)
            if watch.task is not asyncio.current_task():
                watch.task.cancel()

    async def trade_for_admission(self, identity):
        """Read a fresh, exact-contract Last even before a plan has an operation."""
        if self.closing:
            return None
        watch = self.ensure_stream(identity)
        latest = watch.latest
        if latest is not None and timedelta(0) <= self.clock() - latest.time <= MAX_LIVE_TRADE_AGE:
            return latest
        waiter = asyncio.get_running_loop().create_future()
        watch.admission_waiters.add(waiter)
        try:
            return await asyncio.wait_for(waiter, ADMISSION_TRADE_WAIT_SECONDS)
        except TimeoutError:
            return None
        finally:
            watch.admission_waiters.discard(waiter)
            self.release_idle(identity)

    def update(self, receipt):
        plan = receipt.get("conditionalPlan", {})
        if self.closing or plan.get("priceEvidence") not in {"live_trade_after_close", TOUCH_REVIEW}:
            return
        contract = plan["contract"]
        identity = plan["symbol"], contract["id"], contract["localSymbol"]
        operation = receipt["operationId"]
        watch = self.watches.get(identity)
        if receipt["status"] in LIVE_STATES:
            self.ensure_stream(identity).operations[operation] = receipt
        elif watch is not None:
            watch.operations.pop(operation, None)
            self.release_idle(identity)

    async def _read(self, identity, watch):
        symbol, contract_id, local_symbol = identity
        try:
            contract = await self.broker.qualify_contract({
                "symbol": symbol, "secType": "FUT", "conId": contract_id, "localSymbol": local_symbol,
            })
            if (contract.get("conId") != contract_id or contract.get("localSymbol") != local_symbol
                    or contract.get("secType") != "FUT" or contract.get("symbol") != symbol):
                raise ValueError("Copilot live trade contract identity changed")
            stream = await self.broker.stream_tick_by_tick_data(contract, tick_type="Last", number_of_ticks=0)
            previous = None
            async with aclosing(stream):
                async for payload in stream:
                    try:
                        trade = LiveTrade.from_native(payload)
                    except (ValueError, KeyError, ArithmeticError):
                        continue
                    if (not timedelta(0) <= self.clock() - trade.time <= MAX_LIVE_TRADE_AGE
                            or previous is not None and trade.time < previous.time):
                        continue
                    watch.latest = trade
                    for waiter in watch.admission_waiters:
                        if not waiter.done():
                            waiter.set_result(trade)
                    if identity in self.observations and self.on_observation is not None:
                        self.on_observation(identity, previous, trade)
                    for operation, receipt in tuple(watch.operations.items()):
                        now = self.clock()
                        if now.timestamp() >= receipt["expiresAt"]:
                            continue  # The persisted expiry sweep owns the terminal receipt.
                        if receipt["status"] in TOUCH_STATES:
                            if observe_touch_review(receipt, trade, now) is not receipt:
                                if await self.on_trade(operation, identity, trade) is False:
                                    # A lost touch or protection update cannot authorize a later release.
                                    watch.operations.pop(operation, None)
                                    await self.on_unavailable(operation)
                            continue
                        if receipt.get("_requireCross"):
                            plan = receipt["conditionalPlan"]
                            from .copilot_automation import crossed
                            rule = dict(price=plan["breakoutPrice"], direction="above" if plan["side"] == "buy" else "below",
                                        condition="cross")
                            rule["price"] = str(amount(plan["breakoutPrice"]) +
                                amount(plan["tickSize"]) * (1 if plan["side"] == "buy" else -1))
                            if not crossed(rule, previous.price if previous else None, trade.price):
                                continue
                        reason, _ = live_release_price(receipt, trade, now)
                        if reason not in {"COPILOT_CONDITIONAL_TRADE_STALE", "COPILOT_CONDITIONAL_PRICE_OUTSIDE_BOUNDARY"}:
                            await self.on_trade(operation, identity, trade)
                    previous = trade
                    if not watch.operations and not watch.admission_waiters and identity not in self.observations:
                        break
        except asyncio.CancelledError:
            raise
        except Exception as error:
            LOGGER.warning("Copilot native Last unavailable | symbol=%s contract_id=%s code=%s",
                           symbol, contract_id, getattr(error, "code", None) or type(error).__name__)
        finally:
            for waiter in watch.admission_waiters:
                if not waiter.done():
                    waiter.set_result(None)
            if self.watches.get(identity) is watch:
                self.watches.pop(identity)
                if not self.closing:
                    for operation in tuple(watch.operations):
                        try:
                            await self.on_unavailable(operation, preserve_review=True)
                        except Exception as error:
                            LOGGER.warning("Copilot live stream failure receipt unavailable (%s)", type(error).__name__)

    async def close(self):
        self.closing = True
        tasks = tuple(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.watches.clear()
