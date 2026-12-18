"""Persist a price instruction and its cancellation in one transaction."""

from contextlib import asynccontextmanager
from copy import copy
from datetime import timezone
from urllib.parse import quote

from ati_shared_sdk.common.options.account_evidence import account_key, execution_account_key
from ati_shared_sdk.common.options.cancel import OptionCancelRequest
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, utc_datetime
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import CommandAccepted, OptionExecutionSpec, OptionOrderGroupCommand
from ati_shared_sdk.common.options.reprice import ConfirmedOpenRepriceResult, OptionReplaceRequest, opening_remaining

from .options_cancel import OptionCancelRepository
from .options_leases import OptionWriterLeaseRepository
from .options_ownership import group_event, payload, rows
from .options_store import lock_account, row


class OptionRepriceRepository:
    def __init__(self, sessions):
        self.sessions = sessions

    async def prior(self, group_id, request, issuer):
        async with self.sessions() as session:
            previous = await row(session, "SELECT * FROM option_reprice_request WHERE account_key=:key AND command_id=:id",
                {"key": account_key(request.context), "id": request.command_id})
            if previous is not None:
                check_instruction(previous, group_id, request, issuer)
                return CommandAccepted.model_validate(payload(previous["accepted_receipt"]))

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
            require((issuer, group.action) in {("risk", "CLOSE"), ("risk", "REDUCE_RESIDUAL"), ("options", "OPEN")},
                    "REPRICE_AUTHORITY_UNAVAILABLE", "Repricing requires the action's owning service.")
            confirmed = group.action == "OPEN" and group.reservation_id is None
            if confirmed:
                # A scheduled opening has authority for one exact limit only.
                # Reject before cancellation. Guardian close/reduction prices
                # use the independent close permit below, even after revocation.
                require(not group.round_id.startswith('auto_'), 'ENTRY_REPLACEMENT_BLOCKED',
                        'A scheduled opening cannot be repriced under its original grant.')
                require(details is None and state["open_round_key"] == digest([key, group.round_id]),
                    "ENTRY_REPLACEMENT_BLOCKED", "Only the current user-confirmed opening can be repriced.")
                require(state["status"] not in {"CANCEL_PENDING", "CANCELED", "REJECTED", "EXPIRED"},
                    "ENTRY_REPLACEMENT_BLOCKED", "An opening already being canceled cannot be repriced.")
                require(await row(session, """SELECT group_id FROM option_order_group WHERE account_key=:key
                    AND session_id=:id AND action<>'OPEN' LIMIT 1""", {"key": key, "id": group.protection_session_id}) is None,
                    "ENTRY_REPLACEMENT_BLOCKED", "An exiting round cannot reopen.")
            else:
                require(group.action in {"CLOSE", "REDUCE_RESIDUAL"}, "RESERVED_ENTRY_RETIRED", "Reserved option openings cannot be repriced.")
            if not confirmed:
                require(details.session.protection_session_id == group.protection_session_id
                        and execution_account_key(details.session.execution_target) == execution_account_key(target)
                        and details.session.status != "CLOSED",
                        "PROTECTION_SCOPE_CONFLICT", "Price changes belong to the current normal exit intent.")
                require(details.session.active_close_group_id == group_id and not details.close_cancel_group_id
                        and 'EXIT_SESSION_EXPIRED' not in details.health_reasons,
                        'CLOSE_CONTROL_UNAVAILABLE', 'Only the current normal close can be repriced.')
                from ati_shared_sdk.common.options.canonical import decimal_value
                market = details.market_evidence
                shape = market.execution_shape if market is not None else None
                if shape is not None:
                    price = decimal_value(request.new_signed_limit)
                    tick = shape.get('net_tick')
                    require(tick is None or price % decimal_value(tick) == 0, 'PRICE_OFF_TICK', 'Close price must follow the native net tick.')
                    require(price != 0 or shape.get('zero_net_price'), 'PRICE_DIRECTION_INVALID', 'This route does not accept a zero net price.')
                await OptionWriterLeaseRepository(self.sessions).assert_writer(session, target, group.protection_session_id,
                    details.session.guardian_epoch, owner=details.session.guardian_owner)
            require(state["resource_version"] == request.expected_version, "VERSION_CONFLICT", "Group changed before repricing.")
            require(state["status"] != "FILLED", "ORDER_ALREADY_TERMINAL", "A fully filled order has no quantity to reprice.")
            known_quotes = {command.quote_snapshot_hash}
            if details is not None and details.market_evidence is not None:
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


def check_instruction(instruction, group_id, request, issuer="options"):
    require(instruction["group_id"] == group_id and instruction["request_hash"] ==
        digest([group_id, issuer, request.model_dump(mode="json")]),
        "IDEMPOTENCY_CONFLICT", "Replacement ID already has another price instruction.")


