"""Native market, Risk and Orders adapters for the dedicated binding owner."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
from zoneinfo import ZoneInfo

from ati_shared_sdk.common.schemas import OrderIntent
from ati_shared_sdk.common.risk_api import OrderEvaluationRequest
from ati_shared_sdk.common.execution_templates import (
    resolve_fee_profile,
    FeeFill,
    calculate_fill_fees,
)
from ati_shared_sdk.common.screener_trading import amount, instant
from .screener_execution import identity, integer


class NativeScreenerExecution:
    def __init__(self, spec, screeners, broker, *, fee_profile_id, calendar):
        self.spec, self.screeners, self.broker = spec, screeners, broker
        self.fees = resolve_fee_profile(fee_profile_id)
        self.calendar = calendar
        self.subscriptions = {}
        if self.fees.currency != "USD":
            raise ValueError("SCREENER_USD_FEE_PROFILE_REQUIRED")

    async def definition(self, screener):
        return await self.screeners.get_definition(screener)

    async def candidates(self, binding, day):
        response = await self.screeners.request(
            "GET",
            f"/screeners/definitions/{binding['screener_id']}/report-candidates",
            params={"definitionHash": binding["definition_hash"], "sessionDate": day.isoformat()},
        )
        return response.json()

    async def retained(self, key):
        page = await self.spec._orders_client.list_orders({"command_id": key, "page_size": 2})
        if len(page.items) > 1:
            raise ValueError("SCREENER_NATIVE_INTENT_AMBIGUOUS")
        return page.items[0].model_dump(mode="json") if page.items else None

    async def observe(self, binding, intents):
        ledger = await self.spec._orders_client.get_performance_ledger()
        owner = "screener-binding:" + binding["binding_id"]
        snapshot = ledger.snapshot(owners={owner})
        if snapshot["quality"]["status"] != "COMPLETE":
            raise ValueError("SCREENER_NATIVE_FILL_EVIDENCE_INCOMPLETE")
        orders = {}
        for item in intents:
            result = await self.retained(item["intent_id"])
            if result is not None:
                orders[item["intent_id"]] = result
        return {"ledger": snapshot, "orders": orders}

    async def previous_session_flat(self, binding, state, records, ledger, day, now):
        owner = "screener-binding:" + binding["binding_id"]
        for item in state.get("instances", {}).values():
            packet = await self.spec._orders_client.get_current_strategy_positions(item["symbol"])
            if packet.get("schemaVersion") != "strategy-positions.v1":
                raise ValueError("SCREENER_POSITION_OWNERSHIP_UNAVAILABLE")
            if any(p["ownerId"] == owner for p in packet["positions"]):
                return False
        for row in records:
            order = row.get("order")
            if order is None:
                if row["state"] in {"PREPARED", "SUBMITTED"}:
                    return False
                continue
            if str(order["status"]).lower() not in {
                "filled",
                "cancelled",
                "canceled",
                "rejected",
                "inactive",
                "failed",
                "apicancelled",
            }:
                return False
            opened = [
                e
                for e in ledger["events"]
                if not e.get("entryId") and str(e["orderId"]) == str(order["id"])
            ]
            if sum((amount(e["qty"]) for e in opened), amount(0)) != amount(
                order.get("filled_quantity") or 0
            ):
                return False
            for entry in opened:
                closed = [e for e in ledger["events"] if e.get("entryId") == entry["id"]]
                if sum((amount(e["qty"]) for e in closed), amount(0)) != amount(entry["qty"]):
                    return False
                if any(
                    instant(e["at"]).astimezone(ZoneInfo("America/New_York")).date()
                    >= day.session_date
                    for e in closed
                ):
                    raise ValueError("SCREENER_PRIOR_SESSION_CLOSE_RECONCILIATION_REQUIRED")
        return True

    async def capital(self, symbol, *, now=None):
        market = await self.spec._ensure_market_data_client()
        quote = await market.fetch_latest_ticker(symbol)
        now = now or datetime.now(UTC)
        if quote.symbol != symbol or quote.status != "ok" or quote.timestamp is None:
            raise ValueError("SCREENER_EXECUTABLE_QUOTE_MISSING")
        age = now - instant(quote.timestamp)
        if age < timedelta(0) or age > timedelta(seconds=10):
            raise ValueError("SCREENER_EXECUTABLE_QUOTE_STALE")
        if quote.ask is None:
            raise ValueError("SCREENER_EXECUTABLE_QUOTE_MISSING")
        price = amount(quote.ask)
        if price <= 0:
            raise ValueError("SCREENER_EXECUTABLE_QUOTE_MISSING")
        rows = await self.broker.get_account_summary()
        available = [row for row in rows if row.tag == "AvailableFunds" and row.currency == "USD"]
        if len(available) != 1:
            raise ValueError("SCREENER_NATIVE_AVAILABLE_FUNDS_UNAVAILABLE")
        pnl = await self.broker.get_account_pnl()
        raw = pnl.get("dailyPnL", pnl.get("daily_pnl")) if isinstance(pnl, dict) else None
        if raw is None:
            raise ValueError("SCREENER_NATIVE_DAILY_PNL_UNAVAILABLE")
        return price, amount(available[0].value), amount(raw)

    def cost(self, symbol, entry, stop):
        def estimate(quantity):
            return sum(
                (
                    calculate_fill_fees(
                        self.fees,
                        FeeFill(
                            product=symbol,
                            assetClass="STK",
                            side=side,
                            quantity=quantity,
                            price=price,
                        ),
                    ).total
                    for side, price in [("buy", entry), ("sell", stop)]
                ),
                Decimal(0),
            )

        return estimate

    async def history(self, symbol, day, until):
        # Fifteen preceding real RTH bars seed ATR; the entire current RTH
        # prefix establishes VWAP/ORB. Never substitute future full-day data.
        previous = day.session_date - timedelta(days=1)
        while True:
            prior = await self.calendar.session(previous)
            if not prior.closed:
                break
            previous -= timedelta(days=1)
        start = prior.session_close - timedelta(minutes=75)
        market = await self.spec._ensure_market_data_client()
        payload = await market.fetch_historical(
            symbol=symbol, timeframe="5m", start=start, end=until, schedule_backfill=True
        )
        if (
            payload.symbol != symbol
            or payload.timeframe != "5m"
            or payload.count != len(payload.items)
        ):
            raise ValueError("SCREENER_HISTORY_IDENTITY_MISMATCH")
        rows = {}
        for bar in payload.items:
            if bar.start is None or bar.end is None:
                raise ValueError("SCREENER_HISTORY_BOUNDARIES_REQUIRED")
            left, right = instant(bar.start), instant(bar.end)
            if not (
                start <= left < right <= prior.session_close
                or day.session_open <= left < right <= until
            ):
                continue
            if (
                right - left != timedelta(minutes=5)
                or bar.is_closed is False
                or instant(bar.timestamp) not in {left, right}
            ):
                raise ValueError("SCREENER_HISTORY_BOUNDARIES_INVALID")
            row = {key: getattr(bar, key) for key in ("open", "high", "low", "close", "volume")}
            row.update(start=left.isoformat(), end=right.isoformat(), is_closed=True)
            if left in rows and rows[left] != row:
                raise ValueError("SCREENER_HISTORY_CONFLICT")
            rows[left] = row
        expected = []
        for begin, end in ((start, prior.session_close), (day.session_open, until)):
            cursor = begin
            while cursor + timedelta(minutes=5) <= end:
                expected.append(cursor)
                cursor += timedelta(minutes=5)
        if set(rows) != set(expected):
            raise ValueError("SCREENER_HISTORY_GAP")
        return [rows[key] for key in sorted(rows)]

    async def prepare(
        self, binding, contract, item, key, quantity, proposal, price, protection, now
    ):
        symbol = item["symbol"]
        terms = item["contract"]
        if (
            terms.get("secType") != "STK"
            or terms.get("currency") != "USD"
            or terms.get("symbol") != symbol
        ):
            raise ValueError("SCREENER_SELECTED_INSTRUMENT_INVALID")
        qualified = await self.spec._resolve_strategy_runtime_contract_identity(symbol=symbol)
        if not terms.get("conId") or str(qualified.get("contract_id")) != str(terms["conId"]):
            raise ValueError("SCREENER_SELECTED_INSTRUMENT_CHANGED")
        protection["metadata"].update(
            exitMarketSessions={symbol: "RTH"},
            sessionCalendarStatus="broker_required",
            sessionCalendarSources=[
                {
                    "subscriptionId": key,
                    "symbol": symbol,
                    "session": "RTH",
                    "contractIdentity": {
                        "symbol": symbol,
                        "contractId": terms["conId"],
                        "secType": "STK",
                        "currency": "USD",
                    },
                }
            ],
        )
        # Hash all effective protection metadata, including the qualified calendar source.
        import hashlib

        protection.pop("specHash", None)
        protection["specHash"] = hashlib.sha256(
            json.dumps(protection, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        stop = amount(proposal["stopPrice"])
        target = amount(price) + (amount(price) - stop) * contract.parameters.target_r
        signal = dict(
            symbol=symbol,
            side="buy",
            entryPrice=float(price),
            timestamp=now.isoformat(),
            atr=proposal["atr"],
            referenceLevels={"screenerStop": float(stop), "screenerTarget": float(target)},
        )
        return OrderIntent(
            intentId=key,
            symbol=symbol,
            side="buy",
            quantity=quantity,
            orderType="limit",
            limitPrice=float(price),
            ts=now.isoformat(),
            source="strategy",
            localSymbol=qualified.get("local_symbol"),
            contractId=terms["conId"],
            trace=dict(
                strategyId=protection["strategyId"],
                workflowId=protection["workflowId"],
                correlationId=key,
                decisionTraceId=key,
            ),
            metadata=dict(
                packageId=binding["package_id"],
                packageVersionId=binding["version_id"],
                workflowId=protection["workflowId"],
                strategyId=protection["strategyId"],
                specHash=protection["specHash"],
                metricsOwnerId=protection["metadata"]["metricsOwnerId"],
                strategyName=contract.name,
                screenerRiskPolicy=contract.risk.model_dump(mode="json", by_alias=True),
                intentType="ENTRY",
                positionEffect="OPEN",
                ibOpenClose="O",
                entrySignal=signal,
                screenerBindingId=binding["binding_id"],
                notes="Screener " + binding["screener_id"] + " | " + contract.name,
                **qualified,
            ),
        ).model_dump(mode="json", by_alias=True)

    async def submit(self, intent, protection):
        metadata = intent["metadata"]
        signal = metadata["entrySignal"]
        pnl = await self.broker.get_account_pnl()
        raw = pnl.get("dailyPnL", pnl.get("daily_pnl")) if isinstance(pnl, dict) else None
        if raw is None:
            raise ValueError("SCREENER_NATIVE_DAILY_PNL_UNAVAILABLE")
        if amount(raw) <= -amount(metadata["screenerRiskPolicy"]["accountDailyLoss"]):
            return {"rejected": True, "reason": "ACCOUNT_DAILY_LOSS_STOP"}
        await self.spec._risk_client.register_spec_runtime(
            {**protection, "activatedAt": intent["ts"]}
        )
        decision = await self.spec._risk_client.evaluate_order(
            OrderEvaluationRequest(
                symbol=intent["symbol"],
                side="BUY",
                quantity=intent["quantity"],
                entryPrice=signal["entryPrice"],
                stopPrice=signal["referenceLevels"]["screenerStop"],
                atr=signal["atr"],
                riskDistance=signal["entryPrice"] - signal["referenceLevels"]["screenerStop"],
                referenceLevels=signal["referenceLevels"],
                contractId=intent["contractId"],
                localSymbol=intent.get("localSymbol"),
                workflowId=protection["workflowId"],
                strategyId=protection["strategyId"],
                specHash=protection["specHash"],
                decisionTraceId=intent["intentId"],
                timestamp=datetime.now(UTC).isoformat(),
                riskManagementSpec=protection["riskManagementSpec"],
                exitEngineSpec=protection["exitEngineSpec"],
                metadata=protection["metadata"],
            )
        )
        if not decision.permitted:
            return {"rejected": True, "reason": decision.reason}
        result = await self.spec._orders_client.submit_order_intent(intent)
        return {"order": result.order.model_dump(mode="json")}

    async def cancel_unfilled(self, key):
        order = await self.retained(key)
        if order is not None and str(order["status"]).lower() not in {
            "filled",
            "cancelled",
            "canceled",
            "rejected",
            "inactive",
            "failed",
            "apicancelled",
        }:
            await self.spec._orders_client.cancel_order(
                order["id"], reason="SCREENER_ENTRY_WINDOW_ENDED_OR_PAUSED"
            )

    async def enforce_daily_loss(self, binding, contract, instances, records, day, now):
        pnl = await self.broker.get_account_pnl()
        raw = pnl.get("dailyPnL", pnl.get("daily_pnl")) if isinstance(pnl, dict) else None
        if raw is None:
            raise ValueError("SCREENER_NATIVE_DAILY_PNL_UNAVAILABLE")
        if amount(raw) > -contract.risk.account_daily_loss:
            return False
        for row in records:
            if row["state"] in {"PREPARED", "SUBMITTED"}:
                await self.cancel_unfilled(row["intent_id"])
        for item in instances.values():
            await self.close_symbol(
                binding, item["symbol"], "ACCOUNT_DAILY_LOSS_STOP", now.isoformat()
            )
        return True

    async def close_failed_pattern(self, binding, item, pattern, bar, now, day):
        if now < day.session_close - timedelta(minutes=5) and not pattern.failure_exit(bar):
            return
        reason = (
            "SESSION_FLATTEN" if now >= day.session_close - timedelta(minutes=5) else "VWAP_FAILURE"
        )
        await self.close_symbol(binding, item["symbol"], reason, bar["end"])

    async def close_symbol(self, binding, symbol, reason, at):
        packet = await self.spec._orders_client.get_current_strategy_positions(symbol)
        if packet.get("schemaVersion") != "strategy-positions.v1":
            raise ValueError("SCREENER_CLOSE_OWNERSHIP_UNAVAILABLE")
        owner = "screener-binding:" + binding["binding_id"]
        for position in packet["positions"]:
            if position["ownerId"] != owner:
                continue
            if position.get("issues"):
                raise ValueError("SCREENER_CLOSE_OWNERSHIP_CONFLICT")
            if position["side"] != "LONG":
                raise ValueError("SCREENER_LONG_POSITION_EVIDENCE_REQUIRED")
            close_clock = (
                instant(at).astimezone(ZoneInfo("America/New_York")).date().isoformat()
                if reason in {"SESSION_FLATTEN", "ACCOUNT_DAILY_LOSS_STOP"}
                else at
            )
            key = identity(binding["binding_id"], position["positionId"], reason, close_clock)
            if await self.retained(key) is not None:
                continue
            intent = OrderIntent(
                intentId=key,
                symbol=symbol,
                side="sell",
                quantity=integer(position["quantity"]),
                orderType="market",
                ts=at,
                source="strategy",
                reduceOnly=True,
                contractId=position["contractId"],
                localSymbol=position["localSymbol"],
                trace={"strategyId": "screener:" + binding["binding_id"], "correlationId": key},
                metadata={
                    "intentType": "EXIT",
                    "positionEffect": "CLOSE",
                    "ibOpenClose": "C",
                    "reduceOnly": True,
                    "metricsOwnerId": owner,
                    "workflowId": position["workflowId"],
                    "specHash": position["specHash"],
                    "strategyId": "screener:" + binding["binding_id"],
                    "strategyName": position["strategyName"],
                    "performanceEntryLinks": position["entryLinks"],
                    "strategy_position_scope": {
                        key: position[key]
                        for key in (
                            "positionId",
                            "ownerId",
                            "deploymentId",
                            "workflowId",
                            "specHash",
                            "openedAt",
                            "entryLinks",
                        )
                    },
                    "expected_position_side": position["side"],
                    "exitReasonSemantic": reason,
                    "packageId": binding["package_id"],
                    "packageVersionId": binding["version_id"],
                },
            )
            await self.spec._orders_client.submit_order_intent(
                intent.model_dump(mode="json", by_alias=True)
            )

    async def subscribe(self, owner, symbol):
        market = await self.spec._ensure_market_data_client()
        result = await market.start_subscription(
            {
                "owner_id": owner,
                "source": "screener-binding",
                "symbol": symbol,
                "sec_type": "STK",
                "currency": "USD",
                "enable_dom": False,
                "enable_ticker": True,
                "enable_bars": True,
                "bar_timeframe": "5m",
                "bar_use_rth": True,
            }
        )
        if str(result.status).lower() not in {
            "ok",
            "started",
            "active",
            "success",
            "created",
            "attached",
        }:
            raise ValueError("SCREENER_SUBSCRIPTION_UNAVAILABLE")
        self.subscriptions[owner] = result.subscription_id

    async def unsubscribe(self, owner, symbol):
        market = await self.spec._ensure_market_data_client()
        subscription = self.subscriptions.pop(owner, None)
        if subscription:
            await market.stop_subscription(
                subscription, owner_id=owner, source="screener-binding", symbol=symbol
            )
