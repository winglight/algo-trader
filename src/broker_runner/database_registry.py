"""Build isolated adapter clients from database-backed profile settings."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

from .account_models import EquitySource, FundSnapshot, SnapshotQuality
from .profile_models import AdapterProfileError, AdapterProfileState
from .profile_registry import AdapterProfileRegistry, BUILTIN_PROFILES, EXTERNAL_PROFILES
from .plugin_loader import load_adapter


ACCOUNT_TAGS = {
    "netliquidation": "equity",
    "equitywithloanvalue": "equity",
    "totalcashvalue": "cash_balance",
    "cashbalance": "cash_balance",
    "buyingpower": "buying_power",
    "availablefunds": "available_funds",
    "maintmarginreq": "maintenance_margin",
    "initmarginreq": "initial_margin",
    "unrealizedpnl": "unrealized_pnl",
    "dailypnl": "broker_daily_pnl",
}


class DatabaseProfileAdapterFactory:
    """Allowlisted factory; database values can never select an entrypoint."""

    def __init__(
        self,
        *,
        projectx_state_root: str | Path = "data/broker-profile-state",
        deployment_settings: Mapping[str, Mapping[str, Any]] | None = None,
        provider_env: Mapping[str, str] | None = None,
        discovered_entrypoints: Mapping[str, str] | None = None,
        probe_timeout_seconds: float = 45.0,
    ) -> None:
        supported_adapter_types = tuple(BUILTIN_PROFILES) + tuple(EXTERNAL_PROFILES)
        registry = AdapterProfileRegistry(
            supported_adapter_types,
            provider_env or {},
            discovered=discovered_entrypoints,
        )
        self._states: dict[str, AdapterProfileState] = {
            adapter_type: registry.state(adapter_type)
            for adapter_type in supported_adapter_types
        }
        self._state_root = Path(projectx_state_root)
        self._deployment_settings = {
            str(key): dict(value) for key, value in (deployment_settings or {}).items()
        }
        self._probe_timeout_seconds = probe_timeout_seconds

    def settings(
        self,
        adapter_type: str,
        profile_id: str,
        config: Mapping[str, Any],
        secrets: Mapping[str, Any],
    ) -> dict[str, Any]:
        settings = {
            **self._deployment_settings.get(adapter_type, {}),
            **dict(config),
            **dict(secrets),
        }
        if adapter_type == "ibkr_paper" and "ib_flex_query_id" in config:
            # Once managed in the credential store, clearing a token must not
            # silently restore an old deployment environment credential.
            settings["ib_flex_token"] = secrets.get("ib_flex_token", "")
        # State paths are derived, never accepted from web configuration.  A
        # different profile therefore cannot reuse another account's state.
        if adapter_type == "projectx_topstep":
            allowed_roots = settings.get("allowed_roots")
            if isinstance(allowed_roots, str):
                settings["allowed_roots"] = tuple(
                    item.strip().upper()
                    for item in allowed_roots.split(",")
                    if item.strip()
                )
            root = self._state_root / profile_id
            settings.update(
                dry_run_state_path=str(root / "dry-run-state.json"),
                provider_risk_state_path=str(root / "provider-risk-state.json"),
                provider_pending_state_path=str(root / "provider-pending-state.json"),
                profile_id=profile_id,
            )
            if settings.get("provider_api_activation_enabled"):
                settings["confirmed_account"] = settings.get("account")
        return settings

    def load(
        self,
        adapter_type: str,
        profile_id: str,
        config: Mapping[str, Any],
        secrets: Mapping[str, Any],
    ) -> Any:
        state = self._states.get(adapter_type)
        if state is None:
            raise AdapterProfileError(
                "broker_profile_unknown", f"Unknown broker adapter type: {adapter_type}"
            )
        if not state.installed:
            raise AdapterProfileError(
                "broker_profile_plugin_unavailable",
                f"Broker adapter type {adapter_type} is not installed",
            )
        return load_adapter(
            state.definition.entrypoint,
            self.settings(adapter_type, profile_id, config, secrets),
        )

    async def probe(
        self,
        adapter_type: str,
        profile_id: str,
        config: Mapping[str, Any],
        secrets: Mapping[str, Any],
    ) -> FundSnapshot:
        adapter = self.load(adapter_type, profile_id, config, secrets)
        try:
            await asyncio.wait_for(adapter.start(), timeout=self._probe_timeout_seconds)
            rows = list(
                await asyncio.wait_for(
                    adapter.get_account_summary(None),
                    timeout=self._probe_timeout_seconds,
                )
            )
            return normalize_account_summary(adapter_type, rows)
        finally:
            await adapter.close()


def normalize_account_summary(adapter_type: str, rows: list[Any]) -> FundSnapshot:
    values: dict[str, Decimal] = {}
    account = ""
    currency = ""
    for row in rows:
        tag = str(getattr(row, "tag", "") or "").strip().lower()
        field = ACCOUNT_TAGS.get(tag)
        if not field:
            continue
        try:
            values[field] = Decimal(str(getattr(row, "value", "")))
        except Exception:  # noqa: BLE001 - ignore non-numeric diagnostic tags
            continue
        account = account or str(getattr(row, "account", "") or "").strip()
        currency = currency or str(getattr(row, "currency", "") or "").strip()
    equity = values.get("equity")
    if equity is None:
        raise AdapterProfileError(
            "broker_account_snapshot_invalid",
            "Broker account API did not provide NetLiquidation/equity",
        )
    if not account:
        raise AdapterProfileError(
            "broker_account_identity_missing",
            "Broker account API did not provide an account identity",
        )
    observed = datetime.now(timezone.utc)
    return FundSnapshot(
        broker_account_ref=account,
        equity=equity,
        currency=currency or "USD",
        broker_observed_at=observed,
        equity_source=(
            EquitySource.SIMULATED if adapter_type == "sim" else EquitySource.BROKER
        ),
        source_revision=max(1, int(observed.timestamp() * 1_000_000)),
        cash_balance=values.get("cash_balance"),
        buying_power=values.get("buying_power"),
        available_funds=values.get("available_funds"),
        maintenance_margin=values.get("maintenance_margin"),
        initial_margin=values.get("initial_margin"),
        unrealized_pnl=values.get("unrealized_pnl"),
        broker_daily_pnl=values.get("broker_daily_pnl"),
        quality=SnapshotQuality.GOOD,
    )
