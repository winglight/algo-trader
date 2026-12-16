"""Durable cancel requests, independent of entry prices and exposure release."""

from datetime import timedelta, timezone
from urllib.parse import quote

from ati_shared_sdk.common.options.account_evidence import account_key, execution_account_key
from ati_shared_sdk.common.options.cancel import OptionCancelRequest, OptionCancelCommand, OptionCancelApproval, OptionCancelReceipt
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, utc_string
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.models import CommandAccepted, OptionOrderGroupCommand
from ati_shared_sdk.common.options.option_dispatch import OptionDispatchReceipt, native_no_effect_snapshot_hash

from .options_leases import OptionWriterLeaseRepository
from .options_ownership import group_event, payload, rows
from .options_store import lock_account, row


class OptionCancelRepository:
    def __init__(self, sessions):
        self.sessions, self.leases = sessions, OptionWriterLeaseRepository(sessions)

    async def request(self, group_id, request, *, issuer, details, preflight_rejected=False, entry_preflight=None,
                      no_effect_snapshot_hash=None):
        request = OptionCancelRequest.model_validate(request.model_dump(mode="json"))
        target, key = request.context, account_key(request.context)
        request_hash = digest([group_id, issuer, request.model_dump(mode="json")])
        async with self.sessions() as session:
            await lock_account(session, target)
            previous = await row(session, "SELECT * FROM option_cancel_command WHERE account_key=:key AND command_id=:command",
                {"key": key, "command": request.command_id})
            if previous:
                require(previous["request_hash"] == request_hash, "IDEMPOTENCY_CONFLICT", "Cancel command ID already has different contents.")
                return CommandAccepted.model_validate(payload(previous["accepted_receipt"]))
            state = await row(session, "SELECT * FROM option_order_group WHERE account_key=:key AND group_id=:id FOR UPDATE", {"key": key, "id": group_id})
            require(state is not None, "ORDER_GROUP_NOT_FOUND", "No group exists in this account.")
            original = OptionOrderGroupCommand.model_validate(payload(state["request"]))
            group = original.order_group
            require(issuer in {"risk", "EMERGENCY"} or (issuer == "options" and group.action == "OPEN"), "SERVICE_SCOPE_DENIED", "Only Guardian can cancel a closing order.")
            manual = issuer == "options" and group.action == "OPEN" and group.reservation_id is None
            if not manual:
                require(details is not None and details.session.protection_session_id == group.protection_session_id
                        and execution_account_key(details.session.execution_target) == execution_account_key(target)
                        and details.session.plan_hash == group.plan_hash
                        and details.session.status != "CLOSED",
                        "PROTECTION_SCOPE_CONFLICT", "Cancellation needs the group's current Guardian.")
            if issuer == "EMERGENCY":
                from .options_emergency import active
                emergency = await active(session, target, group.protection_session_id)
                require(emergency is not None and emergency.details.session.guardian_epoch == details.session.guardian_epoch
                        and emergency.details.session.guardian_owner == details.session.guardian_owner,
                        "EMERGENCY_AUTHORIZATION_REQUIRED", "Cancellation needs the retained emergency writer.")
            owner, epoch = ('orders-confirmed-open', group.guardian_epoch) if manual else (
                details.session.guardian_owner, details.session.guardian_epoch)
            if not manual:
                await self.leases.assert_writer(session, target, group.protection_session_id, epoch, owner=owner)
            require(state["resource_version"] == request.expected_version, "VERSION_CONFLICT", "Group changed before cancellation.")
            require(state["status"] not in {"FILLED", "CANCELED", "REJECTED", "EXPIRED"}, "ORDER_ALREADY_TERMINAL", "Terminal groups need reconciliation.")
            existing = await row(session, "SELECT command_id FROM option_cancel_command WHERE account_key=:key AND group_id=:id LIMIT 1",
                {"key": key, "id": group_id})
            require(existing is None, "CANCEL_ALREADY_REQUESTED", "Reconcile the existing cancel instead of issuing another native attempt.")
            accepted = CommandAccepted(command_id=request.command_id, status="ACCEPTED", resource_id=group_id,
                resource_version=state["resource_version"] + 1, status_url="/internal/options/v1/order-groups/" + quote(group_id, safe=""),
                correlation_id=digest([key, request.command_id]))
            proved_unsent = False
            if manual and state["admission_phase"] == "AUTHORIZED" and (
                    state["status"] == "SUBMISSION_UNKNOWN" or preflight_rejected and state["status"] == "SENDING"):
                # Runner takes the same group-row lock before inserting its
                # first attempt. Once aborted it can no longer start.
                attempt_scope = {"key": key, "id": group_id}
                if no_effect_snapshot_hash is None:
                    attempt = await row(session, """SELECT group_id FROM broker_option_dispatch
                        WHERE account_key=:key AND group_id=:id FOR UPDATE""", attempt_scope)
                    proved_unsent = attempt is None
                else:
                    attempt = await row(session, """SELECT d.*,n.proof AS no_effect_proof,n.proof_hash AS no_effect_hash
                        FROM broker_option_dispatch d LEFT JOIN broker_option_no_effect n
                        ON n.account_key=d.account_key AND n.group_id=d.group_id
                        WHERE d.account_key=:key AND d.group_id=:id FOR UPDATE""", attempt_scope)
                    proved_unsent = (attempt is not None and attempt['receipt_payload'] is None
                        and attempt['command_hash'] == original.payload_hash and attempt['no_effect_proof'] is not None
                        and native_no_effect_snapshot_hash(attempt) == no_effect_snapshot_hash)
            require(not (preflight_rejected or no_effect_snapshot_hash is not None) or proved_unsent,
                    "ORDER_MAY_HAVE_BEEN_SENT", "No exact evidence proves the native order was never sent.")
            if proved_unsent or state["status"] == "PENDING" and state["admission_phase"] == "PENDING":
                from .options_unsent import cancel_unsent
                await cancel_unsent(session, state, original, request, issuer=issuer, details=details,
                    accepted=accepted, request_hash=request_hash, proved_unsent=proved_unsent,
                    entry_preflight=entry_preflight)
                return accepted
            native = None
            if state["dispatch_receipt"] is not None:
                receipt = OptionDispatchReceipt.model_validate(payload(state["dispatch_receipt"]))
                require(digest(receipt.model_dump(mode="json")) == state["dispatch_receipt_hash"], "DISPATCH_RECEIPT_INVALID", "Stored dispatch receipt changed.")
                native = receipt.check(original).parent_order_ref
            if native is None:
                links = await rows(session, "SELECT broker_order_id FROM option_broker_order_link WHERE account_key=:key AND group_id=:id AND leg_id IS NULL AND broker_order_id NOT LIKE 'api:%'",
                    {"key": key, "id": group_id})
                require(len(links) == 1, "CANCEL_NATIVE_ORDER_UNRESOLVED", "Resolve the original native parent before cancellation.")
                native = links[0]["broker_order_id"]
            command = OptionCancelCommand(request=request, original=original, parent_order_ref=native,
                guardian_instance_id=owner, guardian_epoch=epoch)
            await session.execute("""INSERT INTO option_cancel_command
                (account_key,command_id,group_id,request_hash,command_hash,command_payload,accepted_receipt,phase,created_at,updated_at)
                VALUES (:key,:id,:group,:request_hash,:hash,:command,:receipt,'PENDING',UTC_TIMESTAMP(6),UTC_TIMESTAMP(6))""",
                {"key": key, "id": request.command_id, "group": group_id, "request_hash": request_hash, "hash": command.command_hash,
                 "command": canonical_bytes(command.model_dump(mode="json")).decode(), "receipt": canonical_bytes(accepted.model_dump(mode="json")).decode()})
            state["resource_version"] += 1
            await session.execute("UPDATE option_order_group SET status='CANCEL_PENDING',resource_version=:version,updated_at=UTC_TIMESTAMP(6) WHERE group_id=:id",
                {"id": group_id, "version": state["resource_version"]})
            await group_event(session, state, "CANCEL_REQUESTED", {"command_id": request.command_id, "command_hash": command.command_hash})
            return accepted

    async def pending(self):
        return (await self.pending_page())[0]

    async def pending_page(self, *, after=None, as_of=None, account_keys=None):
        params, predicate = {}, ''
        if after is not None:
            params.update(after_time=after[0], after_key=after[1], after_id=after[2])
            predicate += ' AND (c.created_at,c.account_key,c.command_id)>(:after_time,:after_key,:after_id)'
        if as_of is not None:
            params['as_of'] = as_of
            predicate += ' AND c.created_at<=:as_of'
        if account_keys is not None:
            if not account_keys:
                return [], None
            params.update({f'key_{i}': key for i, key in enumerate(sorted(account_keys))})
            predicate += ' AND c.account_key IN (' + ','.join(':'+key for key in params if key.startswith('key_')) + ')'
        async with self.sessions() as session:
            result = await rows(session, """SELECT c.command_payload,c.phase,c.created_at,c.account_key,c.command_id FROM option_cancel_command c
                JOIN option_order_group g ON g.group_id=c.group_id WHERE c.phase IN ('PENDING','SENDING','UNKNOWN')
                AND g.status NOT IN ('FILLED','CANCELED','REJECTED','EXPIRED')""" + predicate +
                ' ORDER BY c.created_at,c.account_key,c.command_id LIMIT 100', params)
            cursor = (result[-1]['created_at'], result[-1]['account_key'], result[-1]['command_id']) if len(result) == 100 else None
            return [(OptionCancelCommand.model_validate(payload(item["command_payload"])), item["phase"] != "PENDING") for item in result], cursor

    async def authorize(self, command):
        target, group = command.request.context, command.original.order_group
        async with self.sessions() as session:
            await lock_account(session, target)
            stored = await row(session, "SELECT * FROM option_cancel_command WHERE account_key=:key AND command_id=:id",
                {"key": account_key(target), "id": command.request.command_id})
            require(stored is not None and stored["command_hash"] == command.command_hash
                    and payload(stored["command_payload"]) == command.model_dump(mode="json") and stored["phase"] in {"PENDING", "SENDING"},
                    "CANCEL_AUTHORIZATION_INVALID", "The exact cancellation must remain pending in Orders.")
            state = await row(session, "SELECT status,payload_hash FROM option_order_group WHERE group_id=:id", {"id": group.order_group_id})
            require(state is not None and state["payload_hash"] == command.original.payload_hash and state["status"] == "CANCEL_PENDING",
                    "CANCEL_ORDER_CHANGED", "The original order is no longer pending cancellation.")
            from .options_emergency import active
            emergency = await active(session, target, group.protection_session_id)
            epoch, owner = command.guardian_epoch, command.guardian_instance_id
            if emergency is not None:
                # Re-authorize the exact retained cancel, preserving its native
                # identity and immutable bytes. Unknown attempts remain read-only.
                epoch, owner = emergency.lease.guardian_epoch, emergency.lease.guardian_instance_id
                if stored["phase"] == "PENDING":
                    state = await row(session, "SELECT * FROM option_order_group WHERE group_id=:id", {"id": group.order_group_id})
                    state["resource_version"] += 1
                    await session.execute("UPDATE option_order_group SET resource_version=:version WHERE group_id=:id",
                        {"version": state["resource_version"], "id": group.order_group_id})
                    await group_event(session, state, "EMERGENCY_CANCEL_AUTHORIZED", {"command_hash": command.command_hash,
                        "emergency_command_id": emergency.request.command_id, "guardian_epoch": epoch})
            now = (await self.leases._now(session)).replace(tzinfo=timezone.utc)
            from ati_shared_sdk.common.options.canonical import utc_datetime
            valid_until = now + timedelta(seconds=2)
            if not (group.action == "OPEN" and group.reservation_id is None
                    and command.guardian_instance_id == 'orders-confirmed-open'):
                lease = await self.leases.assert_writer(session, target, group.protection_session_id, epoch, owner=owner)
                valid_until = min(valid_until, utc_datetime(lease.expires_at))
            await session.execute("UPDATE option_cancel_command SET phase='SENDING',updated_at=UTC_TIMESTAMP(6) WHERE account_key=:key AND command_id=:id",
                {"key": account_key(target), "id": command.request.command_id})
            return OptionCancelApproval(command_hash=command.command_hash, checked_at=utc_string(now),
                valid_until=utc_string(valid_until))

    async def finish(self, command, receipt=None):
        if receipt is not None:
            receipt = OptionCancelReceipt.model_validate(receipt.model_dump(mode="json"))
            receipt.check(command)
        wire = receipt.model_dump(mode="json") if receipt is not None else None
        async with self.sessions() as session:
            await lock_account(session, command.request.context)
            await session.execute("""UPDATE option_cancel_command SET phase=:phase,receipt_payload=:receipt,receipt_hash=:hash,
                updated_at=UTC_TIMESTAMP(6) WHERE account_key=:key AND command_id=:id AND command_hash=:command_hash AND phase IN ('SENDING','UNKNOWN')""",
                {"key": account_key(command.request.context), "id": command.request.command_id, "command_hash": command.command_hash,
                 "phase": "ACKNOWLEDGED" if wire else "UNKNOWN", "receipt": canonical_bytes(wire).decode() if wire else None,
                 "hash": digest(wire) if wire else None})
