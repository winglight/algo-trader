"""Explicitly armed ProjectX provider order adapter for the Phase 4 scope."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, date, datetime, timedelta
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
        activation_enabled = settings.get("provider_api_activation_enabled") is True
        local_device_attested = settings.get("local_personal_device_attested") is True
        device_id = str(settings.get("local_device_id") or "").strip()
        confirmed_account = str(settings.get("confirmed_account") or "").strip()
        confirmed_contract_id = str(settings.get("active_contract_id") or "").strip()
        confirmed_template_hash = str(settings.get("template_hash") or "").strip()
        configured_equity_floor = float(settings.get("provider_equity_floor") or 0.0)
        # Validate the irreversible provider boundary before constructing an
        # HTTP client. This also keeps malformed configuration independent of
        # optional transport dependencies.
        if not activation_enabled:
            raise ValueError("provider_api_activation_enabled=true is required")
        if not local_device_attested or not device_id:
            raise ValueError("provider_api requires a local personal device attestation")
        if not confirmed_account or not confirmed_contract_id:
            raise ValueError("provider_api requires confirmed account and active contract IDs")
        if confirmed_template_hash != RISK_TOPSTEP_50K.template_hash:
            raise ValueError("provider_api template hash does not match the installed Topstep template")
        if configured_equity_floor <= 0:
            raise ValueError("provider_api requires the current equity floor confirmed from TopstepX")

        super().__init__(settings, client=client, realtime_connections=realtime_connections)
        self.execution_mode = "provider_api"
        self._activation_enabled = activation_enabled
        self._local_device_attested = local_device_attested
        self._device_id = device_id
        self._confirmed_account = confirmed_account
        self._confirmed_contract_id = confirmed_contract_id
        self._confirmed_template_hash = confirmed_template_hash
        self._equity_floor = configured_equity_floor
        self._dry_run_state_path = Path(str(settings.get("state_path") or ""))
        self._risk_state_path = Path(
            str(settings.get("provider_risk_state_path") or "")
        ) if settings.get("provider_risk_state_path") else self._dry_run_state_path.with_name(
            f"{self._dry_run_state_path.stem}.provider-risk.json"
        )
        self._pending_state_path = Path(
            str(settings.get("provider_pending_state_path") or "")
        ) if settings.get("provider_pending_state_path") else self._dry_run_state_path.with_name(
            f"{self._dry_run_state_path.stem}.provider-pending.json"
        )
        self._mutation_lock = asyncio.Lock()
        self._pending_intents: list[dict[str, Any]] = []
        self._order_receipts: dict[str, dict[str, Any]] = {}
        self._risk_state_persisted_at: datetime | None = None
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
        self._restore_provider_risk_state()
        self._restore_pending_intents()
        self._emergency_in_progress = False

    async def start(self) -> None:
        await super().start()
        self._validate_provider_identity()
        self._archive_verified_flat_dry_run_state()
        self._persist_provider_risk_state()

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
            default_time_in_force="DAY",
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
            supports_screener=False,
            supports_options=False,
            supports_futures=True,
            default_asset_class="FUT",
            symbol_examples={"FUT": ["MNQ", "MES", "M2K"]},
            native={
                "symbols": ["MNQ"],
                "executionMode": "provider_api",
                "providerOrderApiEnabled": True,
                "providerAccountApiEnabled": True,
                "orderSnapshotsComplete": False,
                "positionSnapshotsComplete": False,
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
        if self._provider_working_orders():
            raise BrokerOrderError(
                "Provider execution cannot be armed with open orders",
                code="provider_activation_open_orders",
            )
        if self._pending_intents:
            raise BrokerOrderError(
                "Provider execution cannot be armed while an order outcome is unresolved",
                code="provider_order_outcome_unresolved",
            )
        if self._provider_risk_state.hard_breach or self._provider_risk_state.session_locked:
            raise BrokerOrderError(
                "Provider risk state is halted and cannot be armed",
                code="account_risk_halt",
            )
        self._require_observed_position()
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
        for order in self._provider_working_orders():
            try:
                await self._client.cancel_order(int(order["id"]))
            except Exception as exc:
                failures.append(f"cancel:{order.get('id')}:{type(exc).__name__}")
        if any(float(item.get("size") or 0.0) != 0 for item in self._positions):
            try:
                await self._client.close_contract()
            except Exception as exc:
                failures.append(f"flatten:{type(exc).__name__}")
        event = {
            "event": "provider_kill_switch_engaged",
            "timestamp": self._now_utc().isoformat(),
            "reason": normalized_reason,
            "failures": failures,
            "resultState": "AWAITING_NATIVE_RESULTS" if not failures else "COMMAND_FAILED",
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
            "riskStatePersistedAt": self._risk_state_persisted_at.isoformat()
            if self._risk_state_persisted_at
            else None,
            "pendingIntentCount": len(self._pending_intents),
            "unresolvedOrderOutcome": bool(self._pending_intents),
            "localDeviceId": self._device_id,
            "quote": quote,
            "audit": list(self._activation_audit),
        }

    async def _handle_realtime_event(self, target: str, arguments: list[Any]) -> None:
        if target == "GatewayUserOrder":
            order = next((item for item in reversed(arguments) if isinstance(item, Mapping)), {})
            if int(order.get("status") or 0) in {1, 6} and any(
                int(receipt.get("status") or 0) in {2, 3, 4, 5}
                and self._matches_retained_order(order, tag, receipt)
                for tag, receipt in self._order_receipts.items()
            ):
                return
        await super()._handle_realtime_event(target, arguments)
        if target == "GatewayUserOrder":
            self._settle_pending_order_callbacks()
            self._retain_terminal_order_callbacks()
        if target not in {"GatewayUserAccount", "GatewayUserPosition", "GatewayQuote"}:
            return
        await self._evaluate_provider_risk()

    async def _evaluate_provider_risk(self) -> None:
        if (self._emergency_in_progress or not self._account
                or self._confirmed_contract_id not in self._observed_position_contracts):
            return
        current = self._current_position()
        if current != 0 and self._quote is None:
            return
        balance = float(self._account.get("balance") or 0.0)
        unrealized = 0.0
        if current:
            position = self._positions[0]
            assert self._quote is not None
            mark = float(self._quote.get("lastPrice") or 0.0)
            unrealized = (mark - float(position.get("averagePrice") or 0.0)) * current * 2.0
        equity = balance + unrealized - (0.61 if current else 0.0)
        transition = self._provider_risk_state.advance(
            timestamp=self._now_utc(), equity=equity, balance=balance
        )
        self._equity_floor = self._provider_risk_state.equity_floor
        self._persist_provider_risk_state()
        if current == 0:
            if transition.hard_breach or transition.session_locked:
                self._armed = False
                self._kill_switch = True
            return
        local = self._now_utc().astimezone(CHICAGO)
        minute = local.hour * 60 + local.minute
        close_guard = 15 * 60 + 8 <= minute < SESSION_REOPEN_MINUTE
        buffer_guard = equity <= self._equity_floor + 150.0
        if (
            not close_guard
            and not buffer_guard
            and not transition.hard_breach
            and not transition.session_locked
        ):
            return
        reason = (
            "market_close_protection"
            if close_guard
            else "maximum_loss_limit"
            if transition.hard_breach
            else "maximum_loss_liquidation_buffer"
            if buffer_guard
            else "daily_loss_limit"
        )
        if self._kill_switch and any(event.get("event") == "provider_kill_switch_engaged"
                for event in self._activation_audit[-1:]):
            return
        self._emergency_in_progress = True
        try:
            await self.engage_kill_switch(reason=reason)
        finally:
            self._emergency_in_progress = False

    async def _reset_user_observations(self) -> None:
        await super()._reset_user_observations()
        self._armed = False
        self._kill_switch = True

    def _require_observed_position(self) -> None:
        if self._confirmed_contract_id not in self._observed_position_contracts:
            raise BrokerOrderError("Wait for a ProjectX position callback for the confirmed contract",
                code="provider_position_unobserved")

    async def place_future_order(self, request: FutureOrderRequest) -> OrderResult:
        async with self._mutation_lock:
            self._assert_armed()
            await self.ensure_connected()
            self._validate_request_shape(request)
            client_order_id = str(request.client_order_id or "").strip()
            if self._pending_intents:
                raise BrokerOrderError(
                    "An earlier ProjectX order outcome is unresolved",
                    code="provider_order_outcome_unresolved",
                )
            existing = self._find_order_by_client_id(client_order_id)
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
            intent = {
                "clientOrderId": client_order_id,
                "state": "submitting",
                "createdAt": self._now_utc().isoformat(),
                "payload": payload,
            }
            self._pending_intents = [intent]
            self._persist_pending_intents()
            try:
                order_id = await self._client.place_order(payload)
            except (BrokerConnectionError, BrokerContractError) as exc:
                recovered = self._pending_order_callback(intent)
                if recovered is not None:
                    self._pending_intents = []
                    self._cache_submitted_order(recovered)
                    self._persist_pending_intents()
                    return self._order_result(recovered)
                intent["state"] = "uncertain"
                intent["updatedAt"] = self._now_utc().isoformat()
                self._persist_pending_intents()
                self._armed = False
                self._kill_switch = True
                raise BrokerOrderError(
                    "ProjectX order outcome is uncertain; automatic retry is disabled",
                    code="order_outcome_uncertain",
                    details={"clientOrderId": client_order_id},
                ) from exc
            except BrokerOrderError:
                self._pending_intents = []
                self._persist_pending_intents()
                raise
            self._pending_intents = []
            self._cache_submitted_order(
                {
                    "id": order_id,
                    "accountId": int(self._account["id"]),
                    "contractId": self._confirmed_contract_id,
                    "status": 6,
                    "size": 1,
                    "fillVolume": 0,
                    "customTag": client_order_id,
                    "side": payload["side"],
                    "type": payload["type"],
                    "creationTimestamp": self._now_utc().isoformat(),
                    "updateTimestamp": self._now_utc().isoformat(),
                }
            )
            self._persist_pending_intents()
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
        self._require_observed_position()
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
        if self._provider_working_orders():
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

    def _restore_provider_risk_state(self) -> None:
        if not self._risk_state_path.exists():
            return
        payload = self._read_state_file(self._risk_state_path, "provider risk")
        expected = (1, self.adapter_id, self._confirmed_account, self._confirmed_contract_id)
        actual = (
            payload.get("schemaVersion"),
            payload.get("adapterId"),
            str(payload.get("account") or ""),
            str(payload.get("contractId") or ""),
        )
        if actual != expected or payload.get("templateHash") != self._confirmed_template_hash:
            raise BrokerContractError("Persisted provider risk state identity is invalid")
        try:
            persisted_floor = float(payload["equityFloor"])
            if persisted_floor < 0:
                raise ValueError
            self._equity_floor = max(self._equity_floor, persisted_floor)
            state = self._provider_risk_state
            state.equity_floor = self._equity_floor
            session = payload.get("currentSession")
            state.current_session = date.fromisoformat(str(session)) if session else None
            state.session_start_balance = float(payload["sessionStartBalance"])
            state.last_balance = float(payload["lastBalance"])
            state.hard_breach = bool(payload.get("hardBreach"))
            state.session_locked = bool(payload.get("sessionLocked"))
            self._risk_state_persisted_at = datetime.fromisoformat(
                str(payload["updatedAt"]).replace("Z", "+00:00")
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise BrokerContractError("Persisted provider risk state is malformed") from exc

    def _persist_provider_risk_state(self) -> None:
        updated = self._now_utc()
        state = self._provider_risk_state
        self._write_state_file(
            self._risk_state_path,
            {
                "schemaVersion": 1,
                "adapterId": self.adapter_id,
                "account": self._confirmed_account,
                "contractId": self._confirmed_contract_id,
                "templateHash": self._confirmed_template_hash,
                "equityFloor": self._equity_floor,
                "currentSession": state.current_session.isoformat()
                if state.current_session
                else None,
                "sessionStartBalance": state.session_start_balance,
                "lastBalance": state.last_balance,
                "hardBreach": state.hard_breach,
                "sessionLocked": state.session_locked,
                "updatedAt": updated.isoformat(),
            },
        )
        self._risk_state_persisted_at = updated

    def _restore_pending_intents(self) -> None:
        if not self._pending_state_path.exists():
            return
        payload = self._read_state_file(self._pending_state_path, "provider pending intent")
        expected = (1, self.adapter_id, self._confirmed_account, self._confirmed_contract_id)
        actual = (
            payload.get("schemaVersion"),
            payload.get("adapterId"),
            str(payload.get("account") or ""),
            str(payload.get("contractId") or ""),
        )
        intents = payload.get("intents")
        if actual != expected or not isinstance(intents, list):
            raise BrokerContractError("Persisted provider pending-intent state is invalid")
        self._pending_intents = [dict(item) for item in intents if isinstance(item, Mapping)]
        saved = payload.get("orderReceipts", {})
        if not isinstance(saved, dict) or not all(isinstance(item, dict) and item.get("id")
                and item.get("customTag") == tag and item.get("contractId") == self._confirmed_contract_id
                for tag, item in saved.items()):
            raise BrokerContractError("Persisted ProjectX order receipts are invalid")
        self._order_receipts = saved

    def _persist_pending_intents(self) -> None:
        self._write_state_file(
            self._pending_state_path,
            {
                "schemaVersion": 1,
                "adapterId": self.adapter_id,
                "account": self._confirmed_account,
                "contractId": self._confirmed_contract_id,
                "intents": self._pending_intents,
                "orderReceipts": self._order_receipts,
                "updatedAt": self._now_utc().isoformat(),
            },
        )

    def _settle_pending_order_callbacks(self) -> None:
        unresolved = []
        for intent in self._pending_intents:
            result = self._pending_order_callback(intent)
            if result is None:
                unresolved.append(intent)
            else:
                self._cache_submitted_order(result)
        if len(unresolved) != len(self._pending_intents):
            self._pending_intents = unresolved
            self._persist_pending_intents()

    def _pending_order_callback(self, intent: Mapping[str, Any]) -> Mapping[str, Any] | None:
        matches = [item for item in self._orders if item.get("customTag") == intent.get("clientOrderId")]
        if len(matches) != 1:
            return None
        item = matches[0]
        payload = intent["payload"]
        if not all(item.get(key) == payload.get(key) for key in ("accountId", "contractId", "side", "size", "type")):
            return None
        if item.get("status") not in {1, 2, 3, 4, 5, 6}:
            return None
        return item

    def _cache_submitted_order(self, order: Mapping[str, Any]) -> None:
        tag = order["customTag"]
        evidence = next((row for row in self._orders if row.get("id") == order.get("id")), order)
        # The HTTP acknowledgement proves the order identity. The User Hub
        # cache is reserved for broker callbacks with their native timestamps.
        self._order_receipts[tag] = dict(evidence)

    def _provider_working_orders(self) -> list[dict[str, Any]]:
        working = {str(order["id"]): order for order in self._working_orders()}
        for receipt in self._order_receipts.values():
            if int(receipt.get("status") or 0) in {1, 6}:
                working.setdefault(str(receipt["id"]), receipt)
        return list(working.values())

    async def request_open_orders(self) -> list[TradeUpdate]:
        await self.ensure_connected()
        return [self._order_update(order, source="callback_cache.open_orders")
                for order in self._provider_working_orders()]

    def _retain_terminal_order_callbacks(self) -> None:
        terminal = {str(order.get("id")): order for order in self._orders
                    if int(order.get("status") or 0) in {2, 3, 4, 5}}
        changed = False
        for tag, receipt in self._order_receipts.items():
            if int(receipt.get("status") or 0) not in {1, 6}:
                continue
            observed = terminal.get(str(receipt["id"]))
            if observed is not None and self._matches_retained_order(observed, tag, receipt):
                self._order_receipts[tag] = {**observed, "customTag": tag}
                changed = True
        if changed:
            self._persist_pending_intents()

    def _matches_retained_order(self, order, tag, receipt) -> bool:
        return (str(order.get("id")) == str(receipt["id"])
                and order.get("customTag") in (None, "", tag)
                and str(order.get("accountId")) == str(receipt.get("accountId")) == str(self._account.get("id"))
                and order.get("contractId") == receipt.get("contractId"))

    @staticmethod
    def _read_state_file(path: Path, label: str) -> dict[str, Any]:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise BrokerContractError(f"Persisted {label} state is invalid") from exc
        if not isinstance(payload, dict):
            raise BrokerContractError(f"Persisted {label} state is invalid")
        return payload

    @staticmethod
    def _write_state_file(path: Path, payload: Mapping[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(f"{path.suffix}.tmp")
        temporary.write_text(
            json.dumps(payload, sort_keys=True, separators=(",", ":")),
            encoding="utf-8",
        )
        temporary.replace(path)

    def _find_order_by_client_id(self, client_order_id: str) -> Mapping[str, Any] | None:
        matches = [item for item in self._orders if str(item.get("customTag") or "") == client_order_id
                   and str(item.get("contractId") or "") == self._confirmed_contract_id]
        if len(matches) > 1:
            raise BrokerOrderError(
                "Duplicate ProjectX orders share the same client_order_id",
                code="provider_duplicate_order_detected",
            )
        retained = self._order_receipts.get(client_order_id)
        if matches and retained is not None and str(matches[0].get("id")) != str(retained.get("id")):
            raise BrokerOrderError("ProjectX order callback conflicts with its retained receipt",
                code="provider_duplicate_order_detected")
        return matches[0] if matches else retained

    def _order_result(self, item: Mapping[str, Any]) -> OrderResult:
        update = self._order_update(item, source="received_order_result")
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
