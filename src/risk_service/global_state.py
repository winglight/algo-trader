from __future__ import annotations

import asyncio
import json
import logging
import math
import hashlib
from time import monotonic
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from uuid import UUID, uuid4
from typing import Mapping, Any, Callable, Awaitable, Sequence
from ati_shared_sdk.common.change_signals import ChangeSignals
from ati_shared_sdk.common.change_workers import run_change_worker

from ati_shared_sdk.common.market_hours import next_market_open
from ati_shared_sdk.redis_client.manager import RedisClientManager
from ati_shared_sdk.redis_client.pubsub import PubSubChannel
from ati_shared_sdk.common.orders_api import OrderServiceClient
from ati_shared_sdk.common.account_risk_scope import (
    build_account_risk_scope, parse_account_risk_scope,
)
from ati_shared_sdk.common.notification_localization import build_global_halt_localized_content
from ati_shared_sdk.common.risk.models import RiskEvent, RiskEventLevel
from .config import RiskServiceSettings
from pydantic import ValidationError
from .account_settings_schema import AccountRiskSettingsPayload

LOGGER = logging.getLogger(__name__)


_KEY_BROKER_ACCOUNT_SETTINGS_PREFIX = "risk:broker_account:settings:"
_KEY_INITIAL = "risk:global:today:initial_equity"
_KEY_PEAK = "risk:global:today:peak_equity"
_KEY_DRAW_RATIO = "risk:global:today:drawdown_ratio"
_KEY_LOSS_STREAK_TRADES = "risk:global:loss_streak:trades"
_KEY_LOSS_STREAK_DAYS = "risk:global:loss_streak:days"
_KEY_LOSS_STREAK_LAST_EVALUATED_DAY = "risk:global:loss_streak:last_evaluated_day"
_KEY_HALT_DAILY = "risk:global:halt:daily_active"
_KEY_HALT_UNTIL = "risk:global:halt:until"
_KEY_DAY_DATE = "risk:global:day:date"
_KEY_HALT_NOTIFY = "risk:global:halt:notify"
_KEY_HALT_SNAPSHOT = "risk:global:halt:snapshot"
_KEY_WEEKEND_FORCE_CLOSE_TOKEN = "risk:global:weekend_force_close:token"
_KEY_DAY_EQUITY_CHANGE = "risk:account:today:equity_change"
_KEY_DAY_BROKER_PNL = "risk:account:today:broker_pnl"
_KEY_DAILY_EQUITY_LEDGER = "risk:account:daily_equity"
_KEY_ACTIVE_SCOPE = "risk:global:active_scope"
_KEY_ADAPTER_SCOPE_PREFIX = "risk:global:adapter_scope:"
_KEY_BROKER_ACCOUNT_SCOPE_PREFIX = "risk:global:broker_account_scope:"
_KEY_SCOPE_IDENTITY_PREFIX = "risk:global:scope_identity:"
_KEY_ACTUAL_SCOPE_PREFIX = "risk:global:actual_account_scope:"
_KEY_ACTUAL_LOGICAL_PREFIX = "risk:global:actual_account_logical:"
_UNBOUND_ACTUAL_SCOPE_PREFIX = "actual-unbound:"
_KEY_TRADE_EVIDENCE = "risk:account:trade_loss_evidence"
_KEY_TRADE_SEQUENCE = "risk:account:trade_loss_sequence"
_KEY_HALT_RELEASE = "risk:global:halt:release_baseline"

# Capture inputs, rather than erase financial history on a manual release.
_RELEASE_INPUTS = {
    "day": _KEY_DAY_DATE, "drawdown": _KEY_DRAW_RATIO,
    "loss_trades": _KEY_LOSS_STREAK_TRADES, "trade_sequence": _KEY_TRADE_SEQUENCE,
    "equity_change": _KEY_DAY_EQUITY_CHANGE, "broker_pnl": _KEY_DAY_BROKER_PNL,
}


