"""TopstepX / ProjectX adapter with a fail-closed local dry-run mode.

Dry-run deliberately has no provider client dependency.  Orders, fills,
account state, fees and generic account-rule state remain local and are
persisted atomically.  Provider-backed modes are separate implementations;
until those phases are installed they fail closed during construction.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict
from datetime import UTC, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Mapping
from zoneinfo import ZoneInfo

from ati_shared_sdk.common.broker.adapter import (
    BrokerAdapterManifest,
    BrokerCapabilities,
)
from ati_shared_sdk.common.broker.dto import (
    AccountSummaryItem,
    RealTimePrice,
    StockOrderRequest,
)
from ati_shared_sdk.common.broker.errors import BrokerCapabilityError, BrokerOrderError
from ati_shared_sdk.common.execution_templates import (
    FeeFill,
    RISK_TOPSTEP_50K,
    TOPSTEP_PRODUCT_MULTIPLIERS,
    TOPSTEP_SUPPORTED_FUTURE_ROOTS,
    calculate_fill_fees,
    resolve_fee_profile,
)
from ati_shared_sdk.common.prop_evaluation import AccountRuleState, evaluate_account_path
from ati_shared_sdk.common.trade_update import TradeUpdate

from src.broker_adapters.sim.adapter import (
    SimBrokerAdapter,
    SimOrder,
    SimPosition,
)


DRY_RUN = "dry_run"
READ_ONLY = "read_only"
PROVIDER_API = "provider_api"
SUPPORTED_EXECUTION_MODES = {DRY_RUN, READ_ONLY, PROVIDER_API}
DEFAULT_FEE_PROFILE_ID = "fee_profile.topstepx_index_futures.2026_08_02"
LEGACY_FEE_PROFILE_ID = "fee_profile.topstepx.2026_07_20"
STATE_SCHEMA_VERSION = 1
CHICAGO = ZoneInfo("America/Chicago")
NO_ENTRY_START = time(15, 5)
FORCE_FLATTEN_START = time(15, 8)
SESSION_REOPEN = time(17, 0)
LIQUIDATION_BUFFER = 150.0


class ProjectXTopstepAdapter(SimBrokerAdapter):
    """Local Topstep-compatible execution adapter.

    The current implementation intentionally enables only ``dry_run``.  It
    rejects the two provider-backed modes instead of silently falling back to
    simulated execution.
    """

    adapter_id = "projectx_topstep"

    def __init__(self, settings: Mapping[str, Any] | None = None) -> None:
        settings = dict(settings or {})
        self.execution_mode = str(settings.get("execution_mode") or DRY_RUN).strip().lower()
        if self.execution_mode not in SUPPORTED_EXECUTION_MODES:
            raise ValueError("execution_mode must be dry_run, read_only, or provider_api")
        if self.execution_mode != DRY_RUN:
            raise BrokerCapabilityError(
                f"ProjectX {self.execution_mode} mode is not installed",
                code="projectx_execution_mode_not_implemented",
                details={"executionMode": self.execution_mode},
            )
        fee_profile_id = str(settings.get("fee_profile_id") or DEFAULT_FEE_PROFILE_ID)
        if fee_profile_id != DEFAULT_FEE_PROFILE_ID:
            raise ValueError(f"dry-run requires fee profile {DEFAULT_FEE_PROFILE_ID}")
        allowed_roots = tuple(
            str(item).strip().upper()
            for item in settings.get("allowed_roots", TOPSTEP_SUPPORTED_FUTURE_ROOTS)
        )
        unsupported_roots = sorted(set(allowed_roots) - set(TOPSTEP_SUPPORTED_FUTURE_ROOTS))
        if not allowed_roots or unsupported_roots:
            raise ValueError(
                f"Topstep 50K dry-run unsupported roots: {unsupported_roots or ['<empty>']}"
            )
        self._allowed_roots = tuple(dict.fromkeys(allowed_roots))

        self._fee_profile = resolve_fee_profile(fee_profile_id)
        self._fee_profile_id = fee_profile_id
        self._state_path = Path(
            str(settings.get("state_path") or "logs/projectx_topstep/dry_run_state.json")
        ).expanduser()
        self._provider_transport = settings.get("provider_transport")
        self._provider_call_count = 0
        configured_clock = settings.get("clock")
        self._clock: Callable[[], datetime] = (
            configured_clock if callable(configured_clock) else lambda: datetime.now(UTC)
        )
        self._emergency_flattening = False
        self._settled_balance = float(settings.get("initial_cash") or 50_000.0)
        self._fees_paid = 0.0
        self._risk_points: list[dict[str, Any]] = []
        self._risk_transitions: list[dict[str, Any]] = []
        self._account_rule_state = self._new_account_rule_state(self._settled_balance)

        sim_settings = {
            **settings,
            "account": str(settings.get("account") or "TOPSTEP-DRYRUN-50K"),
            "currency": "USD",
            "initial_cash": self._settled_balance,
            "commission_per_order": 0.0,
            "slippage_bps": float(settings.get("slippage_bps") or 0.0),
            "seed": int(settings.get("seed") or 20260721),
        }
        super().__init__(sim_settings)
        self._instruments = {root: self._instruments[root] for root in self._allowed_roots}
        self._bars = {root: self._bars[root] for root in self._allowed_roots}
        self._generated_sessions = {root: self._generated_sessions[root] for root in self._allowed_roots}
        self._restore_state_if_present()

    @property
    def provider_call_count(self) -> int:
        return self._provider_call_count

    @property
    def fee_profile_id(self) -> str:
        return self._fee_profile_id

    def manifest(self) -> BrokerAdapterManifest:
        return BrokerAdapterManifest(
            adapter_id=self.adapter_id,
            display_name="TopstepX / ProjectX Adapter",
            adapter_version="0.1.0",
            protocol_version="1.0",
            environment="SIMULATED",
            entrypoint="src.broker_adapters.projectx_topstep:create_adapter",
            capabilities=self.capabilities(),
        )

    def capabilities(self) -> BrokerCapabilities:
        return BrokerCapabilities(
            adapter_name=self.adapter_id,
            environment="SIMULATED",
            asset_classes={"FUT"},
            order_types={"MKT", "LMT", "STP", "STP LMT"},
            time_in_force={"DAY", "GTC"},
            market_data_streams={"historical_bars", "realtime_price", "tick_by_tick"},
            account_features={"summary", "positions", "pnl", "position_updates"},
            supports_fractional=False,
            supports_shorting=True,
            supports_replace=False,
            supports_partial_fills=False,
            supports_scanner=False,
            supports_options=False,
            supports_futures=True,
            default_asset_class="FUT",
            symbol_examples={"FUT": ["MNQ", "MES", "M2K"]},
            native={
                "symbols": list(self._allowed_roots),
                "executionMode": self.execution_mode,
                "feeProfileId": self._fee_profile_id,
                "providerOrderApiEnabled": False,
                "providerAccountApiEnabled": False,
            },
        )

    async def place_stock_order(self, request: StockOrderRequest) -> Any:
        raise BrokerCapabilityError(
            "Topstep 50K dry-run permits futures only",
            code="unsupported_instrument",
            details={"symbol": request.symbol, "supported": list(self._allowed_roots)},
        )

    async def _place_order(self, **kwargs: Any) -> Any:
        await self._evaluate_risk_and_safety()
        if self._account_rule_state.hard_breach:
            raise BrokerOrderError(
                "Account is halted after a maximum-loss breach",
                code="account_risk_halt",
            )
        if self._account_rule_state.session_locked:
            raise BrokerOrderError(
                "Account is locked for the current trading session",
                code="account_session_locked",
            )
        symbol = str(kwargs.get("symbol") or "").strip().upper()
        if symbol not in self._allowed_roots:
            raise BrokerCapabilityError(
                f"Unsupported Topstep dry-run instrument: {symbol or '<empty>'}",
                code="unsupported_instrument",
                details={"symbol": symbol, "supported": list(self._allowed_roots)},
            )
        if self._no_entry_window() and self._would_increase_exposure(
            symbol=symbol,
            side=str(kwargs.get("side") or ""),
            quantity=float(kwargs.get("quantity") or 0.0),
        ):
            raise BrokerOrderError(
                f"New {symbol} exposure is blocked from 15:05 until 17:00 America/Chicago",
                code="market_close_entry_blocked",
            )
        self._validate_projected_position(
            symbol=symbol,
            side=str(kwargs.get("side") or ""),
            quantity=float(kwargs.get("quantity") or 0.0),
        )
        result = await super()._place_order(**kwargs)
        self._persist_state()
        return result

    async def cancel_order(self, order_id: int | str) -> None:
        await super().cancel_order(order_id)
        self._persist_state()

    async def _fill_order(self, order: SimOrder, instrument: Any) -> None:
        fee = calculate_fill_fees(
            self._fee_profile,
            FeeFill(
                product=instrument.symbol,
                assetClass=instrument.sec_type,
                side="buy" if order.side == "BUY" else "sell",
                quantity=Decimal(str(order.quantity)),
                price=Decimal(str(self._fill_price(order, instrument))),
            ),
        )
        self._commission_per_order = float(fee.total)
        await super()._fill_order(order, instrument)
        self._fees_paid += self._commission_per_order
        self._settled_balance += float(order.realized_pnl or 0.0) - self._commission_per_order
        now = order.updated_at or datetime.now(UTC)
        equity = self._settled_balance + self._unrealized_pnl()
        point = {
            "timestamp": now.astimezone(UTC).isoformat(),
            "equity": equity,
            "balance": self._settled_balance,
        }
        transition = self._account_rule_state.advance(**point)
        self._risk_points.append(point)
        self._risk_transitions.append(asdict(transition))

    async def request_market_snapshot(
        self,
        contract: Mapping[str, Any],
        *,
        generic_tick_list: str = "",
        snapshot_timeout: float | None = None,
    ) -> dict[str, Any]:
        snapshot = await super().request_market_snapshot(
            contract,
            generic_tick_list=generic_tick_list,
            snapshot_timeout=snapshot_timeout,
        )
        await self._evaluate_risk_and_safety()
        return snapshot

    async def stream_real_time_price(
        self,
        contract: Mapping[str, Any],
        *,
        snapshot: bool = False,
    ) -> AsyncIterator[RealTimePrice]:
        source = await super().stream_real_time_price(contract, snapshot=snapshot)

        async def guarded() -> AsyncIterator[RealTimePrice]:
            async for price in source:
                await self._evaluate_risk_and_safety(timestamp=price.timestamp)
                yield price

        return guarded()

    def _order_update(self, order: SimOrder, source: str) -> TradeUpdate:
        update = super()._order_update(order, source)
        if update.adapter_execution_id:
            update.adapter_execution_id = f"projectx-dry-run-{order.order_id}"
        update.adapter_metadata = {
            "schemaVersion": 1,
            "native": {
                "executionMode": DRY_RUN,
                "feeProfileId": self._fee_profile_id,
                "providerApiCalled": False,
            },
        }
        if isinstance(update.message, dict):
            update.message["source"] = f"projectx.dry_run.{source}"
        return update

    async def get_account_summary(self, account: str | None = None) -> list[AccountSummaryItem]:
        await self.ensure_connected()
        await self._evaluate_risk_and_safety()
        account_id = account or self._account
        unrealized = self._unrealized_pnl()
        net_liq = self._settled_balance + unrealized
        return [
            AccountSummaryItem(account_id, "Currency", self._currency, self._currency),
            AccountSummaryItem(account_id, "TotalCashValue", f"{self._settled_balance:.2f}", self._currency),
            AccountSummaryItem(account_id, "NetLiquidation", f"{net_liq:.2f}", self._currency),
            AccountSummaryItem(account_id, "UnrealizedPnL", f"{unrealized:.2f}", self._currency),
            AccountSummaryItem(account_id, "FeesPaid", f"{self._fees_paid:.2f}", self._currency),
            AccountSummaryItem(account_id, "EquityFloor", f"{self._account_rule_state.equity_floor:.2f}", self._currency),
        ]

    async def get_account_pnl(
        self,
        account: str | None = None,
        *,
        model_code: str | None = None,
        timeout: float = 5.0,
    ) -> dict[str, float | None]:
        return {
            "RealizedPnL": self._settled_balance - self._initial_cash,
            "UnrealizedPnL": self._unrealized_pnl(),
        }

    def dry_run_snapshot(self) -> dict[str, Any]:
        """Return a safe, serializable view for tests, audit and diagnostics."""

        return {
            "schemaVersion": STATE_SCHEMA_VERSION,
            "adapterId": self.adapter_id,
            "executionMode": self.execution_mode,
            "account": self._account,
            "initialBalance": self._initial_cash,
            "settledBalance": self._settled_balance,
            "engineCash": self._cash,
            "feesPaid": self._fees_paid,
            "feeProfileId": self._fee_profile_id,
            "positions": [self._serialize_position(item) for item in self._positions.values()],
            "orders": [self._serialize_order(item) for item in self._orders.values()],
            "riskPoints": list(self._risk_points),
            "riskTransitions": list(self._risk_transitions),
            "riskState": {
                "equityFloor": self._account_rule_state.equity_floor,
                "hardBreach": self._account_rule_state.hard_breach,
                "sessionLocked": self._account_rule_state.session_locked,
            },
            "providerCallCount": self._provider_call_count,
            "updatedAt": datetime.now(UTC).isoformat(),
        }

    def dry_run_report(self) -> dict[str, Any]:
        snapshot = self.dry_run_snapshot()
        evaluation = evaluate_account_path(
            risk_spec=RISK_TOPSTEP_50K.materialize(),
            equity_path=self._risk_points,
            initial_balance=self._initial_cash,
            timezone_name="America/Chicago",
            session_reopen_time="17:00",
        )
        return {
            "schemaVersion": 1,
            "adapterId": self.adapter_id,
            "executionMode": DRY_RUN,
            "dataSource": "local",
            "fillModel": "simulated_latest_mark",
            "seed": self._seed,
            "feeProfileId": self._fee_profile_id,
            "simulatedOrders": snapshot["orders"],
            "simulatedFills": [
                item for item in snapshot["orders"] if item.get("status") == "Filled"
            ],
            "positions": snapshot["positions"],
            "equity": self._settled_balance + self._unrealized_pnl(),
            "settledBalance": self._settled_balance,
            "feesPaid": self._fees_paid,
            "riskTriggerTrace": snapshot["riskTransitions"],
            "firmRequirementResult": evaluation,
            "backtestSimulationComparison": {
                "status": "not_linked",
                "reason": "No Backtest/Simulation run reference is attached to this local adapter session",
            },
            "providerCallCount": self._provider_call_count,
            "generatedAt": datetime.now(UTC).isoformat(),
        }

    async def reset_local_state(self) -> None:
        """Reset only the adapter's local dry-run ledger and persist the reset."""

        async with self._lock:
            self._cash = self._initial_cash
            self._settled_balance = self._initial_cash
            self._fees_paid = 0.0
            self._orders.clear()
            self._positions.clear()
            self._executions.clear()
            self._risk_points.clear()
            self._risk_transitions.clear()
            self._next_order_id = 100000
            self._account_rule_state = self._new_account_rule_state(self._initial_cash)
            self._persist_state()

    async def _evaluate_risk_and_safety(self, *, timestamp: datetime | None = None) -> None:
        """Apply generic account state and EE safety actions to the current mark."""

        if self._emergency_flattening:
            return
        now = timestamp or self._now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        equity = self._settled_balance + self._unrealized_pnl()
        transition = self._account_rule_state.advance(
            timestamp=now,
            equity=equity,
            balance=self._settled_balance,
        )
        point = {
            "timestamp": now.astimezone(UTC).isoformat(),
            "equity": equity,
            "balance": self._settled_balance,
        }
        transition_payload = asdict(transition)
        self._risk_points.append(point)
        self._risk_transitions.append(transition_payload)

        open_positions = [
            position for position in self._positions.values() if abs(position.quantity) > 1e-9
        ]
        if not open_positions:
            return
        local_time = now.astimezone(CHICAGO).time().replace(tzinfo=None)
        close_window = FORCE_FLATTEN_START <= local_time < SESSION_REOPEN
        buffer_hit = equity <= self._account_rule_state.equity_floor + LIQUIDATION_BUFFER
        if not close_window and not buffer_hit and not transition.hard_breach:
            return

        reason = (
            "market_close_protection"
            if close_window
            else "equity_floor_breached"
            if transition.hard_breach
            else "equity_floor_liquidation_buffer"
        )
        transition_payload["action"] = "emergency_flatten"
        transition_payload["reason"] = reason
        self._emergency_flattening = True
        try:
            for position in open_positions:
                await super()._place_order(
                    symbol=position.symbol,
                    sec_type="FUT",
                    side="SELL" if position.quantity > 0 else "BUY",
                    quantity=abs(position.quantity),
                    order_type="MKT",
                    limit_price=None,
                    stop_price=None,
                    exchange=position.exchange,
                    currency=position.currency,
                    client_order_id=f"dry-run-emergency-{reason}-{position.symbol}-{int(now.timestamp())}",
                    account=self._account,
                    order_id=None,
                    local_symbol=position.local_symbol,
                    trading_class=position.trading_class,
                    contract_id=position.contract_id,
                )
        finally:
            self._emergency_flattening = False
        self._persist_state()

    def _validate_projected_position(self, *, symbol: str, side: str, quantity: float) -> None:
        if quantity <= 0:
            return
        existing = self._positions.get(symbol)
        current = existing.quantity if existing is not None else 0.0
        signed = quantity if side.upper() == "BUY" else -quantity
        projected = current + signed
        max_mini_equivalent = 5.0
        projected_mini_equivalent = sum(
            abs(position.quantity) * TOPSTEP_PRODUCT_MULTIPLIERS[product]
            for product, position in self._positions.items()
            if product != symbol
        )
        projected_mini_equivalent += abs(projected) * TOPSTEP_PRODUCT_MULTIPLIERS[symbol]
        if projected_mini_equivalent > max_mini_equivalent:
            raise BrokerOrderError(
                f"Projected {symbol} position exceeds the Topstep 50K position limit",
                code="position_limit_exceeded",
            )

    def _would_increase_exposure(self, *, symbol: str, side: str, quantity: float) -> bool:
        existing = self._positions.get(symbol)
        current = existing.quantity if existing is not None else 0.0
        signed = quantity if side.upper() == "BUY" else -quantity
        return abs(current + signed) > abs(current)

    def _now(self) -> datetime:
        value = self._clock()
        if not isinstance(value, datetime):
            raise ValueError("ProjectX adapter clock must return datetime")
        return value if value.tzinfo else value.replace(tzinfo=UTC)

    def _no_entry_window(self) -> bool:
        local_time = self._now().astimezone(CHICAGO).time().replace(tzinfo=None)
        return NO_ENTRY_START <= local_time < SESSION_REOPEN

    def _new_account_rule_state(self, initial_balance: float) -> AccountRuleState:
        return AccountRuleState(
            risk_spec=RISK_TOPSTEP_50K.materialize(),
            initial_balance=initial_balance,
            timezone_name="America/Chicago",
            session_reopen_time="17:00",
        )

    def _persist_state(self) -> None:
        payload = self.dry_run_snapshot()
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._state_path.with_name(f".{self._state_path.name}.tmp")
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            encoding="utf-8",
        )
        os.replace(temporary, self._state_path)

    def _restore_state_if_present(self) -> None:
        if not self._state_path.exists():
            return
        try:
            payload = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"invalid ProjectX dry-run state file: {self._state_path}") from exc
        identity = (
            payload.get("schemaVersion"),
            payload.get("adapterId"),
            payload.get("executionMode"),
            payload.get("account"),
        )
        expected = (
            STATE_SCHEMA_VERSION,
            self.adapter_id,
            DRY_RUN,
            self._account,
        )
        compatible_fee_profile = payload.get("feeProfileId") in {
            self._fee_profile_id,
            LEGACY_FEE_PROFILE_ID,
        }
        if (
            identity != expected
            or not compatible_fee_profile
            or float(payload.get("initialBalance")) != self._initial_cash
        ):
            raise ValueError("ProjectX dry-run state identity does not match adapter settings")
        self._settled_balance = float(payload.get("settledBalance"))
        self._cash = float(payload.get("engineCash"))
        self._fees_paid = float(payload.get("feesPaid"))
        self._orders = {
            int(item["order_id"]): self._deserialize_order(item)
            for item in payload.get("orders", [])
        }
        self._positions = {
            str(item["symbol"]): SimPosition(**item)
            for item in payload.get("positions", [])
        }
        self._next_order_id = max([100000, *(order_id + 1 for order_id in self._orders)])
        self._risk_points = list(payload.get("riskPoints") or [])
        self._risk_transitions = []
        self._account_rule_state = self._new_account_rule_state(self._initial_cash)
        for point in self._risk_points:
            transition = self._account_rule_state.advance(
                timestamp=point["timestamp"],
                equity=float(point["equity"]),
                balance=float(point["balance"]),
            )
            self._risk_transitions.append(asdict(transition))
        self._executions = [
            self._order_update(order, "execDetailsEvent")
            for order in self._orders.values()
            if order.status == "Filled"
        ]

    @staticmethod
    def _serialize_order(order: SimOrder) -> dict[str, Any]:
        payload = asdict(order)
        for key in ("created_at", "updated_at"):
            value = payload.get(key)
            payload[key] = value.astimezone(UTC).isoformat() if isinstance(value, datetime) else None
        return payload

    @staticmethod
    def _deserialize_order(payload: Mapping[str, Any]) -> SimOrder:
        values = dict(payload)
        for key in ("created_at", "updated_at"):
            value = values.get(key)
            values[key] = datetime.fromisoformat(str(value).replace("Z", "+00:00")) if value else None
        return SimOrder(**values)

    @staticmethod
    def _serialize_position(position: SimPosition) -> dict[str, Any]:
        return asdict(position)
