"""Orders send boundary, using its existing lots, writer lease and raw journal."""

from datetime import timezone

from ati_shared_sdk.common.change_workers import notify_committed
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.models import OptionExecutionSpec, OptionOrderGroupCommand
from ati_shared_sdk.common.options.option_dispatch import OptionDispatchApproval, native_no_effect_snapshot_hash
from ati_shared_sdk.common.options.order_events import BrokerCorrelation, BrokerOrderStatusFact, client_order_reference
from src.orders.confirmed_option_exposure import check_confirmed_open_capacity, check_confirmed_open_funding

from .options_inbox import OptionEventInbox
from .options_leases import OptionWriterLeaseRepository
from .options_ownership import group_event, payload, project_ownership, rows
from .options_store import lock_account, row


class OptionGroupDispatchRepository:
    def __init__(self, sessions):
        self.sessions, self.leases = sessions, OptionWriterLeaseRepository(sessions)

    async def pending(self):
        return (await self.pending_page())[0]

    async def pending_page(self, *, after=None, as_of=None, account_keys=None):
        params, predicate = {}, ''
        if after is not None:
            params.update(after_time=after[0], after_id=after[1])
            predicate += ' AND (created_at,group_id)>(:after_time,:after_id)'
        if as_of is not None:
            params['as_of'] = as_of
            predicate += ' AND created_at<=:as_of'
        if account_keys is not None:
            if not account_keys:
                return [], None
            params.update({f'key_{i}': key for i, key in enumerate(sorted(account_keys))})
            predicate += ' AND account_key IN (' + ','.join(':'+key for key in params if key.startswith('key_')) + ')'
        async with self.sessions() as session:
            pending = await rows(session, """SELECT request,created_at,group_id FROM option_order_group WHERE
                (status IN ('PENDING','SENDING','SUBMISSION_UNKNOWN','CANCEL_PENDING') OR (
                    (status='CANCELED' OR (status IN ('PARTIALLY_FILLED','FILLED')
                        AND JSON_UNQUOTE(JSON_EXTRACT(request,'$.order_group.execution_target.broker'))='IBKR'
                        AND JSON_UNQUOTE(JSON_EXTRACT(request,'$.order_group.execution_target.environment'))='PAPER'))
                    AND created_at>=UTC_TIMESTAMP(6)-INTERVAL 1 DAY AND EXISTS (
                        SELECT 1 FROM broker_option_dispatch d
                        WHERE d.account_key=option_order_group.account_key AND d.group_id=option_order_group.group_id
                        AND d.phase IN ('UNKNOWN','ACKNOWLEDGED') AND d.prepared_native_payload IS NOT NULL)))
                AND admission_phase<>'ABORTED' AND dispatch_receipt IS NULL
                AND (status<>'PENDING' OR (
                    (action='OPEN' AND JSON_EXTRACT(request,'$.order_group.reservation_id') = 'null')
                    OR (action<>'OPEN' AND expires_at>UTC_TIMESTAMP(6))))
                """ + predicate + ' ORDER BY created_at,group_id LIMIT 100', params)
            cursor = (pending[-1]['created_at'], pending[-1]['group_id']) if len(pending) == 100 else None
            return [OptionOrderGroupCommand.model_validate(payload(item["request"])) for item in pending], cursor

    async def _current(self, session, command, owner, account):
        group, target = command.order_group, command.order_group.execution_target
        # Admission (including its new reservations) and all financial writes
        # project under this same lock. A close rechecks the exact current lot
        # allocations, slot and writer without replaying unrelated history on
        # both sides of the broker handoff.
        if group.action == 'OPEN' or account['ownership_sequence'] != account['account_sequence']:
            await project_ownership(session, target)
        state = await row(session, "SELECT * FROM option_order_group WHERE account_key=:key AND group_id=:id",
            {"key": account_key(target), "id": group.order_group_id})
        require(state is not None and state["payload_hash"] == command.payload_hash and payload(state["request"]) == command.model_dump(mode="json"),
                "DISPATCH_COMMAND_MISMATCH", "Runner command differs from the original Orders command.")
        require(not payload(state["progress_reasons"]), "ORDER_RECONCILIATION_REQUIRED", "Group facts need reconciliation.")
        if group.action == "OPEN":
            if group.reservation_id is None:
                repriced = await row(session, """SELECT group_id FROM option_reprice_request
                    WHERE account_key=:key AND successor_group_id=:id AND phase='REPLACED'""",
                    {"key": account_key(target), "id": group.order_group_id})
                if repriced is not None:
                    from .options_reprice import check_confirmed_remainder
                    await check_confirmed_remainder(session, command)
            require(state["open_round_key"] == digest([account_key(target), group.round_id]),
                    "ENTRY_COMMAND_MISMATCH", "Opening no longer owns its round.")
        else:
            require(state["active_close_key"] == group.protection_session_id,
                    "ACTIVE_CLOSE_EXISTS", "This group no longer owns the close slot.")
        if group.action != "OPEN" or group.reservation_id is not None:
            await self.leases.assert_writer(session, target, group.protection_session_id, group.guardian_epoch, owner=owner)
        now = (await self.leases._now(session)).replace(tzinfo=timezone.utc)
        require(now < utc_datetime(command.expires_at), "QUOTE_EXPIRED" if group.action == "OPEN" else "CLOSE_PERMIT_EXPIRED",
                "The exact order command expired.")
        for allocation in command.closing_lot_allocations:
            owned = await row(session, """SELECT a.contracts,a.consumed_contracts,a.released,l.open_contracts,l.closed_contracts,l.reserved_close_contracts
                FROM option_close_allocation a JOIN option_owned_lot l ON l.lot_id=a.lot_id
                WHERE a.group_id=:id AND a.lot_id=:lot AND a.leg_id=:leg""",
                {"id": group.order_group_id, "lot": allocation.lot_id, "leg": allocation.leg_id})
            require(owned is not None and int(owned["contracts"]) == allocation.contracts and int(owned["consumed_contracts"]) == 0 and not owned["released"]
                and int(owned["open_contracts"]) - int(owned["closed_contracts"]) >= int(owned["reserved_close_contracts"]) >= allocation.contracts,
                "CLOSE_QUANTITY_EXCEEDED", "Reserved closing quantities no longer match current owned lots.")
        return state, now

    async def begin(self, command, owner):
        async with self.sessions() as session:
            # Historical sends are recovered through Runner's read path only.
            account = await lock_account(session, command.order_group.execution_target)
            stored = await row(session, "SELECT status,payload_hash FROM option_order_group WHERE group_id=:id", {"id": command.order_group.order_group_id})
            require(stored is not None and stored["payload_hash"] == command.payload_hash, "DISPATCH_COMMAND_MISMATCH", "Command is not retained.")
            if stored["status"] in {"SENDING", "SUBMISSION_UNKNOWN"}:
                return False
            state, _ = await self._current(session, command, owner, account)
            require(state["status"] == "PENDING" and state["admission_phase"] == "PENDING", "DISPATCH_ALREADY_ATTEMPTED", "Only a pending group may begin a native attempt.")
            attempts = await row(session, "SELECT COUNT(*) AS n FROM option_order_group WHERE account_key=:key AND intent_id=:intent AND admission_phase='AUTHORIZED'",
                {"key": account_key(command.order_group.execution_target), "intent": command.order_group.intent_id})
            require((command.order_group.action == "OPEN" and command.order_group.reservation_id is None)
                    or attempts["n"] < payload(state["frozen_spec"])["order_policy"]["max_attempts"],
                    "MAX_ORDER_ATTEMPTS", "This intent exhausted its native attempt limit.")
            await session.execute("UPDATE option_order_group SET status='SENDING',admission_phase='AUTHORIZED',resource_version=resource_version+1,updated_at=UTC_TIMESTAMP(6) WHERE group_id=:id", {"id": state["group_id"]})
            state["resource_version"] += 1
            await group_event(session, state, "DISPATCH_STARTED", {"command_hash": command.payload_hash})
            return True

    async def authorize(self, command, details, permit):
        async with self.sessions() as session:
            account = await lock_account(session, command.order_group.execution_target)
            state, now = await self._current(session, command, details.close_authorization.guardian_instance_id, account)
            require(state["status"] == "SENDING" and state["admission_phase"] == "AUTHORIZED",
                    "DISPATCH_NOT_STARTED", "Orders has not authorized a native send for this group.")
            # The current reserved lots and the exact permit remain
            # authoritative at the native boundary.
            market = details.close_authorization.market or details.market_evidence
            require(market is not None and market.executable,
                    "EXIT_BLOCKED_PRICE", "Executable market evidence is required.")
            expiry = min(utc_datetime(command.expires_at), utc_datetime(permit.expires_at),
                utc_datetime(details.session.lease_expires_at))
            result = OptionDispatchApproval(command_hash=command.payload_hash,
                guardian_instance_id=details.close_authorization.guardian_instance_id, spec=details.spec, market=market,
                checked_at=utc_string(now), valid_until=utc_string(expiry))
            result.check(command, now)
            return result

    async def authorize_confirmed_open(self, command):
        group = command.order_group
        require(group.action == "OPEN" and group.reservation_id is None,
                "ORDER_AUTHORITY_INVALID", "Only a directly confirmed opening uses Orders dispatch authority.")
        async with self.sessions() as session:
            account = await lock_account(session, group.execution_target)
            # This group already occupies the journal. Check the current
            # account cap without charging the same opening a second time.
            await check_confirmed_open_capacity(session, group.execution_target, additional_risk=0)
            state, now = await self._current(session, command, None, account)
            require(state["status"] == "SENDING" and state["admission_phase"] == "AUTHORIZED",
                    "DISPATCH_NOT_STARTED", "Opening send has not started.")
            spec = OptionExecutionSpec.model_validate(payload(state["frozen_spec"]))
            funds_expiry = await check_confirmed_open_funding(session, spec, group, now, queued=True)
            result = OptionDispatchApproval(command_hash=command.payload_hash, guardian_instance_id="orders-confirmed-open",
                spec=spec, market=None, checked_at=utc_string(now),
                valid_until=utc_string(min(utc_datetime(command.expires_at), funds_expiry)))
            result.check(command, now)
            return result

    async def expire_not_started(self, command, *, no_effect_snapshot_hash=None):
        """An expired command needs an absent attempt or an exact Runner proof.

        The expired command cannot acquire another dispatch authorization.
        Retain this local fact; no synthetic native status or fill is emitted.
        """
        group = command.order_group
        async with self.sessions() as session:
            await lock_account(session, group.execution_target)
            state = await row(session, 'SELECT * FROM option_order_group WHERE group_id=:id FOR UPDATE',
                              {'id': group.order_group_id})
            require(state is not None and state['payload_hash'] == command.payload_hash,
                    'DISPATCH_COMMAND_MISMATCH', 'The retained dispatch command differs.')
            now = (await row(session, 'SELECT UTC_TIMESTAMP(6) AS now', {}))['now'].replace(tzinfo=timezone.utc)
            if now < utc_datetime(command.expires_at):
                return False
            require(state['status'] in {'SENDING','SUBMISSION_UNKNOWN'} and state['admission_phase']=='AUTHORIZED',
                    'DISPATCH_STATE_CHANGED', 'The dispatch is no longer unresolved.')
            from .options_unsent import require_no_native_effect
            await require_no_native_effect(session, state)
            # Recheck the durable Runner ledger under the same transaction;
            # NOT_FOUND is never enough for an unexpired in-flight request.
            native = await row(session, '''SELECT d.*,n.proof AS no_effect_proof,n.proof_hash AS no_effect_hash
                FROM broker_option_dispatch d LEFT JOIN broker_option_no_effect n
                ON n.account_key=d.account_key AND n.group_id=d.group_id
                WHERE d.account_key=:key AND d.group_id=:id FOR UPDATE''',
                               {'key':state['account_key'],'id':group.order_group_id})
            if native is not None:
                require(native['receipt_payload'] is None and native['no_effect_proof'] is not None
                        and no_effect_snapshot_hash is not None
                        and native_no_effect_snapshot_hash(native) == no_effect_snapshot_hash,
                        'ORDER_MAY_HAVE_BEEN_SENT', 'A retained Runner attempt requires an exact no-effect proof.')
            else:
                require(no_effect_snapshot_hash is None, 'ORDER_MAY_HAVE_BEEN_SENT',
                        'The validated Runner attempt disappeared before recovery.')
            state['resource_version'] += 1
            await session.execute("UPDATE option_order_group SET status='PENDING',admission_phase='PENDING',resource_version=:version WHERE group_id=:id",
                                  {'version':state['resource_version'],'id':group.order_group_id})
            await group_event(session, state, 'EXPIRED_BEFORE_NATIVE_ATTEMPT',
                              {'command_hash':command.payload_hash,'expires_at':command.expires_at})
            return True

    async def finish(self, command, receipt=None):
        group, target = command.order_group, command.order_group.execution_target
        native = receipt.check(command) if receipt is not None else None
        async with self.sessions() as session:
            account = await lock_account(session, target)
            state = await row(session, "SELECT * FROM option_order_group WHERE group_id=:id AND account_key=:key",
                {"id": group.order_group_id, "key": account_key(target)})
            require(state is not None and state["payload_hash"] == command.payload_hash, "DISPATCH_COMMAND_MISMATCH", "Dispatch outcome changed its command.")
            wire = receipt.model_dump(mode="json") if receipt is not None else None
            if state["dispatch_receipt"] is not None:
                if receipt is not None:
                    require(state["dispatch_receipt_hash"] == digest(wire), "DISPATCH_RECEIPT_INVALID", "Another native outcome is already retained.")
                return
            if wire is None:
                if state["status"] == "SENDING":
                    await session.execute("UPDATE option_order_group SET status='SUBMISSION_UNKNOWN',resource_version=resource_version+1,updated_at=UTC_TIMESTAMP(6) WHERE group_id=:id", {"id": group.order_group_id})
                    state["resource_version"] += 1
                    await group_event(session, state, "DISPATCH_UNRESOLVED", {"command_hash": command.payload_hash})
                return
            await session.execute("UPDATE option_order_group SET dispatch_receipt=:receipt,dispatch_receipt_hash=:hash WHERE group_id=:id",
                {"id": group.order_group_id, "receipt": canonical_bytes(wire).decode(), "hash": digest(wire)})
            if native.status == "SUBMISSION_UNKNOWN":
                await session.execute("UPDATE option_order_group SET status='SUBMISSION_UNKNOWN',resource_version=resource_version+1 WHERE group_id=:id", {"id": group.order_group_id})
                state["resource_version"] += 1
                await group_event(session, state, "DISPATCH_UNRESOLVED", {"command_hash": command.payload_hash})
                return
            inbox = OptionEventInbox(self.sessions)
            raw = await inbox.receive_in_transaction(session, target, account, source="RUNNER_SUBMISSION_ACK",
                raw_payload=canonical_bytes(wire), native_event_id=group.command_id)
            # The parent acknowledgement supplies status, never financial fills.
            fact = BrokerOrderStatusFact(kind="STATUS", correlation=BrokerCorrelation(
                client_order_ref=client_order_reference(target, group.order_group_id), broker_order_id=None, broker_order_session_key=None),
                status=native.status, effective_at=native.observed_at)
            await inbox.stage_in_transaction(session, target, raw["receipt_id"], fact)
            retained = await inbox._receipt(session, target, raw["receipt_id"])
            result = await inbox._apply_component(session, target, account, retained, fact)
            await session.execute("""UPDATE option_order_raw_inbox SET processing_state='APPLIED',reason=NULL,
                result_ref=:result,applied_at=UTC_TIMESTAMP(6) WHERE receipt_id=:id""",
                {"id": raw["receipt_id"], "result": canonical_bytes(result).decode()})
            if native.rejection_reason:
                notify_committed(session, 'orders.options.state', state['account_key'])
