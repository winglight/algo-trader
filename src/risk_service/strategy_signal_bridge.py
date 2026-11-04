"""Admission of non-ML workflow signals into the existing position EE executor.

This module owns no position state and never submits an order. Position quantities,
route ownership and execution capacity remain authoritative in Risk/Orders.
"""
from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timedelta
from typing import Any, Mapping

from ati_shared_sdk.common.ee_engine import ee_signal_context_from_action
from ati_shared_sdk.common.risk.engine import PositionRiskContext
from ati_shared_sdk.common.risk_ee_spec import resolve_ee_rule_semantic
from ati_shared_sdk.common.workflow_timeframes import require_fixed_bar_timeframe_seconds


def reverse_rules(record: Any) -> list[Any]:
    spec = record.exit_engine_spec
    if spec is None or not spec.enabled or spec.strategy_ee_spec is None:
        return []
    return [rule for rule in spec.strategy_ee_spec.layers.state if rule.enabled
            and resolve_ee_rule_semantic(rule.type, rule.params) == "reverse_signal.reduce_then_close"
            and str(rule.params.get("policy") or "reduce_then_close") != "ignore"]


async def _opening_route(service: Any, position: Any, opened_at: datetime, record: Any) -> tuple[str | None, str | None, tuple[int, ...], tuple[str, ...]] | None:
    """Read confirmed opening-order metadata, never trust caller-supplied ownership."""
    from .spec_exit_scope import scoped_orders
    owned = bool(getattr(position, "position_owner_id", None))
    items = await scoped_orders(service, record, position, opened_at=None if owned else opened_at)
    wanted = {str(link["order_id"]) for link in getattr(position, "position_entry_links", ())}
    candidates = set()
    opening_ids = set()
    opening_adapters = set()
    pick = service._order_mapping_value
    for item in items:
        if not isinstance(item, Mapping):
            continue
        if str(pick(item, "account") or "") != str(position.account or ""):
            continue
        if position.contract_id is not None:
            if str(pick(item, "contract_id", "contractId") or "") != str(position.contract_id):
                continue
        elif str(pick(item, "local_symbol", "localSymbol") or "").upper() != str(position.local_symbol or "").upper():
            continue
        if str(pick(item, "side") or "").upper() != ("BUY" if position.quantity > 0 else "SELL"):
            continue
        if str(pick(item, "position_effect", "positionEffect") or "").upper() in {"CLOSE", "REDUCE"}:
            continue
        filled = service._to_float(pick(item, "filled_quantity", "filledQuantity", "filled"))
        if filled is None or filled <= 0:
            continue
        stamp = service._parse_datetime_value(
            pick(item, "position_opened_at", "positionOpenedAt")
            or pick(item, "executed_at", "executedAt")
            or pick(item, "order_timestamp", "orderTimestamp")
            or pick(item, "created_at", "createdAt"))
        if (owned and str(item.get("id")) not in wanted) or (not owned and stamp != opened_at):
            continue
        opening_owner = service._spec_runtime_registry.resolve_by_strategy_identity(
            symbol=position.symbol, identities=service._order_strategy_identity_candidates(item))
        if opening_owner is None or opening_owner.deployment_key != record.deployment_key:
            continue
        order_id = service._to_int(pick(item, "id"))
        if order_id is not None:
            opening_ids.add(order_id)
        adapter = str(pick(item, "adapter_id", "adapterId") or "").strip()
        if adapter:
            opening_adapters.add(adapter)
        route = str(pick(item, "routeKey", "route_key") or "").strip()
        episode = str(pick(item, "routeEpisodeId", "route_episode_id") or "").strip()
        candidates.add((route or None, episode or None))
    route = next(iter(candidates)) if len(candidates) == 1 else (None, None)
    return (*route, tuple(sorted(opening_ids)), tuple(sorted(opening_adapters))) if opening_ids else None


