"""Persist a close-price instruction and its cancellation in one transaction."""

from contextlib import asynccontextmanager
from urllib.parse import quote

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.cancel import OptionCancelRequest
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, decimal_value
from decimal import localcontext
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.models import CommandAccepted, OptionOrderGroupCommand
from ati_shared_sdk.common.options.reprice import OptionReplaceRequest

from .options_cancel import OptionCancelRepository
from .options_leases import OptionWriterLeaseRepository
from .options_ownership import group_event, payload
from .options_store import lock_account, row


class OptionRepriceRepository:
    def __init__(self, sessions):
        self.sessions = sessions

    async def request(self, group_id, request, *, issuer, details):
        request = OptionReplaceRequest.model_validate(request.model_dump(mode="json"))
        target, key = request.context, account_key(request.context)
        hashed = digest([group_id, issuer, request.model_dump(mode="json")])
        async with self.sessions() as session:
            await lock_account(session, target)
            prior = await row(session, "SELECT * FROM option_reprice_request WHERE account_key=:key AND command_id=:id",
                {"key": key, "id": request.command_id})
            if prior:
                require(prior["request_hash"] == hashed, "IDEMPOTENCY_CONFLICT", "Replacement ID already has another price instruction.")
                return CommandAccepted.model_validate(payload(prior["accepted_receipt"]))
            state = await row(session, "SELECT * FROM option_order_group WHERE account_key=:key AND group_id=:id", {"key": key, "id": group_id})
            require(state is not None, "ORDER_GROUP_NOT_FOUND", "No group exists in this account.")
            command = OptionOrderGroupCommand.model_validate(payload(state["request"]))
            group = command.order_group
            require((issuer, group.action) in {("risk", "CLOSE"), ("options", "OPEN")},
                    "REPRICE_AUTHORITY_UNAVAILABLE", "Repricing requires the action's owning service.")
            if group.action == "OPEN":
                require(details.active_close_intent_id is None, "ENTRY_REPLACEMENT_BLOCKED", "An exit intent prevents entry repricing.")
                with localcontext() as context:
                    context.prec = 160
                    require(decimal_value(request.new_signed_limit) <= decimal_value(details.spec.order_policy.entry_signed_limit)
                            + decimal_value(details.spec.order_policy.max_adverse_slippage),
                            "PRICE_POLICY_EXCEEDED", "Entry repricing exceeds the original adverse slippage bound.")
            require(details.session.protection_session_id == group.protection_session_id and details.session.execution_target == target
                    and details.session.status != "CLOSED" and not details.residual_exit,
                    "PROTECTION_SCOPE_CONFLICT", "Price changes belong to the current normal exit intent.")
            await OptionWriterLeaseRepository(self.sessions).assert_writer(session, target, group.protection_session_id,
                details.session.guardian_epoch, owner=details.session.guardian_owner)
            require(state["resource_version"] == request.expected_version, "VERSION_CONFLICT", "Group changed before repricing.")
            require(state["status"] != "FILLED", "ORDER_ALREADY_TERMINAL", "A fully filled order has no quantity to reprice.")
            known_quotes = {command.quote_snapshot_hash}
            if details.market_evidence is not None:
                known_quotes.add(details.market_evidence.snapshot_hash)
            require(request.quote_snapshot_hash in known_quotes, "REPRICE_QUOTE_UNKNOWN", "The price instruction must reference an observed quote.")
            existing = await row(session, "SELECT command_id FROM option_reprice_request WHERE account_key=:key AND group_id=:id",
                {"key": key, "id": group_id})
            require(existing is None, "REPLACE_ALREADY_REQUESTED", "This order already has a retained replacement instruction.")
            if state["status"] not in {"CANCEL_PENDING", "CANCELED", "REJECTED", "EXPIRED"}:
                @asynccontextmanager
                async def bound_session():
                    yield session
                await OptionCancelRepository(bound_session).request(group_id, OptionCancelRequest(context=target,
                    command_id="reprice-cancel-" + hashed, expected_version=request.expected_version, reason="REPRICE"),
                    issuer=issuer, details=details)
                state = await row(session, "SELECT * FROM option_order_group WHERE group_id=:id", {"id": group_id})
            state["resource_version"] += 1
            accepted = CommandAccepted(command_id=request.command_id, status="ACCEPTED", resource_id=group_id,
                resource_version=state["resource_version"], status_url="/internal/options/v1/order-groups/" + quote(group_id, safe=""),
                correlation_id=digest([key, request.command_id]))
            await session.execute("""INSERT INTO option_reprice_request
                (account_key,command_id,group_id,request_hash,request_payload,accepted_receipt,phase,created_at)
                VALUES (:key,:id,:group,:hash,:payload,:accepted,'PENDING',UTC_TIMESTAMP(6))""",
                {"key": key, "id": request.command_id, "group": group_id, "hash": hashed,
                 "payload": canonical_bytes(request.model_dump(mode="json")).decode(),
                 "accepted": canonical_bytes(accepted.model_dump(mode="json")).decode()})
            await session.execute("UPDATE option_order_group SET resource_version=:version,updated_at=UTC_TIMESTAMP(6) WHERE group_id=:id",
                {"id": group_id, "version": state["resource_version"]})
            await group_event(session, state, "REPLACE_REQUESTED", {"command_id": request.command_id, "request_hash": hashed})
            return accepted
