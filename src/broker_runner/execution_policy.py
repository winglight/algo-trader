"""Resolve execution preferences inside Broker Runner using its current configuration."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
from typing import Any, Mapping

from ati_shared_sdk.common.broker.asset_capability import normalize_asset_class, require_broker_capability
from ati_shared_sdk.common.execution_settings import (
    AccountOrderSettings, DeploymentExecutionPreferences, ExecutionCapabilities,
    GlobalExecutionSettings, resolve_execution_settings,
)
from ati_shared_sdk.common.execution_settings_store import ExecutionSettingsStore


def _positive(value: Any, label: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{label} is unavailable") from exc
    if not result.is_finite() or result <= 0:
        raise ValueError(f"{label} must be finite and positive")
    return result


def executable_quote(snapshot: Mapping[str, Any], *, max_age: float, now: datetime) -> tuple[Decimal, Decimal]:
    raw = snapshot.get("quoteTimestamp", snapshot.get("timestamp"))
    try:
        observed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise ValueError("quote timestamp is unavailable") from exc
    if observed.tzinfo is None or now.tzinfo is None:
        raise ValueError("quote timestamps require an explicit timezone")
    age = (now - observed).total_seconds()
    if age < 0 or age > max_age:
        raise ValueError("quote is stale or dated in the future")
    bid, ask = _positive(snapshot.get("bid"), "bid"), _positive(snapshot.get("ask"), "ask")
    if bid > ask:
        raise ValueError("crossed quote cannot price an order")
    return bid, ask


def limit_from_quote(snapshot: Mapping[str, Any], *, side: str, tick_size: Any,
                     offset_ticks: int, max_age: float, now: datetime,
                     price_increments: list[Mapping[str, Any]] | None = None) -> Decimal:
    """Use executable bid/ask, never last/close or a guessed price increment."""
    bid, ask = executable_quote(snapshot, max_age=max_age, now=now)
    if side not in {"BUY", "SELL"}:
        raise ValueError("order side must be BUY or SELL")
    buy = side == "BUY"
    bands: list[tuple[Decimal, Decimal]] = []
    for band in price_increments or []:
        lower = Decimal(str(band.get("lowEdge")))
        increment = _positive(band.get("increment"), "price increment")
        if not lower.is_finite() or lower < 0 or (bands and lower <= bands[-1][0]):
            raise ValueError("instrument price bands must be finite, nonnegative and increasing")
        bands.append((lower, increment))

    def tick_at(price: Decimal) -> Decimal:
        if not bands:
            return _positive(tick_size, "instrument tick size")
        matching = [increment for lower, increment in bands if price >= lower]
        if not matching:
            raise ValueError("instrument price bands do not cover this price")
        return matching[-1]

    base = ask if buy else bid
    tick = tick_at(base)
    price = base + tick * offset_ticks * (1 if buy else -1)
    tick = tick_at(price)
    price = (price / tick).to_integral_value(rounding=ROUND_CEILING if buy else ROUND_FLOOR) * tick
    return _positive(price, "computed limit price")


async def prepare_strategy_execution(repository: Any, client: Any, *,
                                     contract: Mapping[str, Any], side: str, position_effect: str,
                                     instrument_id: str, preferences: Mapping[str, Any] | None = None,
                                     explicit_entry_type: str | None = None, explicit_limit_price: float | None = None,
                                     expected_adapter_id: str | None = None,
                                     expected_profile_id: str | None = None) -> dict[str, Any]:
    if preferences is not None and not isinstance(preferences, Mapping):
        raise ValueError("deployment execution preferences must be an object")
    if (explicit_entry_type is not None and (position_effect != "OPEN" or explicit_entry_type not in {"MKT", "LMT"})
            or (explicit_entry_type == "LMT") != (explicit_limit_price is not None)):
        raise ValueError("an explicit entry requires a market order or an exact limit price")
    store = ExecutionSettingsStore(repository)
    global_snapshot = await store.read()
    settings = GlobalExecutionSettings.model_validate(global_snapshot["settings"])
    async with asyncio.timeout(settings.request_timeout_seconds):
        manifest = await client.get_manifest()
        if expected_adapter_id and manifest.get("adapter_id") != expected_adapter_id:
            raise ValueError("broker adapter changed while preparing the order")
        profile_id = str(manifest.get("profile_id") or "").strip()
        if not profile_id:
            raise ValueError("active broker profile identity is unavailable")
        if expected_profile_id and profile_id != expected_profile_id:
            raise ValueError("broker profile changed while preparing the order")
        profile = await repository.fetch_one(
            "SELECT current_broker_account_id FROM broker_adapter_profiles WHERE profile_id = ? AND deleted_at IS NULL",
            (profile_id,),
        )
        account_id = str((profile or {}).get("current_broker_account_id") or "").strip() or None
        # Account discovery is optional; the active adapter owns runtime execution.
        account_snapshot = await store.read(account_id, profile_id=profile_id)
        capabilities = manifest.get("capabilities") or {}
        asset_class = normalize_asset_class(contract.get("secType"))
        resolved = resolve_execution_settings(
            settings, AccountOrderSettings.model_validate(account_snapshot["settings"]),
            account_id=account_id, asset_class=asset_class, instrument_id=instrument_id,
            capabilities=ExecutionCapabilities(
                orderTypes=list(capabilities.get("order_types") or []),
                timeInForce=list(capabilities.get("time_in_force") or []),
                defaultTimeInForce=capabilities.get("default_time_in_force"),
            ),
            deployment=DeploymentExecutionPreferences.model_validate(dict(preferences or {})),
            global_revision=global_snapshot["revision"], account_revision=account_snapshot["revision"],
        )
        if position_effect not in {"OPEN", "CLOSE"}:
            raise ValueError("ordinary strategy orders require explicit OPEN or CLOSE position effect")
        order_type = explicit_entry_type or (
            resolved.preferences.exit_order_type if position_effect == "CLOSE" else resolved.preferences.entry_order_type
        )
        require_broker_capability(capabilities, asset_class=asset_class, order_type=order_type,
                                  time_in_force=resolved.preferences.time_in_force)
        result = {"orderType": order_type, "timeInForce": resolved.preferences.time_in_force,
                  "limitPrice": None, "referencePrice": None, "quoteTimestamp": None,
                  "snapshot": resolved.model_dump(by_alias=True, mode="json"),
                  "requestTimeoutSeconds": settings.request_timeout_seconds}
        result['snapshot'].pop('accountId', None)
        # Explicit Copilot entries already selected the order type and the
        # optional limit. Broker policy supplies capabilities and time in force.
        if explicit_entry_type is not None:
            if explicit_limit_price is not None:
                result["limitPrice"] = str(_positive(explicit_limit_price, "explicit limit price"))
            return result
        quote = await client.request_market_snapshot(dict(contract), snapshot_timeout=settings.request_timeout_seconds)
        bid, ask = executable_quote(quote, max_age=resolved.preferences.quote_max_age_seconds, now=datetime.now(timezone.utc))
        result['referencePrice'] = str(ask if side == 'BUY' else bid)
        result["quoteTimestamp"] = quote.get("quoteTimestamp", quote.get("timestamp"))
        if order_type == "LMT":
            details = await client.request_contract_details(dict(contract))
            if len(details) != 1:
                raise ValueError("limit pricing requires one unambiguous instrument definition")
            tick_size = details[0].get("minTick")
            # Market fallback is permission for an explicit replacement workflow,
            # not permission to turn missing/stale data into a market submission.
            price = limit_from_quote(quote, side=side, tick_size=tick_size,
                                     offset_ticks=resolved.preferences.limit_offset_ticks,
                                     max_age=resolved.preferences.quote_max_age_seconds,
                                     now=datetime.now(timezone.utc),
                                     price_increments=details[0].get("priceIncrements"))
            result["limitPrice"] = str(price)
            result["quoteTimestamp"] = quote.get("quoteTimestamp", quote.get("timestamp"))
        return result
