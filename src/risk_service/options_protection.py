"""Financial protection and owned-position exit state."""

from contextlib import asynccontextmanager
from asyncio import timeout, to_thread
from collections import Counter, OrderedDict
from hashlib import sha256
from copy import copy
import logging
from time import perf_counter
from datetime import timedelta, timezone
from uuid import uuid4
from pydantic import ValidationError
from ati_shared_sdk.common.change_workers import notify_committed

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, strict_json_loads, utc_datetime, utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.latency import exit_trace, mark, order_attempt, record
from ati_shared_sdk.common.options.exit_evaluator import ExitState, tighten_stop
from ati_shared_sdk.common.options.canonical import decimal_string, decimal_value
from ati_shared_sdk.common.options.models import ExecutionTarget, ProtectionSession
from ati_shared_sdk.common.options.orders_control import WriterLease
from ati_shared_sdk.common.options.protection import ProtectionCloseRequest, ProtectionDetails, ProtectionTighten, ProtectionOrdersEvidence, ProtectionEvaluation, ProtectionTerminalReceipt, ProtectionReplacementReceipt, reconcile_protection, evaluate_protection, require_terminal_flat
from ati_shared_sdk.common.options.protection import protection_quote_times
from ati_shared_sdk.common.options.protection import partial_user_close_pending
from ati_shared_sdk.common.options.residual import close_selection
from ati_shared_sdk.common.options.trail_mode import ProtectionTrailToggle, change_trail_mode
from ati_shared_sdk.common.options.profit_target_trail import ProfitTargetTrail, supports_profit_target_trail
from ati_shared_sdk.common.options.account_client import AccountEvidenceSnapshot
from ati_shared_sdk.common.options.market import OptionMarketEvidence
from ati_shared_sdk.common.options.close_authorization import build_close_authorization
from ati_shared_sdk.common.options.schedule import intraday_exit_day, ny_date, require_current_intraday_exit

from .exposure_repository import AccountScope
from .options_exit_session import EXIT_EXPIRY_SETTLEMENT_PENDING, EXIT_SESSION_EXPIRED, EXIT_SESSION_WAIT, require_exit_not_expired

EXIT_PRIORITY = {"RESIDUAL": 0, "ASSIGNMENT": 0, "GLOBAL_HALT": 0, "TIME": 1, "STOP": 2, "USER": 3, "TAKE_PROFIT": 4, 'PROFIT_STAGE':5}
URGENT_CLOSE_REASONS = frozenset({'STOP', 'TIME', 'GLOBAL_HALT'})
# Internal absence marker, never a snapshot or a wire value. None remains an
# explicit failed/unavailable Account observation and clears that source.
ACCOUNT_UNOBSERVED = object()
LOGGER = logging.getLogger(__name__)


def _close_orders_unresolved(details):
    state = details.session
    referenced = {state.active_close_group_id, details.close_cancel_group_id} - {None}
    if details.close_authorization is not None:
        referenced.add(details.close_authorization.command.order_group.order_group_id)
    orders = details.orders_evidence
    groups = [item for item in orders.groups if item.order_group.action != 'OPEN'] if orders is not None else []
    unresolved = set(orders.ownership.unresolved_order_refs) if orders is not None else set()
    terminal = {'FILLED', 'CANCELED', 'REJECTED', 'EXPIRED'}
    confirmed = {item.order_group.order_group_id for item in groups if item.order_group.status in terminal
                 and not item.progress_reasons and item.order_group.order_group_id not in unresolved}
    return not referenced.issubset(confirmed) or len(confirmed) != len(groups)


def _expired_exit_allows_price_revision(details):
    state = details.session
    return (EXIT_SESSION_EXPIRED in details.health_reasons
            and EXIT_EXPIRY_SETTLEMENT_PENDING not in details.health_reasons
            and state.status not in {'CLOSED', 'FLAT_PENDING_RECONCILE', 'RESIDUAL_EXPOSURE'}
            and any(leg.signed_contracts for leg in state.actual_legs) and not _close_orders_unresolved(details))


# Bound only the optional on-demand quote read. Journal replay and the final
# ownership/revision check still use the authoritative database transaction.
PROTECTION_OBSERVATIONS = frozenset({
    'GUARDIAN_LEASE_OBSERVED', 'PROTECTION_INPUTS_OBSERVED', 'PROTECTION_INPUTS_UNAVAILABLE',
    'PROTECTION_EVALUATED', 'OVERNIGHT_REVIEWED',
})


def working_close(details):
    """Find the current native close that still holds the round's close slot."""
    state, orders = details.session, details.orders_evidence
    group_id = getattr(state, 'active_close_group_id', None)
    if (state.status != 'EXIT_WORKING' or group_id is None or orders is None or not details.active_close_intent_id
            or getattr(details, 'close_cancel_group_id', None) is not None
            or EXIT_SESSION_EXPIRED in getattr(details, 'health_reasons', ())):
        return None
    return next((item for item in orders.groups if item.order_group.order_group_id == group_id
        and item.order_group.action == 'CLOSE' and item.order_group.status in {'ACKNOWLEDGED', 'PARTIALLY_FILLED'}
        and item.active_close and item.order_group.intent_id == details.active_close_intent_id
        and item.reprice_request is None and not item.progress_reasons
        and group_id not in orders.ownership.unresolved_order_refs), None)


def quote_rule_eligible(details):
    state = details.session
    if details.active_close_intent_id is None:
        return state.status == 'ARMED'
    if state.status not in {'EXIT_REQUESTED', 'EXIT_WORKING'} or details.close_reason != 'USER':
        return False
    orders = details.orders_evidence
    if (orders is None or orders.checkpoint != state.orders_checkpoint or 'DELIVERY_REVIEW' in details.health_reasons
            or any(g.progress_reasons or g.order_group.order_group_id in orders.ownership.unresolved_order_refs
                   or g.order_group.status in {'SENDING', 'SUBMISSION_UNKNOWN', 'CANCEL_PENDING'} for g in orders.groups)):
        return False
    owned = Counter()
    for lot in orders.lots:
        owned[lot.leg_id] += lot.signed_remaining_contracts
    if owned != Counter({leg.leg_id:leg.signed_contracts for leg in state.actual_legs}):
        return False
    if partial_user_close_pending(details):
        return True
    if not details.managed_leg_exits and working_close(details) is not None:
        return True
    # Selected-leg exits can protect only independently guarded owned legs.
    # Retain the normal short-cover protection when determining what this
    # request actually selects, including an unlimited quantity on one leg.
    policy = details.exit_policy_override or details.spec.exit_policy
    if not (details.selected_leg_ids and details.managed_leg_exits and policy.rule and policy.rule.mode in {'any', 'trailLeg'}):
        return False
    try:
        selected, quantity, _ = close_selection(details)
    except OptionDomainError:
        return False
    guarded = {price.leg_id for price in policy.rule.leg_prices}
    return any(leg.leg_id in guarded and abs(leg.signed_contracts) > (quantity if leg.leg_id == selected[0].leg_id else 0)
               for leg in state.actual_legs)


def partial_quote_progress(details):
    state = details.session
    return (details.active_close_intent_id, details.close_reason, details.requested_groups, details.selected_leg_ids,
            state.highwater_value, state.effective_stop_value, details.trailing_active, details.leg_stops,
            details.leg_targets, details.underlying_stop, details.trail_mode, details.profit_target_trail)


def protection_progress(details):
    state = details.session
    trail = (details.leg_stops, details.leg_targets, details.trail_mode.net_distance, state.effective_stop_value) if details.trail_mode is not None else None
    delayed = details.profit_target_trail
    return (state.status, state.actual_legs, state.active_close_group_id, details.active_close_intent_id,
            details.close_reason, details.requested_groups, trail, details.trail_activation_pending,
            (delayed.enabled, delayed.distance, delayed.stop) if delayed is not None else None)


def same_protection(before, after):
    state = after.session.model_copy(update={'resource_version': before.session.resource_version})
    return before == after.model_copy(update={'session': state})


def close_authority_projection(details):
    fields = {'session', 'spec', 'reservation_id', 'health_reasons', 'active_close_intent_id',
        'close_reason', 'requested_groups', 'close_authorization'}
    if details.close_authorization is None or details.close_authorization.market is None:
        fields.add('market_evidence')
    return ProtectionDetails.model_validate(details.model_dump(mode='json', include=fields))


def terminal_archive_clock(details, receipt, *, same_snapshot, now):
    checked = utc_datetime(receipt.checked_at)
    # The sealed receipt binds the exact post-release groups and lots under
    # the Orders lock. Newer facts from this round still fence archiving.
    sealed = (same_snapshot and (receipt.account is None or details.reservation_id is None)
              and not any(item.active_close for item in receipt.orders.groups))
    max_age = 15 if sealed else 5
    require(0 <= (now - checked).total_seconds() <= max_age,
            'TERMINAL_EVIDENCE_STALE', 'Terminal reconciliation must still be current.')
    if sealed and details.orders_evidence is not None:
        known = details.orders_evidence
        versions = {item.order_group.order_group_id: item.resource_version for item in receipt.orders.groups}
        require(all(versions.get(item.order_group.order_group_id, 0) >= item.resource_version for item in known.groups),
                'TERMINAL_EVIDENCE_CHANGED', 'Newer Orders facts require a new terminal receipt.')
    return checked if sealed else now


