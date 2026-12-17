"""Reconcile position-owned price protection with the Orders service."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timezone
from decimal import Decimal
from functools import partial
from hashlib import sha256
import logging
import math
import time
from types import SimpleNamespace

from ati_shared_sdk.common.ee_engine import trailing_reference_price
from ati_shared_sdk.common.orders import OrderSide, OrderSource, OrderType
from ati_shared_sdk.common.pricing_defaults import normalize_stop_order_price
from ati_shared_sdk.common.risk.engine import PositionRiskContext
from ati_shared_sdk.common.strategy_orders_api import (
    OrderSubmissionRequest, OrdersClientResponseError, OrdersClientUnavailable,
)

from .global_state import GlobalRiskCache
from .copilot_trail_mode import (
    ProtectionLevels, TrailMode, apply_trail_mode, change_trail_mode, mode_override,
)
from .protective_stop_recovery import stop_lock

BROKER = "broker_stp"
RISK = "risk_market"
SUPPORTED_ADAPTERS = {"ibkr_paper", "ibkr_live", "ibkr"}
TERMINAL = {"Cancelled", "ApiCancelled", "Rejected", "Inactive", "Filled"}
REJECTED_STOP_RETRY_SECONDS = 60
INITIAL_STOP_RETRY_SECONDS = 10
LOGGER = logging.getLogger(__name__)
STOP_REASONS = {
    "current_stop_crossed", "stop_crossed", "reference_stop_crossed",
    "hard_stop_crossed", "percent_hard_stop_crossed", "atr_hard_stop_crossed",
}

MANUAL_RECORD = SimpleNamespace(
    strategy_id="manual", workflow_id="", spec_hash="", exit_engine_spec=None,
    risk_management_spec=None, metadata={"kind": "manual_position", "strategyName": "Manual"},
)


def editable(context, record) -> bool:
    return bool(context.position_lifecycle_id and (context.position_owner_id == "MANUAL" or (
        record is not None and record.metadata.get("kind") == "copilot_order_protection"
    )))


def is_copilot_protection(record):
    return record is not None and record.metadata.get("kind") == "copilot_order_protection"


def trailing_points(record):
    if is_copilot_protection(record):
        return record.metadata.get("trailingPoints") or {}
    return {}


def crossing(context, sl, tp):
    price = context.market_price
    if price is None:
        return None
    long = context.quantity > 0
    if sl is not None and (price <= sl if long else price >= sl):
        return {"action": {"type": "EXIT_POSITION", "reason": "reference_stop_crossed", "targetPrice": sl},
                "source": {"ruleId": "manual-stop", "layer": "risk"},
                "explanation": {"effectiveStopPrice": sl}}
    if tp is not None and (price >= tp if long else price <= tp):
        return {"action": {"type": "EXIT_POSITION", "reason": "take_profit_reference_price", "targetPrice": tp},
                "source": {"ruleId": "manual-target", "layer": "profit"},
                "explanation": {"takeProfitThresholdPrice": tp}}
    return None


class PositionProtection:
    def __init__(self, service):
        self.service = service
        self._policy = {}
        self._checked = {}
        self._receipts = {}
        self._initial_stop_retry_at = {}
        self._initial_stop_projection_log_at = {}
        self._stop_amendment_attempts = {}

    def invalidate_policy(self):
        self._policy.clear()
        self._checked.clear()

    @staticmethod
    def _identity(context):
        return (context.account, context.contract_id, context.position_owner_id, context.position_lifecycle_id)

    def _redis_key(self, context):
        identity = "|".join(str(value) for value in self._identity(context))
        return "risk:position-exit-levels:" + sha256(identity.encode()).hexdigest()

    async def levels(self, context):
        manager = self.service._redis_manager
        if manager is None:
            return {}
        client = await manager.get_client()
        values = await client.hgetall(self._redis_key(context))
        return {(key.decode() if isinstance(key, bytes) else key): float(value) for key, value in values.items()}

    async def save_level(self, context, field, price):
        client = await self.service._redis_manager.get_client()
        await client.hset(self._redis_key(context), field, str(price))

    async def _claim_stop_amendment(self, context, adapter, receipt, target, *, manual_price):
        # Reserve this exact amendment before calling Orders. An unchanged
        # desired price and native snapshot do not justify a second send after
        # a rejection, lost response, or an acknowledgement still in flight.
        signature = (adapter, receipt['id'], receipt.get('client_order_id'), receipt['status'],
                     receipt['confirmed_stop_price'], receipt['quantity'], receipt['filled_quantity'],
                     target, abs(context.quantity), manual_price)
        manager = self.service._redis_manager
        if manager is None:
            identity = self._identity(context)
            previous = self._stop_amendment_attempts.get(identity)
            self._stop_amendment_attempts[identity] = signature
            return signature != previous
        client = await manager.get_client()
        fingerprint = sha256(repr(signature).encode()).hexdigest().encode()
        previous = await client.set(f'{self._redis_key(context)}:stop-amendment', fingerprint, get=True)
        return previous not in (fingerprint, fingerprint.decode())

    async def _save_manual_trail(self, context, **fields):
        client = await self.service._redis_manager.get_client()
        await client.hset(self._redis_key(context), mapping={key: str(value) for key, value in fields.items()})

    async def edit_manual_level(self, context, field, price, *, levels=None):
        async with self.service._lock:
            saved = await self.levels(context)
            edits = levels if levels is not None else {field: price}
            quote = context.market_timestamp
            if (levels is not None and quote is None) or (
                quote is not None and quote.timestamp() < saved.get("quote_time", 0)
            ):
                raise ValueError("fresh_position_market_price_required")
            if not saved.get("trail_enabled"):
                if levels is None:
                    await self.save_level(context, field, price)
                else:
                    await self._save_manual_trail(context, **edits, quote_time=quote.timestamp())
                return edits
            if quote is None or quote.timestamp() < saved["trail_quote_time"]:
                raise ValueError("fresh_position_market_price_required")
            distances = {f"trail_{key}_points": abs(context.market_price - value) or saved[f"trail_{key}_points"]
                         for key, value in edits.items()}
            await self._save_manual_trail(context, **edits, **distances, trail_quote_time=quote.timestamp())
            return edits

    async def change_manual_trail(self, context, *, enabled, expected_revision):
        service = self.service
        key = service._protective_stop_key(record=MANUAL_RECORD, context=context)
        async with stop_lock(service, key):
            confirmed_stop = await self._confirmed_stop_for_trail(context)
            async with service._lock:
                if not await service._protective_position_is_current(context):
                    raise ValueError("position_lifecycle_closed")
                saved = await manual_levels(service, context)
                if not saved.get("sl") or not saved.get("tp"):
                    raise ValueError("copilot_trail_effective_levels_unavailable")
                quote = context.market_timestamp
                if quote is None or quote.timestamp() < saved.get("trail_quote_time", 0):
                    raise ValueError("fresh_position_market_price_required")
                current = TrailMode(bool(saved.get("trail_enabled")), int(saved.get("trail_revision", 0)),
                                    ProtectionLevels(saved["sl"], saved["tp"]), {})
                selected = change_trail_mode(current, enabled=enabled, expected_revision=expected_revision,
                                             market_price=context.market_price, is_long=context.quantity > 0,
                                             confirmed_stop=confirmed_stop)
                if selected is not current:
                    await self._save_manual_trail(context, sl=selected.levels.stop, tp=selected.levels.target,
                        trail_enabled=int(enabled), trail_revision=selected.revision, trail_quote_time=quote.timestamp(),
                        trail_sl_points=selected.points.get("copilotStop", 0),
                        trail_tp_points=selected.points.get("copilotTarget", 0))
                return selected

    async def evaluate_manual_levels(self, context):
        levels = await manual_levels(self.service, context)
        sl, tp = levels.get("sl"), levels.get("tp")
        quote_time = context.market_timestamp
        if levels.get("quote_time") and (quote_time is None or quote_time.timestamp() < levels["quote_time"]):
            return None
        if not levels.get("trail_revision"):
            return crossing(context, sl, tp)
        if quote_time is None or quote_time.timestamp() < levels["trail_quote_time"]:
            return None
        crossed = crossing(context, sl, tp)
        if crossed is not None or not levels.get("trail_enabled"):
            return crossed
        side = "long" if context.quantity > 0 else "short"
        target_side = "short" if side == "long" else "long"
        sign = 1 if side == "long" else -1
        price = Decimal(str(context.market_price))
        stop = normalize_stop_order_price(float(price - sign * Decimal(str(levels["trail_sl_points"]))),
                                          symbol=context.symbol, side=side)
        target = normalize_stop_order_price(float(price + sign * Decimal(str(levels["trail_tp_points"]))),
                                            symbol=context.symbol, side=target_side)
        tighter = max if side == "long" else min
        tightened = tighter(sl, stop) if stop > 0 else sl
        await self._save_manual_trail(context, sl=tightened, tp=target if target > 0 else tp,
                                      trail_quote_time=quote_time.timestamp())
        return None

    async def routing(self, context):
        service = self.service
        if (not context.account or not context.contract_id
                or service._redis_manager is None
                or not callable(getattr(service._orders_client, "managed_stop_observation", None))):
            return None, RISK
        now = time.monotonic()
        cached = self._policy.get(context.account)
        if cached and now < cached[0]:
            return cached[1:]
        cache = GlobalRiskCache(service._redis_manager)
        identity = await cache.scope_identity()
        fingerprint = sha256(context.account.strip().encode()).hexdigest()
        if not identity or identity.get("account_fingerprint") != fingerprint:
            return None, BROKER
        adapter = identity["adapter_id"]
        if adapter not in SUPPORTED_ADAPTERS:
            return None, RISK
        logical_id = identity.get("routing_broker_account_id") or identity.get("broker_account_id")
        settings = await cache.load_settings(adapter, broker_account_id=logical_id) if logical_id else None
        mode = settings.stop_loss_execution if settings is not None else BROKER
        self._policy[context.account] = (now + 2, adapter, mode)
        return adapter, mode

    async def observe(self, context, adapter):
        return await self.service._orders_client.managed_stop_observation(
            symbol=context.symbol, account=context.account, adapter_id=adapter,
            position_id=context.position_lifecycle_id, owner_id=context.position_owner_id,
            contract_id=context.contract_id,
        )

    def confirmed(self, context):
        return self._receipts.get(self._identity(context), {}).get("confirmed_stop_price")

    async def apply_copilot_levels(self, record, context, *, enforce_quote_order=False):
        if trailing_points(record):
            return  # The EE state owns the trailing levels and their point distances.
        values = await self.levels(context)
        if not values or self.service._spec_ee_state_store is None:
            return
        state = ee_state(self.service, record, context)
        if is_copilot_protection(record) and mode_override(state) is not None:
            return  # The old manual-price cache cannot overwrite this lifecycle mode.
        quote = context.market_timestamp
        if enforce_quote_order and values.get("quote_time") and (quote is None or quote.timestamp() < values["quote_time"]):
            return False
        if "sl" in values:
            state.risk.current_stop_price = values["sl"]
            state.risk.effective_stop_price = values["sl"]
        if "tp" in values:
            state.risk.current_take_profit_price = values["tp"]
            state.risk.manual_take_profit_price = values["tp"]

    async def _confirmed_stop_for_trail(self, context):
        adapter, stop_execution = await self.routing(context)
        if stop_execution != BROKER:
            return None
        if not adapter:
            raise ValueError("copilot_trail_stop_confirmation_unavailable")
        receipt = await self.observe(context, adapter)
        confirmed_stop = receipt.get("confirmed_stop_price")
        pending_stop = receipt.get("requested_stop_price")
        if (not receipt.get("id") or receipt.get("status") not in {
                "Submitted", "PreSubmitted", "Working", "PartiallyFilled",
            } or type(confirmed_stop) not in (int, float)
                or (pending_stop is not None and pending_stop != confirmed_stop)):
            raise ValueError("copilot_trail_stop_confirmation_unavailable")
        return confirmed_stop

    async def change_copilot_trail(self, record, context, *, owner_id, enabled, expected_revision):
        service = self.service
        if not (is_copilot_protection(record) and context.quantity and context.position_lifecycle_id
                and owner_id == context.position_owner_id):
            raise ValueError("copilot_trail_position_unavailable")
        if service._spec_ee_state_store is None or service._redis_manager is None:
            raise ValueError("position_protection_storage_unavailable")
        key = service._protective_stop_key(record=record, context=context)
        async with stop_lock(service, key):
            confirmed_stop = await self._confirmed_stop_for_trail(context)
            async with service._lock:
                if not await service._protective_position_is_current(context):
                    raise ValueError("position_lifecycle_closed")
                await service._restore_spec_ee_state(record=record, context=context, strict=True)
                from .entry_references import restore as restore_entry_references
                await restore_entry_references(service, record, context)
                await self.apply_copilot_levels(record, context)
                state = ee_state(service, record, context)
                configured = mode_override(state) or (bool(trailing_points(record)), 0)
                risk = state.risk
                current_stop = risk.effective_stop_price or risk.current_stop_price or risk.initial_stop_price
                current_tp = risk.current_take_profit_price or risk.manual_take_profit_price or risk.initial_take_profit_price
                partial_id = "copilot-partial-target"
                partial_rule = any(rule.rule_id == partial_id and rule.enabled
                                   for rule in record.exit_engine_spec.strategy_ee_spec.layers.profit)
                partial = None
                if partial_rule and not state.triggered_rules.get(partial_id, {}).get("triggered"):
                    partial = state.orders.get("entryReference:" + partial_id)
                    if partial is None:
                        raise ValueError("copilot_trail_effective_levels_unavailable")
                if current_stop is None or current_tp is None:
                    raise ValueError("copilot_trail_effective_levels_unavailable")
                last = service._parse_datetime_value(risk.trailing_price_timestamp)
                if enabled and last is not None and (context.market_timestamp is None or context.market_timestamp < last):
                    raise ValueError("fresh_position_market_price_required")
                current = TrailMode(configured[0], configured[1], ProtectionLevels(current_stop, current_tp, partial),
                                    dict(risk.reference_trailing_points))
                selected = change_trail_mode(current, enabled=enabled, expected_revision=expected_revision,
                                             market_price=context.market_price, is_long=context.quantity > 0,
                                             confirmed_stop=confirmed_stop)
                if selected is not current:
                    old_risk = risk.model_copy(deep=True)
                    old_orders = dict(state.orders)
                    apply_trail_mode(state, selected)
                    if (context.market_timestamp is not None
                            and (last is None or context.market_timestamp >= last)):
                        risk.trailing_price_timestamp = context.market_timestamp.isoformat()
                    try:
                        await service._persist_spec_ee_state(record=record, context=context, strict=True)
                    except BaseException:
                        state.risk, state.orders = old_risk, old_orders
                        raise
                return selected

    async def edit_trailing_level(self, record, context, field, price, *, levels=None):
        service = self.service
        async with service._lock:
            await service._restore_spec_ee_state(record=record, context=context, strict=True)
            state = ee_state(service, record, context)
            risk = state.risk
            override = mode_override(state)
            edits = dict(levels) if levels is not None else {field: price}
            timestamp = getattr(context, "market_timestamp", None)
            if not override and not trailing_points(record):
                if levels is None:
                    await self.save_level(context, field, price)
                else:
                    saved = await self.levels(context)
                    if timestamp is None or timestamp.timestamp() < saved.get("quote_time", 0):
                        raise ValueError("fresh_position_market_price_required")
                    await self._save_manual_trail(context, **edits, quote_time=timestamp.timestamp())
                return edits if levels is not None else price
            last = service._parse_datetime_value(risk.trailing_price_timestamp)
            if last is not None and (timestamp is None or timestamp < last):
                raise ValueError("fresh_position_market_price_required")
            old = risk.model_copy(deep=True)
            if override and not override[0]:
                if "tp" in edits:
                    risk.manual_take_profit_price = edits["tp"]
            else:
                defaults = trailing_points(record)
                points = {**defaults, **risk.reference_trailing_points}
                if "tp" in edits:
                    crossed = crossing(context, None, edits["tp"]) is not None
                    distance = float(abs(Decimal(str(edits["tp"])) - Decimal(str(context.market_price))))
                    if (not crossed and "copilotPartialTarget" in points
                            and not state.triggered_rules.get("copilot-partial-target", {}).get("triggered")
                            and distance <= points["copilotPartialTarget"]):
                        raise ValueError("trailing_final_target_must_exceed_first_target")
                    points["copilotTarget"] = distance or points["copilotTarget"]
                if "sl" in edits:
                    points["copilotStop"] = float(abs(Decimal(str(edits["sl"])) - Decimal(str(context.market_price))))
                    if risk.initial_stop_price is None:
                        risk.initial_stop_price = trailing_reference_price(
                            state, state.position.entry_price, defaults["copilotStop"], stop=True,
                        )
                        risk.initial_risk_points = defaults["copilotStop"]
                    existing = risk.effective_stop_price or risk.current_stop_price or risk.initial_stop_price
                    edits["sl"] = max(existing, edits["sl"]) if context.quantity > 0 else min(existing, edits["sl"])
                    risk.current_stop_rule_id = "copilot-stop"
                risk.reference_trailing_points = points
            if "sl" in edits:
                risk.current_stop_price = risk.effective_stop_price = edits["sl"]
            if "tp" in edits:
                risk.current_take_profit_price = edits["tp"]
            if timestamp is not None:
                risk.trailing_price_timestamp = timestamp.isoformat()
            try:
                await service._persist_spec_ee_state(record=record, context=context, strict=True)
            except BaseException:
                state.risk = old
                raise
        return edits if levels is not None else edits[field]

    def _save_receipt(self, context, receipt):
        key = self._identity(context)
        previous = self._receipts.get(key)
        self._receipts[key] = dict(receipt)
        changed = previous != receipt
        if changed:
            from .strategy_positions import invalidate
            invalidate(self.service, context.symbol)
        return changed

    def _tracked(self, record, context, receipt):
        from .service import _ProtectiveStopState
        key = self.service._protective_stop_key(record=record, context=context)
        now = datetime.now(timezone.utc)
        self.service._protective_stops[key] = _ProtectiveStopState(
            context.symbol, context.account, OrderSide.SELL if context.quantity > 0 else OrderSide.BUY,
            float(receipt.get("quantity") or abs(context.quantity)), receipt.get("confirmed_stop_price"),
            receipt.get("client_order_id"), receipt["id"], now, now,
            managed_broker_stop=True,
        )

    async def find_managed(self, record, context):
        adapter, _ = await self.routing(context)
        if not adapter:
            return None
        receipt = await self.observe(context, adapter)
        if receipt.get("id") and receipt.get("status") not in TERMINAL:
            self._tracked(record, context, receipt)
            return self.service._protective_stops[self.service._protective_stop_key(record=record, context=context)]
        return None

    def schedule(self, record, context, target):
        if not context.position_lifecycle_id or not context.contract_id or not context.account:
            return
        self.service._live_position_orders.enqueue(
            self.service._live_position_order_scope(context),
            partial(self.reconcile, record, context, target),
            target_key="stop",
        )

    def refresh_positions(self, positions):
        if self.service._redis_manager is None:
            return
        now = time.monotonic()
        self._initial_stop_retry_at = {
            key: until for key, until in self._initial_stop_retry_at.items() if until > now
        }
        self._initial_stop_projection_log_at = {
            key: until for key, until in self._initial_stop_projection_log_at.items() if until > now
        }
        for position in positions:
            if not position.quantity or position.sec_type not in {"FUT", "STK"} or not position.contract_id:
                continue
            context = PositionRiskContext(
                position.symbol, position.quantity, position.avg_cost, account=position.account,
                contract_id=position.contract_id, local_symbol=position.local_symbol,
            )
            self.service._live_position_orders.enqueue(
                ("initial_stop", position.account, position.contract_id),
                partial(self._refresh_initial_stop, context),
                target_key="initial_stop",
            )

    async def _refresh_initial_stop(self, context):
        from .strategy_positions import PositionProjectionPending

        key = (context.account, context.contract_id, context.quantity)
        if time.monotonic() < self._initial_stop_retry_at.get(key, 0):
            return
        try:
            await self._prepare_initial_stops(context)
        except PositionProjectionPending as exc:
            # Orders is reachable. The next source update may already contain
            # valid ownership, so throttle only logs, never the protection read.
            now = time.monotonic()
            if now >= self._initial_stop_projection_log_at.get(key, 0):
                self._initial_stop_projection_log_at[key] = now + INITIAL_STOP_RETRY_SECONDS
                LOGGER.warning(
                    "Initial stop awaits matching Orders projection | symbol=%s contract_id=%s detail=%s",
                    context.symbol, context.contract_id, exc,
                )
        except (OrdersClientResponseError, OrdersClientUnavailable) as exc:
            if isinstance(exc, OrdersClientResponseError) and exc.status_code != 503:
                raise
            self._initial_stop_retry_at[key] = time.monotonic() + INITIAL_STOP_RETRY_SECONDS
            detail = exc.detail if isinstance(exc, OrdersClientResponseError) else str(exc)
            LOGGER.warning(
                "Initial stop awaits Orders evidence | symbol=%s contract_id=%s retry_in=%ss detail=%s",
                context.symbol, context.contract_id, INITIAL_STOP_RETRY_SECONDS, detail,
            )
        else:
            self._initial_stop_projection_log_at.pop(key, None)

    async def _prepare_initial_stops(self, base):
        from ati_shared_sdk.common.ee_engine import initialize_ee_entry_protection
        from .entry_references import restore
        from .strategy_positions import contexts, projection_supported

        service = self.service
        if not projection_supported(service) or not (await self.routing(base))[0]:
            return
        await service._ensure_spec_position_management_for_context(base)
        for context in await contexts(service, base):
            record = service._resolve_spec_exit_record_for_position(context, require_attribution=True)
            if record is None:
                continue
            async with service._lock if is_copilot_protection(record) else nullcontext():
                if is_copilot_protection(record) and record.metadata.get("fillProtection"):
                    await service._restore_spec_ee_state(record=record, context=context)
                    await restore(service, record, context)
                target = await desired_stop(service, record, context)
                if (target is None and record.exit_engine_spec and record.exit_engine_spec.enabled
                        and service._spec_ee_state_store is not None):
                    await service._restore_spec_ee_state(record=record, context=context)
                    await restore(service, record, context)
                    state = ee_state(service, record, context)
                    atr = await service._spec_atr_value(record, context.symbol, context)
                    preview = initialize_ee_entry_protection(
                        record.exit_engine_spec, state.model_copy(deep=True), atr=atr,
                        timeframe=service._spec_ee_atr_timeframe(record),
                    )
                    target = preview["stopLoss"]
            self.schedule(record, context, target)

    async def reconcile(self, record, context, target, *, force=False):
        service = self.service
        adapter, mode = await self.routing(context)
        if not adapter:
            return
        override = None
        identity = self._identity(context)
        key = service._protective_stop_key(record=record, context=context)
        async with stop_lock(service, key):
            updated_mode = None
            if is_copilot_protection(record) and service._spec_ee_state_store is not None:
                async with service._lock:
                    await service._restore_spec_ee_state(record=record, context=context, strict=True)
                    state = ee_state(service, record, context)
                    updated_mode = mode_override(state)
                    if updated_mode is not None:
                        # A deferred calculation may straddle a mode switch.
                        target = state.risk.effective_stop_price or state.risk.current_stop_price
            if updated_mode is None and editable(context, record) and not trailing_points(record):
                override = (await self.levels(context)).get("sl")
                if override is not None:
                    target = override
            if target is not None and (not math.isfinite(target) or target <= 0):
                return
            signature = (mode, target, context.quantity)
            prior = self._checked.get(identity)
            now = time.monotonic()
            if not force and prior and prior[0] == signature and now < prior[1]:
                return
            self._checked[identity] = (signature, now + 3)
            receipt = await self.observe(context, adapter)
            changed = self._save_receipt(context, receipt)
            active = receipt.get("id") and receipt.get("status") not in TERMINAL
            if active:
                self._tracked(record, context, receipt)
            if mode == RISK:
                if not active:
                    legacy = await service._find_legacy_spec_stop(record, context, datetime.now(timezone.utc))
                    if legacy is not None:
                        service._protective_stops[key] = legacy
                        active = True
                if active:
                    released = await service._cancel_tracked_exit_order(
                        states=service._protective_stops, key=key, context=context, reason="stop_execution_risk_market",
                    )
                    if released:
                        changed |= self._save_receipt(context, {})
                if changed:
                    await service.publish_exit_summary_snapshot(evaluate_positions=False, force=True)
                return
            if target is None:
                if changed:
                    await service.publish_exit_summary_snapshot(evaluate_positions=False, force=True)
                return
            position = await service._state_store.get_position(
                context.symbol, local_symbol=context.local_symbol, contract_id=context.contract_id,
            )
            if position is None or position.sec_type not in {"FUT", "STK"}:
                return
            target = normalize_stop_order_price(
                target, symbol=context.symbol, sec_type=position.sec_type,
                side="long" if context.quantity > 0 else "short",
            )
            if target <= 0:
                return
            if receipt.get("status") == "Rejected" and receipt.get("requested_stop_price") == target:
                rejected_at = service._parse_datetime_value(receipt.get("rejected_at"))
                if (rejected_at is not None and abs(context.quantity) == receipt.get("quantity")
                        and (datetime.now(timezone.utc) - rejected_at).total_seconds() < REJECTED_STOP_RETRY_SECONDS):
                    return
            client = service._orders_client
            replace_for_eth = (
                active and position.sec_type == "FUT" and receipt.get("confirmed_outside_rth") is False
                and not receipt.get("requested_outside_rth")
            )
            if replace_for_eth:
                if override is None:
                    confirmed = receipt["confirmed_stop_price"]
                    target = max(target, confirmed) if context.quantity > 0 else min(target, confirmed)
                if not await service._protective_position_is_current(context):
                    return
                if not await service._cancel_tracked_exit_order(
                    states=service._protective_stops, key=key, context=context, reason="enable_futures_stop_eth",
                ):
                    return
                retired = await self.observe(context, adapter)
                changed |= self._save_receipt(context, retired)
                if retired.get("id") != receipt["id"] or retired.get("status") not in {"Cancelled", "ApiCancelled"}:
                    return
                receipt = retired
                active = False
            if active:
                confirmed = receipt.get("confirmed_stop_price")
                if confirmed is not None:
                    if position.sec_type == "FUT" and override is None:
                        # The native writer only accepts automated tightening.
                        # A quantity change can still use the working stop price.
                        target = max(target, confirmed) if context.quantity > 0 else min(target, confirmed)
                    remaining = float(receipt["quantity"] or 0) - float(receipt["filled_quantity"] or 0)
                    if (not math.isclose(confirmed, target, abs_tol=1e-9)
                            or not math.isclose(remaining, abs(context.quantity), abs_tol=1e-8)):
                        from .strategy_positions import scope
                        manual_price = override is not None
                        if await self._claim_stop_amendment(context, adapter, receipt, target, manual_price=manual_price):
                            await client.modify_stop_order(
                                id=receipt["id"], stop_price=target, remaining_quantity=abs(context.quantity),
                                reason="update_managed_broker_stop", position_scope=scope(context),
                                manual_price=manual_price,
                            )
                            changed |= self._save_receipt(context, await self.observe(context, adapter))
            elif await service._protective_position_is_current(context):
                if not await service._cancel_tracked_take_profit_target(
                    record=record, context=context, reason="switch_to_broker_stop",
                ):
                    raise RuntimeError("take_profit_handoff_unconfirmed")
                existing = await service._find_legacy_spec_stop(record, context, datetime.now(timezone.utc))
                if existing is not None:
                    # Historical attached stops already protect this episode.
                    service._protective_stops[key] = existing
                    if not math.isclose(existing.stop_price, target, abs_tol=1e-9):
                        await client.modify_stop_order(id=existing.order_id, stop_price=target, reason="update_existing_broker_stop")
                    return
                submission = self._submission(record, context, position, target, receipt.get("id"))
                await client.submit_order(submission)
                changed |= self._save_receipt(context, await self.observe(context, adapter))
            if changed:
                await service.publish_exit_summary_snapshot(evaluate_positions=False, force=True)

    def _submission(self, record, context, position, target, predecessor):
        service = self.service
        identity = "|".join(str(value) for value in (*self._identity(context), predecessor))
        digest = sha256(identity.encode()).hexdigest()[:32]
        metadata = service._protective_order_position_metadata(context)
        metadata.update(close_position=True, reduce_only=True, protective_stop=True,
                        managed_broker_stop=True, runtime_exit_trigger_type="protective_order",
                        runtime_exit_trigger_id="stop_loss", target_price=target)
        if position.sec_type == "FUT":
            metadata["outside_rth"] = True
        submission = OrderSubmissionRequest(
            symbol=context.symbol, account=context.account, sec_type=position.sec_type, currency=position.currency,
            side=OrderSide.SELL if context.quantity > 0 else OrderSide.BUY, quantity=abs(context.quantity),
            order_type=OrderType.STOP, stop_price=target, tif="GTC",
            outside_rth=True if position.sec_type == "FUT" else None,
            order_source=OrderSource.RISK, command_id=f"managed-stop:{digest}", client_order_id=f"stp-{digest}",
            strategy=context.position_owner_id, metrics_owner_id=context.position_owner_id,
            strategy_name=context.position_owner_name, workflow_id=record.workflow_id or None,
            spec_hash=record.spec_hash or None, deployment_id=service._to_int(record.metadata.get("deploymentId")),
            rule_id=f"spec-ee:{record.strategy_id}:broker-stop", position_effect="CLOSE",
            raw_payload={"metadata": metadata},
        )
        service._apply_position_contract_to_submission(submission, position)
        service._apply_risk_exit_route(submission, sec_type=position.sec_type, exchange=position.exchange)
        return submission


def ee_state(service, record, context):
    return service._spec_ee_state_store.get_or_create(
        record=record, symbol=context.symbol, quantity=context.quantity, avg_cost=context.avg_cost,
        side="long" if context.quantity > 0 else "short", local_symbol=context.local_symbol,
        contract_id=context.contract_id, position_opened_at=context.position_opened_at,
        position_lifecycle_id=context.position_lifecycle_id,
    )


def manual_fixed_rules(service, context):
    rules = []
    for rule in service.engine.iter_rules_for_symbol(context.symbol):
        if not (rule.enabled and rule.symbol and rule.symbol.upper() == context.symbol.upper()
                and rule.rule_type == "fixed" and not rule.auto_trailing and not rule.trailing_stop):
            continue
        config = service._extract_exit_config_from_notes(rule.notes)
        if any(config.get(key) not in {None, "fixed", "fixed_price", "fixed_offset"}
               for key in ("exit_mode", "stop_loss_mode", "take_profit_mode")):
            continue
        rules.append(rule)
    return rules


async def manual_levels(service, context, *, saved_levels=None):
    levels = (await service._position_protection.levels(context)
              if saved_levels is None else dict(saved_levels))
    if levels.get("sl") is not None or levels.get("tp") is not None:
        return levels
    position = await service._state_store.get_position(
        context.symbol, local_symbol=context.local_symbol, contract_id=context.contract_id,
    )
    if (position is None or position.account != context.account
            or not math.isclose(position.quantity, context.quantity, abs_tol=1e-9) or context.avg_cost is None):
        return levels
    rules = manual_fixed_rules(service, context)
    if not rules or sum(1 for peer in await service._state_store.list_positions()
                        if peer.quantity and peer.symbol.upper() == context.symbol.upper()
                        and peer.account == context.account) != 1:
        return levels
    sign = 1 if context.quantity > 0 else -1
    for field, direction, price_key, offset_key in (
        ("sl", -sign, "stop_loss_price", "stop_loss_offset"),
        ("tp", sign, "take_profit_price", "take_profit_offset"),
    ):
        candidates = []
        for rule in rules:
            price = getattr(rule, price_key)
            if price is not None and (price - context.avg_cost) * direction >= -1e-9:
                candidates.append(price)
            offset = getattr(rule, offset_key)
            if offset:
                candidates.append(context.avg_cost + direction * abs(offset))
        valid = [value for value in candidates if math.isfinite(value) and value > 0]
        if valid:
            levels[field] = min(valid) if direction > 0 else max(valid)
    return levels


async def desired_stop(service, record, context):
    if record is MANUAL_RECORD:
        return (await manual_levels(service, context)).get("sl")
    if (service._spec_ee_state_store is None or not context.position_lifecycle_id
            or record.exit_engine_spec is None or not record.exit_engine_spec.enabled):
        return None
    state = ee_state(service, record, context)
    return state.risk.current_stop_price or state.risk.effective_stop_price or state.risk.initial_stop_price


async def editable_position(
    service, *, symbol, contract_id, position_id, broker_account_id,
    expected_position_quantity=None,
):
    # The manual-net selector discovers the current lifecycle at submit time.
    # It is not an order or a claim that a broker stop already exists.
    manual_net = position_id is None
    if manual_net and (
        type(expected_position_quantity) not in (float, int)
        or not math.isfinite(expected_position_quantity)
        or expected_position_quantity == 0
    ):
        raise ValueError("position_protection_quantity_required")
    from .strategy_positions import contexts

    if service._redis_manager is None:
        raise ValueError("position_protection_storage_unavailable")
    policy = GlobalRiskCache(service._redis_manager)
    identity = await policy.scope_identity()
    if not identity or broker_account_id not in {
        identity.get("broker_account_id"), identity.get("routing_broker_account_id"),
    }:
        raise ValueError("position_account_changed")
    positions = await service.refresh_positions_from_account(reason="chart_protection_edit")
    candidates = [row for row in positions or () if row.symbol == symbol and row.contract_id == contract_id
                  and row.sec_type in {"FUT", "STK"} and row.account
                  and sha256(row.account.encode()).hexdigest() == identity["account_fingerprint"]]
    if len(candidates) != 1:
        raise ValueError("position_lifecycle_closed")
    row = candidates[0]
    if manual_net and not math.isclose(
        row.quantity, expected_position_quantity, rel_tol=0, abs_tol=1e-9,
    ):
        raise ValueError("position_quantity_changed")
    price = await service._state_store.get_price(symbol, contract_id=contract_id, local_symbol=row.local_symbol)
    market, source = price.best_live_price_with_source(
        now=datetime.now(timezone.utc), ticker_stale_seconds=service.settings.price_ticker_stale_seconds,
        account_stale_seconds=service.settings.price_account_stale_seconds,
    ) if price is not None else (None, None)
    if market is None or price.contract_id != contract_id:
        raise ValueError("fresh_position_market_price_required")
    base = PositionRiskContext(symbol, row.quantity, row.avg_cost, account=row.account, market_price=market,
                               market_timestamp=price.risk_market_context_fields(source)["market_timestamp"],
                               contract_id=row.contract_id, local_symbol=row.local_symbol)
    await service._ensure_spec_position_management_for_context(base)
    try:
        owned = await contexts(service, base, refresh=True)
    except ValueError as exc:
        if manual_net:
            raise ValueError("position_protection_ownership_unavailable") from exc
        raise
    if manual_net:
        if (
            len(owned) != 1 or owned[0].position_owner_id != "MANUAL"
            or not math.isclose(owned[0].quantity, row.quantity, rel_tol=0, abs_tol=1e-9)
            or not owned[0].position_lifecycle_id or not owned[0].position_opened_at
            or not owned[0].position_entry_links
        ):
            raise ValueError("position_protection_single_manual_lifecycle_required")
        position_id = owned[0].position_lifecycle_id
    for context in owned:
        if context.position_lifecycle_id != position_id:
            continue
        record = service._resolve_spec_exit_record_for_position(context, require_attribution=True)
        if record is not None and editable(context, record):
            return record, context, row.sec_type
        break
    raise ValueError("position_protection_edit_not_allowed")
