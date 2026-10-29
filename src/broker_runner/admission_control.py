"""Durable account admission fence across the Runner's ordinary write routes."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from ati_shared_sdk.common.options.admission_activation import RunnerAdmissionFence
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError, require

from .options_journal import _row
from .account_security import account_ref_hash

BROKERS = {"alpaca_paper": "ALPACA", "ibkr_paper": "IBKR"}


@asynccontextmanager
async def ordinary_entry(app, active, request=None):
    control = getattr(app.state, "admission_control", None)
    if control is not None:
        async with control.ordinary(active, request) as position_target:
            yield position_target
        return
    auth = getattr(app.state, "options_service_auth", None)
    require(active.adapter_id not in BROKERS or auth is None or not auth.outbound_token("broker-runner"),
            "ADMISSION_STORAGE_UNAVAILABLE", "Configured coordinated Runner cannot write without durable admission storage.")
    yield


class RunnerAdmissionControl:
    def __init__(self, context, *, sessions=None, position_limits=None):
        self.context = context
        self.position_limits = position_limits
        self.sessions = sessions if sessions is not None else context.repository.sessions
        # Drain ordinary in-flight writes before persisting enforcement. The
        # SQL transaction itself never holds a lock over broker I/O.
        self._writes = asyncio.Lock()

    async def fence(self, target, *, enforce=False):
        async with self._writes:
            require(self.context is not None, "ADMISSION_CONTEXT_UNAVAILABLE", "Verified Runner context is required.")
            active, native = await self.context.guard(self.context.scope(target))
            require(getattr(active, "submission_gate_version", None) == 1 and all(callable(getattr(active, name, None))
                    for name in ("place_stock_order_guarded", "submit_option_order_guarded", "cancel_option_order_guarded")),
                    "ADMISSION_WRITERS_INCOMPLETE", "Both cash and option native writers must support guarded submission.")
            identity_hash = account_ref_hash(f"options:{target.broker}:{target.environment}", native)
            profile_hash = account_ref_hash(active.adapter_id, native)
            async with self.sessions() as session:
                if enforce:
                    identity = await _row(session, """SELECT a.*,c.profile_id FROM option_broker_account_identity a
                        JOIN option_broker_connection c ON c.connection_id=a.active_connection_id
                        WHERE a.account_id=:account FOR UPDATE""", {"account": target.account_id})
                    require(identity is not None and (identity["broker"], identity["environment"], identity["native_identity_hash"],
                        identity["profile_id"], identity["generation"]) == (target.broker, target.environment, identity_hash,
                        target.profile_id, target.expected_generation), "CONNECTION_FENCED", "Account changed while enabling admission enforcement.")
                    await session.execute("""INSERT INTO broker_account_admission_fence
                        (account_id,broker,environment,native_identity_hash,profile_identity_hash,enforcement_version)
                        VALUES (:account,:broker,:environment,:native,:profile,1)
                        ON DUPLICATE KEY UPDATE account_id=account_id""", {"account": target.account_id,
                        "broker": target.broker, "environment": target.environment, "native": identity_hash, "profile": profile_hash})
                retained = await _row(session, "SELECT * FROM broker_account_admission_fence WHERE account_id=:account",
                    {"account": target.account_id})
                if retained is not None:
                    require((retained["broker"], retained["environment"], retained["native_identity_hash"],
                        retained["profile_identity_hash"], retained["enforcement_version"]) ==
                        (target.broker, target.environment, identity_hash, profile_hash, 1),
                        "ADMISSION_FENCE_CONFLICT", "Stored admission enforcement differs from the verified account.")
            checked, _ = await self.context.guard(self.context.scope(target))
            require(checked is active, "EXECUTION_TARGET_CHANGED", "Adapter changed while checking writer enforcement.")
            now = datetime.now(timezone.utc)
            return RunnerAdmissionFence(context=target, enforcement_version=1, generation_guard=True,
                required=retained is not None, checked_at=utc_string(now), valid_until=utc_string(now + timedelta(seconds=5)))

    @asynccontextmanager
    async def ordinary(self, active, request=None):
        async with self._writes:
            from .position_limits import verify_quantity
            position_target = await verify_quantity(self, active, request)
            if position_target is None:
                await self._ordinary_account(active, request)
            yield position_target

    async def _ordinary_account(self, active, request):
        broker = BROKERS.get(active.adapter_id)
        if broker is None:
            return
        environment = active.manifest().environment
        async with self.sessions() as session:
            required = (await session.execute("""SELECT native_identity_hash,profile_identity_hash
                FROM broker_account_admission_fence WHERE broker=:broker AND environment=:environment""",
                {"broker": broker, "environment": environment})).mappings().all()
        if not required:
            return
        runtime = self.context
        require(runtime is not None and runtime.profiles is not None,
                "ADMISSION_CONTEXT_UNAVAILABLE", "Durable admission enforcement requires account identity.")
        await runtime.switch_guard()
        profile_id = runtime.active_profile()
        require(await runtime.selected_profile() == profile_id and runtime.active_adapter() is active,
                "EXECUTION_TARGET_CHANGED", "Active broker selection changed.")
        profile = await runtime.profiles.repository.get_profile(profile_id)
        require(profile is not None and profile.enabled and profile.deleted_at is None and profile.configuration_status == "valid"
                and profile.adapter_type == active.adapter_id and profile.environment == environment,
                "ADMISSION_CONTEXT_UNAVAILABLE", "Ordinary writes require a current broker profile.")
        account = await runtime.profiles.repository.account_view(profile.current_broker_account_id)
        require(account is not None and account.get("deleted_at") is None and account["profile_id"] == profile.id,
                "ADMISSION_CONTEXT_UNAVAILABLE", "Ordinary writes require a selected account.")
        # Legacy fences used keyed fingerprints. Preserve their enforcement
        # across keyless registration rather than losing it after an upgrade.
        async with self.sessions() as session:
            retained = (await session.execute(
                "SELECT broker_account_ref_hash FROM broker_accounts WHERE profile_id=:profile",
                {"profile": profile.id},
            )).mappings().all()
        profile_hashes = {item["broker_account_ref_hash"] for item in retained}
        profile_hashes.add(account.get("broker_account_ref_hash"))
        fenced = bool(profile_hashes & {item["profile_identity_hash"] for item in required})
        # An explicit account cannot bypass the selected account's fence. Pin
        # default broker selection to the independently verified native account.
        if request is not None:
            summaries = await active.get_account_summary(None)
            candidates = {str(item.account).strip() for item in summaries if item.account}
            matches = [native for native in candidates if native == account.get("broker_account_ref")]
            require(len(matches) == 1, "BROKER_ACCOUNT_IDENTITY_MISMATCH", "Native account does not match the selected profile.")
            native = matches[0]
            require(request.account in {None, "", native}, "EXECUTION_TARGET_CHANGED", "Ordinary request cannot override the selected account.")
            if account_ref_hash(f"options:{broker}:{environment}", native) in {
                    item["native_identity_hash"] for item in required}:
                fenced = True
            request.account = native
        if fenced:
            from .future_reduction import FutureReductionCancellation, verify_future_cancellation, verify_future_reduction
            if isinstance(request, FutureReductionCancellation):
                await verify_future_cancellation(active, request)
            else:
                await verify_future_reduction(active, request)
        require(runtime.active_adapter() is active and runtime.active_profile() == profile_id
                and await runtime.selected_profile() == profile_id,
                "EXECUTION_TARGET_CHANGED", "Broker profile changed while checking admission enforcement.")
