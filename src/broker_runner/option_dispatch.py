"""Durable normal option sends through the existing verified connection."""

import logging
import asyncio
from collections import OrderedDict
from datetime import datetime, timedelta, timezone

from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.submission_gate import order_fingerprint
from algo_trader_broker_sdk.options import OptionExecutionRequest, OptionLegIntent, SnapshotRequest, option_from_payload
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, decimal_string, decimal_value, digest, strict_json_loads, utc_datetime, utc_string
from ati_shared_sdk.common.options.economics import quote_boundary_limit, quote_value
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import EconomicLeg, OptionOrderGroupCommand, Quote
from ati_shared_sdk.common.options.option_dispatch import (
    OptionDispatchNoEffect, OptionDispatchReceipt, native_no_effect_snapshot_hash,
)
from ati_shared_sdk.common.options.order_events import client_order_reference
from ati_shared_sdk.common.options.residual import execution_structure
from ati_shared_sdk.common.options.semantics import execution_status_available
from .options_context import RunnerOptionContext
from .options_journal import _row

LOGGER = logging.getLogger(__name__)


def close_quote_deadline(snapshot, *, command, legs, feed, policy, slippage, tick, now):
    require(snapshot.complete and not snapshot.missing_contract_ids
            and {item.canonical_id for item in snapshot.quotes} == {leg.contract.contract_id for leg in legs}
            and utc_datetime(snapshot.observed_at) <= now,
            'EXIT_BLOCKED_PRICE', 'Native close quote does not cover the exact frozen legs.')
    quotes = [Quote(contract_id=item.canonical_id, as_of=item.quote_at,
                    **{name: getattr(item, name) for name in Quote.model_fields if name not in {'contract_id', 'as_of'}})
              for item in snapshot.quotes]
    target = command.order_group.execution_target
    value = quote_value(legs, quotes, now=now, purpose='LIQUIDATION',
        max_age_ms=policy.max_quote_age_ms, max_leg_skew_ms=policy.max_leg_skew_ms,
        allowed_sources=frozenset({(target.broker, feed)}), execution_target=target)
    require(value.value is not None and value.as_of is not None and not value.reasons,
            'EXIT_BLOCKED_PRICE', 'Native close needs a current executable quote.')
    limit = quote_boundary_limit(decimal_string(value.value.copy_negate()),
        adverse_buffer=slippage, certified_net_tick=tick)
    if decimal_value(command.order_group.signed_limit) > limit:
        by_contract = {quote.contract_id: quote for quote in quotes}
        leg_quotes = []
        for leg in legs[:4]:
            quote = by_contract[leg.contract.contract_id]
            leg_quotes.append({
                "leg_id": leg.leg_id, "contract_id": quote.contract_id, "ratio": leg.ratio,
                "bid": quote.bid, "ask": quote.ask, "as_of": quote.as_of, "received_at": quote.received_at,
            })
        LOGGER.warning("Native option close limit exceeded the current price boundary", extra={
            "event": "broker.options.close_price_rejected",
            "reason_code": "PRICE_POLICY_EXCEEDED",
            "order_group_id": command.order_group.order_group_id,
            "signed_limit": command.order_group.signed_limit,
            "signed_boundary": decimal_string(limit),
            "liquidation_value": decimal_string(value.value),
            "net_tick": tick,
            "max_exit_slippage": slippage,
            "feed": feed,
            "quotes": leg_quotes,
        })
        raise OptionDomainError('PRICE_POLICY_EXCEEDED', 'The frozen close limit exceeds slippage against the current native quote.')
    return value.as_of + timedelta(milliseconds=policy.max_quote_age_ms)