async def current_execution_binding_verified(client, logical: str) -> bool:
    """Confirm selected account is currently uniquely bound; no raw account data."""
    active = await client.get(_KEY_ACTIVE_SCOPE)
    if isinstance(active, bytes):
        active = active.decode("ascii")
    if not isinstance(active, str) or not active.startswith("v2:"):
        return False
    raw = await client.get(f"{_KEY_SCOPE_IDENTITY_PREFIX}{active}")
    decoded = parse_account_risk_scope(active, raw)
    if not decoded:
        return False
    actual = {field: decoded[field] for field in ("schemaVersion", "adapter_id", "account_fingerprint")}
    actual["broker_account_id"] = None
    actual_scope = "v2:" + hashlib.sha256(json.dumps(actual, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    claimed, routed, current = await client.mget(
        f"{_KEY_ACTUAL_LOGICAL_PREFIX}{actual_scope}", f"{_KEY_BROKER_ACCOUNT_SCOPE_PREFIX}{logical}", _KEY_ACTIVE_SCOPE,
    )
    try:
        logical_record = json.loads(claimed or "{}")
    except (TypeError, ValueError):
        return False
    return logical_record == {"logical": logical} and all(value in (active, active.encode()) for value in (routed, current))


@dataclass(slots=True)
class GlobalRiskSettings:
    max_drawdown_ratio: float
    max_loss_streak_trades: int
    consecutive_loss_days_threshold: int
    halt_duration_days: int
    single_trade_max_loss: float | None = None
    daily_max_loss: float | None = None
    weekend_force_close: bool = False
    stop_loss_execution: str = "broker_stp"


def default_account_risk_settings() -> GlobalRiskSettings:
    """One backend-owned initial policy, persisted before it is used."""
    return GlobalRiskSettings(
        max_drawdown_ratio=0.05,
        max_loss_streak_trades=3,
        consecutive_loss_days_threshold=2,
        halt_duration_days=1,
    )


class GlobalRiskCache:
    def __init__(self, manager: RedisClientManager, *, signals=None) -> None:
        self._manager = manager
        self.signals = signals
        # A runtime cache is shared by subscribers, HTTP handlers and timers.
        # Binding must not let another task change keys between awaited reads.
        self._scope_context: ContextVar[str | None] = ContextVar("global_risk_scope", default=None)
        self._settings_problem_context: ContextVar[dict | None] = ContextVar("account_settings_problem", default=None)

    @property
    def _scope(self) -> str | None:
        return self._scope_context.get()

    @_scope.setter
    def _scope(self, value: str | None) -> None:
        self._scope_context.set(value)

    async def _client(self):
        return await self._manager.get_client()

    async def bind_scope(
        self,
        *,
        adapter_id: str,
        account: str,
        broker_account_id: str | None = None,
    ) -> str:
        scope, metadata = build_account_risk_scope(
            adapter_id=adapter_id, account=account, broker_account_id=broker_account_id,
        )
        normalized_adapter = metadata["adapter_id"]
        normalized_broker_account_id = metadata["broker_account_id"]
        client = await self._client()
        # Stable actual-account index: logical routing can disappear/recover
        # without resetting that same account's peak or inheriting another one.
        actual_scope, _ = build_account_risk_scope(adapter_id=adapter_id, account=account)
        index_key = f"{_KEY_ACTUAL_SCOPE_PREFIX}{actual_scope}"
        logical_index_key = f"{_KEY_ACTUAL_LOGICAL_PREFIX}{actual_scope}"
        if normalized_broker_account_id:
            await client.set(logical_index_key, json.dumps({"logical": normalized_broker_account_id}), nx=True)
        try:
            logical_record = json.loads(await client.get(logical_index_key) or "{}")
        except (TypeError, ValueError):
            logical_record = {"ambiguous": True}
        if not isinstance(logical_record, Mapping):
            logical_record = {"ambiguous": True}
        ambiguous = bool(logical_record.get("ambiguous"))
        if normalized_broker_account_id and logical_record.get("logical") not in (None, normalized_broker_account_id):
            ambiguous = True
            await client.set(logical_index_key, json.dumps({"ambiguous": True}))
        if not normalized_broker_account_id and ambiguous:
            # Reused broker labels (e.g. Sim) cannot identify one of several
            # explicit logical accounts. Keep their unattributed observations
            # separate; this is storage isolation, never an admission condition.
            scope = f"{_UNBOUND_ACTUAL_SCOPE_PREFIX}{actual_scope}"
            await client.set(f"{_KEY_SCOPE_IDENTITY_PREFIX}{scope}", json.dumps(metadata), nx=True)
            await client.set(_KEY_ACTIVE_SCOPE, scope)
            await client.set(f"{_KEY_ADAPTER_SCOPE_PREFIX}{normalized_adapter}", scope)
            self._scope = scope
            return scope

        async def existing(candidate: Any) -> tuple[str, dict[str, Any]] | None:
            if isinstance(candidate, bytes):
                candidate = candidate.decode("utf-8", errors="ignore")
            key = str(candidate or "")
            if not key or key.startswith(_UNBOUND_ACTUAL_SCOPE_PREFIX):
                return None
            raw = await client.get(f"{_KEY_SCOPE_IDENTITY_PREFIX}{key}")
            try:
                document = json.loads(raw) if raw else None
            except (TypeError, ValueError):
                return None
            parsed = parse_account_risk_scope(key, document)
            if (parsed is not None and parsed["adapter_id"] == normalized_adapter
                    and parsed["account_fingerprint"] == metadata["account_fingerprint"]):
                existing_logical = document.get("routing_broker_account_id") or parsed["broker_account_id"]
                if normalized_broker_account_id and existing_logical and existing_logical != normalized_broker_account_id:
                    # Distinct explicit logical accounts (including Sim accounts
                    # that share a broker label) retain their existing isolation.
                    return None
                return key, document
            return None

        # Fixed, bounded reads also adopt an already persisted pre-index v2 key.
        # An absent logical annotation follows the current matching actual account.
        selected = (await existing(await client.get(f"{_KEY_ADAPTER_SCOPE_PREFIX}{normalized_adapter}"))
                    if not normalized_broker_account_id else None)
        if selected is None:
            selected = await existing(await client.get(index_key))
        if selected is None:
            selected = await existing(scope)
        if selected is None:
            selected = await existing(await client.get(f"{_KEY_ADAPTER_SCOPE_PREFIX}{normalized_adapter}"))
        if selected is None and normalized_broker_account_id:
            selected = await existing(await client.get(f"{_KEY_BROKER_ACCOUNT_SCOPE_PREFIX}{normalized_broker_account_id}"))
        if selected is not None:
            scope, metadata = selected
        # Publish the immutable canonical identity before making its index visible.
        await client.set(f"{_KEY_SCOPE_IDENTITY_PREFIX}{scope}", json.dumps(metadata), nx=True)
        await client.set(index_key, scope, nx=True)
        winner = await existing(await client.get(index_key))
        if winner is not None:
            scope, metadata = winner
        else:
            # This actual label may belong to another explicit logical account;
            # retain both states and point the recovery index at this observation.
            await client.set(index_key, scope)
        if normalized_broker_account_id:
            # Routing is separate from the immutable storage key. It is written
            # only after this observation supplied a verified logical binding.
            metadata["routing_broker_account_id"] = normalized_broker_account_id
            await client.set(f"{_KEY_SCOPE_IDENTITY_PREFIX}{scope}", json.dumps(metadata))
        await client.set(_KEY_ACTIVE_SCOPE, scope)
        await client.set(f"{_KEY_ADAPTER_SCOPE_PREFIX}{normalized_adapter}", scope)
        if normalized_broker_account_id:
            await client.set(
                f"{_KEY_BROKER_ACCOUNT_SCOPE_PREFIX}{normalized_broker_account_id}", scope
            )
        changed = self._scope != scope
        self._scope = scope
        if changed and self.signals is not None:
            self.signals.notify('risk.global.scope', scope)
        return scope

    async def bind_broker_account(self, broker_account_id: str) -> str | None:
        from ati_shared_sdk.common.account_risk_routing import resolve_account_risk_scope
        scope = await resolve_account_risk_scope(await self._client(), broker_account_id)
        if scope is not None:
            self._scope = scope
        return scope

    async def bind_adapter(self, adapter_id: str) -> str | None:
        normalized_adapter = str(adapter_id or "").strip().lower()
        if not normalized_adapter:
            return None
        client = await self._client()
        raw_scope = await client.get(f"{_KEY_ADAPTER_SCOPE_PREFIX}{normalized_adapter}")
        if isinstance(raw_scope, bytes):
            raw_scope = raw_scope.decode("utf-8", errors="ignore")
        scope = str(raw_scope or "").strip()
        if not scope:
            self._scope = f"{normalized_adapter}:unbound"
            return None
        self._scope = scope
        return scope

    async def active_scope(self) -> str | None:
        if self._scope:
            return self._scope
        client = await self._client()
        raw = await client.get(_KEY_ACTIVE_SCOPE)
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="ignore")
        scope = str(raw or "").strip()
        self._scope = scope or None
        return self._scope

    async def bind_active_scope(self) -> str | None:
        """Pin the current published identity for one timer/request operation."""
        self._scope = None
        return await self.active_scope()

    async def scope_identity(self) -> dict[str, Any] | None:
        scope = await self.active_scope()
        if not scope:
            return None
        canonical_scope = scope.removeprefix(_UNBOUND_ACTUAL_SCOPE_PREFIX)
        if not canonical_scope.startswith("v2:"):
            return None
        client = await self._client()
        raw = await client.get(f"{_KEY_SCOPE_IDENTITY_PREFIX}{scope}")
        try:
            identity = json.loads(raw) if raw else None
        except (TypeError, ValueError):
            return None
        parsed = parse_account_risk_scope(canonical_scope, identity)
        if parsed is not None and isinstance(identity, Mapping):
            routing = identity.get("routing_broker_account_id")
            if isinstance(routing, str) and routing and routing == routing.strip():
                bound = await client.get(f"{_KEY_BROKER_ACCOUNT_SCOPE_PREFIX}{routing}")
                if isinstance(bound, bytes):
                    bound = bound.decode("utf-8", errors="ignore")
                if bound == scope:
                    parsed["routing_broker_account_id"] = routing
                    parsed["legacy_scope"] = f"account:{routing}"
        return parsed

    async def verified_position_execution_account(self, account: str) -> tuple[str, str] | None:
        """Read a uniquely pinned logical account for a native position, never bind."""
        scope = await self.bind_active_scope()
        if not scope or not scope.startswith("v2:") or not str(account or "").strip():
            return None
        identity = await self.scope_identity()
        if not identity:
            return None
        logical = identity.get("routing_broker_account_id") or identity.get("broker_account_id")
        if not logical:
            return None
        actual_scope, actual = build_account_risk_scope(adapter_id=identity["adapter_id"], account=account)
        if actual["account_fingerprint"] != identity["account_fingerprint"]:
            return None
        client = await self._client()
        actual_index, logical_index, current = await client.mget(
            f"{_KEY_ACTUAL_LOGICAL_PREFIX}{actual_scope}", f"{_KEY_BROKER_ACCOUNT_SCOPE_PREFIX}{logical}", _KEY_ACTIVE_SCOPE,
        )
        try:
            actual_record = json.loads(actual_index or "{}")
        except (TypeError, ValueError):
            return None
        if actual_record != {"logical": logical}:
            return None
        if logical_index not in (scope, scope.encode()) or current not in (scope, scope.encode()):
            return None
        return logical, scope

    async def _legacy_halt_value(self, base: str) -> Any:
        identity = await self.scope_identity()
        scope = await self.active_scope()
        legacy_scope = identity["legacy_scope"] if identity else scope
        if not legacy_scope or (not identity and legacy_scope.startswith("v2:")):
            return None
        client = await self._client()
        return await client.get(f"{base}:{legacy_scope}")

    async def acknowledge_legacy_halt(self) -> None:
        """Explicit operator action; never called by snapshots, timers or reset.

        Retain the old ledger, peak and captured halt snapshot. Only the two
        unassigned blocking keys are cleared, with an acknowledgement record.
        """
        identity = await self.scope_identity()
        scope = await self.active_scope()
        # A bound legacy target can be cleared without a new identity proof.
        # Unknown v2 metadata cannot identify a different historical key.
        legacy_scope = identity["legacy_scope"] if identity else scope
        if not legacy_scope or (not identity and legacy_scope.startswith("v2:")):
            raise ValueError("legacy halt target is unavailable")
        client = await self._client()
        daily_key = f"{_KEY_HALT_DAILY}:{legacy_scope}"
        until_key = f"{_KEY_HALT_UNTIL}:{legacy_scope}"
        await client.set(f"risk:global:legacy_halt_acknowledgement:{scope}:{uuid4().hex}", json.dumps({
            "schemaVersion": "legacy-risk-halt-acknowledgement.v1",
            "acknowledgedAt": datetime.now(timezone.utc).isoformat(),
            "scopeHash": scope,
            "legacyDailyPresent": bool(await client.get(daily_key)),
            "legacyUntilPresent": bool(await client.get(until_key)),
        }))
        await client.delete(daily_key, until_key)

    async def identity_diagnostics(self) -> dict[str, Any]:
        identity = await self.scope_identity()
        legacy_daily = await self._legacy_halt_value(_KEY_HALT_DAILY)
        legacy_until = await self._legacy_halt_value(_KEY_HALT_UNTIL)
        initial = await self.get_day_initial_equity() if identity else None
        client = await self._client()
        trade_status = await client.get(await self._key(_KEY_TRADE_EVIDENCE))
        if isinstance(trade_status, bytes):
            trade_status = trade_status.decode("utf-8", errors="ignore")
        return {"schemaVersion": "account-risk-identity.v2",
                "verified": identity is not None,
                "equityBaselineReady": initial is not None and math.isfinite(initial) and initial > 0,
                "scopeHash": await self.active_scope(),
                "legacyIdentityUnverified": bool(legacy_daily or legacy_until),
                "tradeLossStreakEvidence": "VERIFIED" if trade_status == "VERIFIED" else "UNVERIFIED"}

    async def set_trade_evidence_verified(self, verified: bool) -> None:
        client = await self._client()
        await client.set(await self._key(_KEY_TRADE_EVIDENCE), "VERIFIED" if verified else "UNVERIFIED")

    async def _key(self, base: str) -> str:
        scope = await self.active_scope()
        return f"{base}:{scope or 'unbound'}"

    async def _settings_target(
        self, adapter_id: str | None, broker_account_id: str | None,
    ) -> tuple[str, str]:
        """Resolve routing hints, without rebinding the caller or storing policy."""
        account_id = str(broker_account_id or "").strip()
        adapter = str(adapter_id or "").strip().lower()
        if adapter and not account_id and self._scope is not None:
            # An observation already pinned an exact account in this task.
            # The adapter index is only a discovery hint: another account can
            # repoint it while this task is suspended. Never replace a matching
            # pinned identity (even one without a logical binding) with it.
            pinned = await self.scope_identity()
            if pinned and pinned["adapter_id"] == adapter:
                return str(pinned.get("routing_broker_account_id") or pinned.get("broker_account_id") or ""), adapter
        target = self
        if account_id or adapter:
            target = GlobalRiskCache(self._manager)
            if account_id:
                await target.bind_broker_account(account_id)
            else:
                await target.bind_adapter(adapter)
        identity = await target.scope_identity()
        if identity:
            resolved_account = str(identity.get("routing_broker_account_id") or identity.get("broker_account_id") or "")
            resolved_adapter = str(identity["adapter_id"])
            if ((not account_id or account_id == resolved_account)
                    and (not adapter or adapter == resolved_adapter)):
                return account_id or resolved_account, adapter or resolved_adapter
        if not account_id and not adapter:
            scope = str(await target.active_scope() or "")
            if scope.startswith("account:"):
                account_id = scope.split(":", 1)[1]
        return account_id, adapter

    async def load_settings(
        self,
        adapter_id: str | None = None,
        *,
        broker_account_id: str | None = None,
    ) -> GlobalRiskSettings | None:
        client = await self._client()
        normalized_account_id, _ = await self._settings_target(adapter_id, broker_account_id)
        raw = (
            await client.get(f"{_KEY_BROKER_ACCOUNT_SETTINGS_PREFIX}{normalized_account_id}")
            if normalized_account_id
            else None
        )
        if raw is None and normalized_account_id:
            key = f"{_KEY_BROKER_ACCOUNT_SETTINGS_PREFIX}{normalized_account_id}"
            # First settings-page read and background evaluation share this
            # path. NX never replaces an explicit policy saved concurrently.
            created = await client.set(
                key, json.dumps(asdict(default_account_risk_settings())), nx=True,
            )
            # Always use the stored winner, including a concurrent custom save.
            raw = await client.get(key)
            if created and self.signals is not None:
                self.signals.notify('risk.global.settings', normalized_account_id)
        if not raw:
            self._settings_problem_context.set({"reason": "missing" if normalized_account_id else "unbound", "fields": list(AccountRiskSettingsPayload.model_fields)})
            return None
        try:
            validated = AccountRiskSettingsPayload.model_validate(json.loads(raw))
        except (TypeError, ValueError, ValidationError) as exc:
            fields = {"document"}
            if isinstance(exc, ValidationError):
                fields = {
                    str(error["loc"][0])
                    if error["loc"] and str(error["loc"][0]) in AccountRiskSettingsPayload.model_fields
                    else "document"
                    for error in exc.errors()
                } or {"document"}
            fields = sorted(fields)
            self._settings_problem_context.set({"reason": "invalid", "fields": fields})
            return None
        self._settings_problem_context.set(None)
        return GlobalRiskSettings(**validated.model_dump())

    @property
    def settings_problem(self) -> dict | None:
        return self._settings_problem_context.get()

    async def save_settings(
        self,
        settings: GlobalRiskSettings,
        adapter_id: str | None = None,
        *,
        broker_account_id: str | None = None,
    ) -> None:
        client = await self._client()
        normalized_account_id, _ = await self._settings_target(adapter_id, broker_account_id)
        if not normalized_account_id:
            raise ValueError("broker_account_id is required for account risk settings")
        payload = {
            "max_drawdown_ratio": settings.max_drawdown_ratio,
            "max_loss_streak_trades": settings.max_loss_streak_trades,
            "consecutive_loss_days_threshold": settings.consecutive_loss_days_threshold,
            "halt_duration_days": settings.halt_duration_days,
            "single_trade_max_loss": settings.single_trade_max_loss,
            "daily_max_loss": settings.daily_max_loss,
            "weekend_force_close": settings.weekend_force_close,
            "stop_loss_execution": settings.stop_loss_execution,
        }
        await client.set(f"{_KEY_BROKER_ACCOUNT_SETTINGS_PREFIX}{normalized_account_id}", json.dumps(payload))
        if self.signals is not None:
            self.signals.notify('risk.global.settings', normalized_account_id)

    async def record_daily_equity(
        self,
        *,
        date_key: str,
        equity: float,
        observed_at: datetime,
        broker_daily_pnl: float | None,
    ) -> dict[str, Any]:
        scope = await self.active_scope()
        if not scope or await self.scope_identity() is None:
            raise ValueError("account risk identity is unavailable")
        client = await self._client()
        ledger_key = f"{_KEY_DAILY_EQUITY_LEDGER}:{scope}:{date_key}"
        raw = await client.get(ledger_key)
        ledger: dict[str, Any] = {}
        if raw:
            try:
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", errors="ignore")
                parsed = json.loads(str(raw))
                if isinstance(parsed, dict):
                    ledger = parsed
            except Exception:
                ledger = {}
        opening = float(ledger.get("opening_equity", equity))
        peak = max(float(ledger.get("peak_equity", equity)), float(equity))
        low = min(float(ledger.get("low_equity", equity)), float(equity))
        equity_change = float(equity) - opening
        ledger.update({
            "date": date_key,
            "scope": scope,
            "opening_equity": opening,
            "peak_equity": peak,
            "low_equity": low,
            "latest_equity": float(equity),
            "equity_change": equity_change,
            "broker_daily_pnl": broker_daily_pnl,
            "first_observed_at": ledger.get("first_observed_at") or observed_at.isoformat(),
            "last_observed_at": observed_at.isoformat(),
            "sample_count": int(ledger.get("sample_count", 0)) + 1,
        })
        await client.set(ledger_key, json.dumps(ledger, separators=(",", ":")))
        await client.expire(ledger_key, 400 * 24 * 60 * 60)
        await client.set(await self._key(_KEY_DAY_EQUITY_CHANGE), str(equity_change))
        if broker_daily_pnl is None:
            await client.delete(await self._key(_KEY_DAY_BROKER_PNL))
        else:
            await client.set(await self._key(_KEY_DAY_BROKER_PNL), str(float(broker_daily_pnl)))
        return ledger

    async def get_day_equity_change(self) -> float | None:
        client = await self._client()
        raw = await client.get(await self._key(_KEY_DAY_EQUITY_CHANGE))
        try:
            return float(raw) if raw is not None else None
        except (TypeError, ValueError):
            return None

    async def get_day_broker_pnl(self) -> float | None:
        client = await self._client()
        raw = await client.get(await self._key(_KEY_DAY_BROKER_PNL))
        try:
            return float(raw) if raw is not None else None
        except (TypeError, ValueError):
            return None

    async def clear_day_equity_metrics(self) -> None:
        client = await self._client()
        await client.delete(
            await self._key(_KEY_DAY_EQUITY_CHANGE),
            await self._key(_KEY_DAY_BROKER_PNL),
        )

    async def load_daily_equity_ledger(self, date_key: str | None = None) -> dict[str, Any] | None:
        scope = await self.active_scope()
        if not scope:
            return None
        effective_date = date_key or await self.get_day_date()
        if not effective_date:
            return None
        client = await self._client()
        raw = await client.get(f"{_KEY_DAILY_EQUITY_LEDGER}:{scope}:{effective_date}")
        if not raw:
            return None
        try:
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="ignore")
            parsed = json.loads(str(raw))
        except Exception:
            return None
        return parsed if isinstance(parsed, dict) else None

    async def set_day_initial_equity(self, value: float) -> None:
        client = await self._client()
        await client.set(await self._key(_KEY_INITIAL), str(float(value)))

    async def clear_day_initial_equity(self) -> None:
        client = await self._client()
        await client.delete(await self._key(_KEY_INITIAL))

    async def set_day_peak_equity(self, value: float) -> None:
        client = await self._client()
        await client.set(await self._key(_KEY_PEAK), str(float(value)))

    async def clear_day_peak_equity(self) -> None:
        client = await self._client()
        await client.delete(await self._key(_KEY_PEAK))

    async def get_day_peak_equity(self) -> float | None:
        client = await self._client()
        raw = await client.get(await self._key(_KEY_PEAK))
        try:
            return float(raw) if raw is not None else None
        except (TypeError, ValueError):
            return None

    async def get_day_initial_equity(self) -> float | None:
        client = await self._client()
        raw = await client.get(await self._key(_KEY_INITIAL))
        try:
            return float(raw) if raw is not None else None
        except (TypeError, ValueError):
            return None

    async def set_drawdown_ratio(self, ratio: float) -> None:
        client = await self._client()
        await client.set(await self._key(_KEY_DRAW_RATIO), str(float(ratio)))

    async def get_drawdown_ratio(self) -> float:
        client = await self._client()
        raw = await client.get(await self._key(_KEY_DRAW_RATIO))
        try:
            return float(raw) if raw is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    async def set_loss_streak_trades(self, count: int, *, sequence: str | None = None) -> None:
        client = await self._client()
        key = await self._key(_KEY_LOSS_STREAK_TRADES)
        if sequence is None:
            await client.set(key, str(int(count)))
        else:
            # A reset must never capture a new count with an old sequence.
            await client.mset({key: str(int(count)), await self._key(_KEY_TRADE_SEQUENCE): sequence})

    async def get_loss_streak_trades(self) -> int:
        client = await self._client()
        raw = await client.get(await self._key(_KEY_LOSS_STREAK_TRADES))
        try:
            return int(raw) if raw is not None else 0
        except (TypeError, ValueError):
            return 0

    async def set_loss_streak_days(self, count: int) -> None:
        client = await self._client()
        await client.set(await self._key(_KEY_LOSS_STREAK_DAYS), str(int(count)))

    async def get_loss_streak_days(self) -> int:
        client = await self._client()
        raw = await client.get(await self._key(_KEY_LOSS_STREAK_DAYS))
        try:
            return int(raw) if raw is not None else 0
        except (TypeError, ValueError):
            return 0

    async def set_loss_streak_last_evaluated_day(self, date_key: str) -> None:
        client = await self._client()
        await client.set(
            await self._key(_KEY_LOSS_STREAK_LAST_EVALUATED_DAY),
            str(date_key),
        )

    async def get_loss_streak_last_evaluated_day(self) -> str | None:
        client = await self._client()
        raw = await client.get(await self._key(_KEY_LOSS_STREAK_LAST_EVALUATED_DAY))
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="ignore")
        value = str(raw or "").strip()
        return value or None

    async def set_daily_halt(self, active: bool) -> None:
        client = await self._client()
        key = await self._key(_KEY_HALT_DAILY)
        if not active:
            await client.delete(key)
            return
        await client.set(key, "1")

    async def set_daily_halt_with_ttl(self, active: bool, *, until: datetime | None) -> None:
        client = await self._client()
        key = await self._key(_KEY_HALT_DAILY)
        if not active:
            await client.delete(key)
            return
        await client.set(key, "1")
        ttl_seconds = self._ttl_until(until)
        if ttl_seconds is not None:
            await client.expire(key, ttl_seconds)

    async def is_daily_halt(self) -> bool:
        client = await self._client()
        raw = await client.get(await self._key(_KEY_HALT_DAILY))
        if raw is None:
            return False
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="ignore")
        return str(raw).strip() == "1"

    async def is_stored_daily_halt(self) -> bool:
        """Return only the explicitly stored halt for the bound account."""
        return await self.is_daily_halt()

    async def set_halt_until(self, until_iso: str | None) -> None:
        client = await self._client()
        key = await self._key(_KEY_HALT_UNTIL)
        if until_iso:
            await client.set(key, until_iso)
            ttl_seconds = self._ttl_from_iso(until_iso)
            if ttl_seconds is not None:
                await client.expire(key, ttl_seconds)
        else:
            await client.delete(key)

    async def get_halt_until(self) -> str | None:
        client = await self._client()
        raw = await client.get(await self._key(_KEY_HALT_UNTIL))
        if raw is None:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="ignore")
        text = str(raw).strip()
        return text or None

    async def save_halt_snapshot(
        self,
        payload: Mapping[str, Any],
        *,
        until: datetime | None = None,
        until_iso: str | None = None,
    ) -> None:
        client = await self._client()
        key = await self._key(_KEY_HALT_SNAPSHOT)
        await client.set(key, json.dumps(dict(payload)))
        ttl_seconds = self._ttl_until(until)
        if ttl_seconds is None and until_iso:
            ttl_seconds = self._ttl_from_iso(until_iso)
        if ttl_seconds is not None:
            await client.expire(key, ttl_seconds)

    async def load_halt_snapshot(self) -> dict[str, Any] | None:
        client = await self._client()
        raw = await client.get(await self._key(_KEY_HALT_SNAPSHOT))
        if not raw:
            return None
        try:
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="ignore")
            data = json.loads(str(raw))
        except Exception:
            return None
        return data if isinstance(data, dict) else None

    async def clear_halt_snapshot(self) -> None:
        client = await self._client()
        await client.delete(await self._key(_KEY_HALT_SNAPSHOT))

    async def set_day_date(self, date_key: str) -> None:
        client = await self._client()
        await client.set(await self._key(_KEY_DAY_DATE), date_key)

    async def get_day_date(self) -> str | None:
        client = await self._client()
        raw = await client.get(await self._key(_KEY_DAY_DATE))
        if raw is None:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="ignore")
        text = str(raw).strip()
        return text or None

    async def set_halt_notification(
        self, scope: str, token: str, *, until: datetime | None = None
    ) -> None:
        client = await self._client()
        key = f"{await self._key(_KEY_HALT_NOTIFY)}:{scope}"
        await client.set(key, token)
        ttl_seconds = self._ttl_until(until)
        if ttl_seconds is not None:
            await client.expire(key, ttl_seconds)

    async def get_halt_notification(self, scope: str) -> str | None:
        client = await self._client()
        raw = await client.get(f"{await self._key(_KEY_HALT_NOTIFY)}:{scope}")
        if raw is None:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="ignore")
        text = str(raw).strip()
        return text or None

    async def clear_halt_notifications(self) -> None:
        client = await self._client()
        base_key = await self._key(_KEY_HALT_NOTIFY)
        await client.delete(f"{base_key}:daily", f"{base_key}:global")

    async def clear_bound_halt(self) -> None:
        await self.clear_bound_halt_once(None)

    async def load_halt_release(self) -> dict[str, Any]:
        client = await self._client()
        raw = await client.get(await self._key(_KEY_HALT_RELEASE))
        try:
            value = json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    @staticmethod
    def halt_release_window(release: Mapping[str, Any]) -> dict[str, Any]:
        try:
            reset = datetime.fromisoformat(str(release["resetAt"]).replace("Z", "+00:00"))
            if release.get("schemaVersion") != "account-halt-release.v2":
                return {"active": False, "until": None}
            until = datetime.fromisoformat(str(release["releaseUntil"]).replace("Z", "+00:00"))
            now = datetime.now(timezone.utc)
            if reset.tzinfo is None or until.tzinfo is None or until - reset != timedelta(hours=24):
                return {"active": False, "until": None}
            return {"active": reset <= now < until, "until": until.isoformat()}
        except (KeyError, TypeError, ValueError):
            return {"active": False, "until": None}

    async def halt_release_status(self) -> dict[str, Any]:
        return self.halt_release_window(await self.load_halt_release())

    async def get_trade_sequence(self) -> str | None:
        client = await self._client()
        raw = await client.get(await self._key(_KEY_TRADE_SEQUENCE))
        return raw.decode() if isinstance(raw, bytes) else raw

    async def _halt_reset_keys(self) -> list[str]:
        notify = await self._key(_KEY_HALT_NOTIFY)
        return [await self._key(_KEY_HALT_UNTIL), await self._key(_KEY_HALT_DAILY),
                await self._key(_KEY_HALT_SNAPSHOT), f"{notify}:daily", f"{notify}:global"]

    @staticmethod
    def _halt_state_hash(values: Sequence[Any]) -> str:
        # Fingerprint raw state, including corrupt/non-UTF8 legacy values. Never
        # interpret or repair business state merely to display diagnostics.
        normalized = [None if value is None else
                      (value if isinstance(value, bytes) else str(value).encode("utf-8")).hex()
                      for value in values]
        return hashlib.sha256(json.dumps(normalized, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()

    async def halt_state_hash(self) -> str:
        client = await self._client()
        return self._halt_state_hash([await client.get(key) for key in await self._halt_reset_keys()])

    async def clear_bound_halt_once(self, request_id: str | None, *, expected_state_hash: str | None = None) -> bool:
        """Atomically record this reset and clear only the confirmed state.

        Duplicate delivery reads the receipt instead of clearing a newer halt.
        WATCH covers both the receipt and all trigger-state keys; no process-local
        lock can substitute for this transaction across Risk replicas.
        """
        from redis.exceptions import WatchError
        client = await self._client()
        keys = await self._halt_reset_keys()
        scope = str(self._scope or "")
        release_key = await self._key(_KEY_HALT_RELEASE)
        inputs = {name: await self._key(base) for name, base in _RELEASE_INPUTS.items()}
        logical, _ = await self._settings_target(None, None)
        inputs["settings"] = f"{_KEY_BROKER_ACCOUNT_SETTINGS_PREFIX}{logical}"
        receipt_key = ("risk:global:reset_receipt:" + hashlib.sha256(request_id.encode()).hexdigest()
                       if request_id is not None else None)
        for _ in range(3):
            async with client.pipeline(transaction=True) as pipe:
                try:
                    await pipe.watch(*keys, release_key, *inputs.values(), *([receipt_key] if receipt_key else []))
                    receipt = await pipe.get(receipt_key) if receipt_key else None
                    if receipt:
                        if json.loads(receipt).get("scope") != scope:
                            raise ValueError("Reset request belongs to a different account target")
                        return True
                    before = self._halt_state_hash([await pipe.get(key) for key in keys])
                    if expected_state_hash is not None and before != expected_state_hash:
                        raise ValueError("Account risk event changed; refresh and confirm the new event")
                    baseline = {}
                    for name, key in inputs.items():
                        value = await pipe.get(key)
                        baseline[name] = value.decode() if isinstance(value, bytes) else value
                    reset_at = datetime.now(timezone.utc)
                    baseline.update(schemaVersion="account-halt-release.v2", resetAt=reset_at.isoformat(),
                                    releaseUntil=(reset_at + timedelta(hours=24)).isoformat())
                    pipe.multi()
                    pipe.delete(*keys)
                    pipe.set(release_key, json.dumps(baseline))
                    if receipt_key:
                        pipe.set(receipt_key, json.dumps({"scope": scope, "stateHashBefore": before,
                                 "resetAt": baseline["resetAt"]}), ex=30 * 86400)
                    await pipe.execute()
                    if self.signals is not None:
                        self.signals.notify('risk.global.release', scope)
                    return False
                except WatchError:
                    continue
        raise ValueError("Account risk state changed concurrently; refresh before retrying")

    async def clear_adapter_account_state(self, adapter_id: str) -> bool:
        """Clear a previously bound account scope for the target adapter."""
        normalized_adapter = str(adapter_id or "").strip().lower()
        if not normalized_adapter:
            return False
        client = await self._client()
        raw_scope = await client.get(f"{_KEY_ADAPTER_SCOPE_PREFIX}{normalized_adapter}")
        if isinstance(raw_scope, bytes):
            raw_scope = raw_scope.decode("utf-8", errors="ignore")
        scope = str(raw_scope or "").strip()
        if not scope:
            return False
        scoped_keys = [
            f"{base}:{scope}"
            for base in (
                _KEY_INITIAL,
                _KEY_PEAK,
                _KEY_DRAW_RATIO,
                _KEY_LOSS_STREAK_TRADES,
                _KEY_LOSS_STREAK_DAYS,
                _KEY_LOSS_STREAK_LAST_EVALUATED_DAY,
                _KEY_HALT_DAILY,
                _KEY_HALT_UNTIL,
                _KEY_DAY_DATE,
                _KEY_HALT_SNAPSHOT,
                _KEY_WEEKEND_FORCE_CLOSE_TOKEN,
                _KEY_DAY_EQUITY_CHANGE,
                _KEY_DAY_BROKER_PNL,
                _KEY_TRADE_EVIDENCE,
                _KEY_TRADE_SEQUENCE,
                _KEY_HALT_RELEASE,
            )
        ]
        scoped_keys.extend(
            (
                f"{_KEY_HALT_NOTIFY}:{scope}:daily",
                f"{_KEY_HALT_NOTIFY}:{scope}:global",
            )
        )
        await client.delete(*scoped_keys)
        return True

    async def set_weekend_force_close_token(self, token: str) -> None:
        client = await self._client()
        await client.set(await self._key(_KEY_WEEKEND_FORCE_CLOSE_TOKEN), token)

    async def get_weekend_force_close_token(self) -> str | None:
        client = await self._client()
        raw = await client.get(await self._key(_KEY_WEEKEND_FORCE_CLOSE_TOKEN))
        if raw is None:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="ignore")
        text = str(raw).strip()
        return text or None

    @staticmethod
    def _ttl_until(until: datetime | None) -> int | None:
        if until is None:
            return None
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        remaining = (until.astimezone(timezone.utc) - datetime.now(timezone.utc)).total_seconds()
        if remaining <= 0:
            return 1
        return max(1, int(remaining))

    @classmethod
    def _ttl_from_iso(cls, value: str | None) -> int | None:
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(str(value))
        except Exception:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return cls._ttl_until(parsed)


class GlobalRiskRuntime:
    def __init__(
        self,
        settings: RiskServiceSettings,
        redis_manager: RedisClientManager,
        pubsub: PubSubChannel,
        orders_client: OrderServiceClient | None,
        event_sink: Callable[[Sequence[RiskEvent]], Awaitable[None]] | None = None,
        *, signals=None,
    ) -> None:
        self._settings = settings
        self.signals = signals if signals is not None else ChangeSignals(redis_manager)
        self._owns_signals = signals is None
        self._cache = GlobalRiskCache(redis_manager, signals=self.signals)
        self._pubsub = pubsub
        self._orders_client = orders_client
        self._event_sink = event_sink
        self._release_timers: dict[str, tuple[str, asyncio.TimerHandle]] = {}
        self._tz = ZoneInfo(settings.market_timezone or "UTC")
        self._tasks: list[asyncio.Task[None]] = []
        self._shutdown = asyncio.Event()
        self._latest_positions: dict[str, Mapping[str, Any]] = {}
        self._latest_positions_by_scope: dict[str, dict[str, Mapping[str, Any]]] = {}
        self._snapshot_locks: dict[str, asyncio.Lock] = {}
        self._day_boundary_lock = asyncio.Lock()
        self._account_identity = None
        self._weekend_timer, self._weekend_deadline = None, None
        self._weekend_lock = asyncio.Lock()
        self._settings_notice_locks: dict[str, asyncio.Lock] = {}
        self._settings_notice_retry_after: dict[str, float] = {}

    def set_orders_client(self, orders_client: OrderServiceClient | None) -> None:
        self._orders_client = orders_client
        if not self._shutdown.is_set():
            self.signals.notify('risk.global.dependency')

    async def _load_account_settings(self) -> GlobalRiskSettings | None:
        settings = await self._cache.load_settings()
        await self._publish_account_settings_status(settings)
        return settings

    async def _publish_account_settings_status(self, settings: GlobalRiskSettings | None) -> None:
        """Notify missing/invalid policy and recovery, without changing admission.

        The per-scope receipt survives timers/restarts. Failed delivery remains
        retryable; it must never create/clear a halt or abort ordinary evaluation.
        """
        scope = None
        try:
            scope = await self._cache.active_scope()
            if not scope:
                return
            if monotonic() < self._settings_notice_retry_after.get(scope, 0):
                return
            lock = self._settings_notice_locks.setdefault(scope, asyncio.Lock())
            async with lock:
                if monotonic() < self._settings_notice_retry_after.get(scope, 0):
                    return
                client = await self._cache._client()
                key = f"risk:account:settings_notice:{scope}"
                previous = await client.get(key)
                if isinstance(previous, bytes):
                    previous = previous.decode("utf-8", errors="ignore")
                problem = getattr(self._cache, "settings_problem", None) or {"reason": "missing", "fields": []}
                state = "CONFIGURED" if settings else json.dumps(problem, sort_keys=True)
                if previous == state:
                    return
                if settings and previous is None:
                    await client.set(key, state)
                    return  # No recovery alert before any missing-policy alert.
                code = "ACCOUNT_RISK_SETTINGS_RESTORED" if settings else "ACCOUNT_RISK_SETTINGS_REQUIRED"
                fields = ", ".join(problem.get("fields") or [])
                labels = {
                    "max_drawdown_ratio": "最大回撤比例", "max_loss_streak_trades": "连续亏损笔数",
                    "consecutive_loss_days_threshold": "连续亏损天数", "halt_duration_days": "暂停天数",
                    "single_trade_max_loss": "单笔最大亏损", "daily_max_loss": "每日最大亏损",
                    "weekend_force_close": "周末强制平仓", "document": "配置记录格式",
                }
                readable_fields = "、".join(labels.get(field, "配置记录格式") for field in problem.get("fields") or [])
                reason_label = {"missing": "缺少账户配置", "invalid": "配置字段缺失或无效", "unbound": "未能绑定逻辑账户"}.get(problem.get("reason"), "账户配置不可用")
                checks = "drawdown, consecutive losing trades/days, single-trade/daily loss, scheduled close"
                message = (
                    "账户级风控配置已恢复，后续按该账户配置评估；已有风控暂停保持原状。"
                    if settings else
                    f"账户级风控配置不可用（{reason_label}；字段：{readable_fields}）。"
                    "回撤、连续亏损笔数/天数、单笔/每日亏损及计划平仓检查未评估。"
                    "未使用旧适配器、全局配置或默认阈值；请在账户风控设置中完整保存。"
                    "此告警不新增开仓限制，也不解除已有风控暂停。"
                )
                english = (
                    "Account risk settings restored. Subsequent checks use this account policy; existing halts are unchanged."
                    if settings else
                    f"Account risk settings are {problem.get('reason')}; fields: {fields}. "
                    f"Checks NOT_EVALUATED: {checks}. No legacy or default policy is used. "
                    "Save complete account risk settings. This warning adds no entry block and clears no existing halt."
                )
                # A short storage-scope digest distinguishes accounts without
                # publishing broker account numbers or routing identifiers.
                from hashlib import sha256
                reference = sha256(scope.encode()).hexdigest()[:12]
                event = RiskEvent(rule_id="account_settings", symbol="ACCOUNT",
                    message=f"[{reference}] {message}", level=RiskEventLevel.INFO if settings else RiskEventLevel.WARNING,
                    created_at=datetime.now(timezone.utc), actions=(), metrics={
                        "event": code, "account_reference": reference,
                        "evaluation_status": "CONFIGURED" if settings else "NOT_EVALUATED",
                        "reason": None if settings else problem.get("reason"),
                        "fields": None if settings else fields,
                    })
                payload = {"id": event.id, "rule_id": event.rule_id, "symbol": event.symbol,
                    "message": event.message, "level": event.level.value,
                    "created_at": event.created_at.isoformat(), "metrics": dict(event.metrics or {}), "actions": []}
                await self._pubsub.publish(self._settings.alerts_channel, payload)
                await self._pubsub.publish("notifications", {
                    "id": event.id, "title": "账户风控配置已恢复" if settings else "账户风控配置待补全",
                    "message": event.message, "level": event.level.value, "category": "risk",
                    "created_at": event.created_at.isoformat(), "read": False,
                    "metadata": {**dict(event.metrics or {}), "channel": self._settings.alerts_channel,
                        "ruleId": event.rule_id, "localized_content": {
                            "zh": {"title": "账户风控配置已恢复" if settings else "账户风控配置待补全", "message": event.message},
                            "en": {"title": "Account risk settings restored" if settings else "Account risk settings required", "message": f"[{reference}] {english}"},
                        }},
                })
                if self._event_sink is not None:
                    await self._event_sink([event])
                await client.set(key, state)
        except Exception:
            if scope:
                self._settings_notice_retry_after[scope] = monotonic() + 60
            LOGGER.warning("Account risk configuration notification failed; policy status remains visible in diagnostics", exc_info=True)

    def _next_day_boundary_utc(self) -> datetime:
        now = datetime.now(self._tz)
        next_boundary = datetime(now.year, now.month, now.day, tzinfo=self._tz) + timedelta(days=1)
        return next_boundary.astimezone(timezone.utc)

    def _next_weekend_resume_utc(self) -> datetime:
        anchor = datetime.now(self._tz)
        if anchor.weekday() == 4 and anchor.time() < datetime(
            anchor.year,
            anchor.month,
            anchor.day,
            17,
            0,
            tzinfo=self._tz,
        ).time():
            anchor = datetime(
                anchor.year,
                anchor.month,
                anchor.day,
                17,
                0,
                tzinfo=self._tz,
            )
        next_resume = next_market_open(
            anchor,
            exchange="CME",
            sec_type="FUT",
        )
        return next_resume.astimezone(timezone.utc)

    async def start(self) -> None:
        if self._tasks:
            return
        self._shutdown.clear()
        snap_channel = f"{self._settings.account_channel_prefix}{self._settings.account_snapshots_channel}"
        self._tasks.append(asyncio.create_task(self._consume_account_snapshots(snap_channel)))
        pos_channel = f"{self._settings.account_channel_prefix}{self._settings.account_positions_channel}"
        self._tasks.append(asyncio.create_task(self._consume_account_positions(pos_channel)))
        self._tasks.append(asyncio.create_task(self._global_inputs()))
        self._tasks.append(asyncio.create_task(self._day_boundary_watcher()))

    async def stop(self) -> None:
        for _, timer in self._release_timers.values():
            timer.cancel()
        self._release_timers.clear()
        if self._weekend_timer is not None:
            self._weekend_timer.cancel()
            self._weekend_timer = None
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        if self._owns_signals:
            await self.signals.close()
        self._shutdown.set()

    async def wait_stopped(self) -> None:
        await self._shutdown.wait()

    async def describe_halt_status(self, adapter_id: str | None = None, *, broker_account_id: str | None = None,
                                   _preserve_bound_scope: bool = False) -> dict[str, Any]:
        if broker_account_id:
            await self._cache.bind_broker_account(broker_account_id)
        elif adapter_id:
            await self._cache.bind_adapter(adapter_id)
        elif not _preserve_bound_scope:
            await self._cache.bind_active_scope()
        identity_status = await self._cache.identity_diagnostics()
        settings = await self._cache.load_settings(adapter_id, broker_account_id=broker_account_id)
        drawdown_ratio = await self._cache.get_drawdown_ratio()
        loss_streak_trades = await self._cache.get_loss_streak_trades()
        loss_streak_days = await self._cache.get_loss_streak_days()
        daily_pnl = await self._calculate_daily_pnl()
        daily_equity = await self._cache.load_daily_equity_ledger()
        daily_pnl_details = await self._daily_pnl_details(daily_equity, daily_pnl=daily_pnl)
        daily_halt = await self._cache.is_daily_halt()
        halt_until = await self._cache.get_halt_until()
        daily_max_loss = settings.daily_max_loss if settings else None
        drawdown_triggered = drawdown_ratio >= settings.max_drawdown_ratio if settings else None
        loss_trades_triggered = loss_streak_trades >= settings.max_loss_streak_trades if settings else None
        daily_loss_triggered = (
            daily_max_loss is not None and daily_pnl < -abs(daily_max_loss)
        ) if settings else None
        loss_days_triggered = loss_streak_days >= settings.consecutive_loss_days_threshold if settings else None
        thresholds_payload = {
            "max_drawdown_ratio": settings.max_drawdown_ratio if settings else None,
            "max_loss_streak_trades": settings.max_loss_streak_trades if settings else None,
            "consecutive_loss_days_threshold": settings.consecutive_loss_days_threshold if settings else None,
            "daily_max_loss": settings.daily_max_loss if settings else None,
            "single_trade_max_loss": settings.single_trade_max_loss if settings else None,
        }
        metrics_payload = {
            "drawdown_ratio": drawdown_ratio,
            "daily_pnl": daily_pnl,
            "loss_streak_trades": loss_streak_trades,
            "loss_streak_days": loss_streak_days,
            "opening_equity": daily_equity.get("opening_equity") if daily_equity else None,
            "latest_equity": daily_equity.get("latest_equity") if daily_equity else None,
            "equity_change": daily_equity.get("equity_change") if daily_equity else None,
            "broker_daily_pnl": daily_equity.get("broker_daily_pnl") if daily_equity else None,
            "equity_sample_count": daily_equity.get("sample_count") if daily_equity else 0,
            **daily_pnl_details,
        }
        triggers_payload = {
            "drawdown": drawdown_triggered,
            "loss_streak_trades": loss_trades_triggered,
            "daily_max_loss": daily_loss_triggered,
            "loss_streak_days": loss_days_triggered,
        }
        active_reasons = self._build_halt_reasons(
            thresholds_payload,
            metrics_payload,
            triggers_payload,
        )
        halt_reason_summary = "；".join(active_reasons) if active_reasons else None
        halt_until_active, remaining_seconds, remaining_duration = (
            self._resolve_halt_window(halt_until)
        )
        halt_active = daily_halt or halt_until_active
        halt_scope = None
        if halt_active:
            halt_scope = "daily" if daily_halt else "global"
        snapshot = await self._cache.load_halt_snapshot() if halt_active else None
        snapshot_thresholds = snapshot.get("thresholds") if isinstance(snapshot, Mapping) else None
        snapshot_metrics = snapshot.get("metrics") if isinstance(snapshot, Mapping) else None
        snapshot_triggers = snapshot.get("triggers") if isinstance(snapshot, Mapping) else None
        snapshot_reasons_raw = snapshot.get("active_reasons") if isinstance(snapshot, Mapping) else None
        if isinstance(snapshot_reasons_raw, Sequence) and not isinstance(snapshot_reasons_raw, (str, bytes)):
            snapshot_reasons = [str(item).strip() for item in snapshot_reasons_raw if str(item).strip()]
        else:
            snapshot_reasons = []
        snapshot_reason_summary = None
        if isinstance(snapshot, Mapping):
            raw_summary = snapshot.get("halt_reason_summary")
            if raw_summary is not None and str(raw_summary).strip():
                snapshot_reason_summary = str(raw_summary).strip()
        effective_reason_summary = halt_reason_summary
        effective_reasons = active_reasons
        if halt_active and not effective_reasons and snapshot_reasons:
            effective_reasons = snapshot_reasons
        if halt_active and not effective_reason_summary and snapshot_reason_summary:
            effective_reason_summary = snapshot_reason_summary
        return {
            "settings_status": "CONFIGURED" if settings else "ACCOUNT_RISK_SETTINGS_REQUIRED",
            "haltRelease": await self._cache.halt_release_status(),
            "haltStateHash": await self._cache.halt_state_hash(),
            "evaluation_status": "EVALUATED" if settings else "NOT_EVALUATED",
            "settings_problem": getattr(self._cache, "settings_problem", None),
            "adapter_id": adapter_id or (await self._cache.scope_identity() or {}).get("adapter_id"),
            "riskIdentity": identity_status,
            "scope_bound": bool(await self._cache.active_scope()),
            "daily_halt": daily_halt,
            "halt_active": halt_active,
            "halt_scope": halt_scope,
            "halt_until": halt_until,
            "remaining_seconds": remaining_seconds,
            "remaining_duration": remaining_duration,
            "halt_reason_summary": effective_reason_summary,
            "active_reasons": effective_reasons,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "thresholds": thresholds_payload,
            "metrics": metrics_payload,
            "triggers": triggers_payload,
            "trigger_snapshot": {
                "captured_at": snapshot.get("captured_at") if isinstance(snapshot, Mapping) else None,
                "scope": snapshot.get("scope") if isinstance(snapshot, Mapping) else None,
                "halt_until": snapshot.get("halt_until") if isinstance(snapshot, Mapping) else None,
                "halt_reason_summary": snapshot_reason_summary,
                "active_reasons": snapshot_reasons,
                "thresholds": snapshot_thresholds if isinstance(snapshot_thresholds, Mapping) else None,
                "metrics": snapshot_metrics if isinstance(snapshot_metrics, Mapping) else None,
                "triggers": snapshot_triggers if isinstance(snapshot_triggers, Mapping) else None,
            }
            if snapshot is not None
            else None,
        }

    async def _consume_account_snapshots(self, channel: str) -> None:
        try:
            async for payload in await self._pubsub.listen(channel):
                if not isinstance(payload, Mapping):
                    continue
                await self._update_drawdown_from_account_snapshot(payload)
        except asyncio.CancelledError:
            raise

    async def _update_drawdown_from_account_snapshot(self, payload: Mapping[str, Any]) -> None:
        metrics = payload.get("metrics")
        if not isinstance(metrics, Mapping):
            return
        fields = payload.get("fields")
        if not isinstance(fields, Mapping):
            fields = {}

        adapter_id = self._field_text(payload, fields, "adapter_id", "BrokerAdapterId")
        account = self._field_text(payload, fields, "account", "Account")
        if not adapter_id or not account:
            return
        self._account_identity = (adapter_id, account)
        broker_account_id = self._field_text(
            payload, fields, "broker_account_id", "BrokerAccountId"
        )
        if broker_account_id:
            await self._cache.bind_scope(
                adapter_id=adapter_id,
                account=account,
                broker_account_id=broker_account_id,
            )
        else:
            await self._cache.bind_scope(adapter_id=adapter_id, account=account)

        scope = await self._cache.active_scope()
        async with self._snapshot_locks.setdefault(str(scope), asyncio.Lock()):
            await self._update_bound_account_equity(payload, fields, metrics)

    async def _update_bound_account_equity(self, payload: Mapping[str, Any], fields: Mapping[str, Any], metrics: Mapping[str, Any]) -> None:

        equity = self._metric_float(
            metrics,
            fields,
            ("NetLiquidation", "EquityWithLoanValue"),
        )
        if equity is None or not math.isfinite(equity) or equity <= 0:
            return

        daily_pnl = self._metric_float(
            metrics,
            fields,
            ("DailyPnL", "RealizedPnLToday", "PnLDay"),
        )
        # RealizedPnL/UnrealizedPnL are commonly account-lifetime/current-position
        # values (not New-York-session PnL).  Treating their sum as DailyPnL can
        # manufacture a losing day.  The daily equity ledger remains the
        # authoritative fallback when a broker has no explicit daily metric.

        observed_at = self._coerce_timestamp(payload.get("updated_at")) or datetime.now(timezone.utc)
        day_key = observed_at.astimezone(self._tz).strftime("%Y-%m-%d")
        previous_day = await self._cache.get_day_date()
        if previous_day is not None and previous_day != day_key:
            await self._evaluate_loss_streak_days(previous_day)
            await self._reset_daily_halt()
        await self._cache.set_day_date(day_key)
        ledger = await self._cache.record_daily_equity(
            date_key=day_key,
            equity=equity,
            observed_at=observed_at,
            broker_daily_pnl=daily_pnl,
        )
        initial = float(ledger["opening_equity"])
        peak = float(ledger["peak_equity"])
        ratio = max(0.0, (peak - equity) / peak) if peak > 0 else 0.0
        await self._cache.set_day_initial_equity(initial)
        await self._cache.set_day_peak_equity(peak)
        await self._cache.set_drawdown_ratio(ratio)
        await self._evaluate_daily_halt()

    @staticmethod
    def _field_text(
        payload: Mapping[str, Any],
        fields: Mapping[str, Any],
        payload_key: str,
        field_key: str,
    ) -> str | None:
        raw = payload.get(payload_key)
        if raw is None:
            field_raw = fields.get(field_key)
            raw = field_raw.get("value") if isinstance(field_raw, Mapping) else field_raw
        text = str(raw or "").strip()
        return text or None

    @staticmethod
    def _metric_float(
        metrics: Mapping[str, Any],
        fields: Mapping[str, Any],
        keys: Sequence[str],
    ) -> float | None:
        for key in keys:
            raw = metrics.get(key)
            value = GlobalRiskRuntime._coerce_metric_float(raw)
            if value is not None:
                return value
            field_raw = fields.get(key)
            if isinstance(field_raw, Mapping):
                value = GlobalRiskRuntime._coerce_metric_float(field_raw.get("value"))
            else:
                value = GlobalRiskRuntime._coerce_metric_float(field_raw)
            if value is not None:
                return value
        return None

    @staticmethod
    def _coerce_metric_float(value: Any) -> float | None:
        if value is None:
            return None
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, bytes):
            try:
                value = value.decode("utf-8")
            except UnicodeDecodeError:
                return None
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            negative = text.startswith("(") and text.endswith(")")
            if negative:
                text = text[1:-1]
            text = text.replace(",", "").replace("$", "")
            try:
                number = float(text)
            except ValueError:
                return None
            return -number if negative else number
        return None

    @staticmethod
    def _coerce_timestamp(value: Any) -> datetime | None:
        if value is None:
            return None
        try:
            parsed = datetime.fromisoformat(str(value))
        except (TypeError, ValueError):
            return None
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)

    async def _consume_account_positions(self, channel: str) -> None:
        try:
            async for payload in await self._pubsub.listen(channel):
                if not isinstance(payload, Mapping):
                    continue
                adapter_id = str(payload.get("adapter_id") or "").strip()
                account = str(payload.get("account") or "").strip()
                if not adapter_id or not account:
                    continue
                self._account_identity = (adapter_id, account)
                broker_account_id = str(payload.get("broker_account_id") or "").strip()
                if broker_account_id:
                    await self._cache.bind_scope(
                        adapter_id=adapter_id,
                        account=account,
                        broker_account_id=broker_account_id,
                    )
                else:
                    await self._cache.bind_scope(adapter_id=adapter_id, account=account)
                positions = payload.get("positions")
                if not isinstance(positions, list):
                    continue
                latest: dict[str, Mapping[str, Any]] = {}
                for pos in positions:
                    if not isinstance(pos, Mapping):
                        continue
                    symbol = pos.get("symbol") or pos.get("contract", {}).get("symbol")
                    if isinstance(symbol, str) and symbol.strip():
                        latest[symbol.strip().upper()] = pos
                self._latest_positions = latest
                self._latest_positions_by_scope[str(await self._cache.active_scope())] = latest

                # bind_scope above pins this observation's exact task-local
                # identity. Use it for both policy and deduplicated warnings;
                # do not rediscover the account through shared adapter indexes.
                settings = await self._load_account_settings()
                if not settings or settings.single_trade_max_loss is None:
                    continue

                limit = abs(float(settings.single_trade_max_loss))
                if limit <= 1e-9:
                    continue

                for pos in positions:
                    if not isinstance(pos, Mapping):
                        continue
                    unrealized_pnl = pos.get("unrealized_pnl") or pos.get("unrealizedPnL")
                    try:
                        pnl_val = float(unrealized_pnl) if unrealized_pnl is not None else 0.0
                    except (TypeError, ValueError):
                        continue

                    if pnl_val < -limit:
                        await self._force_close_position(pos, "risk_single_trade_loss")
        except asyncio.CancelledError:
            raise

    async def _force_close_all_cached_positions(self, reason: str) -> int:
        if self._orders_client is None:
            return 0
        closed = 0
        positions = self._latest_positions_by_scope.get(str(await self._cache.active_scope()), {})
        for pos in list(positions.values()):
            symbol = pos.get("symbol") or pos.get("contract", {}).get("symbol")
            qty = pos.get("position") or pos.get("quantity")
            try:
                qty_val = float(qty) if qty is not None else 0.0
            except (TypeError, ValueError):
                continue
            if not symbol or abs(qty_val) < 1e-9:
                continue
            await self._force_close_position(pos, reason)
            closed += 1
        return closed

    async def _force_close_position(self, pos: Mapping[str, Any], reason: str) -> None:
        if self._orders_client is None:
            return
        symbol = pos.get("symbol") or pos.get("contract", {}).get("symbol")
        qty = pos.get("position") or pos.get("quantity")
        try:
            qty_val = float(qty) if qty is not None else 0.0
        except (TypeError, ValueError):
            return

        if abs(qty_val) < 1e-9 or not symbol:
            return

        side = "SELL" if qty_val > 0 else "BUY"
        entry_price_hint = None
        avg_cost = pos.get("avg_cost") or pos.get("avgCost")
        try:
            entry_price_hint = float(avg_cost) if avg_cost is not None else None
        except (TypeError, ValueError):
            entry_price_hint = None
        metadata = {"close_position": True}
        if entry_price_hint is not None:
            metadata["entry_price_hint"] = entry_price_hint
        order = {
            "symbol": symbol,
            "side": side,
            "quantity": abs(qty_val),
            "order_type": "MARKET",
            "reason": reason,
            "notes": f"Force close by risk service: {reason}",
            "metadata": metadata,
        }
        try:
            await self._orders_client.submit_order(order)
        except Exception:
            pass

    async def _global_inputs(self):
        async def reconcile(keys):
            # Restore one-shot expiry deadlines after restart/reconnect; normal
            # notifications arm only their account, without periodic polling.
            if keys is None:
                client = await self._cache._client()
                async for key in client.scan_iter(match=f"{_KEY_HALT_RELEASE}:*"):
                    key = key.decode() if isinstance(key, bytes) else key
                    await self._arm_halt_release_expiry(key[len(_KEY_HALT_RELEASE) + 1:])
            else:
                for key in keys:
                    if key.startswith(("v2:", "account:")):
                        await self._arm_halt_release_expiry(key)
            await self._cache.bind_active_scope()
            await self._evaluate_loss_streak_trades()
            await self._arm_halt_release_expiry(await self._cache.active_scope())
            await self._arm_weekend_close()
        await run_change_worker(self.signals, reconcile,
            topics={'orders.cash.native', 'orders.options.facts', 'risk.global.settings', 'risk.global.scope', 'risk.global.dependency', 'risk.global.release'},
            registry_services={'orders', 'broker-runner'}, logger=LOGGER)

    async def _arm_halt_release_expiry(self, scope: str | None) -> None:
        if not scope:
            return
        previous_scope = self._cache._scope
        self._cache._scope = scope
        try:
            release = await self._cache.load_halt_release()
            window = self._cache.halt_release_window(release)
        finally:
            self._cache._scope = previous_scope
        until = window["until"]
        if not until or release.get("expiryEvaluatedAt"):
            return
        existing = self._release_timers.get(scope)
        if existing and existing[0] == until:
            return
        if existing:
            existing[1].cancel()
        def reached():
            self._release_timers.pop(scope, None)
            task = asyncio.create_task(self._expire_halt_release(scope, release))
            self._tasks.append(task)
            def completed(done):
                if done in self._tasks:
                    self._tasks.remove(done)
                if not done.cancelled() and done.exception() is not None:
                    exc = done.exception()
                    LOGGER.error('Halt release expiry awaits another source notification', exc_info=(type(exc), exc, exc.__traceback__))
            task.add_done_callback(completed)
        delay = max(0, (datetime.fromisoformat(until) - datetime.now(timezone.utc)).total_seconds())
        self._release_timers[scope] = (until, asyncio.get_running_loop().call_later(delay, reached))

    async def _expire_halt_release(self, scope: str, release: dict[str, Any]) -> None:
        self._cache._scope = scope
        if (await self._cache.load_halt_release() != release
                or self._cache.halt_release_window(release)["active"]):
            return
        await self._evaluate_daily_halt()
        settings = await self._load_account_settings()
        if settings is None:
            return  # A later configuration/dependency push retries this expiry.
        days = await self._cache.get_loss_streak_days()
        if (settings is not None and days >= settings.consecutive_loss_days_threshold
                and not self._resolve_halt_window(await self._cache.get_halt_until())[0]):
            # Recheck the retained day count, without counting the same day twice.
            if await self._cache.load_halt_release() != release:
                return
            until = self._compute_halt_until(settings.halt_duration_days)
            await self._cache.set_halt_until(until)
            if await self._cache.load_halt_release() != release:
                if (await self._cache.halt_release_status())["active"]:
                    await self._cache.set_halt_until(None)
                return
            await self._persist_halt_snapshot(scope="global", until_iso=until)
            await self._publish_global_halt_notification("global", until)
        from redis.exceptions import WatchError
        client = await self._cache._client()
        key = await self._cache._key(_KEY_HALT_RELEASE)
        async with client.pipeline(transaction=True) as pipe:
            try:
                await pipe.watch(key)
                raw = await pipe.get(key)
                if not raw or json.loads(raw) != release:
                    return
                pipe.multi()
                pipe.set(key, json.dumps({**release, "expiryEvaluatedAt": datetime.now(timezone.utc).isoformat()}))
                await pipe.execute()
            except WatchError:
                return
        self.signals.notify('risk.global.scope', scope)

    async def _day_boundary_watcher(self) -> None:
        try:
            while True:
                await self._cache.bind_active_scope()
                now = datetime.now(self._tz)
                day_key = now.strftime("%Y-%m-%d")
                prev = await self._cache.get_day_date()
                if prev is None:
                    await self._cache.set_day_date(day_key)
                elif prev != day_key:
                    await self._evaluate_loss_streak_days(prev)
                    await self._reset_daily_halt()
                    await self._cache.set_day_date(day_key)
                boundary = self._next_day_boundary_utc()
                await asyncio.sleep(max(0, (boundary-datetime.now(timezone.utc)).total_seconds()))
        except asyncio.CancelledError:
            raise

    async def _arm_weekend_close(self):
        settings = await self._load_account_settings()
        scope = await self._cache.active_scope()
        if not settings or not settings.weekend_force_close or not scope:
            if self._weekend_timer is not None:
                self._weekend_timer.cancel()
            self._weekend_timer, self._weekend_deadline = None, None
            return
        now = datetime.now(self._tz)
        friday = now.date()+timedelta(days=(4-now.weekday()) % 7)
        cutoff = datetime(friday.year, friday.month, friday.day, 15, 30, tzinfo=self._tz)
        if cutoff <= now and await self._cache.get_weekend_force_close_token() == friday.isoformat():
            cutoff += timedelta(days=7)
        key = (scope, cutoff)
        if self._weekend_timer is not None and self._weekend_deadline == key:
            return
        if self._weekend_timer is not None:
            self._weekend_timer.cancel()
        self._weekend_deadline = key
        def reached():
            self._weekend_timer, self._weekend_deadline = None, None
            task = asyncio.create_task(self._weekend_close_at(scope))
            self._tasks.append(task)
            def completed(done):
                if done in self._tasks:
                    self._tasks.remove(done)
                if not done.cancelled() and done.exception() is not None:
                    exc = done.exception()
                    LOGGER.error('Weekend close awaits another actual source event', exc_info=(type(exc),exc,exc.__traceback__))
            task.add_done_callback(completed)
        self._weekend_timer = asyncio.get_running_loop().call_later(
            max(0, (cutoff.astimezone(timezone.utc)-datetime.now(timezone.utc)).total_seconds()), reached)

    async def _weekend_close_at(self, scope):
        async with self._weekend_lock:
            await self._weekend_close(scope)

    async def _weekend_close(self, scope):
        if await self._cache.active_scope() != scope:
            return
        settings = await self._load_account_settings()
        now = datetime.now(self._tz)
        token = now.strftime('%Y-%m-%d')
        if (settings and settings.weekend_force_close and now.weekday() == 4 and (now.hour,now.minute) >= (15,30)
                and await self._cache.get_weekend_force_close_token() != token):
            # Scheduled liquidation is independent of loss protection. Market
            # calendars idle strategies while closed and resume them at open;
            # a weekend must never create a global risk halt or risk alert.
            if self._orders_client:
                await self._orders_client.cancel_all(reason='weekend_force_close')
                await self._force_close_all_cached_positions('weekend_force_close')
            await self._cache.set_weekend_force_close_token(token)
        await self._arm_weekend_close()

    async def _reset_daily_halt(self) -> None:
        await self._cache.set_daily_halt(False)
        halt_until = await self._cache.get_halt_until()
        halt_until_active, _, _ = self._resolve_halt_window(halt_until)
        snapshot = await self._cache.load_halt_snapshot() if halt_until_active else None
        preserve_snapshot = False
        if isinstance(snapshot, Mapping):
            snapshot_scope = str(snapshot.get("scope") or "").strip().lower()
            preserve_snapshot = snapshot_scope == "global"
        if not preserve_snapshot:
            await self._cache.clear_halt_snapshot()
        await self._cache.set_loss_streak_trades(0)
        await self._cache.set_drawdown_ratio(0.0)
        await self._cache.clear_day_initial_equity()
        await self._cache.clear_day_peak_equity()
        await self._cache.clear_day_equity_metrics()
        await self.publish_halt_status()

    async def reset_account_risk_state(self, *, target_adapter_id: str) -> None:
        """Switch runtime context without erasing adapter/account risk history."""
        await self._cache.bind_adapter(target_adapter_id)
        self._latest_positions.clear()
        self._latest_positions_by_scope.clear()

    async def _evaluate_daily_halt(self, _release_retry: int = 0) -> None:
        release = await self._cache.load_halt_release()
        settings = await self._load_account_settings()
        if settings is None:
            return

        ratio = await self._cache.get_drawdown_ratio()
        loss_trades = await self._cache.get_loss_streak_trades()
        daily_pnl = await self._calculate_daily_pnl()
        triggers = {
            "drawdown": ratio >= settings.max_drawdown_ratio,
            "loss_trades": loss_trades >= settings.max_loss_streak_trades,
            "daily_loss": settings.daily_max_loss is not None and daily_pnl < -abs(settings.daily_max_loss),
        }
        if self._cache.halt_release_window(release)["active"]:
            # This is the operator's explicit 24-hour release, scoped to the
            # account. Continue recording actual metrics and preserve limits.
            triggers = dict.fromkeys(triggers, False)
        elif release and release.get("schemaVersion") != "account-halt-release.v2":
            # Missing/invalid policy never prevents a release. If configuration
            # is later repaired, evaluate it afresh instead of using that data.
            try:
                policy = json.loads(release.get("settings") or "{}")
            except (TypeError, ValueError):
                policy = {}
            if not isinstance(policy, Mapping):
                policy = {}
            same_day = release.get("day") == await self._cache.get_day_date()
            if same_day and policy.get("max_drawdown_ratio") == settings.max_drawdown_ratio:
                baseline = release.get("drawdown")
                if baseline is not None and ratio <= float(baseline):
                    triggers["drawdown"] = False
            if policy.get("max_loss_streak_trades") == settings.max_loss_streak_trades:
                baseline = release.get("loss_trades")
                sequence = await self._cache.get_trade_sequence()
                if baseline is not None and loss_trades <= int(baseline) and sequence == release.get("trade_sequence"):
                    triggers["loss_trades"] = False
            if same_day and policy.get("daily_max_loss") == settings.daily_max_loss:
                baseline = release.get("equity_change")
                if baseline is None:
                    baseline = release.get("broker_pnl")
                if baseline is not None and daily_pnl >= float(baseline):
                    triggers["daily_loss"] = False
        should_halt = any(triggers.values())

        # Do not restore a decision calculated before an overlapping release.
        if await self._cache.load_halt_release() != release:
            if _release_retry < 3:
                await self._evaluate_daily_halt(_release_retry + 1)
            return

        was_halted = await self._cache.is_stored_daily_halt()
        halt_ttl_until = self._next_day_boundary_utc() if should_halt else None
        await self._cache.set_daily_halt_with_ttl(should_halt, until=halt_ttl_until)
        if await self._cache.load_halt_release() != release:
            if _release_retry < 3:
                await self._evaluate_daily_halt(_release_retry + 1)
            return
        if should_halt and not was_halted:
            await self._persist_halt_snapshot(
                scope="daily",
                until=halt_ttl_until,
                until_iso=halt_ttl_until.isoformat() if halt_ttl_until is not None else None,
            )
            await self._publish_global_halt_notification(
                "daily",
                halt_ttl_until.isoformat() if halt_ttl_until is not None else None,
            )
        elif was_halted and not should_halt:
            await self.publish_halt_status()

    async def _calculate_daily_pnl(self) -> float:
        equity_change = await self._cache.get_day_equity_change()
        if equity_change is not None:
            return equity_change
        broker_daily_pnl = await self._cache.get_day_broker_pnl()
        return broker_daily_pnl if broker_daily_pnl is not None else 0.0

    async def _daily_pnl_details(self, ledger=None, *, daily_pnl=None) -> dict[str, Any]:
        """Explain the existing loss metric without changing its admission semantics."""
        equity_change = await self._cache.get_day_equity_change()
        broker_daily_pnl = await self._cache.get_day_broker_pnl()
        if ledger is None:
            ledger = await self._cache.load_daily_equity_ledger()
        ledger = ledger or {}
        metric = equity_change if equity_change is not None else broker_daily_pnl
        matches_metric = daily_pnl is None or metric == daily_pnl
        ledger_metric = ledger.get("equity_change" if equity_change is not None else "broker_daily_pnl")
        matches_ledger = matches_metric and metric is not None and ledger_metric == metric
        source_ledger = ledger if matches_ledger else {}
        return {
            "daily_pnl_basis": "UNAVAILABLE" if not matches_metric else
                "EQUITY_CHANGE" if equity_change is not None else
                "BROKER_DAILY_PNL" if broker_daily_pnl is not None else "UNAVAILABLE",
            "equity_change": equity_change if matches_metric else None,
            "broker_daily_pnl": broker_daily_pnl if matches_metric else None,
            "opening_equity": source_ledger.get("opening_equity"),
            "latest_equity": source_ledger.get("latest_equity"),
            "daily_pnl_date": source_ledger.get("date"),
            "daily_pnl_timezone": str(self._tz),
            "daily_pnl_first_observed_at": source_ledger.get("first_observed_at"),
            "daily_pnl_last_observed_at": source_ledger.get("last_observed_at"),
        }

    async def _evaluate_loss_streak_trades(self) -> None:
        if self._orders_client is None:
            return
        await self._cache.bind_active_scope()
        scope = await self._cache.active_scope()
        end = datetime.now(timezone.utc).isoformat()
        identity = await self._cache.scope_identity()
        logical = (identity.get("routing_broker_account_id") or identity.get("broker_account_id")) if identity else None
        if not logical:
            return
        expected_scope = {"schemaVersion": "account-order-history.v1",
                          "adapter_id": identity["adapter_id"],
                          "broker_account_id": logical,
                          "account_fingerprint": identity["account_fingerprint"]}
        count = 0
        sequence = hashlib.sha256()
        page = 1
        while True:
            try:
                response = await self._orders_client.list_orders({
                    # Partial fills retain their broker lifecycle status (e.g.
                    # Submitted or Cancelled); PARTIALLY_FILLED is not an Orders
                    # status. Read the same exact account scope and select fill
                    # evidence below, without inventing a status alias.
                    'adapter_id':identity['adapter_id'],
                    'broker_account_id':logical, 'account_fingerprint':identity['account_fingerprint'],
                    'end':end, 'page':page, 'page_size':100})
            except Exception:
                await self._cache.set_trade_evidence_verified(False)
                return
            receipt = response.get("account_scope") if isinstance(response, Mapping) else getattr(response, "account_scope", None)
            if callable(getattr(receipt, "model_dump", None)):
                receipt = receipt.model_dump()
            if receipt != expected_scope:
                await self._cache.set_trade_evidence_verified(False)
                return
            items = response.get('items') if isinstance(response, Mapping) else getattr(response, 'items', None)
            if not isinstance(items, list):
                await self._cache.set_trade_evidence_verified(False)
                return
            negative = True
            for item in items:
                filled = item.get('filled_quantity') if isinstance(item, Mapping) else getattr(item, 'filled_quantity', None)
                status = item.get('status') if isinstance(item, Mapping) else getattr(item, 'status', None)
                status = getattr(status, 'value', status)
                try:
                    filled = float(filled) if filled is not None else 0.0
                except (TypeError, ValueError):
                    filled = 0.0
                # Filled supports legacy records without quantity aggregates.
                # Unfilled orders do not interrupt the sequence of actual fills.
                if not (math.isfinite(filled) and filled > 0) and status != 'Filled':
                    continue
                pnl = item.get('realized_pnl') if isinstance(item, Mapping) else getattr(item, 'realized_pnl', None)
                try:
                    value = float(pnl) if pnl is not None else 0.0
                except (TypeError,ValueError):
                    value = 0.0
                if not value < 0:
                    negative = False
                    break
                count += 1
                identity_fields = [str((item.get(name) if isinstance(item, Mapping)
                                   else getattr(item, name, None)) or "")
                                   for name in ("id", "client_order_id", "adapter_order_id")]
                sequence.update(json.dumps(identity_fields + [filled, value], separators=(",", ":")).encode())
                sequence.update(b"\n")
            if not negative or len(items) < 100:
                break
            page += 1
        if await self._cache.scope_identity() != identity or await self._cache.active_scope() != scope:
            return
        await self._cache.set_loss_streak_trades(count, sequence=sequence.hexdigest())
        await self._cache.set_trade_evidence_verified(True)
        await self._evaluate_daily_halt()

    async def _evaluate_loss_streak_days(self, evaluated_day: str | None = None) -> None:
        async with self._day_boundary_lock:
            day_key = str(evaluated_day or await self._cache.get_day_date() or "").strip()
            if day_key:
                already_evaluated = await self._cache.get_loss_streak_last_evaluated_day()
                if already_evaluated == day_key:
                    return

            settings = await self._load_account_settings()

            day_pnl = await self._calculate_daily_pnl()
            days = await self._cache.get_loss_streak_days()
            if day_pnl < 0:
                days += 1
            else:
                days = 0
            await self._cache.set_loss_streak_days(days)
            if day_key:
                await self._cache.set_loss_streak_last_evaluated_day(day_key)
            release = await self._cache.load_halt_release()
            if (settings is not None and days >= settings.consecutive_loss_days_threshold
                    and not self._cache.halt_release_window(release)["active"]):
                until = self._compute_halt_until(settings.halt_duration_days)
                previous_until = await self._cache.get_halt_until()
                if await self._cache.load_halt_release() != release:
                    return
                await self._cache.set_halt_until(until)
                if await self._cache.load_halt_release() != release:
                    if (await self._cache.halt_release_status())["active"]:
                        await self._cache.set_halt_until(None)
                    return
                if previous_until != until:
                    await self._persist_halt_snapshot(
                        scope="global",
                        until_iso=until,
                    )
                    await self._publish_global_halt_notification("global", until)

    async def _persist_halt_snapshot(
        self,
        *,
        scope: str,
        until: datetime | None = None,
        until_iso: str | None = None,
        reason_override: str | None = None,
    ) -> None:
        settings = await self._load_account_settings()
        if settings is None:
            return
        drawdown_ratio = await self._cache.get_drawdown_ratio()
        loss_streak_trades = await self._cache.get_loss_streak_trades()
        loss_streak_days = await self._cache.get_loss_streak_days()
        daily_pnl = await self._calculate_daily_pnl()
        daily_pnl_details = await self._daily_pnl_details(daily_pnl=daily_pnl)
        thresholds_payload = {
            "max_drawdown_ratio": settings.max_drawdown_ratio,
            "max_loss_streak_trades": settings.max_loss_streak_trades,
            "consecutive_loss_days_threshold": settings.consecutive_loss_days_threshold,
            "daily_max_loss": settings.daily_max_loss,
            "single_trade_max_loss": settings.single_trade_max_loss,
        }
        metrics_payload = {
            "drawdown_ratio": drawdown_ratio,
            "daily_pnl": daily_pnl,
            "loss_streak_trades": loss_streak_trades,
            "loss_streak_days": loss_streak_days,
            **daily_pnl_details,
        }
        triggers_payload = {
            "drawdown": drawdown_ratio >= settings.max_drawdown_ratio,
            "loss_streak_trades": loss_streak_trades >= settings.max_loss_streak_trades,
            "daily_max_loss": (
                settings.daily_max_loss is not None
                and daily_pnl < -abs(settings.daily_max_loss)
            ),
            "loss_streak_days": loss_streak_days >= settings.consecutive_loss_days_threshold,
        }
        active_reasons = self._build_halt_reasons(
            thresholds_payload,
            metrics_payload,
            triggers_payload,
        )
        if reason_override:
            active_reasons = [reason_override]
        payload = {
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "scope": scope,
            "halt_until": until.isoformat() if until is not None else until_iso,
            "halt_reason_summary": "；".join(active_reasons) if active_reasons else reason_override,
            "active_reasons": active_reasons,
            "thresholds": thresholds_payload,
            "metrics": metrics_payload,
            "triggers": triggers_payload,
        }
        await self._cache.save_halt_snapshot(payload, until=until, until_iso=until_iso)

    @staticmethod
    def _fmt_percent(value: Any) -> str:
        try:
            return f"{float(value) * 100:.2f}%"
        except (TypeError, ValueError):
            return "—"

    @staticmethod
    def _fmt_number(value: Any) -> str:
        try:
            return f"{float(value):.2f}"
        except (TypeError, ValueError):
            return "—"

    @staticmethod
    def _fmt_negative_abs(value: Any) -> str:
        try:
            return f"-{abs(float(value)):.2f}"
        except (TypeError, ValueError):
            return "—"

    @staticmethod
    def _resolve_halt_window(
        halt_until: str | None,
    ) -> tuple[bool, int | None, str | None]:
        if not halt_until:
            return False, None, None
        try:
            parsed = datetime.fromisoformat(str(halt_until))
        except ValueError:
            return False, None, None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        remaining_seconds = int(
            max(
                0.0,
                (
                    parsed.astimezone(timezone.utc) - datetime.now(timezone.utc)
                ).total_seconds(),
            )
        )
        if remaining_seconds <= 0:
            return False, 0, "0分钟"
        return True, remaining_seconds, GlobalRiskRuntime._format_remaining_duration(
            remaining_seconds
        )

    @staticmethod
    def _format_remaining_duration(total_seconds: int | None) -> str | None:
        if total_seconds is None:
            return None
        if total_seconds <= 0:
            return "0分钟"
        days, remainder = divmod(int(total_seconds), 86_400)
        hours, remainder = divmod(remainder, 3_600)
        minutes, seconds = divmod(remainder, 60)
        parts: list[str] = []
        if days:
            parts.append(f"{days}天")
        if hours:
            parts.append(f"{hours}小时")
        if minutes:
            parts.append(f"{minutes}分钟")
        if seconds and not parts:
            parts.append(f"{seconds}秒")
        return "".join(parts) if parts else "0分钟"

    def _build_halt_reasons(
        self,
        thresholds_map: Mapping[str, Any],
        metrics_map: Mapping[str, Any],
        triggers_map: Mapping[str, Any],
    ) -> list[str]:
        reasons: list[str] = []
        if bool(triggers_map.get("drawdown")):
            reasons.append(
                "回撤率 "
                f"{self._fmt_percent(metrics_map.get('drawdown_ratio'))} ≥ 阈值 "
                f"{self._fmt_percent(thresholds_map.get('max_drawdown_ratio'))}"
            )
        if bool(triggers_map.get("loss_streak_trades")):
            reasons.append(
                "连续亏损笔数 "
                f"{self._fmt_number(metrics_map.get('loss_streak_trades'))} ≥ 阈值 "
                f"{self._fmt_number(thresholds_map.get('max_loss_streak_trades'))}"
            )
        if bool(triggers_map.get("daily_max_loss")):
            reasons.append(
                "当日PnL "
                f"{self._fmt_number(metrics_map.get('daily_pnl'))} ≤ 阈值 "
                f"{self._fmt_negative_abs(thresholds_map.get('daily_max_loss'))}"
            )
        if bool(triggers_map.get("loss_streak_days")):
            reasons.append(
                "连续亏损天数 "
                f"{self._fmt_number(metrics_map.get('loss_streak_days'))} ≥ 阈值 "
                f"{self._fmt_number(thresholds_map.get('consecutive_loss_days_threshold'))}"
            )
        return reasons

    async def _build_halt_notification_payload(
        self, scope: str, until_iso: str | None
    ) -> tuple[str, dict[str, float | int | str | None]]:
        diagnostics = await self.describe_halt_status(_preserve_bound_scope=True)
        thresholds = diagnostics.get("thresholds")
        metrics = diagnostics.get("metrics")
        triggers = diagnostics.get("triggers")
        thresholds_map = thresholds if isinstance(thresholds, Mapping) else {}
        metrics_map = metrics if isinstance(metrics, Mapping) else {}
        triggers_map = triggers if isinstance(triggers, Mapping) else {}
        reasons_raw = diagnostics.get("active_reasons")
        if isinstance(reasons_raw, Sequence) and not isinstance(reasons_raw, (str, bytes)):
            reasons = [str(item).strip() for item in reasons_raw if str(item).strip()]
        else:
            reasons = self._build_halt_reasons(
                thresholds_map,
                metrics_map,
                triggers_map,
            )
        if not reasons:
            reasons.append("账户停交易保护仍在生效")

        scope_text = scope or "global"
        remaining_duration_raw = diagnostics.get("remaining_duration")
        remaining_duration = (
            str(remaining_duration_raw).strip()
            if remaining_duration_raw is not None and str(remaining_duration_raw).strip()
            else None
        )
        message = (
            f"账户风控停交易已触发（Adapter：{diagnostics.get('adapter_id') or 'unknown'}，范围：{scope_text}）"
            f"{f'，剩余中断：{remaining_duration}' if remaining_duration else ''}"
            f"{f'，恢复时间：{until_iso}' if until_iso else ''}。"
            f"\n触发规则：{'；'.join(reasons)}。"
            "\n处理结果：停止新开仓与下单。"
        )
        payload_metrics: dict[str, float | int | str | None] = {
            "event": "GLOBAL_TRADING_HALTED",
            "adapter_id": diagnostics.get("adapter_id"),
            "scope": scope,
            "until": until_iso,
            "remaining_seconds": diagnostics.get("remaining_seconds"),
            "remaining_duration": remaining_duration,
            "halt_reason_summary": diagnostics.get("halt_reason_summary"),
            "drawdown_ratio": metrics_map.get("drawdown_ratio"),
            "daily_pnl": metrics_map.get("daily_pnl"),
            "loss_streak_trades": metrics_map.get("loss_streak_trades"),
            "loss_streak_days": metrics_map.get("loss_streak_days"),
            "max_drawdown_ratio": thresholds_map.get("max_drawdown_ratio"),
            "max_loss_streak_trades": thresholds_map.get("max_loss_streak_trades"),
            "consecutive_loss_days_threshold": thresholds_map.get(
                "consecutive_loss_days_threshold"
            ),
            "daily_max_loss": thresholds_map.get("daily_max_loss"),
            "single_trade_max_loss": thresholds_map.get("single_trade_max_loss"),
            "trigger_drawdown": 1 if bool(triggers_map.get("drawdown")) else 0,
            "trigger_loss_streak_trades": 1
            if bool(triggers_map.get("loss_streak_trades"))
            else 0,
            "trigger_daily_max_loss": 1
            if bool(triggers_map.get("daily_max_loss"))
            else 0,
            "trigger_loss_streak_days": 1
            if bool(triggers_map.get("loss_streak_days"))
            else 0,
            "trigger_reason_1": reasons[0] if len(reasons) > 0 else None,
            "trigger_reason_2": reasons[1] if len(reasons) > 1 else None,
            "trigger_reason_3": reasons[2] if len(reasons) > 2 else None,
        }
        return message, payload_metrics

    def _compute_halt_until(self, duration_days: int) -> str:
        now = datetime.now(self._tz)
        until = now + timedelta(days=max(1, int(duration_days)))
        # Weekend deferral to next Monday 00:00
        while until.weekday() >= 5:  # 5=Sat,6=Sun
            until += timedelta(days=1)
        until_midnight = datetime(until.year, until.month, until.day, tzinfo=self._tz)
        return until_midnight.astimezone(datetime.utcnow().tzinfo or ZoneInfo("UTC")).isoformat()

    async def publish_halt_status(self, broker_account_id: str | None = None) -> None:
        """Send persisted state to UI subscribers independently of alert delivery."""
        try:
            diagnostics_account = broker_account_id
            if not broker_account_id:
                identity = await self._cache.scope_identity()
                broker_account_id = (identity or {}).get("routing_broker_account_id")
            if not broker_account_id or str(UUID(broker_account_id)) != broker_account_id:
                return
            diagnostics = await self.describe_halt_status(
                broker_account_id=diagnostics_account, _preserve_bound_scope=True,
            )
            await self._pubsub.publish(f"risk.global_halt.{broker_account_id}", {
                **diagnostics, "broker_account_id": broker_account_id,
            })
        except Exception:
            LOGGER.warning("Unable to publish the global halt state", exc_info=True)

    async def _publish_global_halt_notification(self, scope: str, until_iso: str | None = None) -> None:
        await self.publish_halt_status()
        try:
            token = until_iso
            if not token:
                token = datetime.now(self._tz).strftime("%Y-%m-%d")
            previous = await self._cache.get_halt_notification(scope)
            if previous == token:
                return
            notification_until = None
            if until_iso:
                try:
                    notification_until = datetime.fromisoformat(str(until_iso))
                except Exception:
                    notification_until = None
            elif scope == "daily":
                notification_until = self._next_day_boundary_utc()
            await self._cache.set_halt_notification(
                scope, token, until=notification_until
            )
            message, event_metrics = await self._build_halt_notification_payload(
                scope, until_iso
            )
            event = RiskEvent(
                rule_id=f"global_halt:{scope or 'global'}",
                symbol=scope or "GLOBAL",
                message=message,
                level=RiskEventLevel.CRITICAL,
                created_at=datetime.now(timezone.utc),
                metrics=event_metrics,
                actions=(),
            )
            await self._pubsub.publish(
                self._settings.alerts_channel,
                {
                    "id": event.id,
                    "rule_id": event.rule_id,
                    "symbol": event.symbol,
                    "message": event.message,
                    "level": event.level.value,
                    "created_at": event.created_at.isoformat(),
                    "metrics": dict(event.metrics or {}),
                    "actions": [],
                },
            )
            localized_content = build_global_halt_localized_content(
                symbol=event.symbol,
                metrics=event.metrics or {},
            )
            try:
                await self._pubsub.publish(
                    "notifications",
                    {
                        "id": event.id,
                        "title": localized_content["zh"]["title"],
                        "message": localized_content["zh"]["message"],
                        "level": event.level.value,
                        "category": "risk",
                        "created_at": event.created_at.isoformat(),
                        "read": False,
                        "metadata": {
                            "event": "GLOBAL_TRADING_HALTED",
                            "channel": self._settings.alerts_channel,
                            "ruleId": event.rule_id,
                            "symbol": event.symbol,
                            "localized_content": localized_content,
                            **dict(event.metrics or {}),
                        },
                    },
                )
            except Exception:
                # A notification persistence/forwarding failure must not hide the risk.alert.
                logging.getLogger(__name__).warning(
                    "Failed to publish global halt notification",
                    exc_info=True,
                )
            if self._event_sink is not None:
                await self._event_sink([event])
        except Exception:
            pass


