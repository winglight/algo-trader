"""Durable normal option sends through the existing verified connection."""

import logging
import asyncio
from datetime import datetime, timezone
from decimal import localcontext

from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.submission_gate import order_fingerprint
from algo_trader_broker_sdk.options import OptionExecutionRequest, OptionLegIntent, option_from_payload
from ati_shared_sdk.common.change_workers import notify_committed
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, decimal_value, digest, strict_json_loads, utc_datetime, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.latency import CLOCK_ID, exit_trace, mark, order_attempt, record
from ati_shared_sdk.common.options.models import EconomicLeg, OptionOrderGroupCommand
from ati_shared_sdk.common.options.option_dispatch import (
    OptionDispatchNoEffect, OptionDispatchReceipt, native_no_effect_snapshot_hash,
)
from ati_shared_sdk.common.options.order_events import client_order_reference
from ati_shared_sdk.common.options.residual import execution_structure
from ati_shared_sdk.common.options.schedule import entry_deadline
from ati_shared_sdk.common.options.semantics import execution_status_available
from .option_open_quote import direct_open_quote_deadline, ibkr_order_cutoff
from .options_context import RunnerOptionContext
from .options_journal import _row

LOGGER = logging.getLogger(__name__)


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
            notify_committed(session, 'runner.options.interpret', account_key(command.order_group.execution_target))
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
        require(stored["phase"] == "ACKNOWLEDGED", "OPTION_DISPATCH_UNKNOWN", "Native outcome is unknown. The command cannot be resent.")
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
            and (current.account_id,current.profile_id) == (original.account_id,original.profile_id),
            'OPTION_DISPATCH_UNKNOWN', 'Native recovery requires the same verified broker account.')
        prepared_bytes = saved.get('prepared_native_payload')
        require(prepared_bytes is not None, 'OPTION_DISPATCH_UNKNOWN', 'Waiting for the original order callback.')
        prepared = strict_json_loads(prepared_bytes)
        require(saved.get('prepared_native_hash') == digest(prepared), 'OPTION_DISPATCH_UNKNOWN',
                'Original native preparation is unavailable.')
        scope = RunnerOptionContext.scope(current)
        native = await self.repository.native_request(scope, saved['client_order_id'])
        active, verified = await self.context.current_account(scope)
        from src.broker_adapters.options import state_extension
        order = await state_extension(active).retained_dispatch_order(
            self.repository.sessions, current, native, prepared, saved['created_at'])
        require(order is not None, 'OPTION_DISPATCH_UNKNOWN', 'Waiting for the original order callback.')
        checked, after = await self.context.current_account(scope)
        require(checked is active and after.native_account_ref == verified.native_account_ref
                and await self.context.current_target() == current,
                'EXECUTION_TARGET_CHANGED', 'The selected option account changed during receipt recovery.')
        receipt = OptionDispatchReceipt(command_hash=command.payload_hash, native=dataclass_to_payload(order))
        return await self.repository.recovered(command, receipt)

    async def submit(self, command):
        command = OptionOrderGroupCommand.model_validate(command.model_dump(mode="json"))
        old = await self.repository.receipt(command)
        if old is not None:
            return old
        require(self.orders is not None, "DISPATCH_AUTHORITY_UNAVAILABLE", "Runner needs authenticated Orders authority.")
        group = command.order_group
        scope = (await self.context.execution_scope(group.execution_target) if isinstance(self.context, RunnerOptionContext)
                 else RunnerOptionContext.scope(group.execution_target))
        approval = None
        active, verified = await self.context.current_account(scope)
        active.bind_option_account(verified)
        caps = await self.context.capability_read(scope) if isinstance(self.context, RunnerOptionContext) else await active.option_capabilities(scope)
        normalizer = getattr(self.context, "normalizer", None)
        require(normalizer is not None, 'QUALIFICATION_PENDING',
                'Native preparation requires retained exact contract qualification.')
        economic_legs, results = [], []
        qualification_target = group.execution_target.model_copy(update={'expected_generation': scope.expected_generation})
        for leg in group.legs:
            frozen = next(binding for binding in command.bindings if binding.contract_id == leg.contract_id)
            item = await normalizer._resolve(qualification_target, active.adapter_id,
                frozen.provider_contract_id, frozen.local_symbol)
            require(item.status == 'EXACT' and item.contract is not None and item.canonical_id == leg.contract_id,
                    'CONTRACT_BINDING_CHANGED', 'Preparation requires the exact retained economic contract.')
            buying_original = leg.side == ('BUY' if group.action == 'OPEN' else 'SELL')
            economic_legs.append(EconomicLeg(leg_id=leg.leg_id, ratio=leg.ratio_qty * (1 if buying_original else -1),
                contract=dict(contract_id=leg.contract_id, **dataclass_to_payload(item.contract.key))))
            results.append(item)
        now = datetime.now(timezone.utc)
        closing = group.action != "OPEN"
        family = execution_structure(economic_legs, closing=closing)
        shapes = [shape for shape in caps.shapes if shape.structure == family and shape.route == "NATIVE"]
        require(caps.scope == scope and utc_datetime(caps.observed_at) <= now < utc_datetime(caps.expires_at)
            and (closing or group.reservation_id is None or execution_status_available(caps.quotes.status, group.execution_target))
            and len(shapes) == 1 and execution_status_available(shapes[0].capability.status, group.execution_target) and shapes[0].net_tick is not None,
            "NATIVE_OPERATION_UNAVAILABLE", "Current broker capabilities must support the native order route.")
        shape = shapes[0]
        require(len(group.legs) == 1 or shape.native_combo,
                "CAPABILITY_CHANGED", "The native route no longer supports this combination.")
        if closing:
            require(len(group.legs) <= shape.max_legs and all(leg.ratio_qty <= shape.max_ratio for leg in group.legs),
                    'CAPABILITY_CHANGED', 'The native route no longer supports the exact closing legs.')
            limit = decimal_value(group.signed_limit)
            with localcontext() as ctx:
                ctx.prec = 160
                require(limit % decimal_value(shape.net_tick) == 0,
                        'PRICE_OFF_TICK', 'The fixed close limit is off the current native price tick.')
            require(limit != 0 or shape.zero_net_price, 'ZERO_NET_PRICE_UNSUPPORTED',
                    'The native route does not support a zero net limit.')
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
        session_cutoff, outside_rth = None, None
        if group.execution_target.broker == 'IBKR':
            session_cutoff, outside_rth = await ibkr_order_cutoff(active, scope, tuple(bindings.values()), 2,
                closing=closing, allow_early=closing or group.reservation_id is None)
        native = OptionExecutionRequest(**dataclass_to_payload(scope), command_id=group.command_id,
            client_order_id=client_order_reference(group.execution_target, group.order_group_id), plan_hash=group.plan_hash,
            authorization_ref=(group.reservation_id or command.payload_hash) if group.action == "OPEN" else group.close_permit_id,
            quote_snapshot_ref=command.quote_snapshot_hash,
            valid_until=command.expires_at, capability_revision=caps.revision, groups=group.groups, order_type="LMT",
            signed_limit=group.signed_limit, tif=group.time_in_force, max_slippage="0", outside_rth=outside_rth,
            legs=tuple(OptionLegIntent(leg.leg_id, bindings[leg.contract_id], leg.side, leg.position_intent.split("_TO_")[1], leg.ratio_qty) for leg in group.legs))
        started, not_sent = False, False
        open_quote_deadline = None
        native_preparation = getattr(active, "option_native_preparation_version", None) == 1
        confirmed_open = not closing and group.reservation_id is None
        capabilities_expiry = utc_datetime(caps.expires_at)

        def check_authority(now):
            require(approval is not None, 'DISPATCH_AUTHORITY_UNAVAILABLE',
                    'Contract preparation is not permission to send an order.')
            approval.check(command, now)
            approved_legs = {leg.leg_id: leg for leg in approval.spec.legs}
            # A residual single-leg reduction normalizes its ratio to one;
            # the full approval checks its permitted original quantities.
            require(all(leg.leg_id in approved_legs and leg.contract == approved_legs[leg.leg_id].contract
                        and leg.ratio * approved_legs[leg.leg_id].ratio > 0 for leg in economic_legs),
                    'CONTRACT_BINDING_CHANGED', 'Prepared economics differ from the independently authorized frozen plan.')
            # Closing liquidity affects execution at the frozen limit. Quote
            # feed health and revisions do not change a fixed broker order.
            if not closing and approval.market is not None:
                require(caps.revision == approval.market.capability_revision and approval.market.feed in caps.feeds,
                        'CAPABILITY_CHANGED', 'Native capabilities differ from the authorized market source.')
            require(now < capabilities_expiry, "CAPABILITY_EXPIRED", "Native capabilities expired before send.")
            require(session_cutoff is None or now < session_cutoff,
                'EXIT_SESSION_CLOSED' if closing else 'ENTRY_SESSION_CLOSED', '原生发送前交易时段已结束。')

        def check():
            check_authority(datetime.now(timezone.utc))
            require(open_quote_deadline is None or datetime.now(timezone.utc) < open_quote_deadline,
                'ENTRY_QUOTE_UNAVAILABLE', '开仓盘口在原生发送前已过期，请重新核对。')

        async def authorize():
            nonlocal approval, started, open_quote_deadline
            # Only this final boundary grants authority. The preceding work
            # reads immutable qualification, never Risk approval or funds.
            approval = await self.orders.authorize_option(command)
            check()
            if group.action == 'OPEN' and self.trading_gate is not None:
                await self.trading_gate(group.execution_target.profile_id, active.adapter_id)
            if confirmed_open:
                # The fresh book validates protection. The original native
                # limit remains the price bound on any broker execution.
                open_quote_deadline = await direct_open_quote_deadline(active, scope, caps, approval.spec, bindings.values())
                check()
            await self.repository.begin(command, approval, native)
            started = True

        async def refresh_expired_open_quote():
            nonlocal open_quote_deadline
            now = datetime.now(timezone.utc)
            if open_quote_deadline is None or now < open_quote_deadline:
                return False
            # The durable begin and account read can outlast the first book.
            # Renew only its protection evidence within the existing authority.
            check_authority(now)
            deadline = min(entry_deadline(approval.spec, now), utc_datetime(approval.valid_until),
                           utc_datetime(native.valid_until), capabilities_expiry)
            if session_cutoff is not None:
                deadline = min(deadline, session_cutoff)
            remaining = (deadline - datetime.now(timezone.utc)).total_seconds()
            require(remaining > 0, 'ENTRY_QUOTE_UNAVAILABLE', '开仓盘口刷新窗口已结束，请重新核对。')
            try:
                async with asyncio.timeout(remaining):
                    open_quote_deadline = await direct_open_quote_deadline(active, scope, caps, approval.spec, bindings.values())
            except TimeoutError as exc:
                raise OptionDomainError('ENTRY_QUOTE_UNAVAILABLE', '开仓盘口刷新窗口已结束，请重新核对。') from exc
            return True

        attempt_id = order_attempt(group.order_group_id)
        trace_id = exit_trace(group.intent_id) if closing else attempt_id
        timing = {'attempt_id': attempt_id, 'lane': 'EXIT' if closing else 'OPEN',
                  'environment': group.execution_target.environment}
        try:
            native_options = {}
            if isinstance(self.context, RunnerOptionContext):
                async def unconsumed():
                    nonlocal not_sent
                    not_sent = await self.repository.no_effect(command, 'RUNNER_UNCONSUMED_GATE_V1', {'gate_consumed':False})
                native_options['on_unconsumed'] = unconsumed
                if confirmed_open:
                    native_options['refresh_expired_open_quote'] = refresh_expired_open_quote
                def send_boundary(monotonic_ns, observed_at):
                    record(LOGGER, trace_id, 'NATIVE_SEND_GATE_CONSUMED',
                           {'clock_id': CLOCK_ID, 'monotonic_ns': monotonic_ns, 'observed_at': utc_string(observed_at)}, **timing)
                native_options['on_send_boundary'] = send_boundary
            if native_preparation:
                async def retain_native(payload):
                    from src.broker_adapters.options import state_extension
                    proof = state_extension(active).preparation(payload)
                    await self.repository.retain_native(command, native, payload, proof=proof)
                native_options.update(retain_native=retain_native, option_shape=shape)
            result = await self.context.guarded_option_order(scope, native, authorize=authorize, check_authority=check, **native_options)
            require(result.status != "SUBMISSION_UNKNOWN", "OPTION_DISPATCH_UNKNOWN",
                    "Native submission has no conclusive acknowledgement. Wait for the original callback.")
            receipt = OptionDispatchReceipt(command_hash=command.payload_hash, native=dataclass_to_payload(result))
            receipt.check(command)
            await self.repository.finish(command, receipt)
            record(LOGGER, trace_id, 'NATIVE_DISPATCH_RESULT', mark(), **timing, outcome=result.status)
            return receipt
        except BaseException as exc:
            record(LOGGER, trace_id, 'NATIVE_DISPATCH_RESULT', mark(), **timing,
                   outcome='OPTION_DISPATCH_UNKNOWN' if started and not not_sent else getattr(exc, 'code', type(exc).__name__))
            if started and not not_sent:
                try:
                    await self.repository.finish(command)
                except Exception:
                    LOGGER.exception("Could not retain unknown option send %s", group.order_group_id)
                if isinstance(exc, Exception):
                    raise OptionDomainError("OPTION_DISPATCH_UNKNOWN", "Native outcome is unknown. Automatic resend is blocked.", status=503) from exc
            raise