class OptionProtectionRepository:
    def __init__(self, exposure):
        self.exposure = exposure
        self.sessions = exposure.sessions
        self._validated = OrderedDict()

    def _remember(self, identity, payload_hash, payload, details):
        key = (identity, payload_hash, payload)
        self._validated[key] = details.model_copy(deep=True)
        self._validated.move_to_end(key)
        while len(self._validated) > 32:
            self._validated.popitem(last=False)

    async def _now(self, session):
        return (await self.exposure._row(session, "SELECT UTC_TIMESTAMP(6) AS now", {}))["now"].replace(tzinfo=timezone.utc)

    async def _read(self, session, identity, target=None, *, closed_archive=False, timing=None):
        row = await self.exposure._row(session, "SELECT * FROM option_protection_session WHERE session_id=:id", {"id": identity})
        if timing is not None:
            timing['payload_read_at'] = perf_counter()
        if row is None:
            raise OptionDomainError("PROTECTION_NOT_FOUND", "Protection session does not exist.", status=404)
        # Only identical retained bytes reuse structural validation. Every
        # read still goes to the database; current writer/freshness checks are
        # separate. Detached copies prevent mutation of cached nested lists.
        cached = None if closed_archive else self._validated.get((identity, row['payload_hash'], row['payload']))
        data = None
        if cached is None:
            data = strict_json_loads(row["payload"])
            require(digest(data) == row["payload_hash"], "PROTECTION_STATE_CONFLICT", "Stored protection state changed.")
        omitted=[]
        if closed_archive:
            retained=ProtectionSession.model_validate(data.get('session'))
            require(retained.status=='CLOSED' and data.get('terminal_receipt') is not None
                and not any(leg.signed_contracts for leg in retained.actual_legs),
                'PROTECTION_ARCHIVE_REQUIRED','Active or unverified protection cannot use historical archive validation.')
            # The mutable observation cache is not the closure proof. Keep
            # original storage/hash intact and expose its omission explicitly.
            # The immutable terminal receipt retains its own Account evidence
            # and still verifies all original financial/flat reconciliation.
            if data.get('account_evidence') is not None:
                omitted=['account_evidence']
                data=dict(data,account_evidence=None)
        try:
            result = cached.model_copy(deep=True) if cached is not None else await to_thread(ProtectionDetails.model_validate,
                data,context={'closed_archive_financial_evidence':True} if closed_archive else None)
        except ValidationError as exc:
            first=exc.errors(include_input=False,include_url=False)[0]
            path='/'+ '/'.join(str(part) for part in first['loc'])
            raise OptionDomainError('PROTECTION_EVIDENCE_INVALID',
                'Retained protection validation failed at '+path+': '+first['msg'][:180],path=path,status=409) from exc
        state = result.session
        require((row["account_key"], row["round_id"], row["resource_version"], row["status"], row["session_id"]) ==
                (account_key(state.execution_target), state.round_id, state.resource_version, state.status, state.protection_session_id)
                and result.spec.execution_target == state.execution_target
                and content_hash("OptionExecutionSpec", result.spec.model_dump(mode="json")) == state.plan_hash,
                "PROTECTION_STATE_CONFLICT", "Stored protection identity or frozen plan changed.")
        if target is not None:
            require(state.execution_target == target, "EXECUTION_TARGET_CHANGED", "Protection belongs to another execution context.")
        if cached is None and not closed_archive:
            self._remember(identity, row['payload_hash'], row['payload'], result)
        return (result,row['payload_hash'],omitted) if closed_archive else result

    async def _save(self, session, details, kind, *, create=False):
        started = perf_counter()
        timing = None
        if details.active_close_intent_id and kind in {'REQUEST_CLOSE', 'RESIDUAL_EXIT_REQUESTED',
                'LATE_EXPOSURE_RESTORED', 'PROTECTION_EXIT_TRIGGERED', 'CLOSE_PERMIT_ISSUED', 'CLOSE_REPLACEMENT_AUTHORIZED'}:
            price = kind in {'CLOSE_PERMIT_ISSUED', 'CLOSE_REPLACEMENT_AUTHORIZED'}
            point = 'EXIT_PRICE_AUTHORIZED' if price else 'EXIT_TRIGGER'
            trace = exit_trace(details.active_close_intent_id)
            timestamp = mark()
            facts = {'lane': 'EXIT', 'outcome': 'PRICED' if price else details.close_reason,
                     'environment': details.session.execution_target.environment}
            if price:
                command = details.close_authorization.command
                facts['attempt_id'] = order_attempt(command.order_group.order_group_id)
                quotes = details.close_authorization.market.quotes if details.close_authorization.market else []
                if quotes:
                    facts['quote_age_ms'] = max(int((utc_datetime(timestamp['observed_at']) - utc_datetime(quote.as_of))
                                                    .total_seconds() * 1000) for quote in quotes)
            timing = {'trace_id': trace, 'point': point, **timestamp, **facts}
            after_commit = getattr(session, 'after_commit', None)
            if after_commit is not None:
                after_commit(lambda: record(LOGGER, trace, point, timestamp, **facts))
        # Validation is pure, but large immutable proofs can occupy the event
        # loop for hundreds of milliseconds. Keep current authority reads and
        # lease heartbeats responsive; all DB writes and fences stay here.
        details = await to_thread(ProtectionDetails.model_validate, details.model_dump(mode="json"))
        validated = perf_counter()
        state = details.session
        wire = details.model_dump(mode='json')
        encoded = canonical_bytes(wire)
        params = dict(id=state.protection_session_id, key=account_key(state.execution_target), round=state.round_id,
            version=state.resource_version, status=state.status, payload=encoded.decode(),
            hash=sha256(encoded).hexdigest())
        serialized = perf_counter()
        if create:
            await session.execute("""INSERT INTO option_protection_session
                (session_id,account_key,round_id,resource_version,status,payload,payload_hash,updated_at)
                VALUES (:id,:key,:round,:version,:status,:payload,:hash,UTC_TIMESTAMP(6))""", params)
        else:
            await session.execute("""UPDATE option_protection_session SET resource_version=:version,status=:status,
                payload=:payload,payload_hash=:hash,updated_at=UTC_TIMESTAMP(6) WHERE session_id=:id""", params)
        # A rolled-back write cannot hit this entry: _read also compares the
        # exact database bytes and hash, not just a version or identity.
        self._remember(params['id'], params['hash'], params['payload'], details)
        written = perf_counter()
        if kind not in PROTECTION_OBSERVATIONS:
            event = {"session_id": params["id"], "resource_version": params["version"], "state": wire}
            if timing is not None:
                event['latency_sample'] = timing
            await self.exposure._event(session, params["key"], params["id"], kind,
                event)
        if kind in {'CLOSE_PERMIT_ISSUED', 'CLOSE_REPLACEMENT_AUTHORIZED'}:
            LOGGER.warning('Option close persistence timing kind=%s validation_ms=%s encoding_ms=%s write_ms=%s event_ms=%s bytes=%s',
                kind, int((validated-started)*1000), int((serialized-validated)*1000),
                int((written-serialized)*1000), int((perf_counter()-written)*1000), len(encoded))
        # Ordinary lease keepalives are writes, not new financial inputs.
        # Do not turn them into periodic downstream projection reads.
        if kind != 'GUARDIAN_LEASE_OBSERVED':
            notify_committed(session, 'risk.options.state', params['key'])
        if kind not in PROTECTION_OBSERVATIONS:
            notify_committed(session, 'risk.options.progress', params['key'])
        if kind in {'TIGHTEN', 'REQUEST_CLOSE', 'REQUEST_CLOSE_CANCEL', 'TRAIL_MODE_CHANGED', 'OVERNIGHT_APPROVED', 'HOLDING_REVISED',
                    'LATE_EXPOSURE_RESTORED', 'RESIDUAL_EXIT_REQUESTED','PARTIAL_CLOSE_COMPLETED'}:
            notify_committed(session, 'risk.options.command', params['key'])
        if kind in {'CLOSE_PERMIT_ISSUED', 'CLOSE_REPLACEMENT_AUTHORIZED'}:
            notify_committed(session, 'risk.options.authority', params['key'])
        if kind in {'PROTECTION_CLOSED', 'OVERNIGHT_APPROVED', 'OVERNIGHT_REVOKED', 'HOLDING_REVISED',
                    'CLOSE_PERMIT_ISSUED', 'CLOSE_REPLACEMENT_AUTHORIZED'}:
            notify_committed(session, 'risk.options.schedule', params['key'])
        return details

    @staticmethod
    def _change(details, **updates):
        # Preserve unchanged validated evidence children. Changed fields and
        # envelope invariants are validated below; _save additionally performs
        # full serialized validation before any durable write.
        payload = {name: getattr(details, name) for name in type(details).model_fields}
        session_updates = updates.pop("session", {})
        payload.update(updates)
        payload['session'] = details.session.model_dump(mode='json')
        payload["session"].update(session_updates)
        payload["session"]["resource_version"] += 1
        return ProtectionDetails.model_validate(payload)

    async def _command(self, target, command_id, operation, body, apply):
        key, hashed = account_key(target), digest(body)
        async with self.sessions() as session:
            await self.exposure._lock(session, key)
            previous = await self.exposure._row(session, """SELECT * FROM option_protection_command
                WHERE account_key=:key AND command_id=:command""", {"key": key, "command": command_id})
            if previous:
                require((previous["operation"], previous["request_hash"]) == (operation, hashed),
                        "IDEMPOTENCY_CONFLICT", "Protection command already has different contents.")
                result = strict_json_loads(previous["receipt"])
                require(digest(result) == previous["receipt_hash"], "PROTECTION_STATE_CONFLICT", "Protection receipt changed.")
                return result
            result = await apply(session)
            await session.execute("""INSERT INTO option_protection_command
                (account_key,command_id,operation,request_hash,request_payload,receipt_hash,receipt,created_at)
                VALUES (:key,:command,:operation,:request_hash,:request_payload,:receipt_hash,:receipt,UTC_TIMESTAMP(6))""",
                dict(key=key, command=command_id, operation=operation, request_hash=hashed,
                     request_payload=canonical_bytes(body).decode(),
                     receipt_hash=digest(result), receipt=canonical_bytes(result).decode()))
            return result

    @staticmethod
    def session_id(target, round_id):
        return "protection-" + digest([account_key(target), round_id])

    async def track_confirmed_open(self, request, orders, lease):
        scope, spec = request.scope(), request.spec
        target = scope.context
        require(orders.query == scope and lease.execution_target == target
                and lease.protection_session_id == scope.protection_session_id,
                'PROTECTION_SCOPE_CONFLICT', 'Tracking requires the same Orders session and writer.')
        async with self.sessions() as session:
            await session.execute("""INSERT INTO account_exposure_budget (account_key,broker,environment,account_id)
                VALUES (:key,:broker,:environment,:account)
                ON DUPLICATE KEY UPDATE account_key=account_key""",
                dict(key=account_key(target), broker=target.broker, environment=target.environment, account=target.account_id))
            await self.exposure._lock(session, account_key(target))
            try:
                existing = await self._read(session, scope.protection_session_id, target)
            except OptionDomainError as exc:
                if exc.code != 'PROTECTION_NOT_FOUND':
                    raise
            else:
                require(existing.spec == spec and existing.reservation_id is None,
                        'PROTECTION_SCOPE_CONFLICT', 'The tracking session belongs to another opening.')
                return existing
            now = await self._now(session)
            require(now < utc_datetime(lease.expires_at), 'WRITER_FENCED', 'Tracking needs a current closing writer.')
            details = ProtectionDetails(session=ProtectionSession(protection_session_id=scope.protection_session_id,
                round_id=request.order_id, plan_hash=scope.plan_hash, execution_target=target, status="PREPARED",
                actual_legs=[], effective_stop_value=spec.exit_policy.initial_stop_value, highwater_value=None,
                guardian_owner=lease.guardian_instance_id, guardian_epoch=lease.guardian_epoch,
                lease_expires_at=lease.expires_at, active_close_group_id=None, orders_checkpoint=orders.checkpoint,
                account_checkpoint='ACCOUNT_OBSERVATION_PENDING', resource_version=1), spec=spec, reservation_id=None,
                health_reasons=["PROTECTION_INPUTS_REQUIRED"], active_close_intent_id=None,
                close_reason=None, requested_groups=None, trail_activation_pending=request.trail_stop_enabled,
                profit_target_trail=ProfitTargetTrail(enabled=True, profile=request.profit_target_trail_profile)
                if request.profit_target_trail_enabled else None)
            result = await self._save(session, details, "PROTECTION_TRACKING_STARTED", create=True)
            notify_committed(session, 'risk.options.command', account_key(target))
            return result

    async def get(self, identity, target, *, timing=None):
        async with self.sessions() as session:
            return await self._read(session, identity, target, timing=timing)

    async def close_authority(self, identity, target, *, read_id=None):
        # Read the current database boundary on every call. A matching SHA of
        # the *actual stored bytes* can reuse their earlier complete validation;
        # it cannot turn a previous version or a changed payload into authority.
        # Avoid transferring/copying large historical proofs in the quote's
        # critical path. Unknown or noncanonical bytes take the full read below.
        started = perf_counter()
        metadata_done = fallback_started = projection_started = None
        fallback = {}
        cache = 'unchecked'
        try:
            async with self.sessions() as session:
                row = await self.exposure._row(session, """SELECT session_id,account_key,round_id,
                    resource_version,status,payload_hash,SHA2(payload,256) AS wire_hash
                    FROM option_protection_session WHERE session_id=:id""", {'id': identity})
            metadata_done = perf_counter()
            if row is None:
                raise OptionDomainError('PROTECTION_NOT_FOUND', 'Protection session does not exist.', status=404)
            cache = 'hash_mismatch'
            details = None
            if row.get('wire_hash') == row['payload_hash']:
                cache = 'miss'
                for (cached_id, hashed, _), validated in self._validated.items():
                    if (cached_id, hashed) != (identity, row['payload_hash']):
                        continue
                    cache = 'hit'
                    state = validated.session
                    require((row['account_key'], row['round_id'], row['resource_version'], row['status'], row['session_id']) ==
                        (account_key(state.execution_target), state.round_id, state.resource_version, state.status, state.protection_session_id),
                        'PROTECTION_STATE_CONFLICT', 'Stored protection identity changed.')
                    require(state.execution_target == target, 'EXECUTION_TARGET_CHANGED',
                        'Protection belongs to another execution context.')
                    details = validated
                    break
            if details is None:
                fallback_started = perf_counter()
                details = await self.get(identity, target, timing=fallback)
            projection_started = perf_counter()
            return close_authority_projection(details)
        finally:
            end = perf_counter()
            if end - started > .3:
                # Only a generated trace ID and an opaque session fingerprint enter this log.
                safe_id = read_id if isinstance(read_id, str) and len(read_id) == 32 and all(
                    char in '0123456789abcdef' for char in read_id) else '-'
                fetched = fallback.get('payload_read_at')
                LOGGER.warning('Option close authority server timing read=%s session_ref=%s cache=%s '
                    'total_ms=%d metadata_db_ms=%d fallback_db_ms=%d fallback_verify_ms=%d projection_ms=%d', safe_id,
                    sha256(identity.encode()).hexdigest()[:16], cache, (end-started)*1000,
                    ((metadata_done or end)-started)*1000,
                    ((fetched or end)-fallback_started)*1000 if fallback_started is not None else 0,
                    ((projection_started or end)-fetched)*1000 if fetched is not None else 0,
                    (end-projection_started)*1000 if projection_started is not None else 0)

    async def closed_archive(self, identity, target):
        from ati_shared_sdk.common.options.protection import ClosedProtectionArchive
        async with self.sessions() as session:
            details,source_hash,omitted=await self._read(session,identity,target,closed_archive=True)
        return ClosedProtectionArchive.model_validate(dict(details=details.model_dump(mode='json'),
            retained_payload_hash=source_hash,omitted_observation_fields=omitted),
            context={'closed_archive_financial_evidence':True})

    async def set_trail(self, identity, request):
        request = ProtectionTrailToggle.model_validate(request.model_dump(mode='json'))

        async def apply(session):
            details = await self._read(session, identity, request.context)
            state = details.session
            require(details.trail_revision == request.expected_revision, 'TRAIL_REVISION_CHANGED',
                    'The current Trail Stop mode changed. Read the latest protection before retrying.')
            require(state.status not in {'CLOSED', 'FLAT_PENDING_RECONCILE'}, 'TRAIL_HOLDING_UNAVAILABLE',
                    'A closed position has no trailing rule to change.')
            active = bool(details.trail_mode and details.trail_mode.enabled)
            delayed = details.profit_target_trail
            delayed_enabled = bool(delayed and delayed.enabled)
            enabled = delayed_enabled if request.kind == 'AFTER_PROFIT_TARGET' else active or details.trail_activation_pending
            if request.enabled == enabled:
                return details.model_dump(mode='json')
            if EXIT_EXPIRY_SETTLEMENT_PENDING in details.health_reasons and not _close_orders_unresolved(details):
                raise OptionDomainError(EXIT_EXPIRY_SETTLEMENT_PENDING, 'Wait for the broker to settle the expired position.')
            require(_expired_exit_allows_price_revision(details) or not (
                details.active_close_intent_id or details.close_cancel_group_id
                or state.status in {'EXIT_REQUESTED', 'EXIT_WORKING'} or _close_orders_unresolved(details)),
                'TRAIL_EXIT_IN_PROGRESS', 'Wait for the active exit and its broker receipts before changing trailing protection.')
            require(not details.recovery and not details.residual_exit and state.status != 'RESIDUAL_EXPOSURE'
                    and EXIT_EXPIRY_SETTLEMENT_PENDING not in details.health_reasons,
                    'TRAIL_PROTECTION_PENDING', 'Protection is being reconciled.')
            policy = details.exit_policy_override or details.spec.exit_policy
            if request.enabled:
                require(not {EXIT_SESSION_EXPIRED, EXIT_EXPIRY_SETTLEMENT_PENDING}.intersection(details.health_reasons)
                        and await self._now(session) < utc_datetime(details.effective_due_at or policy.due_at),
                        'TRAIL_EXIT_DEADLINE_REACHED', 'The exit deadline has passed.')
            if request.kind == 'AFTER_PROFIT_TARGET':
                if request.enabled:
                    require(not active and not details.trail_activation_pending and not details.managed_leg_exits
                            and supports_profit_target_trail(policy), 'PROFIT_TARGET_TRAIL_UNAVAILABLE',
                            'After-target trailing requires a fixed take-profit and no other trailing rule.')
                    require(state.status in {'PREPARED', 'ARMED'}, 'TRAIL_PROTECTION_PENDING',
                            'Protection is not available for a rule change.')
                changes = dict(profit_target_trail=ProfitTargetTrail(enabled=request.enabled,
                    stop=delayed.stop if delayed else None, profile=delayed.profile if delayed else None), trailing_active=False)
                if request.enabled:
                    changes.update(trail_mode=None, leg_targets={})
            else:
                require(not request.enabled or not delayed_enabled, 'PROFIT_TARGET_TRAIL_UNAVAILABLE',
                        'Turn off after-target trailing before enabling Trail Stop.')
                changes = change_trail_mode(details, enabled=False, quotes=()) if not request.enabled and active else {}
                changes.update(trail_activation_pending=request.enabled)
            changes.update(trail_revision=details.trail_revision + 1)
            return (await self._save(session, self._change(details, **changes), 'TRAIL_MODE_CHANGED')).model_dump(mode='json')

        body = {'session_id': identity, 'request': request.model_dump(mode='json')}
        result = await self._command(request.context, request.command_id, 'TRAIL_MODE_CHANGED', body, apply)
        return ProtectionDetails.model_validate(result)

    async def change(self, identity, request):
        model = ProtectionTighten if isinstance(request, ProtectionTighten) else ProtectionCloseRequest
        request = model.model_validate(request.model_dump(mode="json"))
        operation = ("REVISE_PRICES" if request.price_revision else "TIGHTEN") if model is ProtectionTighten else "REQUEST_CLOSE"
        async def apply(session):
            details = await self._read(session, identity, request.context)
            state = details.session
            require(state.status != "CLOSED", "PROTECTION_CLOSED", "Closed protection cannot be changed.")
            user_revision = model is ProtectionTighten and request.price_revision and request.reason == 'USER' and (
                details.spec.confirmation.manual_override_reason == 'USER_FIXED_PER_LEG_LIMIT_PRICES')
            if model is ProtectionTighten and (request.price_revision or request.exit_policy is not None):
                armed = (state.status == 'ARMED' and not details.active_close_intent_id
                         and (not request.price_revision or not _close_orders_unresolved(details)))
                require(not details.recovery and not details.residual_exit
                    and EXIT_EXPIRY_SETTLEMENT_PENDING not in details.health_reasons and (
                    armed or request.price_revision and request.reason == 'USER' and _expired_exit_allows_price_revision(details)),
                    'EXIT_AMENDMENT_UNAVAILABLE', 'Amendment requires a held position without a working exit.')
            # A close is a persistent reduction intent, not an order derived
            # from a stale price/quantity. Guardian resolves the current lots
            # and limit price separately. Lease/quote callbacks must not make
            # every user close impossible between read and submit.
            require((state.resource_version == request.expected_version if model is ProtectionTighten
                     else request.expected_version <= state.resource_version),
                    "VERSION_CONFLICT", "Protection version changed.")
            if model is ProtectionTighten:
                delayed = details.profit_target_trail
                keep_delayed = bool(delayed and delayed.enabled)
                require(not request.rule_revision or (user_revision and request.exit_policy is not None),
                        'EXIT_RULE_INVALID', 'A rule change requires an explicit direct user revision.')
                if request.exit_policy is not None:
                    from ati_shared_sdk.common.options.exit_evaluator import amend_exit_policy
                    previous = details.exit_policy_override or details.spec.exit_policy
                    checkpoint = ExitState(decimal_value(state.effective_stop_value),
                        decimal_value(state.highwater_value) if state.highwater_value else None, details.trailing_active,
                        {key: decimal_value(value) for key, value in details.leg_stops.items()},
                        decimal_value(details.underlying_stop) if details.underlying_stop else None,
                        {key: decimal_value(value) for key, value in details.leg_targets.items()})
                    if request.price_revision:
                        from ati_shared_sdk.common.options.exit_evaluator import revise_exit_prices
                        policy = revise_exit_prices(details.spec.exit_policy, previous, request.exit_policy, checkpoint,
                            user_revision=user_revision, rule_revision=request.rule_revision)
                    else:
                        policy = amend_exit_policy(previous, request.exit_policy, checkpoint)
                    require(not keep_delayed or supports_profit_target_trail(policy), 'PROFIT_TARGET_TRAIL_UNAVAILABLE',
                            '止盈后追踪需要固定止盈。切换到其他退出规则前，请先关闭止盈后追踪。')
                    require(policy.initial_stop_value == request.new_stop_value, 'EXIT_RULE_INVALID', 'Amended stop differs from the submitted stop.')
                    details = self._change(details, exit_policy_override=policy.model_dump(mode='json'),
                        leg_stops={leg.leg_id: leg.stop for leg in policy.rule.leg_prices} if policy.rule else details.leg_stops,
                        underlying_stop=policy.rule.underlying_stop if policy.rule and policy.rule.mode == 'trailSpot' else details.underlying_stop)
                require(not request.price_revision or request.exit_policy is not None,
                        'EXIT_RULE_REQUIRED', 'Explicit price revision requires the complete exit policy.')
                if request.price_revision:
                    # A carry approval is bound to the exact reviewed exit policy.
                    # Restoring a wider fixed stop must not retain that old approval.
                    approval = details.overnight_approval
                    updates = dict(overnight_review=None)
                    if approval and not approval.get('revoked'):
                        updates.update(overnight_approval={**approval, 'revoked': True, 'revoke_reason': 'EXIT_PRICE_REVISION'},
                            effective_due_at=approval['default_due_at'])
                    details = self._change(details, **updates)
                stop = (decimal_value(request.new_stop_value) if request.price_revision else
                        tighten_stop(ExitState(decimal_value(state.effective_stop_value)), request.new_stop_value).effective_stop)
                checkpoints = dict(session={"effective_stop_value": decimal_string(stop)})
                if keep_delayed and delayed.stop is not None:
                    # A price edit can tighten the established trail while its
                    # peak, fixed distance and quote chronology are retained.
                    stop = max(stop, decimal_value(state.effective_stop_value), decimal_value(delayed.stop))
                    checkpoints['session']['effective_stop_value'] = decimal_string(stop)
                    checkpoints['profit_target_trail'] = delayed.model_copy(update={'stop': decimal_string(stop)})
                if user_revision:
                    if not (keep_delayed and delayed.distance is not None):
                        checkpoints['session']['highwater_value'] = None
                        checkpoints.update(leg_targets={}, trailing_active=False)
                    if details.trail_mode is not None or details.trail_activation_pending:
                        checkpoints.update(trail_mode=None, trail_activation_pending=False,
                                           trail_revision=details.trail_revision + 1)
                    if delayed is not None and not keep_delayed:
                        checkpoints.update(profit_target_trail=None, trail_revision=details.trail_revision + 1)
                details = self._change(details, **checkpoints)
            else:
                require(request.requested_groups is None or request.requested_groups <= details.spec.groups,
                        "PROTECTION_REQUEST_INVALID", "Close request exceeds the confirmed groups.")
                exit_day = intraday_exit_day(details)
                requested_at = utc_datetime(request.requested_at) if request.requested_at is not None else None
                renewed = False
                if request.reason == 'USER' and exit_day is not None and requested_at is not None and exit_day < ny_date(requested_at):
                    now = await self._now(session)
                    renewed = ny_date(requested_at) == ny_date(now) and requested_at <= now + timedelta(seconds=5)
                if request.selected_leg_ids:
                    require(not (details.profit_target_trail and details.profit_target_trail.enabled),
                            'PROFIT_TARGET_TRAIL_UNAVAILABLE', 'Turn off after-target trailing before closing one leg.')
                    policy=details.exit_policy_override or details.spec.exit_policy
                    require(policy.rule is not None and policy.rule.mode in {'any','trailLeg'},
                        'SELECTED_CLOSE_RULE_UNSUPPORTED','Selected exits require per-leg guards.')
                    require(state.resource_version==request.expected_version,'VERSION_CONFLICT','Selected exits need the current protection version.')
                    require(details.active_close_intent_id is None or request.retry_selected_close and details.selected_leg_ids==request.selected_leg_ids,
                        'ACTIVE_CLOSE_EXISTS','Wait for the current close receipt or explicitly retry this rejected stage.')
                    require(set(request.selected_leg_ids)<={leg.leg_id for leg in details.spec.legs},
                        'CONTRACT_SCOPE_MISMATCH','Selected exit must retain a fixed leg.')
                    details=self._change(details,selected_leg_ids=request.selected_leg_ids,managed_leg_exits=True,selected_close_retry=request.retry_selected_close)
                elif details.selected_leg_ids:
                    details=self._change(details,selected_leg_ids=None)
                # The accepted intent survives retries, competing triggers and owner changes.
                # It grants no dispatch permission or authority to invent owned quantities.
                reason = request.reason if details.close_reason is None or EXIT_PRIORITY[request.reason] < EXIT_PRIORITY[details.close_reason] else details.close_reason
                if renewed and reason in {'TIME', 'STOP'}:
                    reason = 'USER'
                requested = None if details.active_close_intent_id and (details.requested_groups is None or request.requested_groups is None) else max(details.requested_groups or 0, request.requested_groups or 0) or None
                health = set(details.health_reasons) | {'EXIT_RECONCILIATION_REQUIRED'}
                if renewed:
                    health -= EXIT_SESSION_WAIT | {EXIT_SESSION_EXPIRED}
                details = self._change(details, active_close_intent_id=details.active_close_intent_id or "close-" + str(uuid4()),
                    close_reason=reason, requested_groups=requested,
                    intraday_close_requested_at=request.requested_at if renewed else details.intraday_close_requested_at,
                    session={"status": "EXIT_REQUESTED" if state.active_close_group_id is None else state.status},
                    health_reasons=sorted(health))
            return (await self._save(session, details, operation)).model_dump(mode="json")
        result = await self._command(request.context, request.command_id, operation,
                                     {"session_id": identity, "request": request.model_dump(mode="json")}, apply)
        return ProtectionDetails.model_validate(result)

    async def request_close_cancel(self, identity, group_id, request):
        async def apply(session):
            details = await self._read(session, identity, request.context)
            current = next((item for item in details.orders_evidence.groups
                if item.order_group.order_group_id == group_id), None) if details.orders_evidence else None
            authority = details.close_authorization
            require(current is not None and current.order_group.action == 'CLOSE'
                    and current.order_group.status in {'ACKNOWLEDGED','SUBMITTED','WORKING','PARTIALLY_FILLED'}
                    and details.session.active_close_group_id == group_id and authority is not None
                    and authority.command.order_group.order_group_id == group_id and not details.residual_exit,
                    'CLOSE_CONTROL_UNAVAILABLE', 'Only the current working close can be canceled.')
            require(request.expected_version == current.resource_version, 'VERSION_CONFLICT', 'The broker order has changed.')
            result = await self._save(session, self._change(details, close_cancel_group_id=group_id), 'REQUEST_CLOSE_CANCEL')
            return result.model_dump(mode='json')

        body = dict(session_id=identity, group_id=group_id, request=request.model_dump(mode='json'))
        result = await self._command(request.context, request.command_id, 'REQUEST_CLOSE_CANCEL', body, apply)
        return ProtectionDetails.model_validate(result)

    async def revise_holding(self, identity, request, read_calendar):
        from ati_shared_sdk.common.options.market_calendar import OptionMarketCalendarQuery
        from ati_shared_sdk.common.options.models import OptionExitPolicy

        async def apply(session):
            details = await self._read(session, identity, request.context)
            state, spec = details.session, details.spec
            policy = details.exit_policy_override or spec.exit_policy
            previous = details.effective_due_at or policy.due_at
            require(request.expected_version <= state.resource_version and request.expected_due_at == previous,
                'VERSION_CONFLICT','同一持仓的退出计划已更新。')
            evidence = details.orders_evidence
            terminal = {'FILLED','CANCELED','REJECTED','EXPIRED'}
            require(state.status == 'ARMED' and any(leg.signed_contracts for leg in state.actual_legs)
                and not details.close_reason and not details.active_close_intent_id and not state.active_close_group_id
                and not details.recovery and not details.residual_exit and evidence is not None
                and evidence.ownership.complete and not evidence.ownership.unresolved_order_refs
                and bool(evidence.groups) and all(item.order_group.status in terminal and not item.progress_reasons
                    for item in evidence.groups),
                'HOLDING_REVISION_UNAVAILABLE','须有已核实且没有活动订单或退出请求的持仓。')
            now = await self._now(session)
            require(now < utc_datetime(previous),'HOLDING_REVISION_UNAVAILABLE','原退出截止已到达。')
            expiry = min(leg.contract.expiry for leg in spec.legs)
            chosen = utc_datetime(request.due_at) if request.due_at else None
            today = ny_date(now)
            day = ny_date(chosen) if chosen else expiry if request.mode == 'MULTI_DAY' else today
            require(today <= day <= expiry and (day > today) == (request.mode == 'MULTI_DAY'),
                'HOLDING_WINDOW_INVALID','持有方式须匹配计划退出日与最早合约到期日。')
            schedule = spec.entry_policy.schedule
            buffers = {} if schedule is None else dict(close_buffer_seconds=schedule.close_buffer_minutes*60,
                broker_buffer_seconds=schedule.close_buffer_minutes*60)
            query = OptionMarketCalendarQuery(context=state.execution_target,legs=spec.legs,bindings=spec.bindings,
                trade_date=day,**buffers)
            try:
                async with timeout(4):
                    calendar = await read_calendar(query)
            except TimeoutError as error:
                raise OptionDomainError('HOLDING_CALENDAR_UNAVAILABLE','原生退出日历暂不可用。') from error
            now = await self._now(session)
            require(calendar.query == query and not calendar.reason_codes and calendar.due_at
                and utc_datetime(calendar.calendar['observed_at']) <= now < utc_datetime(calendar.expires_at),
                'HOLDING_CALENDAR_UNAVAILABLE','需要当前且合约范围一致的原生退出日历。')
            native_due = utc_datetime(calendar.due_at)
            due = chosen if chosen is not None else native_due
            require(now < utc_datetime(previous) and now < due <= native_due
                and all(utc_datetime(item['session_open_at']) < due for item in calendar.calendar['sessions']),
                'HOLDING_WINDOW_INVALID','计划退出时间必须在原生可执行时段内，而且原退出尚未触发。')
            overnight = 'HOLD_TO_DEADLINE' if day > today else 'DENY'
            revised = OptionExitPolicy.model_validate({**policy.model_dump(mode='json'),
                'due_at':utc_string(due),'overnight':overnight})
            saved = await self._save(session,self._change(details,exit_policy_override=revised,
                effective_due_at=revised.due_at,overnight_review=None,overnight_approval=None),'HOLDING_REVISED')
            return saved.model_dump(mode='json')

        body = dict(session_id=identity,request=request.model_dump(mode='json'))
        result = await self._command(request.context,request.command_id,'HOLDING_REVISED',body,apply)
        return ProtectionDetails.model_validate(result)

    async def retain_overnight_review(self, observed, report):
        from .options_overnight import inventory_hash, exit_hash
        async with self.sessions() as session:
            await self.exposure._lock(session, account_key(observed.session.execution_target))
            details = await self._read(session, observed.session.protection_session_id, observed.session.execution_target)
            require(details.session.status == 'ARMED' and not details.active_close_intent_id
                and inventory_hash(details) == report['inventory_hash'] and exit_hash(details) == report['exit_policy_hash'],
                'OVERNIGHT_REVIEW_CHANGED', 'Holding or protection changed while computing stress.')
            updates = dict(overnight_review=report)
            approval = details.overnight_approval
            if approval and not approval.get('revoked') and approval['from_day'] == report['from_day']:
                if report['allowed']:
                    updates['overnight_approval'] = {**approval, 'last_checked_at':report.get('checked_at',
                        approval.get('last_checked_at', approval['approved_at']))}
                else:
                    updates.update(overnight_approval={**approval,'revoked':True,'revoke_reason':'OVERNIGHT_STRESS_BUDGET_EXCEEDED'}, effective_due_at=approval['default_due_at'])
            revoked = updates.get('overnight_approval', {}).get('revoked')
            return await self._save(session, self._change(details, **updates), 'OVERNIGHT_REVOKED' if revoked else 'OVERNIGHT_REVIEWED')

    async def revoke_overnight(self, identity, target, reason):
        async with self.sessions() as session:
            await self.exposure._lock(session, account_key(target))
            details = await self._read(session, identity, target)
            approval = details.overnight_approval
            if not approval or approval.get('revoked'): return details
            return await self._save(session,self._change(details,
                overnight_approval={**approval,'revoked':True,'revoke_reason':reason},
                effective_due_at=approval['default_due_at']), 'OVERNIGHT_REVOKED')

    async def approve_overnight(self, identity, request):
        from .options_overnight import inventory_hash, exit_hash
        async def apply(session):
            details = await self._read(session, identity, request.context)
            report = details.overnight_review
            now = await self._now(session)
            require(report is not None and report['review_hash'] == request.review_hash and report['allowed']
                and now < utc_datetime(report['expires_at']) and details.session.status == 'ARMED'
                and not details.active_close_intent_id and request.expected_version <= details.session.resource_version
                and inventory_hash(details) == report['inventory_hash'] and exit_hash(details) == report['exit_policy_hash'],
                'OVERNIGHT_REVIEW_CHANGED', 'Approve a current successful review of this exact holding and exit policy.')
            require(details.account_evidence is not None and details.account_evidence.complete, 'ACCOUNT_EVIDENCE_UNAVAILABLE', 'Carry needs fresh account reconciliation.')
            details.account_evidence.require_fresh(now)
            approval = {**report, 'approved': True, 'approved_at': utc_string(now),
                'last_checked_at':report.get('checked_at', utc_string(now)), 'command_id': request.command_id}
            return (await self._save(session, self._change(details, overnight_approval=approval,
                effective_due_at=report['approved_due_at']), 'OVERNIGHT_APPROVED')).model_dump(mode='json')
        result = await self._command(request.context, request.command_id, 'OVERNIGHT_APPROVE',
            {'session_id': identity, 'request': request.model_dump(mode='json')}, apply)
        return ProtectionDetails.model_validate(result)

    async def record_lease(self, lease: WriterLease):
        lease = WriterLease.model_validate(lease.model_dump(mode="json"))
        async with self.sessions() as session:
            await self.exposure._lock(session, account_key(lease.execution_target))
            details = await self._read(session, lease.protection_session_id, lease.execution_target)
            state = details.session
            require(state.status != "CLOSED" and utc_datetime(lease.expires_at) > await self._now(session),
                    "WRITER_LEASE_EXPIRED", "Protection needs a live Orders writer lease.")
            require(lease.guardian_epoch >= state.guardian_epoch and
                    (lease.guardian_epoch != state.guardian_epoch or state.guardian_owner in {None, lease.guardian_instance_id}),
                    "WRITER_FENCED", "A previous Guardian cannot restore its authority.")
            require(lease.guardian_epoch != state.guardian_epoch or state.lease_expires_at is None or
                    utc_datetime(lease.expires_at) >= utc_datetime(state.lease_expires_at), "WRITER_FENCED", "Lease receipt is stale.")
            same_writer = (state.guardian_owner, state.guardian_epoch) == (lease.guardian_instance_id, lease.guardian_epoch)
            changed_owner = state.guardian_owner is not None and not same_writer
            reasons = set(details.health_reasons) - {"GUARDIAN_LEASE_REQUIRED"}
            if changed_owner:
                reasons.add("RECOVERY_RECONCILIATION_REQUIRED")
            if same_writer and reasons == set(details.health_reasons):
                # A renewal by the same writer extends its lease without
                # invalidating a price edit for the unchanged protection.
                if state.lease_expires_at is not None and utc_datetime(state.lease_expires_at) == utc_datetime(lease.expires_at):
                    return details
                details = details.model_copy(update={'session':state.model_copy(update={'lease_expires_at':lease.expires_at})})
            else:
                details = self._change(details, session=dict(guardian_owner=lease.guardian_instance_id,
                    guardian_epoch=lease.guardian_epoch, lease_expires_at=lease.expires_at,
                    status="RECOVERING" if changed_owner else state.status), health_reasons=sorted(reasons))
            return await self._save(session, details, 'GUARDIAN_LEASE_OBSERVED' if same_writer else 'GUARDIAN_WRITER_CHANGED')

    async def recovery_targets(self, *, after="", limit=100):
        async with self.sessions() as session:
            result = await session.execute("""SELECT s.account_key,s.session_id,s.payload,s.payload_hash
                FROM option_protection_session s JOIN
                (SELECT account_key,MIN(session_id) AS session_id FROM option_protection_session
                 WHERE account_key>:after GROUP BY account_key ORDER BY account_key LIMIT :limit) targets
                ON targets.account_key=s.account_key AND targets.session_id=s.session_id
                ORDER BY s.account_key""", {"after": after, "limit": limit})
            targets = []
            for saved in result.mappings().all():
                data = strict_json_loads(saved['payload'])
                require(digest(data) == saved['payload_hash'], 'PROTECTION_STATE_CONFLICT', 'Stored protection state changed.')
                state = data['session']
                target = ExecutionTarget.model_validate(state['execution_target'])
                require(account_key(target) == saved['account_key'] and state['protection_session_id'] == saved['session_id'],
                        'PROTECTION_STATE_CONFLICT', 'Stored recovery account identity changed.')
                # Discovery does not reuse old Account evidence as authority.
                # Its schema may predate the current validator. Orders supplies
                # fresh recovery notices; every actual state change still uses
                # _read() and validates the full protection and account proof.
                targets.append((saved['account_key'], target))
            return targets

    async def restore_exposure(self, notice, orders, lease):
        from .options_protection_recovery import restore_exposure
        return await restore_exposure(self, notice, orders, lease)

    async def activate_recovery(self, notice, *, owner, epoch):
        async with self.sessions() as session:
            await self.exposure._lock(session, account_key(notice.context))
            details = await self._read(session, notice.protection_session_id, notice.context)
            await self._writer(session, details, owner, epoch)
            require(details.recovery is not None and details.recovery.recovery_id == notice.recovery_id
                    and details.active_close_intent_id == notice.close_intent_id,
                    "RECOVERY_SCOPE_CONFLICT", "Orders activated another recovery intent.")
            return await self._save(session, self._change(details, recovery=notice.model_dump(mode="json")), "RECOVERY_ACTIVATED")

    async def active(self, *, after="", limit=100, account_keys=None):
        params, predicate = {'after': after, 'limit': limit}, ''
        if account_keys is not None:
            if not account_keys:
                return []
            params.update({f'key_{i}': key for i, key in enumerate(sorted(account_keys))})
            predicate = ' AND account_key IN (' + ','.join(':'+key for key in params if key.startswith('key_')) + ')'
        async with self.sessions() as session:
            result = await session.execute("""SELECT session_id FROM option_protection_session
                WHERE status<>'CLOSED' AND session_id>:after""" + predicate + ' ORDER BY session_id LIMIT :limit', params)
            return [await self._read(session, row["session_id"]) for row in result.mappings().all()]

    async def _writer(self, session, details, owner, epoch):
        state = details.session
        require(state.guardian_owner == owner and state.guardian_epoch == epoch and state.lease_expires_at is not None
                and utc_datetime(state.lease_expires_at) > await self._now(session),
                "WRITER_FENCED", "Only the current Guardian may advance protection evidence.")
        require(state.status != "CLOSED", "PROTECTION_CLOSED", "A closed session needs an explicit lifecycle recovery.")

    async def _merge_inputs(self, session, details, orders, account):
        orders = ProtectionOrdersEvidence.model_validate(orders.model_dump(mode="json"))
        account_observed = account is not ACCOUNT_UNOBSERVED
        if account_observed:
            account = AccountEvidenceSnapshot.model_validate(account.model_dump(mode="json")) if account is not None else None
        require(orders.query.protection_session_id == details.session.protection_session_id
                and orders.query.context == details.session.execution_target,
                "PROTECTION_SCOPE_CONFLICT", "Exit inputs belong to another session.")
        if not account_observed:
            # Merge independent source observations under the same lock.
            # The reducer below still checks the retained original clocks,
            # completeness and ownership; omission grants no new authority.
            account = details.account_evidence
        previous = details.orders_evidence
        if previous is not None:
            versions = {item.order_group.order_group_id: item.resource_version for item in orders.groups}
            require(orders.financial_sequence >= previous.financial_sequence and orders.raw_sequence >= previous.raw_sequence
                    and utc_datetime(orders.ownership.as_of) >= utc_datetime(previous.ownership.as_of)
                    and all(versions.get(item.order_group.order_group_id, 0) >= item.resource_version for item in previous.groups),
                    "PROTECTION_EVIDENCE_STALE", "An older Orders observation cannot replace protection facts.")
        if account is not None and details.account_evidence is not None:
            require(account.account_sequence >= details.account_evidence.account_sequence,
                    "PROTECTION_EVIDENCE_STALE", "Account evidence cannot move backwards.")
        updates, reasons = reconcile_protection(details, orders, account, now=await self._now(session))
        waiting = EXIT_SESSION_WAIT | {EXIT_SESSION_EXPIRED} if details.active_close_intent_id else set()
        if EXIT_EXPIRY_SETTLEMENT_PENDING in details.health_reasons and {
                leg['leg_id']: leg['signed_contracts'] for leg in updates['actual_legs']} == {
                leg.leg_id: leg.signed_contracts for leg in details.session.actual_legs}:
            waiting.add(EXIT_EXPIRY_SETTLEMENT_PENDING)
        reasons = sorted(set(reasons) | (waiting & set(details.health_reasons)))
        updates.update(orders_checkpoint=orders.checkpoint,
            account_checkpoint=account.checkpoint if account is not None else details.session.account_checkpoint)
        result = self._change(details, session=updates, health_reasons=reasons,
                              orders_evidence=orders, account_evidence=account)
        return result

    async def record_inputs(self, orders, account, *, owner, epoch):
        orders = ProtectionOrdersEvidence.model_validate(orders.model_dump(mode="json"))
        account_observed = account is not ACCOUNT_UNOBSERVED
        if account_observed:
            account = AccountEvidenceSnapshot.model_validate(account.model_dump(mode="json")) if account is not None else None
        query = orders.query
        async with self.sessions() as session:
            await self.exposure._lock(session, account_key(query.context))
            details = await self._read(session, query.protection_session_id, query.context)
            await self._writer(session, details, owner, epoch)
            result = await self._merge_inputs(session, details, orders, account)
            if same_protection(details, result):
                return details
            if protection_progress(details) != protection_progress(result):
                notify_committed(session, 'risk.options.progress', account_key(query.context))
            return await self._save(session, result, "PROTECTION_INPUTS_OBSERVED")

    async def input_failure(self, identity, target, *, owner, epoch, reason):
        async with self.sessions() as session:
            await self.exposure._lock(session, account_key(target))
            details = await self._read(session, identity, target)
            await self._writer(session, details, owner, epoch)
            price_only = reason in {'QUOTE_EXPIRED', 'QUOTE_MISSING', 'MARKET_DATA_UNAVAILABLE', 'OPTION_STREAM_UNAVAILABLE'}
            exit_window_reason = reason in EXIT_SESSION_WAIT or reason in {EXIT_SESSION_EXPIRED, EXIT_EXPIRY_SETTLEMENT_PENDING}
            wait_only = exit_window_reason or reason == 'CLOSE_PERMIT_EXPIRED'
            price_blocked = details.active_close_intent_id is not None and (price_only or reason in {
                "EXIT_BLOCKED_PRICE", "PRICE_POLICY_EXCEEDED", "ZERO_NET_PRICE_UNSUPPORTED"})
            reasons = set(details.health_reasons + [reason])
            if exit_window_reason:
                reasons.difference_update(EXIT_SESSION_WAIT - {reason})
            if price_blocked:
                # Price availability is a health flag, not loss of the known
                # inventory, exit intent or active closing-order state.
                reasons.add("EXIT_BLOCKED_PRICE")
            status = details.session.status if wait_only or price_only or price_blocked else 'RECOVERING'
            if sorted(reasons) == sorted(details.health_reasons) and status == details.session.status:
                # Repeated source failures do not create a new financial fact.
                # Keep the original receipt/version and avoid flooding SSE and
                # the shared account journal with unchanged health flags.
                return details
            result = self._change(details, session={} if wait_only or price_only or price_blocked else {"status": "RECOVERING"},
                health_reasons=sorted(reasons))
            if exit_window_reason:
                notify_committed(session, 'risk.options.progress', account_key(target))
            return await self._save(session, result, "PROTECTION_INPUTS_UNAVAILABLE")

    async def clear_exit_session_wait(self, identity, target, *, owner, epoch):
        async with self.sessions() as session:
            await self.exposure._lock(session, account_key(target))
            details = await self._read(session, identity, target)
            await self._writer(session, details, owner, epoch)
            if EXIT_SESSION_WAIT.intersection(details.health_reasons):
                details = await self._save(session, self._change(details,
                    health_reasons=sorted(set(details.health_reasons) - EXIT_SESSION_WAIT)),
                    'PROTECTION_INPUTS_OBSERVED')
                notify_committed(session, 'risk.options.progress', account_key(target))
            return details

    async def retire_expired_unsent(self, proof):
        from ati_shared_sdk.common.options.cancel import OptionUnsentCancellation
        proof=OptionUnsentCancellation.model_validate(proof.model_dump(mode='json'))
        command=proof.original
        group,target=command.order_group,command.order_group.execution_target
        require(target.environment=='PAPER' and group.action=='OPEN' and proof.issuer=='risk'
            and utc_datetime(proof.canceled_at)>=utc_datetime(command.expires_at),
            'UNSENT_CANCELLATION_INVALID','Only an Orders-proven expired PAPER opening can release its unused claim.')
        async with self.sessions() as session:
            await self.exposure._lock(session,account_key(target))
            details=await self._read(session,group.protection_session_id,target)
            if details.session.status=='CLOSED':
                require(details.never_sent_cancellation==proof,'UNSENT_CANCELLATION_INVALID','The retained retirement must match.')
                return details
            require(details.entry_authorization is not None and details.entry_authorization.command==command
                and not any(leg.signed_contracts for leg in details.session.actual_legs)
                and details.close_authorization is None and details.session.active_close_group_id is None
                and details.replacement_receipt is None and details.recovery is None
                and (details.orders_evidence is None or not details.orders_evidence.opening_fills and not details.orders_evidence.lots),
                'EXPOSURE_UNRESOLVED','A traded or replaced round requires terminal native reconciliation.')
            @asynccontextmanager
            async def bound_session():
                yield session
            exposure=copy(self.exposure);exposure.sessions=bound_session
            scope=AccountScope(broker=target.broker,environment=target.environment,account_id=target.account_id)
            reservation=await exposure.get(scope,details.reservation_id)
            require(reservation is not None and reservation['owner_domain']=='OPTIONS' and reservation['owner_id']==group.round_id,
                'RESERVATION_SCOPE_CONFLICT','The unused claim must belong to the original round.')
            await exposure.release(scope,details.reservation_id,expected_version=reservation['resource_version'],
                orders_evidence_ref=proof.command_hash,confirmed_no_exposure=True,
                terminal_evidence=proof.model_dump(mode='json'))
            result=self._change(details,session=dict(status='CLOSED',active_close_group_id=None,
                actual_legs=[dict(leg_id=leg.leg_id,signed_contracts=0) for leg in details.spec.legs]),
                health_reasons=[],active_close_intent_id=None,requested_groups=None,close_authorization=None,
                close_reason='CANCELED_BEFORE_NATIVE_ATTEMPT',never_sent_cancellation=proof.model_dump(mode='json'))
            return await self._save(session,result,'PROTECTION_CLOSED')

    async def finalize(self, receipt, orders, account, *, owner, epoch):
        same_orders, same_account = orders is receipt.orders, account is receipt.account
        receipt = ProtectionTerminalReceipt.model_validate(receipt.model_dump(mode="json"))
        orders = receipt.orders if same_orders else ProtectionOrdersEvidence.model_validate(orders.model_dump(mode="json"))
        account = receipt.account if same_account else AccountEvidenceSnapshot.model_validate(account.model_dump(mode="json"))
        query, target = receipt.request.query, receipt.request.query.context
        async with self.sessions() as session:
            await self.exposure._lock(session, account_key(target))
            details = await self._read(session, query.protection_session_id, target)
            if details.session.status == "CLOSED":
                require(details.terminal_receipt is not None, "TERMINAL_EVIDENCE_INVALID", "Closed protection has no terminal receipt.")
                return details
            await self._writer(session, details, owner, epoch)
            state = details.session
            require((receipt.request.guardian_instance_id, receipt.request.guardian_epoch) == (owner, epoch)
                    and (query.basket_id, query.round_id, query.plan_hash) == (details.spec.basket_id, state.round_id, state.plan_hash)
                    and orders.query == query, "TERMINAL_SCOPE_CONFLICT", "Terminal proof differs from the protected round or writer.")
            now = await self._now(session)
            evidence_at = terminal_archive_clock(details, receipt, same_snapshot=same_orders and same_account, now=now)
            unaccepted = receipt.request.unaccepted_command
            if unaccepted is not None:
                require(details.entry_authorization is not None and details.entry_authorization.command == unaccepted
                        and not any(leg.signed_contracts for leg in state.actual_legs),
                        "TERMINAL_SCOPE_CONFLICT", "No-intake release must bind the exact prepared opening and a flat session.")
            require_terminal_flat(orders, account, now=evidence_at, allow_unaccepted=unaccepted is not None)
            require(not any(item.active_close for item in orders.groups)
                    and orders.financial_sequence == receipt.orders.financial_sequence and orders.raw_sequence == receipt.orders.raw_sequence
                    and {item.order_group.order_group_id for item in orders.groups} == {item.group_id for item in receipt.terminal_groups},
                    "TERMINAL_EVIDENCE_CHANGED", "Orders must retain the same terminal facts and release every closing slot.")
            if details.reservation_id is not None:
                @asynccontextmanager
                async def bound_session():
                    yield session
                exposure = copy(self.exposure)
                exposure.sessions = bound_session
                scope = AccountScope(broker=target.broker, environment=target.environment, account_id=target.account_id)
                reservation = await exposure.get(scope, details.reservation_id)
                require(reservation is not None and reservation["owner_domain"] == "OPTIONS" and reservation["owner_id"] == state.round_id,
                        "RESERVATION_SCOPE_CONFLICT", "Release must belong to this exact option round.")
                await exposure.release(scope, details.reservation_id, expected_version=reservation["resource_version"],
                    orders_evidence_ref=receipt.receipt_hash, confirmed_no_exposure=True)
            result = self._change(details, session=dict(status="CLOSED", active_close_group_id=None,
                actual_legs=[dict(leg_id=leg.leg_id, signed_contracts=0) for leg in details.spec.legs],
                orders_checkpoint=orders.checkpoint,
                account_checkpoint=account.checkpoint if account is not None else state.account_checkpoint), health_reasons=[],
                active_close_intent_id=None, requested_groups=None, close_authorization=None,
                orders_evidence=orders.model_dump(mode="json"),
                account_evidence=account.model_dump(mode="json") if account is not None else None,
                terminal_receipt=receipt.model_dump(mode="json"),
                close_reason="CANCELED_BEFORE_OPEN" if not orders.lots and not orders.opening_fills else details.close_reason)
            result = await self._save(session, result, "PROTECTION_CLOSED")
            if details.recovery is not None:
                remaining = await self.exposure._row(session, """SELECT session_id FROM option_protection_session
                    WHERE account_key=:key AND status<>'CLOSED' AND JSON_EXTRACT(payload,'$.recovery') IS NOT NULL LIMIT 1""",
                    {"key": account_key(target)})
                if remaining is None:
                    await session.execute("UPDATE account_exposure_budget SET option_recovery_required=0 WHERE account_key=:key",
                        {"key": account_key(target)})
            return result

    async def evaluate(self, identity, target, *, owner, epoch, market=None, time_only=False, underlying=None, observation_only=False,
                       armed_only=False, expiry_due_at=None):
        market = OptionMarketEvidence.model_validate(market.model_dump(mode="json")) if market is not None else None
        async with self.sessions() as session:
            budget = await self.exposure._lock(session, account_key(target))
            details = await self._read(session, identity, target)
            await self._writer(session, details, owner, epoch)
            if armed_only and not quote_rule_eligible(details):
                return details
            now = await self._now(session)
            if details.reservation_id is None and not any(leg.signed_contracts for leg in details.session.actual_legs):
                return details
            global_halt = bool(budget["global_halt"]) and details.reservation_id is not None
            if details.overnight_approval:
                from .options_overnight import carry_revocation_reason
                approval = details.overnight_approval
                revoke_reason = carry_revocation_reason(details, now)
                if revoke_reason:
                    details = await self._save(session, self._change(details, effective_due_at=approval['default_due_at'],
                        overnight_approval={**approval,'revoked':True,'revoke_reason':revoke_reason}), 'OVERNIGHT_REVOKED')
            configured_due = utc_datetime(details.effective_due_at or details.spec.exit_policy.due_at)
            expiry_due = utc_datetime(expiry_due_at) if expiry_due_at is not None else configured_due
            due = min(expiry_due, configured_due)
            if time_only and now < due and not global_halt:
                return details
            evaluation_scope = details if due == configured_due else details.model_copy(update={'effective_due_at':utc_string(due)})
            if (not time_only and details.close_reason == 'USER' and not details.managed_leg_exits
                    and working_close(details) is not None):
                # A working manual limit still leaves owned contracts exposed.
                # Evaluate their rules while retaining the committed exit intent.
                evaluation_scope = evaluation_scope.model_copy(update={'close_reason': None})
            decision, value, premium, reasons = evaluate_protection(evaluation_scope, market, now=now, global_halt=global_halt,
                underlying=underlying, observation_only=observation_only)
            partial_quote = armed_only and details.active_close_intent_id is not None
            if partial_quote and value is None and decision.reason not in {'DUE_AT', 'GLOBAL_HALT'}:
                return details
            reason = {"DUE_AT": "TIME", "MANUAL_CLOSE": "USER"}.get(decision.reason, decision.reason)
            payload = details.model_dump(mode="json")
            updates = dict(effective_stop_value=decimal_string(decision.state.effective_stop),
                highwater_value=decimal_string(decision.state.highwater) if decision.state.highwater is not None else None)
            if decision.action in {"CLOSE", "REDUCE_RESIDUAL"}:
                payload["active_close_intent_id"] = details.active_close_intent_id or "close-" + str(uuid4())
                if details.close_reason is None or EXIT_PRIORITY[reason] < EXIT_PRIORITY[details.close_reason]:
                    payload["close_reason"] = reason
                if reason=='PROFIT_STAGE' and payload['close_reason']=='PROFIT_STAGE':
                    payload['requested_groups']=(details.exit_policy_override or details.spec.exit_policy).profit_gate.stage_close_groups
                    payload['profit_stage_intent_id']=payload['active_close_intent_id']
                elif reason != "USER" and payload["close_reason"] == reason:
                    payload["requested_groups"] = None
                    payload["selected_leg_ids"] = None
                # Persist the trigger; actual quantities/UNKNOWN and active Orders
                # close slots still control whether a legal order can be sent.
                if details.session.active_close_group_id is None and details.session.status not in {"RECOVERING", "RESIDUAL_EXPOSURE", "FLAT_PENDING_RECONCILE"}:
                    updates["status"] = "EXIT_REQUESTED"
            old_reasons = set(details.last_evaluation.quality_reasons) if details.last_evaluation else set()
            health = set(details.health_reasons) - old_reasons - {"MARKET_EVALUATION_REQUIRED"}
            if value is not None:
                health -= {'QUOTE_EXPIRED', 'QUOTE_MISSING', 'MARKET_DATA_UNAVAILABLE', 'OPTION_STREAM_UNAVAILABLE',
                           'TRAIL_QUOTE_OUT_OF_ORDER'}
            health.update(reasons)
            if payload["active_close_intent_id"] and value is None:
                health.add("EXIT_BLOCKED_PRICE")
            elif value is not None:
                health.discard("EXIT_BLOCKED_PRICE")
            evaluation = ProtectionEvaluation(evaluated_at=utc_string(now), action=decision.action, reason=decision.reason,
                liquidation_value=value, entry_signed_premium=premium, market_snapshot_hash=market.snapshot_hash if market else None,
                orders_checkpoint=details.session.orders_checkpoint, account_checkpoint=details.session.account_checkpoint,
                quality_reasons=reasons, input_mode='OWNED_FILL_OBSERVATION' if observation_only else None)
            trail = details.trail_mode
            priced_quote_times = protection_quote_times(details, market.quotes if market is not None and value is not None else ())
            if trail is not None and value is not None:
                trail = trail.observed(market.quotes)
            trail_updates = dict(trail_mode=trail, trailing_active=decision.state.trailing_active,
                leg_stops={key: decimal_string(value) for key, value in decision.state.leg_stops.items()},
                leg_targets={key: decimal_string(value) for key, value in decision.state.leg_targets.items()})
            if decision.state.profit_target_trail is not None:
                trail_updates['profit_target_trail'] = decision.state.profit_target_trail
            if (details.trail_activation_pending and value is not None and decision.action == 'HOLD'
                    and not payload['active_close_intent_id'] and not details.residual_exit):
                checkpoint = details.model_copy(update={**trail_updates, 'session':details.session.model_copy(update=updates)})
                try:
                    anchored = change_trail_mode(checkpoint, enabled=True, quotes=market.quotes, net_value=value)
                except OptionDomainError as exc:
                    if exc.code not in {'TRAIL_LEVEL_CROSSED', 'TRAIL_LEVELS_UNAVAILABLE', 'TRAIL_QUOTE_UNAVAILABLE'}:
                        raise
                    health.add(exc.code)
                else:
                    anchored.pop('trail_revision', None)
                    trail_updates.update(anchored, trail_activation_pending=False)
            result = self._change(details, session=updates, health_reasons=sorted(health),
                active_close_intent_id=payload["active_close_intent_id"], close_reason=payload["close_reason"],
                requested_groups=payload["requested_groups"], selected_leg_ids=payload.get("selected_leg_ids"),
                profit_stage_intent_id=payload.get('profit_stage_intent_id'),
                underlying_stop=decimal_string(decision.state.underlying_stop) if decision.state.underlying_stop is not None else None,
                underlying_evidence=underlying.model_dump(mode='json') if underlying else None,
                market_evidence=market.model_dump(mode="json") if market else None, last_evaluation=evaluation.model_dump(mode="json"),
                priced_quote_times=priced_quote_times,
                **trail_updates)
            if (partial_quote and partial_quote_progress(details) == partial_quote_progress(result)
                    and details.priced_quote_times == result.priced_quote_times):
                return details
            if details.last_evaluation is not None and same_protection(details, result.model_copy(update={
                'last_evaluation': evaluation.model_copy(update={'evaluated_at': details.last_evaluation.evaluated_at}),
            })):
                return details
            exit_changed = result.active_close_intent_id is not None and (
                result.active_close_intent_id, result.close_reason, result.requested_groups, result.selected_leg_ids
            ) != (details.active_close_intent_id, details.close_reason, details.requested_groups, details.selected_leg_ids)
            if exit_changed:
                return await self._save(session, result, 'PROTECTION_EXIT_TRIGGERED')
            if protection_progress(details) != protection_progress(result):
                notify_committed(session, 'risk.options.progress', account_key(target))
            return await self._save(session, result, "PROTECTION_EVALUATED")

    async def retire_unaccepted_close(self, proof, *, owner, epoch):
        from ati_shared_sdk.common.options.unaccepted_close import UnacceptedCloseProof
        proof = UnacceptedCloseProof.model_validate(proof.model_dump(mode='json'))
        group = proof.original.order_group
        async with self.sessions() as session:
            await self.exposure._lock(session, account_key(group.execution_target))
            details = await self._read(session, group.protection_session_id, group.execution_target)
            await self._writer(session, details, owner, epoch)
            require(details.close_authorization is not None and details.close_authorization.command == proof.original,
                'CLOSE_PERMIT_MISMATCH', 'Only this retained expired authorization can retire.')
            require(details.orders_evidence is not None
                and all(item.order_group.order_group_id != group.order_group_id
                    and item.order_group.status in {'FILLED','CANCELED','REJECTED','EXPIRED'}
                    for item in details.orders_evidence.groups),
                'ORDER_RECONCILIATION_REQUIRED', 'All previous admitted groups must be terminal.')
            return await self._save(session, self._change(details, close_authorization=None,
                unaccepted_close_proof=proof.model_dump(mode='json')), 'UNACCEPTED_CLOSE_RETIRED')

    async def authorize_close(self, identity, target, *, owner, epoch, market=None, inputs=None):
        async with self.sessions() as session:
            await self.exposure._lock(session, account_key(target))
            details = await self._read(session, identity, target)
            await self._writer(session, details, owner, epoch)
            # Retain the exact command across retries/restarts. An expired or
            # unknown command requires Orders reconciliation, never a new ID.
            if details.close_authorization is not None:
                require_exit_not_expired(details)
                require_current_intraday_exit(details, await self._now(session))
                return details.close_authorization
            if inputs is not None:
                details = await self._merge_inputs(session, details, *inputs)
            now = await self._now(session)
            require_exit_not_expired(details)
            require_current_intraday_exit(details, now)
            authorization = build_close_authorization(details, now=now,
                group_id="group-" + str(uuid4()), command_id="command-" + str(uuid4()), permit_id="permit-" + str(uuid4()),
                market_override=market)
            priced_quote_times = protection_quote_times(details, (market or details.market_evidence).quotes)
            await self._save(session, self._change(details, close_authorization=authorization.model_dump(mode="json"),
                priced_quote_times=priced_quote_times), "CLOSE_PERMIT_ISSUED")
            return authorization

    async def complete_partial_close(self,receipt,released,*,owner,epoch):
        from ati_shared_sdk.common.options.protection import completed_partial_reduction
        receipt=ProtectionReplacementReceipt.model_validate(receipt.model_dump(mode='json'))
        query=receipt.request.query
        async with self.sessions() as session:
            await self.exposure._lock(session,account_key(query.context))
            details=await self._read(session,query.protection_session_id,query.context)
            await self._writer(session,details,owner,epoch)
            updates=completed_partial_reduction(details,receipt,released,now=await self._now(session))
            if updates is None:return details
            result=self._change(details,**updates)
            return await self._save(session,result,'PARTIAL_CLOSE_COMPLETED')

    async def begin_residual(self, identity, target, *, owner, epoch):
        async with self.sessions() as session:
            await self.exposure._lock(session, account_key(target))
            details = await self._read(session, identity, target)
            await self._writer(session, details, owner, epoch)
            if details.residual_exit:
                return details
            require(details.session.status != "CLOSED", "PROTECTION_CLOSED", "A closed session requires explicit recovery.")
            result = self._change(details, residual_exit=True, requested_groups=None,
                active_close_intent_id=details.active_close_intent_id or "close-" + str(uuid4()),
                close_reason=details.close_reason or "RESIDUAL")
            return await self._save(session, result, "RESIDUAL_EXIT_REQUESTED")

    async def authorize_replacement(self, receipt, *, owner, epoch, market=None, inputs=None):
        receipt = ProtectionReplacementReceipt.model_validate(receipt.model_dump(mode="json"))
        query = receipt.request.query
        async with self.sessions() as session:
            await self.exposure._lock(session, account_key(query.context))
            details = await self._read(session, query.protection_session_id, query.context)
            await self._writer(session, details, owner, epoch)
            require(details.close_cancel_group_id is None, 'CLOSE_CANCEL_PENDING', 'This exit is being canceled.')
            if inputs is not None:
                details = await self._merge_inputs(session, details, *inputs)
            now = await self._now(session)
            require_exit_not_expired(details)
            require_current_intraday_exit(details, now)
            previous = receipt.previous_group
            require((query.basket_id, query.round_id, query.plan_hash) == (details.spec.basket_id, details.session.round_id, details.session.plan_hash)
                    and (receipt.request.purpose == "FLATTEN" or details.active_close_intent_id == previous.intent_id),
                    "REPLACEMENT_SCOPE_CONFLICT", "Replacement must continue the current frozen exit intent.")
            if details.close_authorization is not None and details.close_authorization.replaces_group_id == previous.order_group_id:
                return details.close_authorization
            require(details.session.active_close_group_id == (None if previous.action == "OPEN" else previous.order_group_id) and details.orders_evidence is not None
                    and details.orders_evidence.lots == receipt.orders.lots
                    and details.orders_evidence.opening_fills == receipt.orders.opening_fills,
                    "REPLACEMENT_EVIDENCE_CHANGED", "Current owned quantities changed since cancellation reconciliation.")
            # These typed inputs were validated above. The transient candidate
            # is never persisted or returned. The assembled authority's full
            # state is validated once by _change and again at the durable edge.
            candidate = details.model_copy(update=dict(replacement_receipt=receipt, close_authorization=None,
                active_close_intent_id=details.active_close_intent_id or "close-" + str(uuid4()),
                close_reason=details.close_reason or "RESIDUAL"))
            authority = build_close_authorization(candidate, now=now,
                group_id="group-" + str(uuid4()), command_id="command-" + str(uuid4()), permit_id="permit-" + str(uuid4()),
                market_override=market)
            priced_quote_times = protection_quote_times(details, (market or details.market_evidence).quotes)
            await self._save(session, self._change(candidate, close_authorization=authority.model_dump(mode="json"),
                priced_quote_times=priced_quote_times, selected_close_retry=False), "CLOSE_REPLACEMENT_AUTHORIZED")
            return authority

    async def close_permit(self, intent_id, permit_id, target):
        async with self.sessions() as session:
            await self.exposure._lock(session, account_key(target))
            selected = await self.exposure._row(session, """SELECT session_id FROM option_protection_session
                WHERE account_key=:key AND JSON_UNQUOTE(JSON_EXTRACT(payload,'$.active_close_intent_id'))=:intent""",
                {"key": account_key(target), "intent": intent_id})
            require(selected is not None, "CLOSE_PERMIT_NOT_FOUND", "No active close intent exists in this account.")
            details = await self._read(session, selected["session_id"], target)
            authorization = details.close_authorization
            require(details.close_cancel_group_id is None, 'CLOSE_CANCEL_PENDING', 'This exit is being canceled.')
            require(authorization is not None and authorization.permit.permit_id == permit_id,
                    "CLOSE_PERMIT_NOT_FOUND", "This intent does not have that close permit.")
            await self._writer(session, details, authorization.guardian_instance_id, authorization.permit.guardian_epoch)
            now = await self._now(session)
            require(now < utc_datetime(authorization.permit.expires_at), "CLOSE_PERMIT_EXPIRED", "The close permit expired.")
            require(details.session.active_close_group_id in {None, authorization.command.order_group.order_group_id, authorization.replaces_group_id},
                    "ACTIVE_CLOSE_EXISTS", "Another closing group holds this session.")
            return authorization.permit
