"""Asynchronous, gated IB Paper/Live switching for the account dialog."""
from __future__ import annotations

import asyncio
from contextlib import suppress
import os
from urllib.parse import quote
from uuid import uuid4

import httpx
from ati_shared_sdk.common.broker_switch import BrokerSwitchOperation, BrokerSwitchStatus
from ati_shared_sdk.common.ib_account_mode import ib_account_mode_store
from .broker_switch import BrokerSwitchConflict


class IBAccountModeCoordinator:
    def __init__(self, orchestrator):
        self.owner = orchestrator
        self.control = orchestrator.control
        self.gates = orchestrator.store
        self.store = ib_account_mode_store(self.control.redis_manager)
        self.tasks = {}

    async def snapshot(self, profile_id, *, allow_unavailable=False):
        if profile_id != "ibkr_paper":
            raise BrokerSwitchConflict("ib_account_mode_unsupported", "Select the installed IB connection")
        mode = None
        connected = False
        identity_hash = None
        try:
            profiles, manifest, connection = await asyncio.gather(
                self.control.profiles(), self.control._get(self.control.broker_runner_url + "/broker/manifest"),
                self.control._get(self.control.broker_runner_url + "/broker/connection"))
            environment = str(manifest.get("environment") or "").lower()
            connected = bool(connection.get("connected"))
            if profiles.get("active_profile_id") == profile_id and connected and environment in {"paper", "live"}:
                group = await self._group(profile_id)
                identity_hash = (group.get("observed") or {}).get("identity_hash")
                mode = environment
        except (httpx.RequestError, httpx.HTTPStatusError) as exc:
            if not allow_unavailable or (isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500):
                raise
            # The runner can be unavailable during its expected restart. The
            # durable receipt still describes the switch, even without a peer.
            connected = False
        operation = await self.store.get_current_operation()
        gate = await self.gates.read_gate()
        return {"profile_id": profile_id, "mode": mode, "connected": connected,
                "identity_hash": identity_hash,
                "operation": operation.to_dict() if operation else None,
                "gate_active": gate is not None,
                "recovery_required": bool(gate and gate.get("operation_type") == "ib_account_mode" and
                    gate.get("operation_id") not in self.tasks)}

    async def _group(self, profile_id):
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.get(self.control.broker_runner_url +
                f"/broker/admin/profiles/{quote(profile_id, safe='')}/accounts",
                headers={"X-Broker-Admin-Token": os.getenv("BROKER_RUNNER_ADMIN_TOKEN", ""), "X-Service-Identity": "main-api"})
        response.raise_for_status()
        return response.json()

    async def start(self, profile_id, payload, key, actor, correlation_id):
        if profile_id != "ibkr_paper":
            raise BrokerSwitchConflict("ib_account_mode_unsupported", "Select the installed IB connection")
        target = payload.mode
        if target == "live" and not payload.confirm_live:
            raise BrokerSwitchConflict("ib_live_confirmation_required", "Confirm real-money trading explicitly")
        if not key:
            raise BrokerSwitchConflict("broker_switch_idempotency_required", "Idempotency-Key is required")
        operation_id = "ibmode_" + uuid4().hex
        created, existing_id, existing_target = await self.store.claim_idempotency(key, target, operation_id)
        if not created:
            if existing_target != target:
                raise BrokerSwitchConflict("broker_switch_idempotency_conflict", "Key belongs to a different account mode")
            existing = await self.store.get_operation(existing_id)
            if existing is None:
                raise BrokerSwitchConflict("ib_account_mode_outcome_unknown", "Read the current switch status before retrying")
            return existing.to_dict()
        token = operation_id + ":" + uuid4().hex
        acquired = False
        gated = False
        try:
            acquired = await self.gates.acquire_lock(token)
            if not acquired or await self.gates.read_gate() is not None:
                raise BrokerSwitchConflict("broker_switch_in_progress", "Another broker switch is in progress")
            current = await self.snapshot(profile_id)
            previous = current["mode"]
            if not previous or previous != payload.expected_mode or current["identity_hash"] != payload.expected_identity_hash:
                raise BrokerSwitchConflict("ib_account_mode_identity_changed", "Connected IB account changed; refresh before switching")
            operation = BrokerSwitchOperation.create(operation_id=operation_id, previous_adapter_id=previous,
                target_adapter_id=target, actor=actor, correlation_id=correlation_id, idempotency_key=key)
            if previous == target:
                operation.transition(BrokerSwitchStatus.COMPLETED)
                await self.store.save_operation(operation)
                return operation.to_dict()
            gated = await self.gates.create_gate({"operation_id": operation_id, "operation_type": "ib_account_mode",
                "profile_id": profile_id, "previous_mode": previous, "target_mode": target})
            if not gated:
                raise BrokerSwitchConflict("broker_switch_in_progress", "Another broker switch is in progress")
            await self.store.save_operation(operation)
            self.tasks[operation_id] = asyncio.create_task(self._run(operation, token), name=operation_id)
            return operation.to_dict()
        except BaseException:
            if gated:
                await self.gates.clear_gate(operation_id)
            await self.store.release_idempotency(key, target, operation_id)
            raise
        finally:
            if acquired and operation_id not in self.tasks:
                await self.gates.release_lock(token)

    async def _assert_flat(self):
        rows = await self.control._get(self.control.broker_runner_url + "/broker/account/positions")
        if not isinstance(rows, list):
            raise RuntimeError("Native position response is unavailable")
        for row in rows:
            quantity = row.get("quantity", row.get("position"))
            if quantity is None or float(quantity) != 0:
                raise BrokerSwitchConflict("ib_account_mode_positions_present", "Close native positions before switching IB account mode")

    async def _gateway(self, operation, mode):
        async with httpx.AsyncClient(timeout=120) as client:
            response = await client.post(self.control.watchdog_url + "/watchdog/actions/ib-gateway/account-mode",
                json={"mode": mode, "operation_id": operation.operation_id},
                headers={"X-Broker-Admin-Token": os.getenv("BROKER_RUNNER_ADMIN_TOKEN", "")})
        response.raise_for_status()
        if response.json().get("succeeded") is not True:
            raise RuntimeError("Gateway account mode was not acknowledged")

    async def _gateway_configuration(self):
        async with httpx.AsyncClient(timeout=10) as client:
            result = await client.get(self.control.watchdog_url + "/watchdog/actions/ib-gateway/account-mode",
                headers={"X-Broker-Admin-Token": os.getenv("BROKER_RUNNER_ADMIN_TOKEN", "")})
        result.raise_for_status()
        if result.json().get("available") is not True:
            raise BrokerSwitchConflict("ib_account_mode_control_unavailable", "IB Gateway account-mode control is not configured")

    async def _verify(self, mode):
        from .dependency_events import wait_for_dependency
        async def read():
            return await self.snapshot("ibkr_paper")
        await wait_for_dependency(read, lambda state: state["connected"] and state["mode"] == mode,
            signals=self.control.signals, services={"broker-runner"}, timeout=300, startup_connect_grace=60)
        group = await self._group("ibkr_paper")
        observed = group.get("observed") or {}
        # The dialog's explicit mode confirmation also authorizes labeling this
        # newly observed identity, through the same native CAS registration API.
        # Never overwrite a previously confirmed conflicting mapping.
        if observed.get("identity_hash") and observed.get("environment_source") != "USER_CONFIRMED":
            async with httpx.AsyncClient(timeout=20) as client:
                result = await client.post(self.control.broker_runner_url +
                    "/broker/admin/profiles/ibkr_paper/accounts/register-observed",
                    headers={"X-Broker-Admin-Token": os.getenv("BROKER_RUNNER_ADMIN_TOKEN", ""),
                        "X-Service-Identity": "main-api", "If-Match": str(group["revision"])},
                    json={"expected_identity_hash": observed["identity_hash"],
                        "environment": mode.upper(), "confirm_environment": True})
            result.raise_for_status()
            group = result.json()
            observed = group.get("observed") or {}
        if (observed.get("status") != "REGISTERED" or observed.get("environment_source") != "USER_CONFIRMED"
                or str(observed.get("environment") or "").lower() != mode
                or not observed.get("account_id") or observed.get("account_id") != group.get("execution_account_id")):
            raise RuntimeError("Native connected account and retained execution ledger did not verify")

    async def _publish(self, operation):
        if self.owner.publish:
            await self.owner.publish("broker.profile.operation", {**operation.to_dict(),
                "profile_id": "ibkr_paper", "operation_type": "ib_account_mode"})

    async def _save(self, operation, status, **kwargs):
        operation.transition(status, **kwargs)
        await self.store.save_operation(operation)
        await self._publish(operation)

    async def _run(self, operation, token):
        lease_lost = asyncio.Event()
        renewal = asyncio.create_task(self.owner._renew_mode_lock(token, lease_lost))
        staged = False
        keep_gate = False
        try:
            await self._save(operation, BrokerSwitchStatus.VALIDATING)
            blockers = await self.control.current_preflight("ibkr_paper")
            await self._assert_flat()
            if blockers:
                await self._save(operation, BrokerSwitchStatus.BLOCKED, blockers=blockers, error_code=blockers[0].code)
                return
            await self._gateway_configuration()
            persisted = await self.store.read_selection()
            if persisted is not None and persisted != operation.previous_adapter_id:
                raise RuntimeError("Persisted IB account mode changed concurrently")
            if lease_lost.is_set():
                raise RuntimeError("IB account mode lock lease lost")
            await self._save(operation, BrokerSwitchStatus.STAGING)
            if not await self.store.compare_and_set_selection(persisted, operation.target_adapter_id):
                raise RuntimeError("IB account mode staging CAS failed")
            staged = True
            await self._save(operation, BrokerSwitchStatus.RESTARTING_TARGET)
            await self._gateway(operation, operation.target_adapter_id)
            await self.control.restart("broker-runner")
            await self._save(operation, BrokerSwitchStatus.VERIFYING_TARGET)
            await self._verify(operation.target_adapter_id)
            await self._assert_flat()
            await self._save(operation, BrokerSwitchStatus.REFRESHING_DEPENDENTS)
            await self.control.refresh_dependents()
            await self._save(operation, BrokerSwitchStatus.COMPLETED)
        except asyncio.CancelledError:
            keep_gate = True
            raise
        except Exception:
            if staged:
                await self._save(operation, BrokerSwitchStatus.ROLLING_BACK)
                try:
                    if not await self.store.compare_and_set_selection(operation.target_adapter_id, operation.previous_adapter_id):
                        raise RuntimeError("IB account mode rollback CAS failed")
                    await self._gateway(operation, operation.previous_adapter_id)
                    await self.control.restart("broker-runner")
                    await self._verify(operation.previous_adapter_id)
                    await self.control.refresh_dependents()
                    await self._save(operation, BrokerSwitchStatus.FAILED_ROLLED_BACK, error_code="ib_account_mode_failed",
                        error_message="IB switch failed; original account mode restored")
                except Exception:
                    keep_gate = True
                    await self._save(operation, BrokerSwitchStatus.FAILED_MANUAL_INTERVENTION,
                        error_code="ib_account_mode_recovery_required", error_message="IB switch requires recovery; order admission remains blocked")
            else:
                await self._save(operation, BrokerSwitchStatus.BLOCKED, error_code="ib_account_mode_preflight_failed",
                    error_message="IB switch preflight failed; verify positions, orders, strategies and connection")
        finally:
            renewal.cancel()
            with suppress(asyncio.CancelledError):
                await renewal
            if not keep_gate:
                await self.gates.clear_gate(operation.operation_id)
            await self.gates.release_lock(token)
            self.tasks.pop(operation.operation_id, None)
            await self._publish(operation)

    async def recover(self):
        gate = await self.gates.read_gate()
        operation = await self.store.get_current_operation()
        if not gate or gate.get("operation_type") != "ib_account_mode" or not operation or gate.get("operation_id") != operation.operation_id:
            raise BrokerSwitchConflict("ib_account_mode_recovery_unavailable", "No matching IB switch to recover")
        token = "recover:" + uuid4().hex
        if not await self.gates.acquire_lock(token):
            raise BrokerSwitchConflict("broker_switch_in_progress", "IB switch is still running")
        # Recovery only restores the previous mode. It never resumes strategies.
        async def run():
            renewal = asyncio.create_task(self.owner._renew_mode_lock(token, asyncio.Event()))
            try:
                current = await self.store.read_selection()
                if current != operation.previous_adapter_id and not await self.store.compare_and_set_selection(current, operation.previous_adapter_id):
                    raise RuntimeError("IB mode recovery CAS failed")
                await self._gateway(operation, operation.previous_adapter_id)
                await self.control.restart("broker-runner")
                await self._verify(operation.previous_adapter_id)
                await self.control.refresh_dependents()
                await self._save(operation, BrokerSwitchStatus.FAILED_ROLLED_BACK)
                await self.gates.clear_gate(operation.operation_id)
            except Exception:
                await self._save(operation, BrokerSwitchStatus.FAILED_MANUAL_INTERVENTION,
                    error_code="ib_account_mode_recovery_required", error_message="Recovery did not verify; order admission remains blocked")
            finally:
                renewal.cancel()
                with suppress(asyncio.CancelledError):
                    await renewal
                await self.gates.release_lock(token)
                self.tasks.pop(operation.operation_id, None)
                await self._publish(operation)
        self.tasks[operation.operation_id] = asyncio.create_task(run())
        return operation.to_dict()
