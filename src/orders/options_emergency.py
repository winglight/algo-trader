"""Orders-owned, explicitly authorized exit after an expired Guardian lease."""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from ati_shared_sdk.common.change_workers import notify_committed

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.allocation_reconciliation import ALLOCATION_CHANGED
from ati_shared_sdk.common.options.cancel import OptionCancelRequest
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.close_authorization import build_close_authorization
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.emergency import OptionEmergencyRequest, OptionEmergencyState
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.market import OptionMarketQuery
from ati_shared_sdk.common.options.models import OptionExecutionSpec, OptionOrderGroupCommand
from ati_shared_sdk.common.options.protection import (ProtectionDetails, ProtectionOrdersQuery,
    ProtectionReplacementRequest, ProtectionTerminalRequest, reconcile_protection)
from ati_shared_sdk.common.options.residual import close_selection

from .options_leases import LEASE_TTL_SECONDS, MAX_VERSION, OptionWriterLeaseRepository
from .options_ownership import payload, rows
from .options_store import lock_account, row

LOGGER = logging.getLogger(__name__)
TERMINAL = {"FILLED", "CANCELED", "REJECTED", "EXPIRED"}


def change(value, **updates):
    wire = value.model_dump(mode="json")
    if "session" in updates:
        updates["session"] = {**wire["session"], **updates["session"]}
    return type(value).model_validate({**wire, **updates})


def retained(state):
    wire = payload(state["payload"])
    result = OptionEmergencyState.model_validate(wire)
    require(digest(wire) == state["payload_hash"] and (result.request.command_id, result.phase,
            result.lease.protection_session_id, account_key(result.request.context), result.resource_version) ==
            (state["command_id"], state["phase"], state["session_id"], state["account_key"], state["resource_version"]),
            "EMERGENCY_EVIDENCE_CHANGED", "Retained emergency authorization changed.")
    return result


def without_lease_keepalive(state):
    wire = state.model_dump(mode='json')
    wire.pop('resource_version')
    for name in ('expires_at','resource_version'):
        wire['lease'].pop(name)
    wire['details']['session'].pop('lease_expires_at')
    return wire


async def active(session, target, identity):
    state = await row(session, "SELECT * FROM option_emergency_exit WHERE account_key=:key AND active_session_id=:id",
        {"key": account_key(target), "id": identity})
    return retained(state) if state else None