async def finish_confirmed_open(repository, ownership, group_id, request, *, adapter, abandon=False, on_admitted=None):
    from ati_shared_sdk.common.options.confirmed_open import ConfirmedOptionOpen
    from ati_shared_sdk.common.options.contract import content_hash
    from ati_shared_sdk.common.options.protection import require_terminal_orders
    from .options_terminal import same_round_projection, terminal_groups

    target, key = request.context, account_key(request.context)
    args = {"key": key, "id": request.command_id, "group": group_id}
    lookup = "SELECT * FROM option_reprice_request WHERE account_key=:key AND command_id=:id"
    terminal = {"FILLED", "CANCELED", "REJECTED", "EXPIRED"}

    def result(status, **values):
        return ConfirmedOpenRepriceResult(command_id=request.command_id, previous_group_id=group_id,
            status=status, **values)

    async def inspect(session):
        instruction = await row(session, lookup, args)
        require(instruction is not None, "REPRICE_NOT_FOUND", "No such accepted price instruction.")
        check_instruction(instruction, group_id, request)
        state = await row(session, "SELECT * FROM option_order_group WHERE account_key=:key AND group_id=:group", args)
        original = OptionOrderGroupCommand.model_validate(payload(state["request"]))
        g = original.order_group
        require(g.action == "OPEN" and g.reservation_id is None
                and execution_account_key(g.execution_target) == execution_account_key(target),
            "REPRICE_SCOPE_CHANGED", "This instruction does not belong to a confirmed opening.")
        return instruction, state, original

    async def resolve(session, *, observed=None, adapter_id=None):
        await lock_account(session, target)
        instruction, state, original = await inspect(session)
        g = original.order_group
        if instruction["phase"] == "REPLACED":
            return result("ACCEPTED", successor_group_id=instruction["successor_group_id"])
        if instruction["phase"] == "SUPERSEDED":
            return result("SUPERSEDED", reason="ENTRY_ALREADY_FILLED" if state["status"] == "FILLED" else "REPRICE_SUPERSEDED")
        reason = None
        now = (await repository.leases._now(session)).replace(tzinfo=timezone.utc)
        if abandon:
            reason = "USER_CLOSE_SUPERSEDES_OPEN_REPRICE"
        elif g.round_id.startswith('auto_'):
            # Resolve old pending instructions without reconstructing a
            # manual confirmation or issuing a new automatic opening.
            reason = "ENTRY_REPLACEMENT_BLOCKED"
        elif state["status"] == "FILLED":
            reason = "ENTRY_ALREADY_FILLED"
        elif now >= utc_datetime(original.expires_at):
            reason = "ENTRY_WINDOW_CLOSED"
        elif (await row(session, """SELECT group_id FROM option_order_group WHERE account_key=:key
                AND session_id=:id AND action<>'OPEN' LIMIT 1""", {"key": key, "id": g.protection_session_id})
                or await row(session, """SELECT receipt_hash FROM option_terminal_reconciliation WHERE account_key=:key
                AND session_id=:id LIMIT 1""", {"key": key, "id": g.protection_session_id})):
            reason = "ENTRY_REPLACEMENT_BLOCKED"
        if reason is None and (state["status"] not in terminal or observed is None):
            return result("WAITING")
        if reason is None:
            @asynccontextmanager
            async def bound_session():
                yield session
            source = copy(ownership.repository)
            source.sessions = bound_session
            orders = await source.snapshot(target, observed_runner_head=await source._cursor(session, key),
                protection_query=observed.query)
            require(same_round_projection(observed, orders),
                "REPLACEMENT_EVIDENCE_CHANGED", "The original round changed during replacement.")
            now = (await repository.leases._now(session)).replace(tzinfo=timezone.utc)
            spec = OptionExecutionSpec.model_validate(payload(state["frozen_spec"]))
            require_terminal_orders(observed, None, now=now)
            require_terminal_orders(orders, None, now=now)
            await terminal_groups(session, orders, None)
            try:
                remaining = opening_remaining(spec, orders)
            except OptionDomainError as exc:
                if exc.code not in {"ENTRY_ALREADY_FILLED", "RESIDUAL_EXPOSURE", "ENTRY_REPLACEMENT_BLOCKED"}:
                    raise
                reason = exc.code
        if reason is not None:
            await session.execute("""UPDATE option_reprice_request SET phase='SUPERSEDED'
                WHERE account_key=:key AND command_id=:id""", args)
            state["resource_version"] += 1
            await session.execute("UPDATE option_order_group SET resource_version=:version,updated_at=UTC_TIMESTAMP(6) WHERE group_id=:group",
                {**args, "version": state["resource_version"]})
            await group_event(session, state, "OPEN_REPRICE_SUPERSEDED", {"command_id": request.command_id, "reason": reason})
            return result("SUPERSEDED", reason=reason)

        successor = "reprice-" + digest([key, group_id, request.command_id])
        wire = original.model_dump(mode="json")
        wire["order_group"].update(order_group_id=successor, command_id=successor,
            groups=remaining, signed_limit=request.new_signed_limit)
        wire["payload_hash"] = content_hash("OptionOrderGroupCommand", wire)
        command = OptionOrderGroupCommand.model_validate(wire)
        from .options_groups import OptionOrderGroupRepository
        @asynccontextmanager
        async def bound_session():
            yield session
        await OptionOrderGroupRepository(bound_session).accept(command, spec, issuer="options",
            guardian_instance_id="orders-confirmed-open", adapter_id=adapter_id,
            confirmed_open=True, confirmed_reprice=(group_id, request))
        await session.execute("""UPDATE option_reprice_request SET phase='REPLACED',successor_group_id=:successor
            WHERE account_key=:key AND command_id=:id""", {**args, "successor": successor})
        if on_admitted is not None:
            session.after_commit(lambda: on_admitted(command))
        return result("ACCEPTED", successor_group_id=successor)

    async with repository.sessions() as session:
        initial = await resolve(session)
        if initial.status != "WAITING":
            return initial
        _, state, original = await inspect(session)
        if state["status"] not in terminal:
            return initial
        spec = OptionExecutionSpec.model_validate(payload(state["frozen_spec"]))
    require(ownership is not None, "ORDERS_EVIDENCE_UNAVAILABLE", "Replacement needs the original order journal.")
    scope = ConfirmedOptionOpen(order_id=original.order_group.round_id, spec=spec).scope()
    observed = await ownership.protection_snapshot(scope)
    if any(item.order_group.status not in terminal or item.progress_reasons for item in observed.groups):
        return initial
    adapter_id = await adapter(target)
    try:
        async with repository.sessions() as session:
            return await resolve(session, observed=observed, adapter_id=adapter_id)
    except OptionDomainError as error:
        if error.code != "ORDER_EVIDENCE_PENDING":
            raise
        # The final account-wide gate found an unresolved broker callback.
        # The transaction rolled back, so the same price instruction can
        # resume when the original journal has a resolved ownership view.
        return result("WAITING", reason=error.code)