class OptionDispatchRepository:
    def __init__(self, sessions):
        self.sessions = sessions
        self._schema_ready = False
        self._schema_lock = asyncio.Lock()

    async def ensure_schema(self):
        if self._schema_ready:
            return
        async with self._schema_lock:
            if self._schema_ready:
                return
            async with self.sessions() as session:
                await session.execute('''CREATE TABLE IF NOT EXISTS broker_option_no_effect (
                    account_key CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
                    group_id VARCHAR(128) COLLATE utf8mb4_bin NOT NULL,
                    command_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
                    proof JSON NOT NULL, proof_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
                    created_at DATETIME(6) NOT NULL DEFAULT UTC_TIMESTAMP(6),
                    PRIMARY KEY(account_key,group_id),
                    FOREIGN KEY(account_key,group_id) REFERENCES broker_option_dispatch(account_key,group_id)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin''')
            self._schema_ready = True

    async def recorded(self, command):
        await self.ensure_schema()
        async with self.sessions() as session:
            stored = await _row(session, '''SELECT d.*,n.proof AS no_effect_proof,n.proof_hash AS no_effect_hash
                FROM broker_option_dispatch d LEFT JOIN broker_option_no_effect n
                ON n.account_key=d.account_key AND n.group_id=d.group_id
                WHERE d.account_key=:key AND d.group_id=:id''',
                dict(key=account_key(command.order_group.execution_target), id=command.order_group.order_group_id))
        if stored is not None:
            require(stored['command_hash'] == command.payload_hash
                and strict_json_loads(stored['request_payload']) == command.model_dump(mode='json'),
                'IDEMPOTENCY_CONFLICT', 'The retained native command changed.')
        return stored

    async def no_effect(self, command, source, evidence):
        from src.broker_adapters.options.no_effect import NativeNoEffectProof, validate_no_effect
        await self.ensure_schema()
        group = command.order_group
        async with self.sessions() as session:
            if source == 'BROKER_RETIRED_CONNECTION_ABSENCE_V1':
                state = await _row(session, '''SELECT status FROM option_order_group
                    WHERE account_key=:key AND group_id=:id FOR UPDATE''',
                    dict(key=account_key(group.execution_target), id=group.order_group_id))
                require(state is not None and state['status'] in {'SENDING', 'SUBMISSION_UNKNOWN'},
                        'ORDER_MAY_HAVE_BEEN_SENT', 'A later order status prevents inferring no native submission.')
            saved = await _row(session, '''SELECT d.*,n.proof AS no_effect_proof,n.proof_hash AS no_effect_hash
                FROM broker_option_dispatch d LEFT JOIN broker_option_no_effect n
                ON n.account_key=d.account_key AND n.group_id=d.group_id
                WHERE d.account_key=:key AND d.group_id=:id FOR UPDATE''',
                dict(key=account_key(group.execution_target), id=group.order_group_id))
            if saved is None:
                return False
            if saved['no_effect_proof'] is not None:
                validate_no_effect(saved, command)
                return True
            require(saved['phase'] in {'SENDING','UNKNOWN'} and saved['receipt_payload'] is None,
                'ORDER_MAY_HAVE_BEEN_SENT', 'A native acknowledgement prevents no-effect recovery.')
            now = (await _row(session, 'SELECT UTC_TIMESTAMP(6) AS now', {}))['now'].replace(tzinfo=timezone.utc)
            proof = NativeNoEffectProof(source=source, command_hash=command.payload_hash,
                native_request_hash=digest(strict_json_loads(saved['native_payload'])),
                native_preparation_hash=saved['prepared_native_hash'], observed_at=utc_string(now), evidence=evidence)
            wire = proof.model_dump(mode='json')
            candidate = dict(saved, no_effect_proof=canonical_bytes(wire).decode(), no_effect_hash=digest(wire))
            validate_no_effect(candidate, command)
            await session.execute('''INSERT INTO broker_option_no_effect
                (account_key,group_id,command_hash,proof,proof_hash) VALUES (:key,:id,:command,:proof,:hash)''',
                dict(key=account_key(group.execution_target), id=group.order_group_id, command=command.payload_hash,
                    proof=candidate['no_effect_proof'], hash=candidate['no_effect_hash']))
            await session.execute("UPDATE broker_option_dispatch SET phase='UNKNOWN',updated_at=UTC_TIMESTAMP(6) WHERE account_key=:key AND group_id=:id",
                dict(key=account_key(group.execution_target), id=group.order_group_id))
        return True

    async def recovered(self, command, receipt):
        receipt.check(command)
        wire = receipt.model_dump(mode='json')
        await self.ensure_schema()
        async with self.sessions() as session:
            result = await session.execute('''UPDATE broker_option_dispatch d SET phase='ACKNOWLEDGED',
                receipt_payload=:receipt,receipt_hash=:hash,updated_at=UTC_TIMESTAMP(6)
                WHERE account_key=:key AND group_id=:id AND command_hash=:command AND phase IN ('SENDING','UNKNOWN')
                AND NOT EXISTS (SELECT 1 FROM broker_option_no_effect n WHERE n.account_key=d.account_key AND n.group_id=d.group_id)''',
                dict(key=account_key(command.order_group.execution_target), id=command.order_group.order_group_id,
                    command=command.payload_hash, receipt=canonical_bytes(wire).decode(), hash=digest(wire)))
            require(result.rowcount == 1, 'NATIVE_RECOVERY_CONFLICT', 'The native attempt changed during recovery.')
        return receipt

    async def native_request(self, scope, client_order_id):
        """Recover identity for a read; expired authority never permits a send."""
        async with self.sessions() as session:
            stored = await _row(session, "SELECT * FROM broker_option_dispatch WHERE account_key=:key AND client_order_id=:client",
                {"key": scope.execution_target, "client": client_order_id})
        if stored is None:
            return None
        command = OptionOrderGroupCommand.model_validate(strict_json_loads(stored["request_payload"]))
        native = option_from_payload(OptionExecutionRequest, strict_json_loads(stored["native_payload"]))
        group = command.order_group
        require(stored["command_hash"] == command.payload_hash and account_key(group.execution_target) == scope.execution_target
            and (native.execution_target, native.account, native.environment) == (scope.execution_target, scope.account, scope.environment)
            and (native.client_order_id, native.command_id, native.plan_hash, native.groups, native.signed_limit) ==
            (client_order_reference(group.execution_target, group.order_group_id), group.command_id, group.plan_hash, group.groups, group.signed_limit)
            and native.client_order_id == client_order_id,
            "DISPATCH_EVIDENCE_INVALID", "Retained native command differs from its accepted group.")
        require([(leg.leg_id, leg.binding.canonical_id, leg.side, leg.ratio, leg.position_effect) for leg in native.legs] ==
            [(leg.leg_id, leg.contract_id, leg.side, leg.ratio_qty, leg.position_intent.split("_TO_")[1]) for leg in group.legs],
            "DISPATCH_EVIDENCE_INVALID", "Retained native legs differ from the accepted group.")
        return native

    async def receipt(self, command):
        from src.broker_adapters.options.no_effect import validate_no_effect
        stored = await self.recorded(command)
        if stored is not None and stored['no_effect_proof'] is not None:
            require(stored['receipt_payload'] is None, 'NATIVE_NO_EFFECT_INVALID',
                    'A retained receipt prevents no-effect recovery.')
            validate_no_effect(stored, command)
            raise OptionDispatchNoEffect('The exact native attempt has a retained no-effect proof.',
                                        native_no_effect_snapshot_hash(stored))
        if stored is None:
            return None
        require(stored["phase"] == "ACKNOWLEDGED", "OPTION_DISPATCH_UNKNOWN", "Native outcome requires reconciliation; the command cannot be resent.")
        receipt = OptionDispatchReceipt.model_validate(strict_json_loads(stored["receipt_payload"]))
        require(digest(receipt.model_dump(mode="json")) == stored["receipt_hash"], "DISPATCH_RECEIPT_INVALID", "Stored native receipt changed.")
        receipt.check(command)
        return receipt

    async def begin(self, command, approval, native):
        group = command.order_group
        async with self.sessions() as session:
            # Serialize the first Runner attempt with the Orders no-send
            # cancellation fence. An earlier authorization cannot outlive it.
            params = dict(key=account_key(group.execution_target), id=group.order_group_id)
            order = await _row(session, """SELECT status,admission_phase,payload_hash FROM option_order_group
                WHERE account_key=:key AND group_id=:id FOR UPDATE""", params)
            require(order is not None and order['status'] == 'SENDING'
                    and order['admission_phase'] == 'AUTHORIZED' and order['payload_hash'] == command.payload_hash,
                    'DISPATCH_NOT_STARTED', 'Orders no longer permits this native attempt.')
            now = (await _row(session, "SELECT UTC_TIMESTAMP(6) AS now", {}))["now"].replace(tzinfo=timezone.utc)
            approval.check(command, now)
            result = await session.execute("""INSERT IGNORE INTO broker_option_dispatch
                (account_key,group_id,command_id,client_order_id,command_hash,request_payload,native_payload,approval_payload,
                 phase,created_at,updated_at) VALUES (:key,:id,:command,:client,:hash,:request,:native,:approval,'SENDING',UTC_TIMESTAMP(6),UTC_TIMESTAMP(6))""",
                dict(key=account_key(group.execution_target), id=group.order_group_id, command=group.command_id,
                    client=native.client_order_id, hash=command.payload_hash, request=canonical_bytes(command.model_dump(mode="json")).decode(),
                    native=canonical_bytes(dataclass_to_payload(native)).decode(), approval=canonical_bytes(approval.model_dump(mode="json")).decode()))
            require(result.rowcount == 1, "OPTION_DISPATCH_UNKNOWN", "A previous or concurrent request already owns this native attempt.")

    async def finish(self, command, receipt=None):
        wire = receipt.model_dump(mode="json") if receipt is not None else None
        async with self.sessions() as session:
            await session.execute("""UPDATE broker_option_dispatch SET phase=:phase,receipt_payload=:receipt,receipt_hash=:hash,
                updated_at=UTC_TIMESTAMP(6) WHERE account_key=:key AND group_id=:id AND command_hash=:command_hash AND phase='SENDING'""",
                dict(key=account_key(command.order_group.execution_target), id=command.order_group.order_group_id,
                    command_hash=command.payload_hash, phase="ACKNOWLEDGED" if wire is not None else "UNKNOWN",
                    receipt=canonical_bytes(wire).decode() if wire else None, hash=digest(wire) if wire else None))

    async def retain_native(self, command, native, payload, *, proof):
        require(type(payload) is bytes and 0 < len(payload) <= 1024 * 1024,
                "NATIVE_PREPARATION_INVALID", "Native preparation must be bounded original bytes.")
        wire = strict_json_loads(payload)
        from src.broker_adapters.options.base import NativePreparationProof
        require(type(proof) is NativePreparationProof and proof.provider_id == command.order_group.execution_target.broker
                and type(wire) is dict and proof.payload_hash == digest(wire)
                and proof.request_fingerprint == order_fingerprint(native)
                and proof.command_id == native.command_id and proof.client_order_ref == native.client_order_id,
                "NATIVE_PREPARATION_INVALID", "Native preparation changed the authorized option request.")
        serialized = canonical_bytes(wire).decode()
        async with self.sessions() as session:
            saved = await _row(session, """SELECT * FROM broker_option_dispatch
                WHERE account_key=:key AND group_id=:id FOR UPDATE""",
                dict(key=account_key(command.order_group.execution_target), id=command.order_group.order_group_id))
            require(saved is not None and saved["phase"] == "SENDING" and saved["command_hash"] == command.payload_hash
                and strict_json_loads(saved["native_payload"]) == dataclass_to_payload(native),
                "NATIVE_PREPARATION_INVALID", "Native preparation has no matching durable sending command.")
            require(saved["prepared_native_payload"] is None, "NATIVE_PREPARATION_CONFLICT", "A native order ID is already retained; never prepare a second send.")
            await session.execute("""UPDATE broker_option_dispatch SET prepared_native_payload=:payload,
                prepared_native_hash=:hash,updated_at=UTC_TIMESTAMP(6) WHERE account_key=:key AND group_id=:id""",
                dict(payload=serialized, hash=digest(wire), key=account_key(command.order_group.execution_target), id=command.order_group.order_group_id))


