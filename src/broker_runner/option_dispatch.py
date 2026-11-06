"""Durable normal option sends through the existing verified connection."""

import logging
from datetime import datetime, timezone

from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.submission_gate import order_fingerprint
from algo_trader_broker_sdk.options import OptionExecutionRequest, OptionLegIntent, option_from_payload
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, strict_json_loads, utc_datetime
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import EconomicLeg, OptionOrderGroupCommand
from ati_shared_sdk.common.options.option_dispatch import OptionDispatchReceipt
from ati_shared_sdk.common.options.order_events import client_order_reference
from ati_shared_sdk.common.options.residual import execution_structure
from ati_shared_sdk.common.options.semantics import execution_status_available
from .options_context import RunnerOptionContext
from .options_journal import _row

LOGGER = logging.getLogger(__name__)


class OptionDispatchRepository:
    def __init__(self, sessions):
        self.sessions = sessions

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
        async with self.sessions() as session:
            stored = await _row(session, "SELECT * FROM broker_option_dispatch WHERE account_key=:key AND group_id=:id",
                {"key": account_key(command.order_group.execution_target), "id": command.order_group.order_group_id})
            if stored is None:
                return None
            require(stored["command_hash"] == command.payload_hash and strict_json_loads(stored["request_payload"]) == command.model_dump(mode="json"),
                    "IDEMPOTENCY_CONFLICT", "Native option command cannot be changed.")
            require(stored["phase"] == "ACKNOWLEDGED", "OPTION_DISPATCH_UNKNOWN", "Native outcome requires reconciliation; the command cannot be resent.")
            receipt = OptionDispatchReceipt.model_validate(strict_json_loads(stored["receipt_payload"]))
            require(digest(receipt.model_dump(mode="json")) == stored["receipt_hash"], "DISPATCH_RECEIPT_INVALID", "Stored native receipt changed.")
            receipt.check(command)
            return receipt

    async def begin(self, command, approval, native):
        group = command.order_group
        async with self.sessions() as session:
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
    def __init__(self, repository, context, *, orders=None):
        self.repository, self.context, self.orders = repository, context, orders

    async def recover(self, command):
        receipt = await self.repository.receipt(command)
        require(receipt is not None, "OPTION_DISPATCH_NOT_FOUND", "No native attempt is retained for this command.")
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
        started = False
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
            require(datetime.now(timezone.utc) < utc_datetime(caps.expires_at), "CAPABILITY_EXPIRED", "Native capabilities expired before send.")
        async def authorize():
            nonlocal approval, started
            # Only this final boundary grants authority. The preceding work
            # reads immutable qualification, never Risk approval or funds.
            approval = await self.orders.authorize_option(command)
            check()
            await self.repository.begin(command, approval, native)
            started = True
        try:
            native_options = {}
            if getattr(active, "option_native_preparation_version", None) == 1:
                async def retain_native(payload):
                    from src.broker_adapters.options import state_extension
                    proof = state_extension(active).preparation(payload)
                    await self.repository.retain_native(command, native, payload, proof=proof)
                native_options = dict(retain_native=retain_native, option_shape=shape)
            result = await self.context.guarded_option_order(scope, native, authorize=authorize, check_authority=check, **native_options)
            require(result.status != "SUBMISSION_UNKNOWN", "OPTION_DISPATCH_UNKNOWN",
                    "Native submission has no conclusive acknowledgement; reconcile without resending.")
            receipt = OptionDispatchReceipt(command_hash=command.payload_hash, native=dataclass_to_payload(result))
            receipt.check(command)
            await self.repository.finish(command, receipt)
            return receipt
        except BaseException as exc:
            if started:
                try:
                    await self.repository.finish(command)
                except Exception:
                    LOGGER.exception("Could not retain unknown option send %s", group.order_group_id)
                if isinstance(exc, Exception):
                    raise OptionDomainError("OPTION_DISPATCH_UNKNOWN", "Native outcome requires reconciliation; automatic resend is blocked.", status=503) from exc
            raise