class OptionEmergencyService:
    def __init__(self, groups, *, ownership, terminal, collector, market, signals=None, pubsub=None):
        self.groups, self.ownership, self.terminal = groups, ownership, terminal
        self.collector, self.market = collector, market
        self.sessions = groups.repository.sessions
        self.leases = OptionWriterLeaseRepository(self.sessions)
        self.signals, self.pubsub = signals, pubsub

    async def _write(self, session, state, kind, *, create=False):
        wire = state.model_dump(mode="json")
        params = dict(key=account_key(state.request.context), command=state.request.command_id,
            session=state.lease.protection_session_id, active=state.lease.protection_session_id if state.phase == "ACTIVE" else None,
            phase=state.phase, version=state.resource_version, payload=canonical_bytes(wire).decode(), hash=digest(wire))
        if create:
            await session.execute("""INSERT INTO option_emergency_exit
                (account_key,command_id,session_id,active_session_id,phase,resource_version,payload,payload_hash,created_at,updated_at)
                VALUES (:key,:command,:session,:active,:phase,:version,:payload,:hash,UTC_TIMESTAMP(6),UTC_TIMESTAMP(6))""", params)
        else:
            await session.execute("""UPDATE option_emergency_exit SET active_session_id=:active,phase=:phase,
                resource_version=:version,payload=:payload,payload_hash=:hash,updated_at=UTC_TIMESTAMP(6)
                WHERE account_key=:key AND command_id=:command""", params)
        await session.execute("""INSERT INTO option_emergency_event
            (account_key,command_id,resource_version,event_kind,payload,payload_hash,created_at)
            VALUES (:key,:command,:version,:kind,:payload,:hash,UTC_TIMESTAMP(6))""", {**params, "kind": kind})
        if kind == 'TAKEOVER':
            notify_committed(session, 'orders.options.emergency.command', params['key'])
        elif kind == 'CLOSED':
            notify_committed(session, 'orders.options.emergency.progress', params['key'])
        return state

    async def _lease(self, session, target, identity, owner, *, takeover=False):
        previous = await self.leases._state(session, identity)
        self.leases._scope(previous, target)
        self.leases._context(previous, target)
        now = await self.leases._now(session)
        expired = now >= previous["expires_at"]
        require(takeover or previous["owner"] == owner, "WRITER_FENCED", "Emergency writer was replaced.")
        epoch = previous["epoch"] + int(takeover or expired)
        require(epoch <= MAX_VERSION and previous["row_version"] < MAX_VERSION, "WRITER_VERSION_EXHAUSTED", "Writer version exhausted.")
        await session.execute("""UPDATE option_writer_lease SET owner=:owner,epoch=:epoch,
            expires_at=:expires,row_version=row_version+1,updated_at=UTC_TIMESTAMP(6) WHERE session_id=:id""",
            {"owner": owner, "epoch": epoch, "expires": now + timedelta(seconds=LEASE_TTL_SECONDS), "id": identity})
        current = await self.leases._state(session, identity)
        await self.leases._event(session, current, target, "CLAIMED" if takeover or expired else "RENEWED")
        return self.leases._view(current, target)

    async def start(self, identity, request):
        request = OptionEmergencyRequest.model_validate(request.model_dump(mode="json"))
        await self.groups.guard.guard(request.context)
        target = request.context
        async with self.sessions() as session:
            await lock_account(session, target)
            prior = await row(session, "SELECT * FROM option_emergency_exit WHERE account_key=:key AND command_id=:id",
                {"key": account_key(target), "id": request.command_id})
            if prior:
                result = retained(prior)
                require(result.request == request and result.lease.protection_session_id == identity,
                        "IDEMPOTENCY_CONFLICT", "Emergency command already has different contents.")
                return result
            writer = await self.leases._state(session, identity)
            require(writer is not None, "WRITER_LEASE_MISSING", "Emergency requires an existing protected round.")
            self.leases._scope(writer, target)
            self.leases._context(writer, target)
            now = await self.leases._now(session)
            require(writer["row_version"] == request.expected_version, "VERSION_CONFLICT", "Writer changed before user-authorized takeover.")
            require(now >= writer["expires_at"], "WRITER_LEASE_BUSY", "Emergency takeover requires an expired Guardian lease.")
            require(0 <= (now.replace(tzinfo=timezone.utc) - utc_datetime(request.user_authorization.confirmed_at)).total_seconds() <= 300,
                    "EMERGENCY_CONFIRMATION_EXPIRED", "Emergency confirmation must be recent and cannot be future-dated.")
            require(await active(session, target, identity) is None, "EMERGENCY_ALREADY_ACTIVE", "An emergency exit already owns this session.")
            originals = await rows(session, """SELECT * FROM option_order_group WHERE account_key=:key AND session_id=:id
                AND action='OPEN' ORDER BY created_at,group_id""", {"key": account_key(target), "id": identity})
            require(bool(originals), "EMERGENCY_SCOPE_MISSING", "Emergency needs the retained frozen opening plan.")
            original = originals[0]
            spec = OptionExecutionSpec.model_validate(payload(original["frozen_spec"]))
            opening = OptionOrderGroupCommand.model_validate(payload(original["request"]))
            require(spec.execution_target == target and content_hash("OptionExecutionSpec", spec.model_dump(mode="json")) == original["plan_hash"],
                    "EMERGENCY_SCOPE_CONFLICT", "Retained frozen scope differs from the authorized account.")
            lease = await self._lease(session, target, identity, "orders-emergency-" + str(uuid4()), takeover=True)
            occupied = await row(session, "SELECT group_id,intent_id FROM option_order_group WHERE active_close_key=:id", {"id": identity})
            details = ProtectionDetails(spec=spec, reservation_id=opening.order_group.reservation_id,
                session=dict(protection_session_id=identity, round_id=original["round_id"], plan_hash=original["plan_hash"],
                    execution_target=target.model_dump(mode="json"), status="RECOVERING", actual_legs=[],
                    effective_stop_value=spec.exit_policy.initial_stop_value, highwater_value=None,
                    guardian_owner=lease.guardian_instance_id, guardian_epoch=lease.guardian_epoch, lease_expires_at=lease.expires_at,
                    active_close_group_id=occupied["group_id"] if occupied else None, orders_checkpoint="emergency-pending",
                    account_checkpoint="emergency-pending", resource_version=1), health_reasons=["EMERGENCY_RECONCILIATION_REQUIRED"],
                active_close_intent_id=occupied["intent_id"] if occupied else "emergency-" + str(uuid4()),
                close_reason="USER", requested_groups=None, residual_exit=True)
            result = await self._write(session, OptionEmergencyState(request=request, phase="ACTIVE", lease=lease,
                details=details, resource_version=1), "TAKEOVER", create=True)
        await self.groups.guard.guard(target)
        return result

    async def get(self, identity, target):
        await self.groups.guard.guard(target)
        async with self.sessions() as session:
            stored = await row(session, """SELECT * FROM option_emergency_exit WHERE account_key=:key AND session_id=:id
                ORDER BY created_at DESC,command_id DESC LIMIT 1""", {"key": account_key(target), "id": identity})
            result = retained(stored) if stored else None
            require(result is None or result.request.context == target, "EXECUTION_TARGET_CHANGED", "Emergency belongs to another context.")
            return result

    async def heartbeat(self, state, *, force=False):
        target, identity = state.request.context, state.lease.protection_session_id
        await self.groups.guard.guard(target)
        async with self.sessions() as session:
            await lock_account(session, target)
            current = await active(session, target, identity)
            require(current is not None, "EMERGENCY_NOT_ACTIVE", "Emergency exit is no longer active.")
            now = (await self.leases._now(session)).replace(tzinfo=timezone.utc)
            if not force and (utc_datetime(current.lease.expires_at) - now).total_seconds() > LEASE_TTL_SECONDS - 5:
                return current
            lease = await self._lease(session, target, identity, current.lease.guardian_instance_id)
            details = change(current.details, session=dict(guardian_epoch=lease.guardian_epoch, lease_expires_at=lease.expires_at))
            return await self._write(session, change(current, lease=lease.model_dump(mode="json"),
                details=details.model_dump(mode="json"), resource_version=current.resource_version + 1), "HEARTBEAT")

    async def save(self, state, details, *, reason=None, closed=False):
        target, identity = state.request.context, state.lease.protection_session_id
        async with self.sessions() as session:
            await lock_account(session, target)
            current = await active(session, target, identity)
            require(current is not None and (current.resource_version == state.resource_version or
                    without_lease_keepalive(current) == without_lease_keepalive(state)),
                    "VERSION_CONFLICT", "Emergency operation changed while collecting evidence.")
            state = current
            details = change(details, session=dict(lease_expires_at=current.lease.expires_at))
            await self.leases.assert_writer(session, target, identity, state.lease.guardian_epoch, owner=state.lease.guardian_instance_id)
            if closed:
                head = await row(session, "SELECT account_sequence,raw_sequence FROM option_order_account WHERE account_key=:key", {"key": account_key(target)})
                require((head["account_sequence"], head["raw_sequence"]) ==
                        (details.terminal_receipt.orders.financial_sequence, details.terminal_receipt.orders.raw_sequence),
                        "TERMINAL_EVIDENCE_CHANGED", "Financial quantities changed before emergency completion.")
                await session.execute("UPDATE option_writer_lease SET expires_at=UTC_TIMESTAMP(6) WHERE session_id=:id", {"id": identity})
            return await self._write(session, change(state, details=details.model_dump(mode="json"),
                blocking_reason=reason, phase="CLOSED" if closed else "ACTIVE", resource_version=state.resource_version + 1),
                "CLOSED" if closed else "BLOCKED" if reason else "PROGRESS")

    async def authority(self, command):
        group = command.order_group
        async with self.sessions() as session:
            state = await active(session, group.execution_target, group.protection_session_id)
            if state is None:
                return None
            authority = state.details.close_authorization
            require(authority is not None and authority.command == command, "CLOSE_PERMIT_MISMATCH", "Emergency did not authorize this exact close.")
            return state.details, authority.permit

    async def advance(self, state):
        state = await self.heartbeat(state)
        target, details = state.request.context, state.details
        authority = details.close_authorization
        # Retained but not yet admitted commands survive process restarts.
        if authority is not None and await self.groups.repository.accepted(authority.command) is None:
            if utc_datetime(authority.command.expires_at) > datetime.now(timezone.utc) and authority.command.order_group.guardian_epoch == state.lease.guardian_epoch:
                await self.groups.accept_close(authority.command)
                return state
        await self.collector.collect(target)
        query = ProtectionOrdersQuery(context=target, protection_session_id=details.session.protection_session_id,
            basket_id=details.spec.basket_id, round_id=details.session.round_id, plan_hash=details.session.plan_hash)
        orders = await self.ownership.protection_snapshot(query)
        correction = ALLOCATION_CHANGED in orders.ownership.quality_reasons
        if correction and all(item.order_group.status in TERMINAL for item in orders.groups):
            await self.terminal.reconcile_allocations(ProtectionTerminalRequest(query=query,
                guardian_instance_id=state.lease.guardian_instance_id, guardian_epoch=state.lease.guardian_epoch))
            orders = await self.ownership.protection_snapshot(query)
        # Observation/cancellation does not need another native account read.
        # Terminal/replacement reconciliation below collects independent fresh
        # Account evidence at the actual release/dispatch boundary.
        try:
            account = await self.terminal.account.snapshot(target, refresh=False)
        except OptionDomainError:
            account = None
        updates, reasons = reconcile_protection(details, orders, account, now=datetime.now(timezone.utc))
        details = change(details, session=updates, health_reasons=reasons,
            orders_evidence=orders.model_dump(mode="json"), account_evidence=account.model_dump(mode="json") if account else None)
        working = [item for item in orders.groups if item.order_group.status not in TERMINAL]
        if working:
            state = await self.save(state, details)
            for item in working:
                group = item.order_group
                # Own live close continues; inherited orders must be canceled first.
                own = authority is not None and authority.command.order_group.order_group_id == group.order_group_id
                if own and not correction and group.guardian_epoch == state.lease.guardian_epoch and group.status != "PENDING":
                    continue
                if own and not correction and group.status == "PENDING" and utc_datetime(authority.command.expires_at) > datetime.now(timezone.utc):
                    continue
                if group.status == "CANCEL_PENDING":
                    continue
                await self.groups.cancels.request(group.order_group_id, OptionCancelRequest(context=target,
                    command_id="emergency-cancel-" + digest([state.request.command_id, group.order_group_id]),
                    expected_version=item.resource_version, reason="EMERGENCY"), issuer="EMERGENCY", details=details)
            return state
        if not any(lot.signed_remaining_contracts for lot in orders.lots):
            receipt = await self.terminal.reconcile(ProtectionTerminalRequest(query=query,
                guardian_instance_id=state.lease.guardian_instance_id, guardian_epoch=state.lease.guardian_epoch))
            details = change(details, session=dict(status="CLOSED", active_close_group_id=None),
                terminal_receipt=receipt.model_dump(mode="json"), close_authorization=None, health_reasons=[])
            return await self.save(state, details, closed=True)
        prior = next((item.order_group.order_group_id for item in orders.groups if item.active_close), None)
        if prior is None:
            async with self.sessions() as session:
                opening = await row(session, """SELECT group_id FROM option_order_group WHERE account_key=:key AND session_id=:id
                    AND action='OPEN' ORDER BY created_at DESC,group_id DESC LIMIT 1""",
                    {"key": account_key(target), "id": query.protection_session_id})
            prior = opening["group_id"]
        receipt = await self.terminal.replacement(ProtectionReplacementRequest(query=query, order_group_id=prior,
            purpose="FLATTEN", guardian_instance_id=state.lease.guardian_instance_id, guardian_epoch=state.lease.guardian_epoch))
        orders = await self.ownership.protection_snapshot(query)
        # Lease keepalives may run during a slow native read. They cannot
        # invalidate the unchanged financial base, nor may an old lease expiry
        # shorten the newly constructed permit. Epoch/owner changes still fence.
        renewed = await self.heartbeat(state, force=True)
        require(renewed.lease.guardian_epoch == state.lease.guardian_epoch,
            'WRITER_FENCED', 'Reconcile again after emergency writer recovery.')
        updates, reasons = reconcile_protection(details, orders, receipt.account, now=datetime.now(timezone.utc))
        updates['lease_expires_at'] = renewed.lease.expires_at
        details = change(details, session=updates, health_reasons=reasons,
            orders_evidence=orders.model_dump(mode="json"), account_evidence=receipt.account.model_dump(mode='json'),
            replacement_receipt=receipt.model_dump(mode="json"))
        legs, _, _ = close_selection(details, residual=True)
        require(self.market is not None, "EXIT_BLOCKED_PRICE", "Emergency closing needs current executable quotes.")
        market = await self.market.snapshot(OptionMarketQuery(context=target, legs=legs,
            bindings=[item for item in details.spec.bindings if item.leg_id in {leg.leg_id for leg in legs}], purpose="PROTECTION",
            max_age_ms=details.spec.entry_policy.max_quote_age_ms, max_leg_skew_ms=details.spec.entry_policy.max_leg_skew_ms))
        authority = build_close_authorization(details, now=datetime.now(timezone.utc), group_id="emergency-group-" + str(uuid4()),
            command_id="emergency-close-" + str(uuid4()), permit_id="emergency-permit-" + str(uuid4()), market_override=market)
        details = change(details, close_authorization=authority.model_dump(mode="json"))
        state = await self.save(state, details)
        await self.groups.accept_close(authority.command)
        return state

    async def run_once(self):
        after = ""
        while True:
            async with self.sessions() as session:
                batch = await rows(session, """SELECT * FROM option_emergency_exit WHERE phase='ACTIVE' AND active_session_id>:after
                    ORDER BY active_session_id LIMIT 100""", {"after": after})
            for stored in batch:
                state = retained(stored)
                try:
                    await self.advance(state)
                except OptionDomainError as exc:
                    LOGGER.warning("Emergency exit %s awaits reconciliation: %s", state.lease.protection_session_id, exc.code)
                    current = await self.get(state.lease.protection_session_id, state.request.context)
                    if current is not None and current.phase == "ACTIVE":
                        try:
                            await self.save(current, current.details, reason=exc.code)
                        except OptionDomainError:
                            pass
            if len(batch) < 100:
                return
            after = batch[-1]["active_session_id"]

    async def run(self):
        from .options_emergency_runtime import EmergencyRuntime
        await EmergencyRuntime(self, self.signals, self.pubsub).run()
