"""Evaluate automated entries from the Market Data service's existing price publications."""
import asyncio
import logging
from contextlib import suppress
from datetime import timedelta

from ati_shared_sdk.common.service_channels import resolve_market_data_channels
from ati_shared_sdk.redis_client.pubsub import PubSubChannel

from src.copilot_service.latest_price import LatestPrice as CurrentPrice
from .copilot_conditional_state import amount

LOGGER = logging.getLogger(__name__)
CURRENT_PRICE_AGE = timedelta(seconds=15)


def plan_identity(plan):
    return plan["symbol"], plan["contract"]["id"], plan["contract"]["localSymbol"]


def favorable_entry_price(side, price, entry):
    return price <= entry if side == "buy" else price >= entry


def confirms_entry(plan, quote, *, now, armed_at):
    if quote.time.timestamp() < armed_at or not quote.is_current(now, CURRENT_PRICE_AGE):
        return False
    side, trigger = plan["side"], amount(plan["breakoutPrice"])
    if plan["trigger"] == "immediate":
        return favorable_entry_price(side, quote.price, trigger)
    return quote.price > trigger if side == "buy" else quote.price < trigger


class CurrentPriceMonitor:
    def __init__(self, clock, on_entry, on_observation):
        self.clock = clock
        self.on_entry = on_entry
        self.on_observation = on_observation
        self.latest = {}
        self.operations = {}
        self.inflight = {}

    def update(self, receipt):
        if not receipt.get("_provenance", {}).get("automation"):
            return
        plan = receipt["conditionalPlan"]
        identity = plan_identity(plan)
        operation = receipt["operationId"]
        if receipt["status"] != "waiting_price":
            operations = self.operations.get(identity)
            if operations is not None:
                operations.pop(operation, None)
                if not operations:
                    self.operations.pop(identity)
            return
        self.operations.setdefault(identity, {})[operation] = receipt
        if price := self.latest.get(identity):
            self.consider(identity, receipt, price)

    def observe(self, payload):
        if (not isinstance(payload, dict) or payload.get("sec_type") != "FUT"
                or payload.get("status") != "ok" or payload.get("delivery_kind") != "PUSH"
                or payload.get("heartbeat")):
            return
        try:
            symbol, cid, local = (payload[key] for key in ("symbol", "contract_id", "local_symbol"))
            if not isinstance(symbol, str) or not symbol or type(cid) is not int or cid <= 0 or not isinstance(local, str) or not local:
                return
            price = CurrentPrice.from_payload(payload)
        except (ValueError, TypeError, KeyError, ArithmeticError):
            return
        if not self.is_current(price):
            return
        identity = symbol, cid, local
        previous = self.latest.get(identity)
        if previous is not None and price.time < previous.time:
            return
        self.latest[identity] = price
        self.on_observation(identity, previous if previous and self.is_current(previous) else None, price)
        for receipt in self.operations.get(identity, {}).values():
            self.consider(identity, receipt, price)

    def is_current(self, price):
        return price.is_current(self.clock(), CURRENT_PRICE_AGE)

    def execution_quote(self, identity, confirming_quote):
        latest = self.latest.get(identity)
        if latest and latest.time >= confirming_quote.time and self.is_current(latest):
            return latest
        return confirming_quote

    def consider(self, identity, receipt, price):
        operation = receipt["operationId"]
        now = self.clock()
        if (operation not in self.inflight and now.timestamp() < receipt["expiresAt"]
                and confirms_entry(receipt["conditionalPlan"], price, now=now, armed_at=receipt["armedAt"])):
            self.inflight[operation] = asyncio.create_task(self.dispatch(operation, identity, price))

    async def dispatch(self, operation, identity, price):
        try:
            await self.on_entry(operation, identity, price)
        except Exception:
            LOGGER.exception("Copilot price entry processing failed | operation=%s", operation)
        finally:
            self.inflight.pop(operation, None)

    async def close(self):
        pending = tuple(self.inflight.values())
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

    async def listen(self, redis_manager):
        channels = resolve_market_data_channels()
        base = channels["MARKET_DATA_REDIS_CHANNEL_PREFIX"] + channels["MARKET_DATA_REDIS_LATEST_PRICE_CHANNEL"]
        channel = PubSubChannel(redis_manager)
        while True:
            listener = None
            try:
                listener = await channel.listen(f"{base}-*")
                async for payload in listener:
                    self.observe(payload)
                raise ConnectionError("latest price listener ended")
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.warning("Copilot latest price subscription unavailable", exc_info=True)
            finally:
                self.latest.clear()
                if listener is not None:
                    with suppress(Exception):
                        await listener.aclose()
            await asyncio.sleep(1)
