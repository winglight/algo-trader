"""Share the broker's native Last stream among confirmed plans for a contract."""
import asyncio
import logging
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import timedelta

from .copilot_conditional_state import MAX_LIVE_TRADE_AGE, LiveTrade, live_release_price

LOGGER = logging.getLogger(__name__)


@dataclass
class ContractWatch:
    operations: dict = field(default_factory=dict)
    task: asyncio.Task | None = None


class LiveEntryMonitor:
    def __init__(self, broker, clock, on_trade, on_unavailable):
        self.broker = broker
        self.clock = clock
        self.on_trade = on_trade
        self.on_unavailable = on_unavailable
        self.watches = {}
        self.tasks = set()
        self.closing = False

    def update(self, receipt):
        plan = receipt.get("conditionalPlan", {})
        if self.closing or plan.get("priceEvidence") != "live_trade_after_close":
            return
        contract = plan["contract"]
        identity = plan["symbol"], contract["id"], contract["localSymbol"]
        operation = receipt["operationId"]
        watch = self.watches.get(identity)
        if receipt["status"] == "waiting_entry":
            if watch is None:
                watch = self.watches[identity] = ContractWatch()
                watch.task = asyncio.create_task(self._read(identity, watch), name="copilot-live-entry")
                self.tasks.add(watch.task)
                watch.task.add_done_callback(self.tasks.discard)
            watch.operations[operation] = receipt
        elif watch is not None:
            watch.operations.pop(operation, None)
            if not watch.operations:
                self.watches.pop(identity)
                if watch.task is not asyncio.current_task():
                    watch.task.cancel()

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
            last_time = None
            async with aclosing(stream):
                async for payload in stream:
                    try:
                        trade = LiveTrade.from_native(payload)
                    except (ValueError, KeyError, ArithmeticError):
                        continue
                    if (not timedelta(0) <= self.clock() - trade.time <= MAX_LIVE_TRADE_AGE
                            or last_time is not None and trade.time < last_time):
                        continue
                    last_time = trade.time
                    for operation, receipt in tuple(watch.operations.items()):
                        now = self.clock()
                        if now.timestamp() >= receipt["expiresAt"]:
                            continue  # The persisted expiry sweep owns the terminal receipt.
                        reason, _ = live_release_price(receipt, trade, now)
                        if reason not in {"COPILOT_CONDITIONAL_TRADE_STALE", "COPILOT_CONDITIONAL_PRICE_OUTSIDE_BOUNDARY"}:
                            await self.on_trade(operation, identity, trade)
                    if not watch.operations:
                        break
        except asyncio.CancelledError:
            raise
        except Exception as error:
            LOGGER.warning("Copilot native Last stream unavailable (%s)", type(error).__name__)
        finally:
            if self.watches.get(identity) is watch:
                self.watches.pop(identity)
                if not self.closing:
                    for operation in tuple(watch.operations):
                        try:
                            await self.on_unavailable(operation)
                        except Exception as error:
                            LOGGER.warning("Copilot live stream failure receipt unavailable (%s)", type(error).__name__)

    async def close(self):
        self.closing = True
        tasks = tuple(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.watches.clear()
