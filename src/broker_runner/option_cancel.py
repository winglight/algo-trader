"""One guarded native cancellation per durable Orders command."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone

from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options import OptionCancelRequest
from algo_trader_broker_sdk.submission_gate import order_fingerprint
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.cancel import OptionCancelCommand, OptionCancelReceipt
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, strict_json_loads, utc_datetime, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.order_events import client_order_reference

from .options_context import RunnerOptionContext
from .options_journal import _row


class GuardedOptionCancel:
    def __init__(self, dispatch):
        self.dispatch = dispatch

    async def receipt(self, command):
        async with self.dispatch.repository.sessions() as session:
            stored = await _row(session, "SELECT * FROM broker_option_cancel WHERE account_key=:key AND command_id=:id",
                {"key": account_key(command.request.context), "id": command.request.command_id})
        if stored is None:
            return None
        require(stored["command_hash"] == command.command_hash and strict_json_loads(stored["command_payload"]) == command.model_dump(mode="json"),
                "IDEMPOTENCY_CONFLICT", "Native cancellation changed its original command.")
        require(stored["phase"] == "ACKNOWLEDGED", "OPTION_CANCEL_UNKNOWN", "Cancellation outcome needs order reconciliation; it cannot be resent.")
        receipt = OptionCancelReceipt.model_validate(strict_json_loads(stored["receipt_payload"]))
        require(digest(receipt.model_dump(mode="json")) == stored["receipt_hash"], "CANCEL_RECEIPT_INVALID", "Stored cancellation receipt changed.")
        receipt.check(command)
        return receipt

    async def recover(self, command):
        receipt = await self.receipt(command)
        require(receipt is not None, "OPTION_CANCEL_NOT_FOUND", "No native cancellation attempt exists.")
        return receipt

    async def finish(self, command, receipt=None):
        wire = receipt.model_dump(mode="json") if receipt is not None else None
        async with self.dispatch.repository.sessions() as session:
            await session.execute("""UPDATE broker_option_cancel SET phase=:phase,receipt_payload=:receipt,receipt_hash=:hash,
                updated_at=UTC_TIMESTAMP(6) WHERE account_key=:key AND command_id=:id AND command_hash=:command_hash AND phase='SENDING'""",
                {"key": account_key(command.request.context), "id": command.request.command_id, "command_hash": command.command_hash,
                 "phase": "ACKNOWLEDGED" if wire else "UNKNOWN", "receipt": canonical_bytes(wire).decode() if wire else None,
                 "hash": digest(wire) if wire else None})

    async def retain_native(self, command, request, original, payload, *, proof):
        require(type(payload) is bytes and 0 < len(payload) <= 1024 * 1024,
                "NATIVE_CANCEL_INVALID", "Native cancellation evidence must be bounded bytes.")
        wire = strict_json_loads(payload)
        from src.broker_adapters.options.base import NativePreparationProof
        require(type(proof) is NativePreparationProof and proof.provider_id == command.request.context.broker
                and type(wire) is dict and proof.payload_hash == digest(wire)
                and proof.command_id == request.command_id and proof.parent_order_ref == command.parent_order_ref
                and proof.request_fingerprint == order_fingerprint(request)
                and proof.original_fingerprint == order_fingerprint(original),
                "NATIVE_CANCEL_INVALID", "Native cancellation differs from its original authorized order.")
        async with self.dispatch.repository.sessions() as session:
            params = dict(key=account_key(command.request.context), id=command.request.command_id)
            stored = await _row(session, """SELECT * FROM broker_option_cancel
                WHERE account_key=:key AND command_id=:id FOR UPDATE""", params)
            require(stored is not None and stored["command_hash"] == command.command_hash and stored["phase"] == "SENDING"
                    and stored["prepared_native_payload"] is None, "NATIVE_CANCEL_INVALID", "Cancellation has no unused durable send record.")
            await session.execute("""UPDATE broker_option_cancel SET prepared_native_payload=:payload,prepared_native_hash=:hash,
                updated_at=UTC_TIMESTAMP(6) WHERE account_key=:key AND command_id=:id""",
                {**params, "payload": canonical_bytes(wire).decode(), "hash": digest(wire)})

    async def submit(self, command):
        command = OptionCancelCommand.model_validate(command.model_dump(mode="json"))
        previous = await self.receipt(command)
        if previous is not None:
            return previous
        dispatch, group = self.dispatch, command.original.order_group
        require(dispatch.orders is not None, "DISPATCH_AUTHORITY_UNAVAILABLE", "Cancellation requires current Orders authority.")
        scope = (await dispatch.context.execution_scope(command.request.context)
                 if isinstance(dispatch.context, RunnerOptionContext) else RunnerOptionContext.scope(command.request.context))
        original = await dispatch.repository.native_request(scope, client_order_reference(command.request.context, group.order_group_id))
        require(original is not None and original.command_id == group.command_id and original.plan_hash == group.plan_hash
                and original.profile_id == scope.profile_id,
                "CANCEL_NATIVE_ORDER_UNRESOLVED", "The original native command must be retained before cancellation.")
        native = OptionCancelRequest(**dataclass_to_payload(scope), command_id=command.request.command_id,
            parent_order_ref=command.parent_order_ref, authorization_ref=command.command_hash,
            valid_until=utc_string(datetime.now(timezone.utc) + timedelta(seconds=30)))
        active, _ = await dispatch.context.current_account(scope)
        native_options = {}
        if getattr(active, "option_native_cancel_preparation_version", None) == 1:
            async def retain_native(payload):
                from src.broker_adapters.options import state_extension
                proof = state_extension(active).preparation(payload,cancel=True)
                await self.retain_native(command, native, original, payload, proof=proof)
            native_options["retain_native"] = retain_native
        approval, started = None, False
        def check():
            require(approval is not None and datetime.now(timezone.utc) < utc_datetime(native.valid_until),
                    "CANCEL_AUTHORIZATION_EXPIRED", "Cancellation window expired before the native boundary.")
            approval.check(command, datetime.now(timezone.utc))
        async def authorize():
            nonlocal approval, started
            approval = await dispatch.orders.authorize_cancel(command)
            check()
            async with dispatch.repository.sessions() as session:
                result = await session.execute("""INSERT IGNORE INTO broker_option_cancel
                    (account_key,command_id,command_hash,command_payload,phase,created_at,updated_at)
                    VALUES (:key,:id,:hash,:payload,'SENDING',UTC_TIMESTAMP(6),UTC_TIMESTAMP(6))""",
                    {"key": account_key(command.request.context), "id": command.request.command_id, "hash": command.command_hash,
                     "payload": canonical_bytes(command.model_dump(mode="json")).decode()})
                require(result.rowcount == 1, "OPTION_CANCEL_UNKNOWN", "A previous native cancellation already owns this command.")
            started = True
        try:
            # Alpaca takes a current-scope copy for its adapter API. The
            # persisted original request remains the authority for order ID,
            # terms and reconciliation.
            adapter_original = (replace(original, expected_generation=scope.expected_generation)
                                if group.execution_target.broker == 'ALPACA' else original)
            result = await dispatch.context.guarded_option_order(scope, native, authorize=authorize, check_authority=check,
                                                                 cancel_original=adapter_original, **native_options)
            receipt = OptionCancelReceipt(command_hash=command.command_hash, native=dataclass_to_payload(result))
            receipt.check(command)
            await self.finish(command, receipt)
            return receipt
        except BaseException as exc:
            if started:
                await self.finish(command)
                if isinstance(exc, Exception):
                    raise OptionDomainError("OPTION_CANCEL_UNKNOWN", "Cancellation requires order reconciliation; it will not be automatically repeated.", status=503) from exc
            raise
