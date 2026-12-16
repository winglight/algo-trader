"""Own the latest-price subscription shared by manual Copilot plans."""
import asyncio
import logging
from contextlib import suppress
from dataclasses import dataclass, field

from ati_shared_sdk.common.market_data.api import MarketDataSubscriptionStartRequest, MarketDataSubscriptionStopRequest

from src.copilot_service.latest_price import LatestPrice
from .copilot_conditional_state import BAR_STATES, POST_CLOSE_PRICE_AGE, POST_CLOSE_PRICE_SOURCES, latest_price_release

LOGGER = logging.getLogger(__name__)
ADMISSION_PRICE_WAIT_SECONDS = 8


@dataclass
class ContractWatch:
    operations: dict = field(default_factory=dict)
    admission_waiters: set[asyncio.Future[LatestPrice | None]] = field(default_factory=set)
    prices: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=64))
    task: asyncio.Task | None = None


class LiveEntryMonitor:
    def __init__(self, broker, market_client, clock, on_price, on_unavailable):
        self.broker = broker
        self.market_client = market_client
        self.clock = clock
        self.on_price = on_price
        self.on_unavailable = on_unavailable
        self.watches = {}
        self.tasks = set()
        self.closing = False

    def ensure_stream(self, identity):
        watch = self.watches.get(identity)
        if watch is None or watch.task.cancelling():
            previous = watch.task if watch is not None else None
            watch = self.watches[identity] = ContractWatch()
            watch.task = asyncio.create_task(self.read_prices(identity, watch, previous), name="copilot-entry-price")
            self.tasks.add(watch.task)
            watch.task.add_done_callback(self.tasks.discard)
        return watch

    def release_idle(self, watch):
        if not watch.operations and not watch.admission_waiters and watch.task is not asyncio.current_task():
            watch.task.cancel()

    async def price_for_admission(self, identity):
        if self.closing:
            return None
        watch = self.ensure_stream(identity)
        waiter = asyncio.get_running_loop().create_future()
        watch.admission_waiters.add(waiter)
        try:
            return await asyncio.wait_for(waiter, ADMISSION_PRICE_WAIT_SECONDS)
        except TimeoutError:
            return None
        finally:
            watch.admission_waiters.discard(waiter)
            self.release_idle(watch)

    def observe(self, identity, price):
        watch = self.watches.get(identity)
        if watch is None or watch.task.cancelling():
            return
        if watch.prices.full():
            watch.prices.get_nowait()
        watch.prices.put_nowait(price)

    def update(self, receipt):
        plan = receipt.get("conditionalPlan", {})
        if self.closing or plan.get("priceEvidence") not in POST_CLOSE_PRICE_SOURCES:
            return
        contract = plan["contract"]
        identity = plan["symbol"], contract["id"], contract["localSymbol"]
        operation = receipt["operationId"]
        watch = self.watches.get(identity)
        if receipt["status"] in BAR_STATES:
            self.ensure_stream(identity).operations[operation] = receipt
        elif watch is not None:
            watch.operations.pop(operation, None)
            self.release_idle(watch)

    async def read_prices(self, identity, watch, previous):
        symbol, contract_id, local_symbol = identity
        owner = f"copilot-entry:{contract_id}"
        market = None
        subscription_id = symbol
        try:
            if previous is not None:
                await asyncio.shield(asyncio.gather(previous, return_exceptions=True))
            contract = await self.broker.qualify_contract({
                "symbol": symbol, "secType": "FUT", "conId": contract_id, "localSymbol": local_symbol,
            })
            if (contract.get("conId"), contract.get("localSymbol"), contract.get("secType"), contract.get("symbol")) != (
                    contract_id, local_symbol, "FUT", symbol):
                raise ValueError("Copilot latest-price contract identity changed")
            market = await self.market_client()
            subscription = await market.start_subscription(MarketDataSubscriptionStartRequest(
                owner_id=owner, source="copilot", symbol=symbol, sec_type="FUT", local_symbol=local_symbol,
                contract=contract, exchange=contract.get("exchange"), currency=contract.get("currency"),
                enable_dom=False, enable_ticker=False, enable_latest_price=True, bar_use_rth=False,
            ))
            subscription_id = subscription.subscription_id or symbol
            while watch.operations or watch.admission_waiters:
                price = await watch.prices.get()
                for waiter in watch.admission_waiters:
                    if not waiter.done() and price.is_current(self.clock(), POST_CLOSE_PRICE_AGE):
                        waiter.set_result(price)
                for operation, receipt in tuple(watch.operations.items()):
                    now = self.clock()
                    if receipt["status"] != "waiting_entry" or now.timestamp() >= receipt["expiresAt"]:
                        continue
                    reason, _ = latest_price_release(receipt, price, now)
                    if reason not in {"COPILOT_CONDITIONAL_TRADE_STALE", "COPILOT_CONDITIONAL_PRICE_OUTSIDE_BOUNDARY"}:
                        await self.on_price(operation, identity, price)
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.warning("Copilot latest-price subscription unavailable | symbol=%s contract_id=%s",
                           symbol, contract_id, exc_info=True)
            for operation, receipt in tuple(watch.operations.items()):
                if receipt["status"] == "waiting_entry":
                    with suppress(Exception):
                        await self.on_unavailable(operation)
        finally:
            for waiter in watch.admission_waiters:
                if not waiter.done():
                    waiter.set_result(None)
            if market is not None:
                with suppress(Exception):
                    await market.stop_subscription(MarketDataSubscriptionStopRequest(
                        subscription_id=subscription_id, symbol=symbol, owner_id=owner, source="copilot",
                        enable_latest_price=False,
                    ))
            if self.watches.get(identity) is watch:
                self.watches.pop(identity, None)

    async def close(self):
        self.closing = True
        tasks = tuple(self.tasks)
        for task in tasks:
            if not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.watches.clear()