async def evaluate_strategy_signals(service: Any, payload: Mapping[str, Any], *, _position_id=None) -> dict[str, Any]:
    signals = payload.get("signals")
    if not isinstance(signals, list) or not 1 <= len(signals) <= 100:
        raise ValueError("signals must contain between 1 and 100 items")
    if any(not isinstance(s, Mapping) or not str(s.get("signalId") or "") for s in signals):
        raise ValueError("every signal requires signalId")
    if len({str(s["signalId"]) for s in signals}) != len(signals):
        raise ValueError("signalId must be unique within the batch")
    def response(reason: str, disposition: str = "rejected", *, events: Any = ()) -> dict[str, Any]:
        return {"results": [{"signalId": s["signalId"], "disposition": disposition,
                             "reason": reason} for s in signals],
                "events": [service._serialize_event(event) for event in events]}

    symbol = str(payload.get("symbol") or "").strip().upper()
    registry = service._spec_runtime_registry
    record = registry.resolve(workflow_id=str(payload.get("workflowId") or ""),
                              strategy_id=str(payload.get("strategyId") or ""),
                              spec_hash=str(payload.get("specHash") or ""),
                              deployment_id=payload.get("deploymentId")) if registry else None
    if record is None or record.status != "running" or record not in registry.records_for_symbol(symbol):
        return response("runtime_identity_unavailable")
    if str(record.metadata.get("deploymentId")) != str(payload.get("deploymentId")):
        return response("deployment_identity_mismatch")
    if record.metadata.get("runtimeKind") != "non_ml":
        return response("non_ml_runtime_required")
    rules = reverse_rules(record)
    if not rules:
        return response("reverse_signal_disabled", "allow_entry")
    if service._state_store is None or service._spec_ee_state_store is None:
        return response("position_state_unavailable")
    # A missing snapshot is not proof of a flat position. Read Account explicitly.
    positions = await service.refresh_positions_from_account(reason="strategy_signal_ee")
    if positions is None:
        return response("account_snapshot_unavailable")
    matches = [p for p in positions if p.symbol.upper() == symbol
               and abs(p.quantity) > service._exit_position_epsilon]
    if len(matches) > 1:
        # The canonical executor currently resolves by symbol; do not allow a
        # qualified request to silently choose a different account/contract.
        return response("position_identity_ambiguous")
    if not matches:
        result = response("position_flat", "allow_entry")
        for signal, item in zip(signals, result["results"]):
            if str(signal.get("action") or "").upper() in {"EXIT_LONG", "EXIT_SHORT", "CLOSE_LONG", "CLOSE_SHORT"}:
                item["disposition"] = "consumed"
        return result
    position = matches[0]
    if not position.account or (not position.contract_id and not position.local_symbol):
        return response("qualified_position_identity_required")
    if payload.get("account") is not None and str(payload["account"]) != str(position.account):
        return response("account_identity_mismatch")
    if payload.get("contractId") is not None and str(payload["contractId"]) != str(position.contract_id):
        return response("contract_identity_mismatch")
    if payload.get("localSymbol") and str(payload["localSymbol"]).upper() != str(position.local_symbol or "").upper():
        return response("contract_identity_mismatch")
    if not payload.get("contractId") and not payload.get("localSymbol"):
        return response("qualified_request_identity_required")
    context = PositionRiskContext(symbol=symbol, quantity=position.quantity, avg_cost=position.avg_cost,
                                  account=position.account, contract_id=position.contract_id,
                                  local_symbol=position.local_symbol)
    await service._ensure_spec_position_management_for_context(context)
    from .strategy_positions import contexts, projection_supported
    if projection_supported(service):
        try:
            owned = [row for row in await contexts(service, context, refresh=True)
                     if row.position_owner_id == service._spec_runtime_owner_id(record)
                     and (_position_id is None or row.position_lifecycle_id == _position_id)]
        except Exception:
            return response("signal_attribution_read_unavailable")
        if not owned:
            result = response("strategy_position_flat", "allow_entry")
            for signal, item in zip(signals, result["results"]):
                if str(signal.get("action") or "").upper().startswith(("EXIT_", "CLOSE_")):
                    item["disposition"] = "consumed"
            return result
        if len(owned) > 1:
            batches = [await evaluate_strategy_signals(service, payload, _position_id=row.position_lifecycle_id)
                       for row in owned]
            return {"results": [item for batch in batches for item in batch["results"]],
                    "events": [item for batch in batches for item in batch["events"]]}
        context = owned[0]
        position = context
    owner = service._resolve_spec_exit_record_for_position(context, require_attribution=True)
    if owner is None or owner.deployment_key != record.deployment_key:
        return response("position_owner_mismatch")
    opened_at = service._spec_position_opened_at(context)
    if opened_at is None:
        return response("position_lifecycle_unavailable")
    stamp = service._parse_datetime_value(payload.get("marketTimestamp"))
    timeframe = str(payload.get("marketTimeframe") or "").strip()
    if payload.get("isBarClose") is not True or not timeframe:
        return response("completed_bar_required")
    try:
        interval_seconds = require_fixed_bar_timeframe_seconds(timeframe)
    except (TypeError, ValueError):
        return response("fixed_bar_timeframe_required")
    # Admission is event-time/lifecycle based, not a new wall-clock latency
    # filter. Delayed/restart compensation is valid while the same position
    # remains open, but a pre-entry boundary cannot target a reopened episode.
    if stamp is None or stamp <= opened_at:
        return response("signal_timestamp_pre_entry_or_missing")
    bar_start = stamp - timedelta(seconds=interval_seconds)
    position_side = "long" if position.quantity > 0 else "short"
    if all(str(signal.get("action") or "").upper() in {"EXIT_LONG", "EXIT_SHORT", "CLOSE_LONG", "CLOSE_SHORT"}
           and ee_signal_context_from_action(signal.get("action"))[1] == position_side
           for signal in signals):
        # A close for the opposite position side cannot act on this position.
        # Do not hide that deterministic result behind an unrelated history
        # transport failure, and never convert EXIT_LONG into closing a short.
        return response("exit_side_does_not_match_position", "consumed")
    try:
        route = await _opening_route(service, position, opened_at, record)
    except Exception:
        return response("signal_attribution_read_unavailable")
    if route is None:
        route = (None, None, (), ())
    if len(route[3]) > 1:
        return response("entry_adapter_ambiguous")
    if not route[0] and not any(str(rule.params.get("ownershipScope") or "any_route") == "any_route"
                                for rule in rules):
        return response("entry_route_ownership_unavailable")
    result = response("same_direction", "allow_entry")
    eligible = []
    for signal, item in zip(signals, result["results"]):
        action, side = ee_signal_context_from_action(signal.get("action"))
        is_exit = str(signal.get("action") or "").upper().startswith(("EXIT_", "CLOSE_"))
        if side is None:
            item.update(disposition="rejected", reason="unsupported_action")
        elif is_exit or side != position_side:
            item.update(disposition="consumed", reason="opposite_signal_not_eligible")
            # EXIT_LONG must not close a short, and EXIT_SHORT must not close a long.
            if side == position_side:
                continue
            signal_stamp = service._parse_datetime_value(signal.get("timestamp"))
            if signal_stamp is not None and signal_stamp not in {stamp, bar_start}:
                item["reason"] = "signal_batch_timestamp_mismatch"
                continue
            if any(str(rule.params.get("ownershipScope") or "any_route") == "any_route"
                   or (str(rule.params.get("ownershipScope")) == "entry_route_only"
                       and route[0] is not None and str(signal.get("routeKey") or "") == route[0]) for rule in rules):
                eligible.append((signal, action, side))
                item["reason"] = "evaluated_by_position_ee"
    if not eligible:
        return result
    if service._redis_manager is None:
        return response("signal_receipt_persistence_unavailable")
    from .spec_exit_receipts import admission_supported
    if not await admission_supported(service):
        return response("signal_durable_admission_unavailable")
    # A close-only batch cannot add/reopen exposure after its close is admitted.
    for item in result["results"]:
        if item["disposition"] == "allow_entry":
            item.update(disposition="consumed", reason="close_batch_excludes_entry")
    # Matching-owner routes win ties; sorting makes caller list order irrelevant.
    signal, action, side = min(eligible, key=lambda v: (v[0].get("routeKey") != route[0], str(v[0]["signalId"])))
    # Strategy supplies the actual closed bar that generated this batch, not
    # a price reconstructed from the signal or a later quote. The endpoint is
    # internal runtime transport; authoritative position data still comes from Account.
    bar = payload.get("marketBar")
    if not isinstance(bar, Mapping) or bar.get("is_closed") is not True:
        return response("completed_market_bar_required")
    if (service._parse_datetime_value(bar.get("end")) != stamp
            or service._parse_datetime_value(bar.get("start")) != bar_start
            or str(bar.get("timeframe") or "") != timeframe
            or str(bar.get("symbol") or "").upper() != symbol):
        return response("market_bar_identity_mismatch")
    try:
        prices = {key: float(bar[key]) for key in ("open", "high", "low", "close")}
    except (KeyError, TypeError, ValueError):
        return response("market_bar_price_invalid")
    if (not all(math.isfinite(value) and value > 0 for value in prices.values())
            or prices["high"] < max(prices["open"], prices["close"])
            or prices["low"] > min(prices["open"], prices["close"])):
        return response("market_bar_price_invalid")
    context.market_price = prices["close"]
    context.market_open = prices["open"]
    context.market_high = prices["high"]
    context.market_low = prices["low"]
    if bar_start < opened_at:
        # The close-generated signal is post-entry, but this candle's earlier
        # extremes are not. Never feed them to virtual targets or stop checks.
        context.market_open = context.market_high = context.market_low = None
    for source, field in (("volume", "market_volume"), ("averageVolume", "market_average_volume")):
        value = service._to_float(bar.get(source))
        if value is not None and math.isfinite(value) and value >= 0:
            setattr(context, field, value)
    context.market_timestamp = stamp
    context.market_bar_start = bar_start
    context.market_bar_end = stamp
    context.market_timeframe = timeframe
    context.is_bar_close = True
    confirmed = {timeframe}
    evidence = payload.get("confirmedBars", [])
    if not isinstance(evidence, list) or len(evidence) > 100:
        return response("confirmed_bars_invalid")
    for completed in evidence:
        if not isinstance(completed, Mapping) or completed.get("is_closed") is not True:
            return response("confirmed_bars_invalid")
        completed_tf = str(completed.get("timeframe") or "")
        try:
            completed_seconds = require_fixed_bar_timeframe_seconds(completed_tf)
            completed_prices = {key: float(completed[key]) for key in ("open", "high", "low", "close")}
        except (KeyError, TypeError, ValueError):
            return response("confirmed_bars_invalid")
        completed_start = service._parse_datetime_value(completed.get("start"))
        if (str(completed.get("symbol") or "").upper() != symbol
                or service._parse_datetime_value(completed.get("end")) != stamp
                or completed_start != stamp - timedelta(seconds=completed_seconds)
                or not all(math.isfinite(value) and value > 0 for value in completed_prices.values())
                or completed_prices["high"] < max(completed_prices["open"], completed_prices["close"])
                or completed_prices["low"] > min(completed_prices["open"], completed_prices["close"])):
            return response("confirmed_bars_invalid")
        if not math.isclose(completed_prices["close"], prices["close"], rel_tol=1e-9, abs_tol=1e-9):
            return response("confirmed_bar_close_conflict")
        confirmed.add(completed_tf)
    context.confirmed_timeframes = tuple(sorted(confirmed))
    context.position_opened_at = opened_at
    context.signal_action, context.signal_side = action, side
    context.signal_route_key = signal.get("routeKey")
    context.signal_route_episode_id = signal.get("routeEpisodeId")
    context.owner_route_key, context.entry_route_episode_id = route[:2]
    context.signal_spec_key = record.key
    # Receipt belongs to the existing durable EE context. It is not a second
    # position ledger or order reservation; Orders still admits close capacity.
    context.signal_batch_id = hashlib.sha256(json.dumps(
        [record.key, position.account, position.contract_id, position.local_symbol,
         opened_at.isoformat(), stamp.isoformat()], sort_keys=True).encode()).hexdigest()
    if context.position_lifecycle_id:
        from .spec_exit_receipts import boundary_id
        context.signal_batch_id = boundary_id(record, context, opened_at)
    try:
        events = await service.evaluate_position(context)
    except RuntimeError as exc:
        if str(exc) == "strategy_signal_receipt_persistence_failed":
            return response("signal_receipt_persistence_unavailable")
        if str(exc) == "strategy_signal_state_restore_failed":
            return response("signal_state_restore_unavailable")
        if str(exc) == "strategy_signal_order_lookup_failed":
            return response("signal_order_lookup_unavailable")
        if str(exc) == "strategy_signal_attribution_read_unavailable":
            return response("signal_attribution_read_unavailable")
        if str(exc) == "strategy_signal_entry_identity_unavailable":
            return response("signal_entry_identity_changed_or_unavailable")
        raise
    result["events"] = [service._serialize_event(event) for event in events]
    from .spec_exit_receipts import receipt_outcome
    try:
        outcome = await receipt_outcome(service, context.signal_batch_id, record=record, context=context, events=events)
    except RuntimeError:
        # Effects may have reached Orders; never downgrade uncertainty to a
        # successful close or release the original identity.
        outcome = {"state": "SUBMISSION_UNKNOWN", "pendingReconciliation": True}
    if outcome is not None:
        result["execution"] = outcome
        status = str(outcome.get("orderStatus") or "").lower()
        for item in result["results"]:
            if item["disposition"] != "consumed":
                continue
            item["executionState"] = outcome["state"]
            if status in {"rejected", "inactive"}:
                item.update(disposition="rejected", reason="signal_order_rejected")
            elif outcome.get("pendingReconciliation"):
                item["reason"] = "signal_submission_pending"
            elif outcome["state"] == "PREPARED":
                item["reason"] = "signal_exit_prepared_retryable"
    return result