class GuardedOptionDispatch:
    def __init__(self, repository, context, *, orders=None, trading_gate=None):
        self.repository, self.context, self.orders = repository, context, orders
        self.trading_gate = trading_gate
        self._recovery_locks = {}
        self._recovery_observations = OrderedDict()

    async def recover(self, command):
        try:
            receipt = await self.repository.receipt(command)
        except OptionDomainError as exc:
            if exc.code != 'OPTION_DISPATCH_UNKNOWN' or not isinstance(self.context, RunnerOptionContext):
                raise
            async with self._recovery_locks.setdefault(command.order_group.order_group_id, asyncio.Lock()):
                return await self._recover_native(command)
        require(receipt is not None, "OPTION_DISPATCH_NOT_FOUND", "No native attempt is retained for this command.")
        return receipt

    async def _recover_native(self, command):
        # This path only observes the exact original request. It never calls
        # an order/cancel send or acquires new financial authority.
        try:
            current_receipt = await self.repository.receipt(command)
        except OptionDomainError as exc:
            if exc.code != 'OPTION_DISPATCH_UNKNOWN':
                raise
        else:
            require(current_receipt is not None, 'OPTION_DISPATCH_NOT_FOUND', 'No original attempt remains.')
            return current_receipt
        saved = await self.repository.recorded(command)
        original = command.order_group.execution_target
        current = await self.context.current_target()
        require(saved is not None and current.broker == original.broker and current.environment == original.environment
            and (current.account_id,current.profile_id) == (original.account_id,original.profile_id)
            and current.expected_generation >= original.expected_generation,
            'OPTION_DISPATCH_UNKNOWN', 'Native recovery requires the same verified broker account.')
        retired = current.expected_generation > original.expected_generation
        can_prove_absence = original.environment == 'PAPER' and retired
        require(can_prove_absence or (original.broker == 'IBKR' and (retired or saved['phase'] == 'UNKNOWN')),
                'OPTION_DISPATCH_UNKNOWN', 'Wait for the original send or its verified native outcome.')
        group_id = command.order_group.order_group_id
        query = (group_id,current.expected_generation)
        now = asyncio.get_running_loop().time()
        previous = self._recovery_observations.get(query)
        require(previous is None or now - previous >= 5, 'OPTION_DISPATCH_UNKNOWN',
                'Waiting for a new observation of the same native order.')
        self._recovery_observations[query] = now
        self._recovery_observations.move_to_end(query)
        if len(self._recovery_observations) > 256:
            self._recovery_observations.popitem(last=False)
        scope = RunnerOptionContext.scope(current)
        active, verified = await self.context.current_account(scope)
        active.bind_option_account(verified)
        native = await self.repository.native_request(scope, saved['client_order_id'])
        prepared = strict_json_loads(saved['prepared_native_payload']) if saved['prepared_native_payload'] is not None else None
        from .options_lifecycle import OptionLifecycleArchive
        from src.broker_adapters.options import state_extension
        archive = OptionLifecycleArchive(self.repository.sessions)
        async def retain(raw):
            return await archive.retain(scope, raw)
        extension = state_extension(active)
        order = None
        if current.environment == 'PAPER' and prepared is not None and saved.get('prepared_native_hash') == digest(prepared):
            order = await extension.retained_dispatch_order(self.repository.sessions, current, native, prepared, saved['created_at'])
        observed = None
        if order is None:
            observed = await extension.observe_dispatch(active, scope, native, prepared, retain)
            order = observed['order'] if observed is not None else None
        require(order is not None or observed is not None, 'OPTION_DISPATCH_UNKNOWN', 'The provider has no exact native recovery observation.')
        checked, after = await self.context.current_account(scope)
        require(checked is active and after == verified and await self.context.current_target() == current,
            'EXECUTION_TARGET_CHANGED', 'The native connection changed during receipt recovery.')
        if order is not None:
            receipt = OptionDispatchReceipt(command_hash=command.payload_hash, native=dataclass_to_payload(order))
            return await self.repository.recovered(command, receipt)
        # A matched broker order is positive evidence in either environment.
        # An empty read only supports the existing retired PAPER proof path.
        require(can_prove_absence, 'OPTION_DISPATCH_UNKNOWN',
                'The original order has no matching native observation yet.')
        recorded = await self.repository.no_effect(command, 'BROKER_RETIRED_CONNECTION_ABSENCE_V1',
            dict(snapshot_raw=observed['snapshot_raw'], snapshot_ref=observed['snapshot_ref'],
                current_context=current.model_dump(mode='json')))
        require(recorded, 'OPTION_DISPATCH_UNKNOWN', 'The native absence proof could not be retained.')
        receipt = await self.repository.receipt(command)
        require(receipt is not None, 'OPTION_DISPATCH_UNKNOWN', 'The original native attempt is no longer available.')
        return receipt

    async def submit(self, command):
        command = OptionOrderGroupCommand.model_validate(command.model_dump(mode="json"))
        old = await self.repository.receipt(command)
        if old is not None:
            return old
        require(self.orders is not None, "DISPATCH_AUTHORITY_UNAVAILABLE", "Runner needs authenticated Orders authority.")
        group = command.order_group
        scope = RunnerOptionContext.scope(group.execution_target)
        approval = None
        active, verified = await self.context.current_account(scope)
        active.bind_option_account(verified)
        caps = await self.context.capability_read(scope) if isinstance(self.context, RunnerOptionContext) else await active.option_capabilities(scope)
        normalizer = getattr(self.context, "normalizer", None)
        require(normalizer is not None, 'QUALIFICATION_PENDING',
                'Native preparation requires retained exact contract qualification.')
        economic_legs, results = [], []
        for leg in group.legs:
            frozen = next(binding for binding in command.bindings if binding.contract_id == leg.contract_id)
            item = await normalizer._resolve(group.execution_target, active.adapter_id,
                frozen.provider_contract_id, frozen.local_symbol)
            require(item.status == 'EXACT' and item.contract is not None and item.canonical_id == leg.contract_id,
                    'CONTRACT_BINDING_CHANGED', 'Preparation requires the exact retained economic contract.')
            buying_original = leg.side == ('BUY' if group.action == 'OPEN' else 'SELL')
            economic_legs.append(EconomicLeg(leg_id=leg.leg_id, ratio=leg.ratio_qty * (1 if buying_original else -1),
                contract=dict(contract_id=leg.contract_id, **dataclass_to_payload(item.contract.key))))
            results.append(item)
        now = datetime.now(timezone.utc)
        confirmed_open = group.action == "OPEN" and group.reservation_id is None
        family = execution_structure(economic_legs, closing=group.action != "OPEN")
        shapes = [shape for shape in caps.shapes if shape.structure == family and shape.route == "NATIVE"]
        require(caps.scope == scope and utc_datetime(caps.observed_at) <= now < utc_datetime(caps.expires_at)
            and (confirmed_open or execution_status_available(caps.quotes.status, group.execution_target))
            and len(shapes) == 1 and execution_status_available(shapes[0].capability.status, group.execution_target) and shapes[0].net_tick is not None,
            "NATIVE_OPERATION_UNAVAILABLE", "Current quote and native execution shape capabilities are required.")
        shape = shapes[0]
        require(len(group.legs) == 1 or shape.native_combo,
                "CAPABILITY_CHANGED", "Native execution capabilities changed since the authorized quote.")
        bindings = {}
        for item in results:
            frozen = next((binding for binding in command.bindings if binding.contract_id == item.canonical_id), None)
            economic = next((leg.contract for leg in economic_legs if leg.contract.contract_id == item.canonical_id), None)
            require(item.status == "EXACT" and item.binding is not None and frozen is not None and
                economic is not None and item.contract is not None and dataclass_to_payload(item.contract.key) == economic.model_dump(exclude={"contract_id"}) and
                (item.binding.broker_contract_id, item.binding.local_symbol, item.binding.exchange) ==
                (frozen.provider_contract_id, frozen.local_symbol, frozen.exchange), "CONTRACT_BINDING_CHANGED", "The frozen native contract binding changed.")
            bindings[item.canonical_id] = item.binding
        require(set(bindings) == {leg.contract_id for leg in group.legs}, "CONTRACT_BINDING_CHANGED", "Native qualification is incomplete.")
        native = OptionExecutionRequest(**dataclass_to_payload(scope), command_id=group.command_id,
            client_order_id=client_order_reference(group.execution_target, group.order_group_id), plan_hash=group.plan_hash,
            authorization_ref=(group.reservation_id or command.payload_hash) if group.action == "OPEN" else group.close_permit_id,
            quote_snapshot_ref=command.quote_snapshot_hash,
            valid_until=command.expires_at, capability_revision=caps.revision, groups=group.groups, order_type="LMT",
            signed_limit=group.signed_limit, tif=group.time_in_force, max_slippage="0",
            legs=tuple(OptionLegIntent(leg.leg_id, bindings[leg.contract_id], leg.side, leg.position_intent.split("_TO_")[1], leg.ratio_qty) for leg in group.legs))
        started, not_sent = False, False
        quote_deadline = None
        native_preparation = getattr(active, "option_native_preparation_version", None) == 1

        async def check_close_price():
            nonlocal quote_deadline
            if (group.action == 'OPEN' or group.execution_target.broker != 'IBKR'
                    or group.execution_target.environment != 'PAPER' or not approval.needs_native_quote_check(command)):
                return
            market, spec = approval.market, approval.spec
            now = datetime.now(timezone.utc)
            if now + timedelta(seconds=1) < utc_datetime(market.expires_at):
                quote_deadline = utc_datetime(market.expires_at)
                return
            policy = spec.entry_policy
            request = SnapshotRequest(**dataclass_to_payload(scope), bindings=tuple(bindings.values()),
                feed=market.feed, purpose='PROTECTION', max_age_ms=policy.max_quote_age_ms,
                max_leg_skew_ms=policy.max_leg_skew_ms)
            async with asyncio.timeout_at(asyncio.get_running_loop().time()
                    + max(0, (utc_datetime(approval.valid_until) - now).total_seconds())):
                snapshot = await active.option_snapshot(request)
            # Risk has already capped the signed limit using its current exit
            # policy. A native quote can veto that exact limit; it cannot edit
            # its price, bindings or owned quantity.
            quote_deadline = close_quote_deadline(snapshot, command=command, legs=economic_legs,
                feed=market.feed, policy=policy, slippage=spec.exit_policy.max_exit_slippage,
                tick=shape.net_tick, now=datetime.now(timezone.utc))

        def check():
            require(approval is not None, 'DISPATCH_AUTHORITY_UNAVAILABLE',
                    'Contract preparation is not permission to send an order.')
            approval.check(command, datetime.now(timezone.utc))
            approved_legs = {leg.leg_id: leg for leg in approval.spec.legs}
            # A residual single-leg reduction normalizes its ratio to one;
            # the full approval checks its permitted original quantities.
            require(all(leg.leg_id in approved_legs and leg.contract == approved_legs[leg.leg_id].contract
                        and leg.ratio * approved_legs[leg.leg_id].ratio > 0 for leg in economic_legs),
                    'CONTRACT_BINDING_CHANGED', 'Prepared economics differ from the independently authorized frozen plan.')
            if approval.market is not None:
                require(caps.revision == approval.market.capability_revision and approval.market.feed in caps.feeds,
                        'CAPABILITY_CHANGED', 'Native capabilities differ from the authorized market source.')
            if quote_deadline is not None:
                require(datetime.now(timezone.utc) < quote_deadline, 'QUOTE_EXPIRED',
                        'The final native close quote expired before the order could be sent.')
            require(datetime.now(timezone.utc) < utc_datetime(caps.expires_at), "CAPABILITY_EXPIRED", "Native capabilities expired before send.")
        async def authorize():
            nonlocal approval, started
            # Only this final boundary grants authority. The preceding work
            # reads immutable qualification, never Risk approval or funds.
            approval = await self.orders.authorize_option(command)
            check()
            if group.action == 'OPEN' and self.trading_gate is not None:
                await self.trading_gate(group.execution_target.profile_id, active.adapter_id)
            await self.repository.begin(command, approval, native)
            started = True
            if not native_preparation:
                await check_close_price()
        try:
            native_options = {}
            if isinstance(self.context, RunnerOptionContext):
                async def unconsumed():
                    nonlocal not_sent
                    not_sent = await self.repository.no_effect(command, 'RUNNER_UNCONSUMED_GATE_V1', {'gate_consumed':False})
                native_options['on_unconsumed'] = unconsumed
            if native_preparation:
                async def retain_native(payload):
                    from src.broker_adapters.options import state_extension
                    proof = state_extension(active).preparation(payload)
                    await self.repository.retain_native(command, native, payload, proof=proof)
                    await check_close_price()
                native_options.update(retain_native=retain_native, option_shape=shape)
            result = await self.context.guarded_option_order(scope, native, authorize=authorize, check_authority=check, **native_options)
            require(result.status != "SUBMISSION_UNKNOWN", "OPTION_DISPATCH_UNKNOWN",
                    "Native submission has no conclusive acknowledgement; reconcile without resending.")
            receipt = OptionDispatchReceipt(command_hash=command.payload_hash, native=dataclass_to_payload(result))
            receipt.check(command)
            await self.repository.finish(command, receipt)
            return receipt
        except BaseException as exc:
            if started and not not_sent:
                try:
                    await self.repository.finish(command)
                except Exception:
                    LOGGER.exception("Could not retain unknown option send %s", group.order_group_id)
                if isinstance(exc, Exception):
                    raise OptionDomainError("OPTION_DISPATCH_UNKNOWN", "Native outcome requires reconciliation; automatic resend is blocked.", status=503) from exc
            raise