async def transfer_confirmed_open(session, command, proof):
    previous_id, request = proof
    group = command.order_group
    key = account_key(group.execution_target)
    params = {"key": key, "id": previous_id, "command": request.command_id}
    instruction = await row(session, """SELECT * FROM option_reprice_request
        WHERE account_key=:key AND command_id=:command AND phase='PENDING'""", params)
    require(instruction is not None, "REPRICE_NOT_FOUND", "The accepted instruction is no longer pending.")
    check_instruction(instruction, previous_id, request)
    state = await row(session, "SELECT * FROM option_order_group WHERE account_key=:key AND group_id=:id", params)
    original = OptionOrderGroupCommand.model_validate(payload(state["request"]))
    previous = original.order_group
    require(state["open_round_key"] == digest([key, group.round_id]) and state["status"] in {"CANCELED", "REJECTED", "EXPIRED"}
        and previous.reservation_id is None and original.quote_snapshot_hash == command.quote_snapshot_hash == request.quote_snapshot_hash
        and group.signed_limit == request.new_signed_limit
        and previous.model_dump(exclude={"order_group_id","command_id","groups","signed_limit"}) ==
            group.model_dump(exclude={"order_group_id","command_id","groups","signed_limit"}),
        "REPRICE_SCOPE_CHANGED", "The successor must retain its original round, legs and confirmed price instruction.")
    await check_confirmed_remainder(session, command, previous_id=previous_id)
    state["resource_version"] += 1
    await session.execute("""UPDATE option_order_group SET open_round_key=NULL,resource_version=:version,
        updated_at=UTC_TIMESTAMP(6) WHERE group_id=:id""", {**params, "version": state["resource_version"]})
    await group_event(session, state, "OPEN_REPLACED", {"next_group_id": group.order_group_id, "command_id": request.command_id})


async def check_confirmed_remainder(session, command, *, previous_id=None):
    """Recheck quantities again at the final native dispatch boundary."""
    group = command.order_group
    data = await rows(session, """SELECT g.group_id,g.action,g.status,g.frozen_spec,l.leg_id,l.filled_contracts
        FROM option_order_group g JOIN option_order_leg l ON l.group_id=g.group_id
        WHERE g.account_key=:key AND g.session_id=:session AND g.group_id<>:id""",
        {"key": account_key(group.execution_target), "session": group.protection_session_id, "id": group.order_group_id})
    require(data and (previous_id is None or any(item["group_id"] == previous_id for item in data))
        and all(item["action"] == "OPEN" and item["status"] in {"FILLED", "CANCELED", "REJECTED", "EXPIRED"} for item in data),
        "ENTRY_REPLACEMENT_BLOCKED", "An active predecessor or closing order prevents another opening.")
    frozen = payload(data[0]["frozen_spec"])
    fills = {leg.leg_id: 0 for leg in group.legs}
    for item in data:
        fills[item["leg_id"]] += int(item["filled_contracts"])
    require(all(fills[leg.leg_id] == (frozen["groups"] - group.groups) * leg.ratio_qty for leg in group.legs),
        "REPLACEMENT_EVIDENCE_CHANGED", "Previous opening fills no longer match the exact remaining quantity.")
