"""Controlled broker adapter switch orchestration for the main API."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Awaitable, Callable, Mapping, Sequence
from urllib.parse import quote
from uuid import uuid4

import httpx

from ati_shared_sdk.common.broker_switch import (
    BrokerSwitchBlocker,
    BrokerSwitchOperation,
    BrokerSwitchStatus,
    BrokerSwitchStore,
)
from ati_shared_sdk.common.schemas import expected_linear_funding_amount


DEPENDENT_SERVICES = (
    "account",
    "orders",
    "market-data",
    "risk",
    "strategy",
    "strategy-spec",
)
ACTIVE_ORDER_STATUSES = (
    "PendingSubmit",
    "PreSubmitted",
    "Submitted",
    "Unknown",
)
RUNNING_STATES = {"starting", "running", "stopping"}
PHASE5_EXECUTION_TARGET = "okx-perpetual-demo-paper-1"
PHASE5_MARKET_DATA_TARGET = "okx-perpetual-demo-market-1"
BROKER_PROFILE_FUND_FRESH_SECONDS = 300.0


def _utc_timestamp(value: Any) -> datetime:
    parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _decimal_text(value: Decimal) -> str:
    rendered = format(value, "f")
    return rendered.rstrip("0").rstrip(".") if "." in rendered else rendered


def build_perpetual_safety_summary(
    *,
    manifest: Mapping[str, Any],
    connection: Mapping[str, Any],
    market_rows: Sequence[Mapping[str, Any]],
    risk_rows: Sequence[Mapping[str, Any]],
    evaluated_at: datetime | None = None,
) -> dict[str, Any]:
    """Return the deliberately small, secret-free Phase 5 UI projection."""

    now = evaluated_at or datetime.now(timezone.utc)
    capabilities = manifest.get("capabilities")
    native = capabilities.get("native") if isinstance(capabilities, Mapping) else None
    native = native if isinstance(native, Mapping) else {}
    policy = native.get("perpetualPolicy")
    policy = policy if isinstance(policy, Mapping) else {}
    execution_targets = native.get("executionTargets")
    market_targets = native.get("marketDataTargets")
    diagnostics = connection.get("diagnostics")
    contexts = diagnostics.get("contexts") if isinstance(diagnostics, Mapping) else None
    context = contexts.get("CRYPTO_PERPETUAL") if isinstance(contexts, Mapping) else None
    context = context if isinstance(context, Mapping) else {}

    ages: dict[str, float | None] = {"mark": None, "index": None, "funding": None}
    funding_rates: dict[str, Decimal] = {}
    for row in market_rows:
        if row.get("marketDataTargetId") != PHASE5_MARKET_DATA_TARGET:
            continue
        kind = str(row.get("objectType") or "")
        if kind not in ages:
            continue
        age = max(0.0, (now - _utc_timestamp(row.get("availableAt"))).total_seconds())
        previous = ages[kind]
        ages[kind] = age if previous is None else max(previous, age)
        if kind == "funding":
            payload = row.get("payload")
            if isinstance(payload, Mapping):
                funding_rates[str(row.get("instrumentId") or "")] = Decimal(
                    str(payload.get("fundingRateDecimal") or "0")
                )

    minimum_distance: Decimal | None = None
    funding_exposure = Decimal(0)
    for row in risk_rows:
        if row.get("executionTargetId") != PHASE5_EXECUTION_TARGET:
            continue
        distance_value = row.get("liquidationDistanceDecimal")
        if distance_value not in (None, ""):
            distance = Decimal(str(distance_value))
            minimum_distance = (
                distance
                if minimum_distance is None
                else min(minimum_distance, distance)
            )
        instrument_id = str(row.get("instrumentId") or "")
        funding_exposure += Decimal(
            expected_linear_funding_amount(
                signed_contracts_decimal=row.get("signedContractsDecimal") or "0",
                mark_notional_decimal=row.get("markNotionalDecimal") or "0",
                funding_rate_decimal=funding_rates.get(instrument_id, Decimal(0)),
            )
        )

    execution_target = (
        execution_targets.get("CRYPTO_PERPETUAL")
        if isinstance(execution_targets, Mapping)
        else None
    )
    market_target = (
        market_targets.get("CRYPTO_PERPETUAL")
        if isinstance(market_targets, Mapping)
        else None
    )
    return {
        "paperOnly": native.get("paperOnly") is True,
        "executionTargetId": str(execution_target or ""),
        "marketDataTargetId": str(market_target or ""),
        "positionMode": str(policy.get("positionMode") or "UNKNOWN"),
        "marginMode": str(policy.get("marginMode") or "UNKNOWN"),
        "leverageDecimal": str(policy.get("fixedLeverage") or ""),
        "readiness": str(context.get("state") or "unavailable"),
        "reconciliationReady": context.get("reconciliationReady") is True,
        "markAgeSeconds": ages["mark"],
        "indexAgeSeconds": ages["index"],
        "fundingAgeSeconds": ages["funding"],
        "minimumLiquidationDistanceDecimal": (
            _decimal_text(minimum_distance) if minimum_distance is not None else None
        ),
        "fundingExposureDecimal": _decimal_text(funding_exposure),
    }


class BrokerSwitchConflict(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class HttpBrokerSwitchControl:
    def __init__(
        self,
        *,
        broker_runner_url: str,
        watchdog_url: str,
        service_urls: Mapping[str, str],
        timeout: float = 10.0,
        target_probe_timeout: float = 8.0,
        crypto_target_probe_timeout: float = 45.0,
    ) -> None:
        self.broker_runner_url = broker_runner_url.rstrip("/")
        self.watchdog_url = watchdog_url.rstrip("/")
        self.service_urls = {key: value.rstrip("/") for key, value in service_urls.items() if value}
        self.timeout = max(float(timeout), 1.0)
        # Target connection probes must fail fast even when ordinary service
        # calls are configured with a longer timeout. In particular, an
        # offline IB Gateway otherwise leaves its adapter retry loop running.
        self.target_probe_timeout = max(float(target_probe_timeout), 1.0)
        # OKX Demo validation loads markets and verifies private read access.
        # Its cold probe is slower than lightweight adapters but remains
        # bounded below the frontend request timeout.
        self.crypto_target_probe_timeout = max(
            float(crypto_target_probe_timeout), self.target_probe_timeout
        )

    async def _get(self, url: str, **kwargs: Any) -> Any:
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.get(url, **kwargs)
        response.raise_for_status()
        return response.json()

    async def _post_json(self, path: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.post(
                f"{self.broker_runner_url}{path}", json=dict(payload)
            )
        if response.status_code >= 400:
            body = response.json() if response.content else {}
            detail = body.get("detail") if isinstance(body, dict) else None
            broker_error = body if isinstance(body, dict) and body.get("code") else detail
            if isinstance(broker_error, dict):
                raise BrokerSwitchConflict(
                    str(broker_error.get("code") or "broker_provider_operation_rejected"),
                    str(broker_error.get("message") or "Broker provider operation was rejected"),
                )
            raise BrokerSwitchConflict(
                "broker_provider_operation_rejected",
                "Broker provider operation was rejected",
            )
        return dict(response.json())

    async def profiles(self) -> dict[str, Any]:
        return dict(await self._get(f"{self.broker_runner_url}/broker/profiles"))

    async def provider_status(self) -> dict[str, Any]:
        return dict(await self._get(f"{self.broker_runner_url}/broker/provider/status"))

    async def perpetual_safety_summary(self) -> dict[str, Any]:
        manifest, connection, market_rows, risk_rows = await asyncio.gather(
            self._get(f"{self.broker_runner_url}/broker/manifest"),
            self._get(f"{self.broker_runner_url}/broker/connection"),
            self._get(
                f"{self.broker_runner_url}/broker/v2/market-data-objects",
                params={"marketDataTargetId": PHASE5_MARKET_DATA_TARGET},
            ),
            self._get(
                f"{self.broker_runner_url}/broker/v2/position-risk",
                params={"executionTargetId": PHASE5_EXECUTION_TARGET},
            ),
        )
        return build_perpetual_safety_summary(
            manifest=manifest if isinstance(manifest, Mapping) else {},
            connection=connection if isinstance(connection, Mapping) else {},
            market_rows=(
                [row for row in market_rows if isinstance(row, Mapping)]
                if isinstance(market_rows, Sequence)
                and not isinstance(market_rows, (str, bytes, bytearray))
                else []
            ),
            risk_rows=(
                [row for row in risk_rows if isinstance(row, Mapping)]
                if isinstance(risk_rows, Sequence)
                and not isinstance(risk_rows, (str, bytes, bytearray))
                else []
            ),
        )

    async def arm_provider(self, confirmation: Mapping[str, Any]) -> dict[str, Any]:
        return await self._post_json("/broker/provider/arm", confirmation)

    async def engage_provider_kill_switch(self, reason: str) -> dict[str, Any]:
        return await self._post_json("/broker/provider/kill-switch", {"reason": reason})

    async def flatten_provider(self) -> dict[str, Any]:
        return await self._post_json("/broker/provider/flatten", {"confirm": True})

    async def validate_target(self, target: str) -> dict[str, Any]:
        timeout = (
            self.crypto_target_probe_timeout
            if target == "ccxt_crypto"
            else self.target_probe_timeout
        )
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.post(
                    f"{self.broker_runner_url}/broker/profiles/{quote(target, safe='')}/validate"
                )
        except httpx.TimeoutException:
            return {
                "valid": False,
                "error": {
                    "code": "broker_switch_target_probe_timeout",
                    "message": f"Target broker read-only probe exceeded {timeout:g} seconds",
                },
            }
        except httpx.HTTPError as exc:
            return {
                "valid": False,
                "error": {
                    "code": "broker_switch_target_probe_unavailable",
                    "message": str(exc)
                    or "Target broker read-only probe is unavailable",
                },
            }
        if response.status_code >= 400:
            detail = response.json().get("detail") if response.content else None
            return {"valid": False, "error": detail or "target probe failed"}
        return dict(response.json())

    async def validate_execution_mode(
        self,
        profile_id: str,
        target_mode: str,
        *,
        provider_activation_confirmation: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"execution_mode": target_mode}
        if provider_activation_confirmation is not None:
            payload["provider_activation_confirmation"] = dict(
                provider_activation_confirmation
            )
        return await self._post_json(
            f"/broker/profiles/{quote(profile_id, safe='')}/execution-mode/validate",
            payload,
        )

    async def current_preflight(self, expected_adapter: str) -> list[BrokerSwitchBlocker]:
        blockers: list[BrokerSwitchBlocker] = []
        try:
            manifest = await self._get(f"{self.broker_runner_url}/broker/manifest")
            runtime_identity = str(
                manifest.get("profile_id") or manifest.get("adapter_id") or ""
            )
            if runtime_identity != expected_adapter:
                blockers.append(_blocker("broker_switch_manifest_mismatch", "broker-runner", "Current broker manifest does not match selection"))
        except Exception:
            blockers.append(_blocker("broker_switch_preflight_unavailable", "broker-runner", "Current broker manifest is unavailable"))

        connection: Mapping[str, Any] = {}
        try:
            payload = await self._get(f"{self.broker_runner_url}/broker/connection")
            if isinstance(payload, Mapping):
                connection = payload
        except Exception:
            # Connection state is diagnostic during a switch away from the
            # current adapter. A broken provider must not trap the user on it.
            pass

        try:
            open_orders = await self._get(
                f"{self.broker_runner_url}/broker/orders/open"
            )
            blockers.extend(_order_blockers(open_orders, source="current-broker"))
        except Exception:
            # When the provider is already disconnected it cannot answer a
            # remote order query. The Orders service preflight below remains
            # authoritative for application-created active orders. If the
            # provider claims to be connected, however, an unavailable remote
            # order check is still a hard blocker.
            if bool(connection.get("connected")):
                blockers.append(
                    _blocker(
                        "broker_switch_preflight_unavailable",
                        "current-broker",
                        "Current broker open-order preflight is unavailable",
                    )
                )

        try:
            stream_status = await self._get(f"{self.broker_runner_url}/broker/streams/status")
            stream_blocker = stream_status.get("blocker")
            if isinstance(stream_blocker, Mapping):
                blockers.append(
                    _blocker(
                        str(stream_blocker.get("code") or "broker_switch_screener_running"),
                        "broker-runner",
                        str(
                            stream_blocker.get("message")
                            or "Active Screeners must be stopped before changing broker adapter"
                        ),
                        (
                            stream_blocker.get("details")
                            if isinstance(stream_blocker.get("details"), Mapping)
                            else {}
                        ),
                    )
                )
        except Exception:
            blockers.append(_blocker("broker_switch_preflight_unavailable", "broker-runner", "Current broker stream preflight is unavailable"))

        service_checks = (
            self._orders_blockers(),
            self._strategy_blockers(),
            self._deployment_blockers(),
            self._health_blockers("risk"),
        )
        results = await asyncio.gather(*service_checks, return_exceptions=True)
        for result in results:
            if isinstance(result, Exception):
                blockers.append(_blocker("broker_switch_preflight_unavailable", "service", "Required service preflight is unavailable"))
            else:
                blockers.extend(result)
        return blockers

    async def _orders_blockers(self) -> list[BrokerSwitchBlocker]:
        base = self.service_urls["orders"]
        payload = await self._get(
            f"{base}/orders",
            params=[("status", status) for status in ACTIVE_ORDER_STATUSES] + [("page_size", "1")],
        )
        return [_blocker("broker_switch_open_orders_present", "orders", "Orders database contains active orders", {"count": int(payload.get("total") or 0)})] if int(payload.get("total") or 0) else []

    async def _strategy_blockers(self) -> list[BrokerSwitchBlocker]:
        payload = await self._get(f"{self.service_urls['strategy']}/strategies", params={"compact": "true"})
        items = payload.get("strategies") or []
        running = [item for item in items if str(item.get("status") or item.get("runtimeStatus") or "").lower() in RUNNING_STATES]
        return [_blocker("broker_switch_strategy_running", "strategy", "Legacy strategies are running", {"count": len(running)})] if running else []

    async def _deployment_blockers(self) -> list[BrokerSwitchBlocker]:
        payload = await self._get(f"{self.service_urls['strategy-spec']}/spec/deployments")
        items = payload.get("items") or payload.get("deployments") or []
        running = [item for item in items if str(item.get("status") or "").lower() in RUNNING_STATES]
        return [_blocker("broker_switch_deployment_running", "strategy-spec", "Strategy Spec deployments are running", {"count": len(running)})] if running else []

    async def _health_blockers(self, service: str) -> list[BrokerSwitchBlocker]:
        payload = await self._get(f"{self.service_urls[service]}/healthz")
        health_status = str(payload.get("status") or "").lower()
        if health_status in {"ok", "healthy"}:
            return []
        if service == "market-data" and health_status == "degraded":
            dependencies = payload.get("dependencies") or {}
            upstream = payload.get("upstream") or {}
            required_dependencies = ("provider", "indexer", "streams")
            if (
                isinstance(dependencies, Mapping)
                and all(bool(dependencies.get(name)) for name in required_dependencies)
                and int(upstream.get("active_subscription_count") or 0) == 0
            ):
                return []
        return [
            _blocker(
                "broker_switch_preflight_unavailable",
                service,
                f"{service} is not healthy",
            )
        ]

    async def restart(self, service: str) -> None:
        async with httpx.AsyncClient(timeout=max(self.timeout, 120.0)) as client:
            response = await client.post(
                f"{self.watchdog_url}/watchdog/actions/services/{quote(service, safe='')}/restart",
                json={"reason": "broker adapter switch", "source": "api:broker-switch"},
            )
        response.raise_for_status()
        payload = response.json()
        if not bool(payload.get("succeeded")):
            raise RuntimeError(f"watchdog restart failed for {service}")

    async def verify_adapter(self, expected: str) -> None:
        deadline = asyncio.get_running_loop().time() + 60.0
        while asyncio.get_running_loop().time() < deadline:
            try:
                ready = await self._get(f"{self.broker_runner_url}/readyz")
                manifest = await self._get(f"{self.broker_runner_url}/broker/manifest")
                runtime_identity = str(
                    manifest.get("profile_id") or manifest.get("adapter_id") or ""
                )
                if ready.get("status") == "ready" and runtime_identity == expected:
                    return
            except Exception:
                pass
            await asyncio.sleep(1.0)
        raise RuntimeError("broker target did not become ready with the expected manifest")

    async def reset_account_risk_state(self, target_adapter_id: str) -> None:
        risk_url = self.service_urls.get("risk")
        if not risk_url:
            raise RuntimeError("risk service URL is not configured")
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.post(
                f"{risk_url}/risk/account-state/reset",
                json={"target_adapter_id": target_adapter_id},
            )
        response.raise_for_status()
        payload = response.json() if response.content else {}
        if not bool(payload.get("reset")):
            raise RuntimeError("risk service did not confirm account state reset")

    async def verify_execution_mode(
        self, expected_profile: str, expected_mode: str
    ) -> None:
        deadline = asyncio.get_running_loop().time() + 60.0
        while asyncio.get_running_loop().time() < deadline:
            try:
                ready = await self._get(f"{self.broker_runner_url}/readyz")
                manifest = await self._get(f"{self.broker_runner_url}/broker/manifest")
                if (
                    ready.get("status") == "ready"
                    and str(manifest.get("profile_id") or manifest.get("adapter_id") or "")
                    == expected_profile
                    and _manifest_execution_mode(manifest) == expected_mode
                ):
                    return
            except Exception:
                pass
            await asyncio.sleep(1.0)
        raise RuntimeError(
            "broker target did not become ready with the expected execution mode"
        )

    async def refresh_dependents(self) -> None:
        for service in DEPENDENT_SERVICES:
            await self.restart(service)
            await self._wait_for_healthy(service)

    async def _wait_for_healthy(self, service: str) -> None:
        deadline = asyncio.get_running_loop().time() + 60.0
        last_error: Exception | None = None
        while asyncio.get_running_loop().time() < deadline:
            try:
                blockers = await self._health_blockers(service)
                if not blockers:
                    return
                last_error = RuntimeError(blockers[0].message)
            except Exception as exc:
                last_error = exc
            await asyncio.sleep(1.0)
        raise RuntimeError(
            f"dependent service {service} did not become healthy"
        ) from last_error


class BrokerAdapterSwitchOrchestrator:
    def __init__(
        self,
        *,
        store: BrokerSwitchStore,
        control: Any,
        publish: Callable[[str, Mapping[str, Any]], Awaitable[None]] | None = None,
        metrics: Any | None = None,
    ) -> None:
        self.store = store
        self.control = control
        self.publish = publish
        self.metrics = metrics
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._metrics_recorded: set[str] = set()

    async def list_adapters(self) -> dict[str, Any]:
        profiles = await self.control.profiles()
        profile_rows = profiles.get("profiles")
        active_profile = str(profiles.get("active_profile_id") or "")
        active_state = _profile_state(profiles, active_profile)
        active_adapter_type = str(
            (active_state or {}).get("adapter_type") or active_profile
        )
        if active_adapter_type == "ccxt_crypto" and isinstance(profile_rows, list):
            summary_method = getattr(self.control, "perpetual_safety_summary", None)
            summary: dict[str, Any]
            if callable(summary_method):
                try:
                    summary = dict(await summary_method())
                except Exception:
                    summary = {
                        "paperOnly": True,
                        "readiness": "unavailable",
                        "reconciliationReady": False,
                    }
            else:
                summary = {
                    "paperOnly": True,
                    "readiness": "unavailable",
                    "reconciliationReady": False,
                }
            for row in profile_rows:
                if isinstance(row, dict) and row.get("profile_id") == active_profile:
                    row["perpetual_safety_summary"] = summary
        current = await self.store.get_current_operation()
        profiles["switch"] = current.to_dict() if current else None
        profiles["gate_active"] = await self.store.read_gate() is not None
        return profiles

    async def provider_status(self) -> dict[str, Any]:
        return await self.control.provider_status()

    async def arm_provider(self, confirmation: Mapping[str, Any]) -> dict[str, Any]:
        return await self.control.arm_provider(confirmation)

    async def engage_provider_kill_switch(self, reason: str) -> dict[str, Any]:
        return await self.control.engage_provider_kill_switch(reason)

    async def flatten_provider(self) -> dict[str, Any]:
        return await self.control.flatten_provider()

    async def change_execution_mode(
        self,
        *,
        profile_id: str,
        target_mode: str,
        actor: str,
        correlation_id: str,
        allow_provider_api: bool = False,
        provider_activation_confirmation: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        safe_targets = {"dry_run", "read_only"}
        if allow_provider_api:
            safe_targets.add("provider_api")
        if target_mode not in safe_targets:
            raise BrokerSwitchConflict(
                "broker_execution_mode_target_invalid",
                "The settings switch supports only dry_run and read_only",
            )
        token = f"mode:{profile_id}:{uuid4().hex}"
        if not await self.store.acquire_lock(token):
            raise BrokerSwitchConflict(
                "broker_switch_in_progress",
                "Another broker adapter or execution-mode change is in progress",
            )
        operation_id = f"bmode_{uuid4().hex}"
        gate_created = False
        keep_gate = False
        staged = False
        previous_persisted: str | None = None
        previous_mode = ""
        renewal_task: asyncio.Task[None] | None = None
        lease_lost = asyncio.Event()
        try:
            if await self.store.read_gate() is not None:
                raise BrokerSwitchConflict(
                    "broker_switch_in_progress",
                    "Another broker adapter or execution-mode gate is active",
                )
            profiles = await self.control.profiles()
            if str(profiles.get("active_profile_id") or "") != profile_id:
                raise BrokerSwitchConflict(
                    "broker_execution_mode_profile_not_active",
                    "projectx_topstep must be active before its execution mode can change",
                )
            state = _profile_state(profiles, profile_id)
            if state is None:
                raise BrokerSwitchConflict(
                    "broker_execution_mode_profile_not_active",
                    "Active projectx_topstep profile state is unavailable",
                )
            adapter_type = str(state.get("adapter_type") or profile_id)
            if adapter_type != "projectx_topstep":
                raise BrokerSwitchConflict(
                    "broker_execution_mode_profile_unsupported",
                    "Execution-mode settings are supported only for ProjectX profiles",
                )
            previous_mode = str(state.get("execution_mode") or "").strip()
            if previous_mode not in {"dry_run", "read_only", "provider_api"}:
                raise BrokerSwitchConflict(
                    "broker_execution_mode_current_invalid",
                    "The active broker did not expose a valid execution mode",
                )
            if previous_mode == "provider_api" and not allow_provider_api:
                raise BrokerSwitchConflict(
                    "broker_execution_mode_provider_api_active",
                    "provider_api must be disarmed and exited through its dedicated maintenance flow",
                )
            if target_mode == "provider_api" and provider_activation_confirmation is None:
                raise BrokerSwitchConflict(
                    "broker_provider_activation_confirmation_required",
                    "provider_api mode activation requires the exact configured scope",
                )
            if previous_mode == "provider_api" and target_mode != "provider_api":
                provider_status = await self.control.provider_status()
                if (
                    provider_status.get("armed") is not False
                    or provider_status.get("killSwitch") is not True
                ):
                    raise BrokerSwitchConflict(
                        "broker_provider_deactivation_not_safe",
                        "provider_api must be disarmed with the kill switch engaged before mode exit",
                    )
            if previous_mode == target_mode:
                return {
                    "profile_id": profile_id,
                    "previous_execution_mode": previous_mode,
                    "execution_mode": target_mode,
                    "changed": False,
                    "status": "already_active",
                }
            previous_persisted = await self.store.read_execution_mode(profile_id)
            if previous_persisted is not None and previous_persisted != previous_mode:
                raise BrokerSwitchConflict(
                    "broker_execution_mode_changed",
                    "Persisted execution mode does not match the active adapter",
                )
            gate = {
                "operation_id": operation_id,
                "operation_type": "execution_mode_change",
                "profile_id": profile_id,
                "previous_execution_mode": previous_mode,
                "target_execution_mode": target_mode,
                "previous_persisted_mode": previous_persisted,
                "actor": actor,
                "correlation_id": correlation_id,
                "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            }
            gate_created = await self.store.create_gate(gate)
            if not gate_created:
                raise BrokerSwitchConflict(
                    "broker_switch_in_progress",
                    "Another broker adapter or execution-mode gate is active",
                )
            renewal_task = asyncio.create_task(
                self._renew_mode_lock(token, lease_lost),
                name=f"broker-mode-lease:{operation_id}",
            )
            blockers = await self.control.current_preflight(profile_id)
            if blockers:
                raise BrokerSwitchConflict(blockers[0].code, blockers[0].message)
            validation = await self.control.validate_execution_mode(
                profile_id,
                target_mode,
                provider_activation_confirmation=provider_activation_confirmation,
            )
            if not bool(validation.get("valid")):
                raise BrokerSwitchConflict(
                    "broker_execution_mode_target_not_ready",
                    "Execution-mode target validation failed",
                )
            if lease_lost.is_set():
                raise BrokerSwitchConflict(
                    "broker_switch_in_progress",
                    "Execution-mode change lock lease was lost during validation",
                )
            if await self.store.read_execution_mode(profile_id) != previous_persisted:
                raise BrokerSwitchConflict(
                    "broker_execution_mode_changed",
                    "Persisted execution mode changed during validation",
                )
            if not await self.store.compare_and_set_execution_mode(
                profile_id, previous_persisted, target_mode
            ):
                raise BrokerSwitchConflict(
                    "broker_execution_mode_changed",
                    "Execution mode changed concurrently before staging",
                )
            staged = True
            await self.control.restart("broker-runner")
            await self.control.verify_execution_mode(profile_id, target_mode)
            await self.control.refresh_dependents()
            result = {
                "profile_id": profile_id,
                "previous_execution_mode": previous_mode,
                "execution_mode": target_mode,
                "changed": True,
                "status": "completed",
                "operation_id": operation_id,
            }
            if self.publish is not None:
                await self.publish("broker.execution_mode.changed", result)
            return result
        except Exception as exc:
            if isinstance(exc, BrokerSwitchConflict) and not staged:
                raise
            if staged:
                try:
                    if previous_persisted is None:
                        restored = await self.store.compare_and_delete_execution_mode(
                            profile_id, target_mode
                        )
                    else:
                        restored = await self.store.compare_and_set_execution_mode(
                            profile_id, target_mode, previous_persisted
                        )
                    if not restored:
                        raise RuntimeError("execution-mode rollback CAS failed")
                    await self.control.restart("broker-runner")
                    await self.control.verify_execution_mode(profile_id, previous_mode)
                    await self.control.refresh_dependents()
                except Exception as rollback_exc:
                    keep_gate = True
                    raise BrokerSwitchConflict(
                        "broker_execution_mode_manual_intervention",
                        f"Execution-mode change {operation_id} failed and rollback requires manual intervention: {rollback_exc}",
                    ) from exc
            raise BrokerSwitchConflict(
                "broker_execution_mode_change_failed",
                (
                    f"Execution-mode change failed and was rolled back: {exc}"
                    if staged
                    else f"Execution-mode change failed before staging: {exc}"
                ),
            ) from exc
        finally:
            if renewal_task is not None:
                renewal_task.cancel()
                with suppress(asyncio.CancelledError):
                    await renewal_task
            if gate_created and not keep_gate:
                await self.store.clear_gate(operation_id)
            await self.store.release_lock(token)

    async def recover_execution_mode(self, operation_id: str) -> dict[str, Any]:
        token = f"mode-recover:{operation_id}:{uuid4().hex}"
        if not await self.store.acquire_lock(token):
            raise BrokerSwitchConflict(
                "broker_switch_in_progress",
                "Another broker adapter or execution-mode change is in progress",
            )
        try:
            gate = await self.store.read_gate()
            if (
                not isinstance(gate, Mapping)
                or gate.get("operation_type") != "execution_mode_change"
                or str(gate.get("operation_id") or "") != operation_id
            ):
                raise BrokerSwitchConflict(
                    "broker_execution_mode_recovery_not_available",
                    "No matching execution-mode recovery gate exists",
                )
            profile_id = str(gate.get("profile_id") or "")
            previous_mode = str(gate.get("previous_execution_mode") or "")
            target_mode = str(gate.get("target_execution_mode") or "")
            previous_persisted = gate.get("previous_persisted_mode")
            if previous_persisted is not None:
                previous_persisted = str(previous_persisted)
            current_persisted = await self.store.read_execution_mode(profile_id)
            if current_persisted == target_mode:
                if previous_persisted is None:
                    restored = await self.store.compare_and_delete_execution_mode(
                        profile_id, target_mode
                    )
                else:
                    restored = await self.store.compare_and_set_execution_mode(
                        profile_id, target_mode, previous_persisted
                    )
                if not restored:
                    raise BrokerSwitchConflict(
                        "broker_execution_mode_changed",
                        "Execution-mode recovery CAS failed",
                    )
            elif current_persisted != previous_persisted:
                raise BrokerSwitchConflict(
                    "broker_execution_mode_changed",
                    "Persisted execution mode no longer matches the failed operation",
                )
            await self.control.restart("broker-runner")
            await self.control.verify_execution_mode(profile_id, previous_mode)
            await self.control.refresh_dependents()
            if not await self.store.clear_gate(operation_id):
                raise BrokerSwitchConflict(
                    "broker_execution_mode_recovery_gate_changed",
                    "Execution-mode recovery completed but its gate changed concurrently",
                )
            result = {
                "profile_id": profile_id,
                "previous_execution_mode": target_mode,
                "execution_mode": previous_mode,
                "changed": True,
                "status": "recovered",
                "operation_id": operation_id,
            }
            if self.publish is not None:
                await self.publish("broker.execution_mode.recovered", result)
            return result
        finally:
            await self.store.release_lock(token)

    async def _renew_mode_lock(self, token: str, lease_lost: asyncio.Event) -> None:
        while True:
            await asyncio.sleep(30.0)
            if not await self.store.renew_lock(token):
                lease_lost.set()
                return

    async def validate(self, target: str) -> dict[str, Any]:
        profiles = await self.control.profiles()
        state = _profile_state(profiles, target)
        blockers = _profile_blockers(state, target)
        if not blockers:
            probe = await self.control.validate_target(target)
            blockers.extend(_target_probe_blockers(probe))
        current = await self.store.read_selection()
        if not current:
            current = str(profiles.get("active_profile_id") or "")
        if current == target:
            blockers.append(
                _blocker(
                    "broker_switch_target_not_available",
                    "profile",
                    "Target adapter is already active",
                )
            )
        if current:
            blockers.extend(
                _without_position_blockers(
                    await self.control.current_preflight(current)
                )
            )
        else:
            blockers.append(
                _blocker(
                    "broker_switch_preflight_unavailable",
                    "selection",
                    "Current adapter selection is unavailable",
                )
            )
        gate = await self.store.read_gate()
        if gate is not None:
            blockers.append(
                _blocker(
                    "broker_switch_in_progress",
                    "gate",
                    "Another broker adapter switch is already in progress",
                )
            )
        return {"adapter_id": target, "valid": not blockers, "blockers": [item.to_dict() for item in blockers]}

    async def get_operation(self, operation_id: str) -> BrokerSwitchOperation | None:
        return await self.store.get_operation(operation_id)

    async def recover(self, operation_id: str) -> BrokerSwitchOperation:
        operation = await self.store.get_operation(operation_id)
        if operation is None:
            raise KeyError(operation_id)
        if operation.status is not BrokerSwitchStatus.FAILED_MANUAL_INTERVENTION:
            raise BrokerSwitchConflict(
                "broker_switch_recovery_not_allowed",
                "Only failed_manual_intervention operations can be recovered",
            )
        token = f"recover:{operation.operation_id}:{uuid4().hex}"
        if not await self.store.acquire_lock(token):
            raise BrokerSwitchConflict(
                "broker_switch_in_progress", "Another broker adapter switch is in progress"
            )
        try:
            selection = await self.store.read_selection()
            if selection == operation.target_adapter_id:
                if not await self.store.compare_and_set_selection(
                    operation.target_adapter_id, operation.previous_adapter_id
                ):
                    raise BrokerSwitchConflict(
                        "broker_switch_selection_changed",
                        "Active adapter selection changed during recovery",
                    )
            elif selection != operation.previous_adapter_id:
                raise BrokerSwitchConflict(
                    "broker_switch_selection_changed",
                    "Active adapter selection does not match previous or target",
                )
            await self.control.restart("broker-runner")
            await self.control.verify_adapter(operation.previous_adapter_id)
            await self.control.refresh_dependents()
            operation.transition(
                BrokerSwitchStatus.FAILED_ROLLED_BACK,
                error_code=operation.error_code,
                error_message=operation.error_message,
                recovery={"completed": True},
            )
            await self.store.save_operation(operation)
            await self.store.clear_gate(operation.operation_id)
            await self._emit(operation, "broker.adapter.switch.failed")
            return operation
        finally:
            await self.store.release_lock(token)

    async def recover_incomplete_on_startup(self) -> BrokerSwitchOperation | None:
        operation = await self.store.get_current_operation()
        if operation is None or operation.status.terminal:
            return operation
        gate = await self.store.read_gate()
        if gate is None or str(gate.get("operation_id") or "") != operation.operation_id:
            operation.transition(
                BrokerSwitchStatus.FAILED_MANUAL_INTERVENTION,
                error_code="broker_switch_rollback_failed",
                error_message="Non-terminal switch operation has no matching persistent gate",
            )
            await self.store.save_operation(operation)
            return operation
        selection = await self.store.read_selection()
        try:
            if selection == operation.target_adapter_id:
                await self.control.verify_adapter(operation.target_adapter_id)
                await self.control.refresh_dependents()
                operation.transition(BrokerSwitchStatus.COMPLETED)
                await self.store.clear_gate(operation.operation_id)
                await self._emit(operation, "broker.adapter.switch.completed")
            elif selection == operation.previous_adapter_id:
                await self.control.verify_adapter(operation.previous_adapter_id)
                await self.control.refresh_dependents()
                operation.transition(
                    BrokerSwitchStatus.FAILED_ROLLED_BACK,
                    error_code=operation.error_code,
                    error_message=operation.error_message or "Recovered previous adapter after API restart",
                )
                await self.store.clear_gate(operation.operation_id)
                await self._emit(operation, "broker.adapter.switch.failed")
            else:
                raise RuntimeError("selection does not match previous or target adapter")
        except Exception as exc:
            operation.transition(
                BrokerSwitchStatus.FAILED_MANUAL_INTERVENTION,
                error_code="broker_switch_rollback_failed",
                error_message=str(exc),
            )
        await self.store.save_operation(operation)
        return operation

    async def activate(
        self,
        *,
        target: str,
        idempotency_key: str,
        actor: str,
        correlation_id: str,
        authorized_overrides: Sequence[str] = (),
        override_reason: str | None = None,
    ) -> tuple[BrokerSwitchOperation, bool]:
        if not idempotency_key.strip():
            raise BrokerSwitchConflict("broker_switch_idempotency_required", "Idempotency-Key is required")
        persisted_previous = await self.store.read_selection()
        previous = persisted_previous
        if not previous:
            profiles = await self.control.profiles()
            previous = str(profiles.get("active_profile_id") or "")
        effective_overrides = [
            item for item in authorized_overrides if item != "current_positions"
        ]
        operation = BrokerSwitchOperation.create(
            operation_id=f"bsw_{uuid4().hex}",
            previous_adapter_id=previous,
            target_adapter_id=target,
            actor=actor,
            correlation_id=correlation_id,
            idempotency_key=idempotency_key,
            authorized_overrides=effective_overrides,
            override_reason=override_reason if effective_overrides else None,
        )
        created, existing_id, existing_target = await self.store.claim_idempotency(idempotency_key, target, operation.operation_id)
        if not created:
            if existing_target != target:
                raise BrokerSwitchConflict("broker_switch_idempotency_conflict", "Idempotency-Key was already used for another target")
            existing = await self.store.get_operation(existing_id or "")
            if existing is None:
                raise BrokerSwitchConflict("broker_switch_preflight_unavailable", "Idempotent operation record is unavailable")
            return existing, False
        token = f"{operation.operation_id}:{uuid4().hex}"
        if not await self.store.acquire_lock(token):
            await self.store.release_idempotency(
                idempotency_key, target, operation.operation_id
            )
            raise BrokerSwitchConflict("broker_switch_in_progress", "Another broker adapter switch is in progress")
        if persisted_previous is None:
            try:
                profiles = await self.control.profiles()
                active_profile_id = str(profiles.get("active_profile_id") or "")
                if not previous or active_profile_id != previous:
                    raise BrokerSwitchConflict(
                        "broker_switch_selection_changed",
                        "Active adapter identity changed while initializing selection",
                    )
                if not await self.store.compare_and_set_selection(None, previous):
                    raise BrokerSwitchConflict(
                        "broker_switch_selection_changed",
                        "Active adapter selection was initialized concurrently",
                    )
            except Exception:
                await self.store.release_lock(token)
                await self.store.release_idempotency(
                    idempotency_key, target, operation.operation_id
                )
                raise
        gate = {
            "operation_id": operation.operation_id,
            "previous_adapter_id": previous,
            "target_adapter_id": target,
            "correlation_id": correlation_id,
            "created_at": operation.created_at,
        }
        if not await self.store.create_gate(gate):
            await self.store.release_lock(token)
            await self.store.release_idempotency(
                idempotency_key, target, operation.operation_id
            )
            raise BrokerSwitchConflict("broker_switch_in_progress", "Another broker adapter switch gate is active")
        await self.store.save_operation(operation)
        await self._emit(operation, "broker.adapter.switch.started")
        self._tasks[operation.operation_id] = asyncio.create_task(
            self._run(operation, token), name=f"broker-switch:{operation.operation_id}"
        )
        return operation, True

    async def _run(self, operation: BrokerSwitchOperation, token: str) -> None:
        keep_gate = False
        lease_lost = asyncio.Event()
        renewal_task = asyncio.create_task(
            self._renew_lock(token, lease_lost),
            name=f"broker-switch-lease:{operation.operation_id}",
        )
        try:
            await self._transition(operation, BrokerSwitchStatus.VALIDATING, "broker.adapter.switch.validating")
            profiles = await self.control.profiles()
            blockers = _profile_blockers(_profile_state(profiles, operation.target_adapter_id), operation.target_adapter_id)
            if operation.previous_adapter_id == operation.target_adapter_id:
                blockers.append(_blocker("broker_switch_target_not_available", "profile", "Target adapter is already active"))
            current_blockers = await self.control.current_preflight(
                operation.previous_adapter_id
            )
            blockers.extend(_without_position_blockers(current_blockers))
            probe = await self.control.validate_target(operation.target_adapter_id) if not blockers else None
            if probe is not None:
                blockers.extend(_target_probe_blockers(probe))
            if await self.store.read_selection() != operation.previous_adapter_id:
                blockers.append(_blocker("broker_switch_selection_changed", "selection", "Active adapter selection changed during preflight"))
            if blockers:
                operation.transition(BrokerSwitchStatus.BLOCKED, blockers=blockers, error_code=blockers[0].code)
                await self.store.save_operation(operation)
                await self._emit(operation, "broker.adapter.switch.blocked")
                return
            if lease_lost.is_set():
                raise BrokerSwitchConflict(
                    "broker_switch_in_progress", "Broker switch lock lease was lost"
                )
            # The current account's equity baseline and halt flags must be
            # cleared before changing the selected adapter. Otherwise the first
            # snapshot from a differently funded account can look like a real
            # drawdown and trip the global trading halt.
            target_state = _profile_state(profiles, operation.target_adapter_id) or {}
            # Existing Risk/Orders contracts continue to receive the Adapter
            # Type.  The switch control plane alone uses the profile instance.
            target_adapter_type = str(
                target_state.get("adapter_type") or operation.target_adapter_id
            )
            await self.control.reset_account_risk_state(target_adapter_type)
            await self._transition(operation, BrokerSwitchStatus.STAGING, "broker.adapter.switch.restarting")
            if not await self.store.compare_and_set_selection(operation.previous_adapter_id, operation.target_adapter_id):
                raise BrokerSwitchConflict("broker_switch_selection_changed", "Active adapter selection changed before staging")
            await self._transition(operation, BrokerSwitchStatus.RESTARTING_TARGET, "broker.adapter.switch.restarting")
            await self.control.restart("broker-runner")
            await self._transition(operation, BrokerSwitchStatus.VERIFYING_TARGET, "broker.adapter.switch.verifying")
            await self.control.verify_adapter(operation.target_adapter_id)
            await self._transition(operation, BrokerSwitchStatus.REFRESHING_DEPENDENTS, "broker.adapter.switch.verifying")
            await self.control.refresh_dependents()
            operation.transition(BrokerSwitchStatus.COMPLETED)
            await self.store.save_operation(operation)
            await self._emit(operation, "broker.adapter.switch.completed")
            await self._emit(operation, "broker.adapter.changed")
        except Exception as exc:
            operation.transition(BrokerSwitchStatus.ROLLING_BACK, error_code=getattr(exc, "code", "broker_switch_target_not_ready"), error_message=str(exc))
            await self.store.save_operation(operation)
            await self._emit(operation, "broker.adapter.switch.rolling_back")
            try:
                selection = await self.store.read_selection()
                if selection == operation.target_adapter_id and not await self.store.compare_and_set_selection(operation.target_adapter_id, operation.previous_adapter_id):
                    raise RuntimeError("rollback selection CAS failed")
                await self.control.restart("broker-runner")
                await self.control.verify_adapter(operation.previous_adapter_id)
                await self.control.refresh_dependents()
                operation.transition(BrokerSwitchStatus.FAILED_ROLLED_BACK, error_code=operation.error_code, error_message=operation.error_message)
            except Exception as rollback_exc:
                keep_gate = True
                operation.transition(
                    BrokerSwitchStatus.FAILED_MANUAL_INTERVENTION,
                    error_code="broker_switch_rollback_failed",
                    error_message=str(rollback_exc),
                    recovery={"required": "verify_selection_and_previous_adapter_then_recover"},
                )
            await self.store.save_operation(operation)
            await self._emit(operation, "broker.adapter.switch.failed")
        finally:
            renewal_task.cancel()
            try:
                await renewal_task
            except asyncio.CancelledError:
                pass
            if operation.status is BrokerSwitchStatus.FAILED_MANUAL_INTERVENTION:
                keep_gate = True
            if not keep_gate:
                await self.store.clear_gate(operation.operation_id)
            await self.store.release_lock(token)
            self._tasks.pop(operation.operation_id, None)

    async def _renew_lock(self, token: str, lease_lost: asyncio.Event) -> None:
        while True:
            await asyncio.sleep(30.0)
            if not await self.store.renew_lock(token):
                lease_lost.set()
                return

    async def _transition(self, operation: BrokerSwitchOperation, status: BrokerSwitchStatus, event: str) -> None:
        operation.transition(status)
        await self.store.save_operation(operation)
        await self._emit(operation, event)

    async def _emit(self, operation: BrokerSwitchOperation, event: str) -> None:
        if (
            operation.status.terminal
            and operation.operation_id not in self._metrics_recorded
            and self.metrics is not None
        ):
            try:
                created = datetime.fromisoformat(operation.created_at.replace("Z", "+00:00"))
                duration = max(
                    (datetime.now(timezone.utc) - created).total_seconds(), 0.0
                )
                reason = operation.blockers[0].code if operation.blockers else operation.error_code or "none"
                self.metrics.record_broker_switch(
                    status=operation.status.value,
                    duration_seconds=duration,
                    reason=reason,
                )
                self._metrics_recorded.add(operation.operation_id)
            except Exception:
                pass
        if self.publish is None:
            return
        payload = operation.to_dict()
        payload["event"] = event
        payload["timestamp"] = datetime.now(timezone.utc).isoformat()
        await self.publish(event, payload)


def _blocker(code: str, source: str, message: str, details: Mapping[str, Any] | None = None) -> BrokerSwitchBlocker:
    return BrokerSwitchBlocker(code=code, source=source, message=message, details=details or {})


def _profile_state(payload: Mapping[str, Any], target: str) -> Mapping[str, Any] | None:
    return next((item for item in payload.get("profiles") or [] if str(item.get("profile_id") or "") == target), None)


def _manifest_execution_mode(payload: Mapping[str, Any]) -> str:
    capabilities = payload.get("capabilities")
    native = capabilities.get("native") if isinstance(capabilities, Mapping) else None
    return str(native.get("executionMode") or "").strip() if isinstance(native, Mapping) else ""


def _profile_blockers(state: Mapping[str, Any] | None, target: str) -> list[BrokerSwitchBlocker]:
    if state is None or not state.get("enabled") or not state.get("installed"):
        return [_blocker("broker_switch_target_not_available", "profile", f"Target adapter {target} is unavailable")]
    if not state.get("configured"):
        return [_blocker("broker_switch_target_not_configured", "profile", f"Target adapter {target} is not configured")]
    if "lifecycle_status" in state and state.get("lifecycle_status") != "ready":
        return [_blocker("broker_switch_target_not_ready", "profile", f"Target profile {target} has not completed account verification")]
    if "current_broker_account_id" in state and not state.get("current_broker_account_id"):
        return [_blocker("broker_switch_account_unverified", "profile", f"Target profile {target} has no verified Broker account binding")]
    fund_state = state.get("fund_state")
    if "fund_state" in state and (
        not isinstance(fund_state, Mapping)
        or str(fund_state.get("quality") or "") not in {"good", "degraded"}
    ):
        return [_blocker("broker_switch_fund_state_stale", "profile", f"Target profile {target} has no fresh Broker fund snapshot")]
    if isinstance(fund_state, Mapping):
        try:
            observed_at = _utc_timestamp(fund_state.get("broker_observed_at"))
            age_seconds = (
                datetime.now(timezone.utc) - observed_at.astimezone(timezone.utc)
            ).total_seconds()
        except (TypeError, ValueError):
            age_seconds = BROKER_PROFILE_FUND_FRESH_SECONDS + 1
        if age_seconds < -60 or age_seconds > BROKER_PROFILE_FUND_FRESH_SECONDS:
            return [_blocker("broker_switch_fund_state_stale", "profile", f"Target profile {target} has no fresh Broker fund snapshot")]
    return []


def _target_probe_blockers(probe: Mapping[str, Any]) -> list[BrokerSwitchBlocker]:
    if not probe.get("valid"):
        error = probe.get("error")
        if isinstance(error, Mapping):
            code = str(error.get("code") or "broker_switch_target_probe_failed")
            message = str(error.get("message") or "Target broker read-only probe failed")
            return [_blocker(code, "target-broker", message)]
        return [_blocker("broker_switch_target_probe_failed", "target-broker", "Target broker read-only probe failed")]
    connection = probe.get("connection")
    if not isinstance(connection, Mapping) or not bool(connection.get("connected")):
        return [_blocker("broker_switch_target_probe_failed", "target-broker", "Target broker is not connected")]
    manifest = probe.get("manifest")
    if not isinstance(manifest, Mapping) or not str(manifest.get("protocol_version") or ""):
        return [_blocker("broker_switch_target_probe_failed", "target-broker", "Target broker protocol manifest is unavailable")]
    blockers = _order_blockers(probe.get("open_orders") or [], source="target-broker")
    return blockers


def _order_blockers(items: Any, *, source: str) -> list[BrokerSwitchBlocker]:
    items = items if isinstance(items, Sequence) and not isinstance(items, (str, bytes, Mapping)) else []
    if not items:
        return []
    partial = [item for item in items if _number(item, "filled", "filled_quantity") > 0 and _number(item, "remaining", "remaining_quantity") > 0]
    code = "broker_switch_partial_fill_present" if partial else "broker_switch_open_orders_present"
    return [_blocker(code, source, "Broker contains open or partially-filled orders", {"count": len(items), "partial_count": len(partial)})]


def _without_position_blockers(
    blockers: Sequence[BrokerSwitchBlocker],
) -> list[BrokerSwitchBlocker]:
    """Asset holdings are account state, not an Adapter-switch side effect."""

    return [
        blocker
        for blocker in blockers
        if blocker.code != "broker_switch_positions_present"
    ]


def _number(item: Any, *keys: str) -> float:
    if not isinstance(item, Mapping):
        return 0.0
    for key in keys:
        try:
            if item.get(key) is not None:
                return float(item[key])
        except (TypeError, ValueError):
            pass
    return 0.0
