"""Wall-clock Strategy Risk session enforcement, independent of price updates.

Only effective, enabled no_overnight_positions registrations participate.  The
broker's current orders and Account snapshots remain authoritative; a cancel or
close submission is never treated as a fill or as a flat position.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any, Mapping
from uuid import uuid4

from ati_shared_sdk.common.orders import OrderSource, OrderStatus
from ati_shared_sdk.common.risk.engine import PositionRiskContext
from .spec_runtime import _record_symbols, no_overnight_exit_decision, no_overnight_rules, no_overnight_state


_ACTIVE = {status.value for status in (
    OrderStatus.PENDING_SUBMIT, OrderStatus.SUBMITTED, OrderStatus.PRESUBMITTED,
    OrderStatus.UNKNOWN,
)}
_TERMINAL = {status.value for status in (
    OrderStatus.CANCELLED, OrderStatus.API_CANCELLED, OrderStatus.FILLED,
    OrderStatus.REJECTED, OrderStatus.INACTIVE,
)}


class NoOvernightPositionSupervisor:
    def __init__(self, service: Any) -> None:
        self.service = service
        self._lock = asyncio.Lock()
        self._cancel_requested: dict[str, dict[str, Any]] = {}
        self._cancel_confirmed: set[str] = set()
        self._discovered = False

    async def _active_orders(self, symbol: str | None = None, *,
                             history: bool = False) -> list[Mapping[str, Any]]:
        client = self.service._orders_client
        if client is None:
            raise RuntimeError("no_overnight_positions: Orders snapshot unavailable")
        items: list[Mapping[str, Any]] = []
        page = 1
        while True:
            params: dict[str, Any] = {"status": sorted(_ACTIVE), "page": page,
                                      "page_size": 100, "include_deleted": False}
            if history:
                params.pop("status")
                params["include_deleted"] = True
            if symbol:
                params["symbol"] = symbol
            payload = await client.list_orders(params)
            batch = payload.get("items") if isinstance(payload, Mapping) else None
            if not isinstance(batch, list):
                raise RuntimeError("no_overnight_positions: invalid Orders snapshot")
            items.extend(item for item in batch if isinstance(item, Mapping)
                         and (history or str(item.get("status") or "") not in _TERMINAL))
            if len(batch) < 100:
                return items
            page += 1
            if page > 1000:
                raise RuntimeError("no_overnight_positions: incomplete Orders snapshot")

    def _resolve_order_owner(self, item: Mapping[str, Any], symbol: str):
        service = self.service
        identities = set(service._order_strategy_identity_candidates(item))
        metrics_owner = service._order_mapping_value(item, "metrics_owner_id", "metricsOwnerId")
        if metrics_owner:
            identities.add(str(metrics_owner))
        deployments = {value.split(":", 1)[1] for value in identities
                       if str(value).startswith("spec-deployment:")}
        direct = service._order_mapping_value(item, "deployment_id", "deploymentId")
        if direct is not None:
            deployments.add(str(direct))
        # Disabled/no-EE registrations still count when deciding whether a
        # legacy bare package identity is ambiguous across deployments.
        records = tuple(record for record in service._spec_runtime_registry.records()
                        if symbol.upper() in _record_symbols(record))
        if deployments:
            if len(deployments) != 1:
                return None
            matches = [record for record in records if str(record.metadata.get("deploymentId")
                       or record.metadata.get("deployment_id") or "") in deployments]
        else:
            matches = [record for record in records if record.strategy_id in identities
                       or service._spec_runtime_owner_id(record) in identities]
        return matches[0] if len(matches) == 1 else None

    def _contract_matches(self, item: Mapping[str, Any], contract_id: int | None,
                          local_symbol: str | None) -> bool | None:
        service = self.service
        if contract_id is not None:
            actual = service._to_int(service._order_mapping_value(item, "contract_id", "contractId", "con_id", "conId"))
            return actual == contract_id if actual is not None else None
        if local_symbol:
            actual = service._to_text(service._order_mapping_value(item, "local_symbol", "localSymbol"))
            return actual.upper() == local_symbol.upper() if actual else None
        return None

    def _entry_contract(self, record: Any, symbol: str):
        sources = [row for row in record.metadata.get("sessionCalendarSources") or []
                   if isinstance(row, Mapping) and str(row.get("symbol") or "").upper() == symbol.upper()]
        identities = []
        for source in sources:
            contract = source.get("contractIdentity") or {}
            identities.append((self.service._to_int(contract.get("conId") or contract.get("contractId") or contract.get("con_id") or contract.get("contract_id")),
                               self.service._to_text(contract.get("localSymbol") or contract.get("local_symbol"))))
        return identities[0] if identities and len(set(identities)) == 1 else (None, None)

    def _entry_belongs_to_record(self, item: Mapping[str, Any], record: Any,
                                 symbol: str, account: str | None,
                                 contract_id: int | None = None, local_symbol: str | None = None) -> bool | None:
        service = self.service
        if str(item.get("symbol") or "").strip().upper() != symbol.upper():
            return False
        if account is not None and service._normalize_account(
            service._order_mapping_value(item, "account")
        ) != service._normalize_account(account):
            return False
        if str(service._order_mapping_value(item, "position_effect", "positionEffect") or "").upper() in {"CLOSE", "REDUCE"}:
            return False
        if service._order_mapping_value(item, "close_position", "reduce_only", "reduceOnly"):
            return False
        if str(item.get("order_source") or "") == OrderSource.RISK.value:
            return False
        owner = self._resolve_order_owner(item, symbol)
        if owner is None:
            identities = set(service._order_strategy_identity_candidates(item))
            if record.strategy_id in identities or service._spec_runtime_owner_id(record) in identities:
                return None
            return False
        if owner.deployment_key != record.deployment_key:
            return False
        if contract_id is None and local_symbol is None:
            contract_id, local_symbol = self._entry_contract(record, symbol)
        return self._contract_matches(item, contract_id, local_symbol)

    def _protective_belongs_to_record(self, item: Mapping[str, Any], record: Any,
                                      symbol: str, account: str | None,
                                      contract_id: int | None, local_symbol: str | None) -> bool | None:
        service = self.service
        if str(item.get("symbol") or "").strip().upper() != symbol.upper():
            return False
        if account is not None and service._normalize_account(service._order_mapping_value(item, "account")) != service._normalize_account(account):
            return False
        if not (service._order_mapping_value(item, "protective_stop")
                or service._order_mapping_value(item, "take_profit_target")):
            return False
        owner = self._resolve_order_owner(item, symbol)
        if owner is None:
            identities = set(service._order_strategy_identity_candidates(item))
            return None if record.strategy_id in identities or service._spec_runtime_owner_id(record) in identities else False
        if owner.deployment_key != record.deployment_key:
            return False
        return self._contract_matches(item, contract_id, local_symbol)

    @staticmethod
    def _same_order(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
        for key in ("id", "client_order_id"):
            if left.get(key) is not None and right.get(key) is not None:
                return str(left[key]) == str(right[key])
        # Adapter IDs can be reused by another client/account or after restart.
        return bool(left.get("adapter_order_id") is not None
                    and right.get("adapter_order_id") is not None
                    and str(left["adapter_order_id"]) == str(right["adapter_order_id"])
                    and left.get("account") and left.get("account") == right.get("account")
                    and left.get("adapter_id") and left.get("adapter_id") == right.get("adapter_id"))

    async def _reconcile_cancellations(self, record: Any, symbol: str) -> bool:
        tracked = [(key, value) for key, value in self._cancel_requested.items()
                   if value["record_key"] == record.deployment_key and value["symbol"] == symbol.upper()]
        if not tracked:
            return True
        history = await self._active_orders(symbol, history=True)
        now = datetime.now(timezone.utc)
        for key, value in tracked:
            observed = next((item for item in history if self._same_order(item, value["order"])), None)
            status = str(observed.get("status") or "") if observed else ""
            if status in _TERMINAL:
                self._cancel_requested.pop(key, None)
                self._cancel_confirmed.add(key)
                continue
            if status in _ACTIVE and (now - value["requested_at"]).total_seconds() >= 30:
                # Retrying an explicitly still-active cancellation is safe; an
                # absent/unknown snapshot never authorizes another action.
                self._cancel_requested.pop(key, None)
            else:
                self.service._append_exit_log(symbol=symbol, event="risk.no_overnight.cancel_pending",
                    level="WARN", details={"order_id": value["order"].get("id"),
                        "reason": "awaiting_terminal_order_state", "status": status or "unavailable"})
        return not any(value["record_key"] == record.deployment_key and value["symbol"] == symbol.upper()
                       for value in self._cancel_requested.values())

    async def _position_owner(self, position: Any, active_orders: list[Mapping[str, Any]]):
        service = self.service
        if not position.account or not (position.contract_id or position.local_symbol):
            return None, None
        # Account and qualified contract are part of the identity.  An old fill
        # in a different futures expiry must never claim this net position.
        history = await self._active_orders(position.symbol, history=True)
        items = []
        for item in [*history, *active_orders]:
            if service._normalize_account(service._order_mapping_value(item, "account")) != service._normalize_account(position.account):
                continue
            if position.contract_id:
                if service._to_int(service._order_mapping_value(item, "contract_id", "contractId", "con_id", "conId")) != position.contract_id:
                    continue
            elif str(service._order_mapping_value(item, "local_symbol", "localSymbol") or "").upper() != position.local_symbol.upper():
                continue
            filled = service._to_float(service._order_mapping_value(item, "filled_quantity", "filledQuantity", "filled"))
            if filled is None and str(item.get("status") or "") == OrderStatus.FILLED.value:
                filled = service._to_float(item.get("quantity"))
            if filled is None or filled <= 0:
                continue
            # Deduplicate an active partial fill also present in the history.
            if any(self._same_order(item, existing) for existing in items):
                continue
            items.append({**item, "filled_quantity": filled})
        timed = []
        for item in items:
            filled_at = service._parse_datetime_value(service._order_mapping_value(
                item, "position_opened_at", "positionOpenedAt", "executed_at", "executedAt", "filled_at", "filledAt"))
            if filled_at is None:
                return None, None
            timed.append((filled_at, item))
        timed.sort(key=lambda pair: (pair[0], str(pair[1].get("id") or "")), reverse=True)
        needed = abs(position.quantity)
        side = "BUY" if position.quantity > 0 else "SELL"
        identities = ()
        opened_at = None
        contributing_owners: set[tuple[Any, ...]] = set()
        for filled_at, item in timed:
            item_side = str(item.get("side") or item.get("action") or "").upper()
            if item_side not in {"BUY", "SELL"}:
                return None, None
            quantity = float(item["filled_quantity"])
            if item_side != side:
                needed += quantity
                continue
            if str(service._order_mapping_value(item, "position_effect", "positionEffect") or "").upper() in {"CLOSE", "REDUCE"}:
                return None, None
            needed -= min(needed, quantity)
            identities = service._order_strategy_identity_candidates(item)
            candidate = self._resolve_order_owner(item, position.symbol)
            contributing_owners.add(candidate.deployment_key if candidate is not None else ("unmanaged", *sorted(identities)))
            if len(contributing_owners) > 1:
                service._append_exit_log(symbol=position.symbol, event="risk.no_overnight.ownership_ambiguous",
                    level="ERROR", details={"reason": "multiple_strategy_owners_share_net_position",
                        "account": position.account, "contract_id": position.contract_id})
                return None, None
            opened_at = filled_at
            if needed <= service._exit_position_epsilon:
                return candidate, opened_at
        # A positive sum of opening fills is insufficient: earlier closes can
        # make the required opening lot fall outside this (incomplete) ledger.
        return None, None

    async def cancel_entries(self, record: Any, *, symbol: str,
                             account: str | None = None,
                             orders: list[Mapping[str, Any]] | None = None,
                             include_protective: bool = False,
                             contract_id: int | None = None, local_symbol: str | None = None) -> bool:
        """Return True only after each matching entry is confirmed terminal."""
        service = self.service
        orders = await self._active_orders(symbol) if orders is None else orders
        confirmed = await self._reconcile_cancellations(record, symbol)
        for order in orders:
            entry_match = self._entry_belongs_to_record(order, record, symbol, account, contract_id, local_symbol)
            protection_match = self._protective_belongs_to_record(order, record, symbol, account, contract_id, local_symbol) if include_protective else False
            if entry_match is None or protection_match is None:
                confirmed = False
                service._append_exit_log(symbol=symbol, event="risk.no_overnight.order_contract_unavailable",
                    level="ERROR", details={"order_id": order.get("id"), "reason": "unambiguous_order_owner_and_contract_required"})
                continue
            if not (entry_match or protection_match):
                continue
            order_id = service._to_int(order.get("id"))
            client_id = service._to_text(order.get("client_order_id"))
            adapter_id = service._to_text(order.get("adapter_order_id"))
            order_account = service._normalize_account(service._order_mapping_value(order, "account"))
            identity = f"{order_account}:{order_id}:{client_id}:{adapter_id}"
            if identity in self._cancel_confirmed:
                continue
            confirmed = False
            if order_id is None and client_id is None:
                service._append_exit_log(symbol=symbol, event="risk.no_overnight.cancel_failed",
                    level="ERROR", details={"reason": "entry_order_identifier_missing"})
                continue
            if identity in self._cancel_requested:
                service._append_exit_log(symbol=symbol, event="risk.no_overnight.cancel_pending",
                    level="WARN", details={"order_id": order_id, "reason": "awaiting_terminal_order_state"})
                continue
            self._cancel_requested[identity] = {"record_key": record.deployment_key, "symbol": symbol.upper(),
                "order": dict(order), "requested_at": datetime.now(timezone.utc)}
            try:
                response = await service._orders_client.cancel_order(
                    **service._order_identifier(order_id, client_id),
                    reason="no_overnight_positions",
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # No acknowledgement: allow the next reconciled sweep to retry
                # the same cancellation instead of waiting forever on a 422.
                self._cancel_requested.pop(identity, None)
                service._append_exit_log(symbol=symbol, event="risk.no_overnight.cancel_failed",
                    level="ERROR", details={"order_id": order_id, "reason": str(exc)})
                continue
            # Even a terminal response may race a fill.  The next authoritative
            # Orders + Account snapshot is required before requesting a close.
            if isinstance(response, Mapping) and str(response.get("status") or "") in _TERMINAL:
                self._cancel_requested.pop(identity, None)
                self._cancel_confirmed.add(identity)
            service._append_exit_log(symbol=symbol, event="risk.no_overnight.cancel_requested",
                details={"order_id": order_id, "status": response.get("status") if isinstance(response, Mapping) else None})
        return confirmed

    async def _tracked_protection_orders(self, record: Any, context: PositionRiskContext):
        service = self.service
        tracked = [
            (service._protective_stops, service._protective_stop_key(record=record, context=context), "protective_stop"),
            (service._take_profit_targets, service._take_profit_target_key(record=record, context=context), "take_profit_target"),
        ]
        if not any(mapping.get(key) is not None for mapping, key, _ in tracked):
            return [], True
        history = await self._active_orders(context.symbol, history=True)
        found = []
        ready = True
        for mapping, key, flag in tracked:
            state = mapping.get(key)
            if state is None:
                continue
            ref = {"id": state.order_id, "client_order_id": state.client_order_id}
            observed = next((item for item in history if self._same_order(item, ref)), None)
            if observed is None:
                service._append_exit_log(symbol=context.symbol, event="risk.no_overnight.protection_unavailable",
                    level="ERROR", details={"reason": "tracked_protection_terminal_state_required", "order_id": state.order_id})
                ready = False
                continue
            if str(observed.get("status") or "") in _TERMINAL:
                mapping.pop(key, None)
                # A fill may be the terminal state.  Re-read Account next cycle.
                ready = False
                continue
            if context.contract_id is not None and service._to_int(service._order_mapping_value(observed, "contract_id", "contractId", "conId")) != context.contract_id:
                continue
            if context.contract_id is None and str(service._order_mapping_value(observed, "local_symbol", "localSymbol") or "").upper() != str(context.local_symbol or "").upper():
                continue
            found.append({**observed, "strategy": service._spec_runtime_owner_id(record), flag: True})
        return found, ready

    async def tick(self, timestamp: datetime | None = None, *, discover=False) -> None:
        async with self._lock:
            registry = self.service._spec_runtime_registry
            has_policy = registry is not None and any(no_overnight_rules(record) for record in registry.records())
            if not discover and not has_policy and self._discovered:
                return
            await self._tick(timestamp)
            self._discovered = True

    async def _tick(self, timestamp: datetime | None) -> None:
        service = self.service
        registry = service._spec_runtime_registry
        store = service._state_store
        if registry is None or store is None:
            return
        # Read all active orders to recover deployments with pending entries but
        # no position after a restart.  This never touches disabled deployments.
        orders = await self._active_orders()
        positions = await service.refresh_positions_from_account(reason="no_overnight_discovery")
        if positions is None:
            positions = await store.list_positions()
        symbols = {str(item.get("symbol") or "").strip().upper() for item in orders}
        symbols.update(position.symbol for position in positions)
        for symbol in sorted(symbols - {""}):
            if service._spec_runtime_loader is not None:
                try:
                    await service._spec_runtime_loader(symbol)
                    service._spec_runtime_snapshot_unavailable.discard(symbol)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    service._append_exit_log(symbol=symbol, event="risk.no_overnight.snapshot_unavailable",
                        level="ERROR", details={"reason": str(exc)})
        active = tuple(record for record in registry.records() if no_overnight_rules(record))
        if not active:
            return
        blocked: set[tuple[Any, ...]] = set()
        for record in active:
            for symbol in symbols:
                if record not in registry.records_for_symbol(symbol):
                    continue
                entry_observed_at = timestamp or datetime.now(timezone.utc)
                await service.refresh_session_calendar(record, symbol, entry_observed_at)
                state = no_overnight_state(record, symbol=symbol, timestamp=entry_observed_at)
                if state is not None and state[1].get("entryBlocked"):
                    if not await self.cancel_entries(record, symbol=symbol, orders=orders):
                        blocked.add((*record.deployment_key, symbol.upper()))
        # Refresh after cancellations and before flattening.  A failed fetch
        # must not turn a stale quantity into an accidental reversing order.
        positions = await service.refresh_positions_from_account(reason="no_overnight_positions")
        if positions is None:
            service._append_exit_log(symbol="*", event="risk.no_overnight.position_unavailable",
                level="ERROR", details={"reason": "authoritative_account_refresh_failed"})
            return
        for position in positions:
            if abs(position.quantity) <= service._exit_position_epsilon:
                continue
            from .strategy_positions import contexts, projection_supported
            base = PositionRiskContext(symbol=position.symbol, quantity=position.quantity,
                avg_cost=position.avg_cost, account=position.account,
                local_symbol=position.local_symbol, contract_id=position.contract_id)
            if projection_supported(service):
                try:
                    candidates = [(service._resolve_spec_exit_record_for_position(context, require_attribution=True), context)
                                  for context in await contexts(service, base, refresh=True)]
                except Exception as exc:
                    service._append_exit_log(symbol=position.symbol, event="risk.no_overnight.attribution_unavailable",
                        level="ERROR", details={"reason": str(exc)})
                    continue
            else:
                record, opened_at = await self._position_owner(position, orders)
                base.position_opened_at = opened_at
                candidates = [(record, base)]
            for record, context in candidates:
                if record is None:
                    if any(no_overnight_rules(candidate) for candidate in registry.records_for_symbol(position.symbol)):
                        service._append_exit_log(symbol=position.symbol, event="risk.no_overnight.attribution_unavailable",
                            level="ERROR", details={"account": position.account})
                    continue
                if (*record.deployment_key, position.symbol.upper()) in blocked:
                    continue
                # Ownership resolution reads the current registry after awaited
                # Account/Orders calls. A concurrent SPEC reload may have replaced
                # the record refreshed above with one without local calendar rows.
                # Refresh this exact owner before interpreting missing rows as a
                # reason to liquidate; never copy evidence across registrations.
                # A fill can arrive while Account and Orders are being read.
                # Sample the live clock after both reads so that fill can be evaluated.
                position_entry = service._spec_position_opened_at(context)
                calendar_at = timestamp or datetime.now(timezone.utc)
                await service.refresh_session_calendar(record, position.symbol, calendar_at)
                # Calendar retrieval can outlast a brief broker/service clock
                # gap. Take the live observation after the last awaited read;
                # an explicit replay timestamp remains authoritative.
                observed_at = timestamp or datetime.now(timezone.utc)
                decision = no_overnight_exit_decision(record, symbol=position.symbol,
                    quantity=context.quantity, timestamp=observed_at, position_entry=position_entry)
                if decision is None:
                    continue
                price = await store.get_price(position.symbol, local_symbol=position.local_symbol,
                                              contract_id=position.contract_id)
                # A clock boundary requires no new tick.  Use a price only if known;
                # the existing execution planner owns its own quote/rejection gate.
                context.market_price = price.best_price() if price is not None else None
                tracked_orders, protections_ready = await self._tracked_protection_orders(record, context)
                if not protections_ready:
                    continue
                if not await self.cancel_entries(record, symbol=position.symbol,
                        account=position.account, orders=[*orders, *tracked_orders], include_protective=True,
                        contract_id=position.contract_id, local_symbol=position.local_symbol):
                    continue
                # Unknown/submitted close orders survive process restarts.  Wait
                # for broker reconciliation; never duplicate an uncertain exit.
                active_close = [item for item in orders
                    if str(item.get("symbol") or "").upper() == position.symbol.upper()
                    and service._normalize_account(service._order_mapping_value(item, "account")) == service._normalize_account(position.account)
                    and (service._to_int(service._order_mapping_value(item, "contract_id", "contractId", "con_id", "conId")) == position.contract_id
                         if position.contract_id else str(service._order_mapping_value(item, "local_symbol", "localSymbol") or "").upper() == str(position.local_symbol or "").upper())
                    and str(item.get("order_source") or "") == OrderSource.RISK.value
                    and (not context.position_owner_id or self._resolve_order_owner(item, position.symbol) is None
                         or self._resolve_order_owner(item, position.symbol).deployment_key == record.deployment_key)
                    and (str(service._order_mapping_value(item, "position_effect", "positionEffect") or "").upper() in {"CLOSE", "REDUCE"}
                         or service._order_mapping_value(item, "close_position", "reduce_only"))]
                if active_close:
                    service._append_exit_log(symbol=position.symbol, event="risk.no_overnight.exit_pending",
                        level="WARN", details={"reason": "awaiting_confirmed_exit_state", "order_id": active_close[0].get("id")})
                    continue
                current_session = no_overnight_state(record, symbol=position.symbol, timestamp=observed_at)
                if current_session is not None:
                    current_metrics = current_session[1].get("metrics") or {}
                    decision["metrics"].update({"executionSessionOpen": current_metrics.get("sessionOpen"),
                                                "executionSessionClose": current_metrics.get("sessionClose")})
                event = service._spec_exit_event_from_decision(record=record, context=context,
                    decision=decision, decision_trace_id=f"no-overnight:{uuid4().hex}")
                if event is not None:
                    service._append_exit_log(symbol=position.symbol, event="risk.no_overnight.flatten_required",
                        level="ERROR", details={"reason": decision.get("reason"),
                                                "reason_code": decision["metrics"].get("reasonCode"),
                                                "observed_at": observed_at.isoformat(),
                                                "position_opened_at": position_entry.isoformat() if position_entry else None,
                                                "position": position.quantity,
                                                "state": "awaiting_confirmed_flat_position"})
                    await service._handle_events((event,))
