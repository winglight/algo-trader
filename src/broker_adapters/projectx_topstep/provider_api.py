"""Explicitly armed ProjectX provider order adapter for the Phase 4 scope."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from shutil import copy2
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from ati_shared_sdk.common.broker.adapter import BrokerAdapterManifest, BrokerCapabilities
from ati_shared_sdk.common.broker.dto import FutureOrderRequest, OrderResult
from ati_shared_sdk.common.broker.errors import (
    BrokerConnectionError,
    BrokerContractError,
    BrokerOrderError,
)
from ati_shared_sdk.common.execution_templates import RISK_TOPSTEP_50K
from ati_shared_sdk.common.prop_evaluation import AccountRuleState
from ati_shared_sdk.common.trade_update import TradeUpdate

from .client import ProjectXGatewayClient
from .read_only import ProjectXTopstepReadOnlyAdapter


CHICAGO = ZoneInfo("America/Chicago")
CLIENT_ORDER_ID = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
ORDER_TYPES = {"LMT": 1, "MKT": 2, "STP": 4}
NO_ENTRY_START_MINUTE = 15 * 60 + 5
SESSION_REOPEN_MINUTE = 17 * 60


class ProjectXTopstepProviderAdapter(ProjectXTopstepReadOnlyAdapter):
    """One-account, one-MNQ provider adapter with a manual arming gate."""

    def __init__(
        self,
        settings: Mapping[str, Any],
        *,
        client: ProjectXGatewayClient | None = None,
        realtime_connections: list[Any] | None = None,
    ) -> None:
        super().__init__(settings, client=client, realtime_connections=realtime_connections)
        self.execution_mode = "provider_api"
        self._activation_enabled = settings.get("provider_api_activation_enabled") is True
        self._local_device_attested = settings.get("local_personal_device_attested") is True
        self._device_id = str(settings.get("local_device_id") or "").strip()
        self._confirmed_account = str(settings.get("confirmed_account") or "").strip()
        self._confirmed_contract_id = str(settings.get("active_contract_id") or "").strip()
        self._confirmed_template_hash = str(settings.get("template_hash") or "").strip()
        self._equity_floor = float(settings.get("provider_equity_floor") or 0.0)
        self._dry_run_state_path = Path(str(settings.get("state_path") or ""))
        self._armed = False
        self._kill_switch = True
        self._activation_audit: list[dict[str, Any]] = []
        configured_clock = settings.get("clock")
        self._provider_clock = configured_clock if callable(configured_clock) else lambda: datetime.now(UTC)
        self._provider_risk_state = AccountRuleState(
            risk_spec=RISK_TOPSTEP_50K.materialize(),
            initial_balance=self._equity_floor + 2000.0,
            timezone_name="America/Chicago",
            session_reopen_time="17:00",
        )
        self._provider_risk_state.equity_floor = self._equity_floor
        self._emergency_in_progress = False
        if not self._activation_enabled:
            raise ValueError("provider_api_activation_enabled=true is required")
        if not self._local_device_attested or not self._device_id:
            raise ValueError("provider_api requires a local personal device attestation")
        if not self._confirmed_account or not self._confirmed_contract_id:
            raise ValueError("provider_api requires confirmed account and active contract IDs")
        if self._confirmed_template_hash != RISK_TOPSTEP_50K.template_hash:
            raise ValueError("provider_api template hash does not match the installed Topstep template")
        if self._equity_floor <= 0:
            raise ValueError("provider_api requires the current equity floor confirmed from TopstepX")

    async def start(self) -> None:
        await super().start()
        self._validate_provider_identity()
        self._archive_verified_flat_dry_run_state()

    def manifest(self) -> BrokerAdapterManifest:
        return BrokerAdapterManifest(
            adapter_id=self.adapter_id,
            display_name="TopstepX / ProjectX Adapter",
            adapter_version="0.3.0",
            protocol_version="1.0",
            environment="PAPER" if not self._client.live else "LIVE",
            entrypoint="src.broker_adapters.projectx_topstep:create_adapter",
            capabilities=self.capabilities(),
        )

    def capabilities(self) -> BrokerCapabilities:
        environment = "PAPER" if not self._client.live else "LIVE"
        return BrokerCapabilities(
            adapter_name=self.adapter_id,
            environment=environment,
            asset_classes={"FUT"},
            order_types=set(ORDER_TYPES),
            time_in_force={"DAY"},
            market_data_streams={"historical_bars", "realtime_price", "tick_by_tick"},
            account_features={"summary", "positions", "pnl", "position_updates"},
            supports_fractional=False,
            supports_shorting=True,
            supports_replace=True,
            supports_partial_fills=True,
            supports_scanner=False,
            supports_options=False,
            supports_futures=True,
            default_asset_class="FUT",
            symbol_examples={"FUT": ["MNQ", "MES", "M2K"]},
            native={
                "symbols": ["MNQ"],
                "executionMode": "provider_api",
                "providerOrderApiEnabled": True,
                "providerAccountApiEnabled": True,
                "maxOrderQuantity": 1,
                "armed": self._armed,
                "killSwitch": self._kill_switch,
            },
        )

    async def arm_provider_execution(self, confirmation: Mapping[str, Any]) -> dict[str, Any]:
        self._validate_provider_identity()
        expected = {
            "account": self._confirmed_account,
            "contractId": self._confirmed_contract_id,
            "templateHash": self._confirmed_template_hash,
            "quantity": 1,
            "localDeviceId": self._device_id,
            "confirm": True,
        }
        if dict(confirmation) != expected:
            raise BrokerOrderError(
                "Provider activation confirmation does not exactly match the configured scope",
                code="provider_activation_confirmation_invalid",
            )
        if self._orders:
            raise BrokerOrderError(
                "Provider execution cannot be armed with open orders",
                code="provider_activation_open_orders",
            )
        if any(float(item.get("size") or 0.0) != 0 for item in self._positions):
            raise BrokerOrderError(
                "Provider execution cannot be armed with an open position",
                code="provider_activation_open_position",
            )
        if self._quote is None:
            raise BrokerOrderError(
                "A current ProjectX quote is required before arming",
                code="provider_activation_quote_required",
            )
        self._armed = True
        self._kill_switch = False
        event = {
            "event": "provider_execution_armed",
            "timestamp": self._now_utc().isoformat(),
            "account": self._confirmed_account,
            "contractId": self._confirmed_contract_id,
            "templateHash": self._confirmed_template_hash,
            "quantity": 1,
            "localDeviceId": self._device_id,
        }
        self._activation_audit.append(event)
        return self.provider_status()

    async def engage_kill_switch(self, *, reason: str) -> dict[str, Any]:
        normalized_reason = str(reason or "").strip()
        if not normalized_reason:
            raise BrokerOrderError(
                "Kill switch reason is required", code="kill_switch_reason_required"
            )
        self._kill_switch = True
        self._armed = False
        failures: list[str] = []
        for order in list(self._orders):
            try:
                await self._client.cancel_order(int(order["id"]))
            except Exception as exc:
                failures.append(f"cancel:{order.get('id')}:{type(exc).__name__}")
        if any(float(item.get("size") or 0.0) != 0 for item in self._positions):
            try:
                await self._client.close_contract()
            except Exception as exc:
                failures.append(f"flatten:{type(exc).__name__}")
        await self._reconcile(reason="kill_switch")
        event = {
            "event": "provider_kill_switch_engaged",
            "timestamp": self._now_utc().isoformat(),
            "reason": normalized_reason,
            "failures": failures,
        }
        self._activation_audit.append(event)
        if failures:
            raise BrokerOrderError(
                "Kill switch could not fully cancel and flatten provider state",
                code="kill_switch_incomplete",
                details={"failures": failures},
            )
        return self.provider_status()

    def provider_status(self) -> dict[str, Any]:
        quote = None
        if self._quote is not None:
            price = self._price_from_quote(self._quote)
            quote = {
                "symbol": "MNQ",
                "bid": price.bid,
                "ask": price.ask,
                "last": price.last,
                "timestamp": price.timestamp.isoformat(),
            }
        return {
            "schemaVersion": 1,
            "adapterId": self.adapter_id,
            "executionMode": "provider_api",
            "armed": self._armed,
            "killSwitch": self._kill_switch,
            "account": self._confirmed_account,
            "contractId": self._confirmed_contract_id,
            "templateHash": self._confirmed_template_hash,
            "maxOrderQuantity": 1,
            "equityFloor": self._equity_floor,
            "localDeviceId": self._device_id,
            "quote": quote,
            "audit": list(self._activation_audit),
        }

    async def _handle_realtime_event(self, target: str, arguments: list[Any]) -> None:
        await super()._handle_realtime_event(target, arguments)
        if target not in {"GatewayUserAccount", "GatewayUserPosition", "GatewayQuote"}:
            return
        await self._evaluate_provider_risk()

    async def _evaluate_provider_risk(self) -> None:
        if self._emergency_in_progress or not self._positions:
            return
        current = self._current_position()
        if current == 0 or self._quote is None:
            return
        balance = float(self._account.get("balance") or 0.0)
        position = self._positions[0]
        mark = float(self._quote.get("lastPrice") or 0.0)
        unrealized = (mark - float(position.get("averagePrice") or 0.0)) * current * 2.0
        equity = balance + unrealized - 0.61
        transition = self._provider_risk_state.advance(
            timestamp=self._now_utc(), equity=equity, balance=balance
        )
        self._equity_floor = self._provider_risk_state.equity_floor
        local = self._now_utc().astimezone(CHICAGO)
        minute = local.hour * 60 + local.minute
        close_guard = 15 * 60 + 8 <= minute < SESSION_REOPEN_MINUTE
        buffer_guard = equity <= self._equity_floor + 150.0
        if not close_guard and not buffer_guard and not transition.hard_breach:
            return
        reason = (
            "market_close_protection"
            if close_guard
            else "maximum_loss_limit"
            if transition.hard_breach
            else "maximum_loss_liquidation_buffer"
        )
        self._emergency_in_progress = True
        try:
            await self.engage_kill_switch(reason=reason)
        finally:
            self._emergency_in_progress = False

    async def place_future_order(self, request: FutureOrderRequest) -> OrderResult:
        self._assert_armed()
        await self.ensure_connected()
        self._validate_request_shape(request)
        client_order_id = str(request.client_order_id or "").strip()
        existing = await self._find_order_by_client_id(client_order_id)
        if existing is not None:
            return self._order_result(existing)
        await self._provider_preflight(request)
        order_type = ORDER_TYPES.get(request.order_type)
        if order_type is None:
            raise BrokerOrderError(
                f"ProjectX provider mode does not support {request.order_type}",
                code="order_type_not_supported",
            )
        bracket_payload = self._bracket_payload(request.adapter_parameters)
        payload = {
            "accountId": int(self._account["id"]),
            "contractId": self._confirmed_contract_id,
            "type": order_type,
            "side": 0 if request.side == "BUY" else 1,
            "size": 1,
            "limitPrice": request.limit_price,
            "stopPrice": request.stop_price,
            "trailPrice": None,
            "customTag": client_order_id,
            **bracket_payload,
        }
        try:
            order_id = await self._client.place_order(payload)
        except BrokerConnectionError as exc:
            recovered = await self._recover_uncertain_order(client_order_id)
            if recovered is not None:
                return self._order_result(recovered)
            raise BrokerOrderError(
                "ProjectX order outcome is uncertain; automatic retry is disabled",
                code="order_outcome_uncertain",
                details={"clientOrderId": client_order_id},
            ) from exc
        return OrderResult(
            adapter_id=self.adapter_id,
            adapter_order_id=str(order_id),
            status="PendingSubmit",
            filled=0.0,
            remaining=1.0,
            avg_fill_price=None,
            contract=self._contract_payload(),
            adapter_order_ref=client_order_id,
            adapter_metadata={
                "schemaVersion": 1,
                "native": {
                    "executionMode": "provider_api",
                    "contractId": self._confirmed_contract_id,
                },
            },
        )

    async def cancel_order(self, order_id: int | str) -> None:
        await self.ensure_connected()
        try:
            numeric_id = int(str(order_id))
        except ValueError as exc:
            raise BrokerOrderError("ProjectX order ID must be numeric") from exc
        await self._client.cancel_order(numeric_id)

    async def modify_order(
        self,
        order_id: int | str,
        *,
        quantity: int | None = None,
        limit_price: float | None = None,
        stop_price: float | None = None,
    ) -> None:
        self._assert_armed()
        if quantity not in {None, 1}:
            raise BrokerOrderError(
                "Phase 4 provider mode permits quantity 1 only",
                code="provider_quantity_limit",
            )
        await self._client.modify_order(
            int(str(order_id)),
            size=quantity,
            limit_price=limit_price,
            stop_price=stop_price,
        )

    async def flatten_position(self) -> None:
        await self.ensure_connected()
        await self._client.close_contract()

    async def partial_close_position(self, quantity: int) -> None:
        await self.ensure_connected()
        if int(quantity) != 1:
            raise BrokerOrderError(
                "Phase 4 provider mode permits a one-contract partial close only",
                code="provider_quantity_limit",
            )
        await self._client.partial_close_contract(1)

    def _order_update(self, item: Mapping[str, Any], *, source: str) -> TradeUpdate:
        update = super()._order_update(item, source=source)
        native = dict(update.adapter_metadata.get("native") or {})
        native["executionMode"] = "provider_api"
        update.adapter_metadata = {"schemaVersion": 1, "native": native}
        return update

    def _trade_update(self, item: Mapping[str, Any], *, source: str) -> TradeUpdate:
        update = super()._trade_update(item, source=source)
        native = dict(update.adapter_metadata.get("native") or {})
        native["executionMode"] = "provider_api"
        update.adapter_metadata = {"schemaVersion": 1, "native": native}
        return update

    async def _provider_preflight(self, request: FutureOrderRequest) -> None:
        self._assert_armed()
        await self.ensure_connected()
        self._validate_request_shape(request)
        if self._account.get("canTrade") is not True:
            raise BrokerOrderError("ProjectX account cannot trade", code="provider_account_not_tradeable")
        now = self._now_utc().astimezone(CHICAGO)
        minute = now.hour * 60 + now.minute
        current = self._current_position()
        projected = current + (1 if request.side == "BUY" else -1)
        if NO_ENTRY_START_MINUTE <= minute < SESSION_REOPEN_MINUTE and abs(projected) > abs(current):
            raise BrokerOrderError("New exposure is blocked near the Topstep close", code="market_close_entry_blocked")
        if abs(projected) > 1:
            raise BrokerOrderError("Provider mode position limit is 1 MNQ", code="position_limit_exceeded")
        if self._orders:
            raise BrokerOrderError("An open provider order already exists", code="provider_open_order_exists")
        if self._quote is None:
            raise BrokerOrderError("A current provider quote is required", code="provider_quote_required")
        quote_time = self._price_from_quote(self._quote).timestamp
        if (self._now_utc() - quote_time).total_seconds() > 5:
            raise BrokerOrderError("ProjectX quote is stale", code="provider_quote_stale")
        balance = float(self._account.get("balance") or 0.0)
        unrealized = 0.0
        if current:
            position = self._positions[0]
            mark = float(self._quote.get("lastPrice") or 0.0)
            unrealized = (mark - float(position.get("averagePrice") or 0.0)) * current * 2.0
        estimated_equity = balance + unrealized - (0.61 if current else 0.0)
        if estimated_equity <= self._equity_floor + 150.0:
            raise BrokerOrderError("Provider equity is inside the MLL liquidation buffer", code="account_risk_halt")

    def _validate_request_shape(self, request: FutureOrderRequest) -> None:
        if request.symbol.upper() != "MNQ" or (
            request.local_symbol
            and request.local_symbol.upper() != str(self._contract.get("name") or "").upper()
        ):
            raise BrokerOrderError(
                "Provider mode permits the confirmed MNQ contract only",
                code="unsupported_instrument",
            )
        if float(request.quantity) != 1.0:
            raise BrokerOrderError(
                "Phase 4 provider mode permits quantity 1 only",
                code="provider_quantity_limit",
            )
        if request.tif != "DAY":
            raise BrokerOrderError(
                "ProjectX provider mode requires DAY time-in-force",
                code="tif_not_supported",
            )
        client_order_id = str(request.client_order_id or "").strip()
        if not CLIENT_ORDER_ID.fullmatch(client_order_id):
            raise BrokerOrderError(
                "A unique 1-64 character client_order_id is required",
                code="client_order_id_required",
            )

    def _assert_armed(self) -> None:
        if not self._armed or self._kill_switch:
            raise BrokerOrderError(
                "ProjectX provider execution is not armed",
                code="provider_execution_not_armed",
            )

    def _validate_provider_identity(self) -> None:
        if str(self._account.get("id")) != self._confirmed_account and str(
            self._account.get("name") or ""
        ) != self._confirmed_account:
            raise BrokerContractError("Confirmed ProjectX account does not match provider snapshot")
        if str(self._contract.get("id") or "") != self._confirmed_contract_id:
            raise BrokerContractError("Confirmed ProjectX contract does not match active contract snapshot")

    def _archive_verified_flat_dry_run_state(self) -> None:
        if not self._dry_run_state_path.is_file():
            raise BrokerContractError("A persisted dry-run state is required before provider activation")
        try:
            payload = json.loads(self._dry_run_state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise BrokerContractError("The persisted dry-run state is invalid") from exc
        identity = (
            payload.get("schemaVersion"),
            payload.get("adapterId"),
            payload.get("executionMode"),
            payload.get("feeProfileId"),
        )
        if identity[:3] != (1, "projectx_topstep", "dry_run") or identity[3] not in {
            "fee_profile.topstepx.2026_07_20",
            "fee_profile.topstepx_index_futures.2026_08_02",
        }:
            raise BrokerContractError("The persisted dry-run state identity is invalid")
        open_orders = [item for item in payload.get("orders", []) if item.get("status") in {"Submitted", "PendingSubmit"}]
        if payload.get("positions") or open_orders:
            raise BrokerContractError("Dry-run account must be flat with no working orders before provider activation")
        archive = self._dry_run_state_path.with_name(
            f"{self._dry_run_state_path.stem}.provider-activation-archive.json"
        )
        if not archive.exists():
            copy2(self._dry_run_state_path, archive)

    async def _find_order_by_client_id(self, client_order_id: str) -> Mapping[str, Any] | None:
        rows = await self._client.orders(start=self._now_utc() - timedelta(hours=72))
        matches = [item for item in rows if str(item.get("customTag") or "") == client_order_id]
        if len(matches) > 1:
            raise BrokerOrderError(
                "Duplicate ProjectX orders share the same client_order_id",
                code="provider_duplicate_order_detected",
            )
        return matches[0] if matches else None

    async def _recover_uncertain_order(self, client_order_id: str) -> Mapping[str, Any] | None:
        try:
            return await self._find_order_by_client_id(client_order_id)
        except Exception:
            return None

    def _order_result(self, item: Mapping[str, Any]) -> OrderResult:
        update = self._order_update(item, source="idempotency_reconciliation")
        return OrderResult(
            adapter_id=self.adapter_id,
            adapter_order_id=str(item.get("id") or ""),
            status=str(update.status or "Unknown"),
            filled=float(update.filled or 0.0),
            remaining=float(update.remaining or 0.0),
            avg_fill_price=update.avg_fill_price,
            contract=self._contract_payload(),
            adapter_order_ref=str(item.get("customTag") or "") or None,
            adapter_metadata=update.adapter_metadata or {"schemaVersion": 1, "native": {}},
        )

    @staticmethod
    def _bracket_payload(parameters: Mapping[str, Any]) -> dict[str, Any]:
        allowed = {"stopLossTicks", "takeProfitTicks"}
        unknown = set(parameters) - allowed
        if unknown:
            raise BrokerOrderError(
                "Unsupported ProjectX adapter_parameters",
                code="invalid_adapter_parameters",
                details={"keys": sorted(unknown)},
            )
        payload: dict[str, Any] = {}
        for key, output_key, order_type in (
            ("stopLossTicks", "stopLossBracket", 4),
            ("takeProfitTicks", "takeProfitBracket", 1),
        ):
            if key not in parameters:
                continue
            try:
                ticks = int(parameters[key])
            except (TypeError, ValueError) as exc:
                raise BrokerOrderError(f"{key} must be a positive integer") from exc
            if ticks <= 0:
                raise BrokerOrderError(f"{key} must be a positive integer")
            payload[output_key] = {"ticks": ticks, "type": order_type}
        return payload

    def _current_position(self) -> int:
        total = 0
        for item in self._positions:
            if str(item.get("contractId") or "") != self._confirmed_contract_id:
                raise BrokerOrderError(
                    "An unsupported provider position is present",
                    code="unsupported_provider_position",
                )
            position_type = int(item.get("type") or 0)
            if position_type not in {1, 2}:
                raise BrokerContractError("Unknown ProjectX position type")
            total += int(item.get("size") or 0) * (1 if position_type == 1 else -1)
        return total

    def _now_utc(self) -> datetime:
        value = self._provider_clock()
        if not isinstance(value, datetime):
            raise ValueError("provider clock must return datetime")
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
