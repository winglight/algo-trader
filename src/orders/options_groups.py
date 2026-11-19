"""Orders' atomic intake journal and owned closing-quantity reservations.

This repository accepts already authenticated, server-fetched plan/permit
evidence. It never submits to a broker. Durable outbox workers must separately
claim Risk and pass all live gates before transitioning to SENDING.
"""

from decimal import Decimal, localcontext
from datetime import timedelta
from urllib.parse import quote
from uuid import uuid4

from algo_trader_broker_sdk.metadata import empty_adapter_metadata
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, decimal_value, digest, utc_datetime
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import ClosePermit, CommandAccepted, OptionExecutionSpec, OptionOrderGroupCommand
from ati_shared_sdk.common.options.semantics import SUPPORTED_STRUCTURES, structure_family, validate_command_for_spec

from .options_leases import OptionWriterLeaseRepository
from .options_ownership import group_event, payload, project_ownership, rows
from .options_store import has_confirmed_opening, lock_account, row
from .options_progress import ensure_client_reference


class OptionOrderGroupRepository:
    def __init__(self, session_factory):
        self.sessions = session_factory
        self.leases = OptionWriterLeaseRepository(session_factory)

    async def _event(self, session, state, kind, data):
        await group_event(session, state, kind, data)

    async def accepted(self, command):
        """Recover an admission receipt without treating it as send authority."""
        async with self.sessions() as session:
            await lock_account(session, command.order_group.execution_target)
            previous = await row(session, "SELECT payload_hash,accepted_receipt FROM option_order_group WHERE account_key=:key AND command_id=:command",
                {"key": account_key(command.order_group.execution_target), "command": command.order_group.command_id})
            if previous is None:
                return None
            require(previous["payload_hash"] == command.payload_hash, "IDEMPOTENCY_CONFLICT", "Command ID has different group contents.")
            return CommandAccepted.model_validate(payload(previous["accepted_receipt"]))

    @staticmethod
    def _validate(command, spec, issuer, permit, replacement_receipt=None, confirmed_reprice=False):
        command = OptionOrderGroupCommand.model_validate(command)
        spec = OptionExecutionSpec.model_validate(spec)
        wire, plan = command.model_dump(mode="json"), spec.model_dump(mode="json")
        validate_command_for_spec(wire, plan)
        require(structure_family(plan["legs"]) in SUPPORTED_STRUCTURES, "UNSUPPORTED_STRUCTURE", "Unknown execution structure.")
        group = command.order_group
        require(issuer in ({"options"} if group.action == "OPEN" else {"risk", "EMERGENCY"}), "SERVICE_SCOPE_DENIED", "Only the action's service may author this group.")
        require(all(value == value.strip() for value in (group.order_group_id, group.command_id, group.intent_id,
            group.basket_id, group.round_id, group.protection_session_id, *(leg.leg_id for leg in group.legs))),
            "GROUP_ID_INVALID", "Journal identifiers cannot contain surrounding whitespace.")
        expected = {binding.leg_id: binding for binding in spec.bindings}
        require(all(binding == expected.get(binding.leg_id) for binding in command.bindings),
                "CONTRACT_MISMATCH", "Command bindings differ from the frozen plan.")
        require(all(group.groups * leg.ratio_qty <= 2**53 - 1 for leg in group.legs), "QUANTITY_EXCEEDED", "Leg target exceeds exact wire range.")
        if group.action == "OPEN":
            require(permit is None, "ORDER_AUTHORITY_INVALID", "An opening group cannot consume a close permit.")
            with localcontext() as context:
                context.prec = 160
                require(confirmed_reprice or decimal_value(group.signed_limit) <= decimal_value(spec.order_policy.entry_signed_limit)
                        + (decimal_value(spec.order_policy.max_adverse_slippage) if replacement_receipt else 0),
                        "PRICE_POLICY_EXCEEDED", "Opening limit is worse than the confirmed entry policy.")
        else:
            require(permit is not None, "CLOSE_PERMIT_REQUIRED", "Closing requires Risk-fetched permit evidence.")
            permit = ClosePermit.model_validate(permit)
            require((permit.permit_id, permit.protection_session_id, permit.round_id, permit.order_group_id,
                     permit.guardian_epoch, permit.execution_target, permit.closing_lot_allocations, permit.payload_hash) ==
                    (group.close_permit_id, group.protection_session_id, group.round_id, group.order_group_id,
                     group.guardian_epoch, group.execution_target, command.closing_lot_allocations, command.payload_hash),
                    "CLOSE_PERMIT_MISMATCH", "Close permit is bound to another exact command.")
        return command, spec, permit

    async def accept(self, command: OptionOrderGroupCommand, spec: OptionExecutionSpec, *, issuer: str,
                     guardian_instance_id: str, adapter_id: str, close_permit: ClosePermit | None = None,
                     replacement_receipt=None, confirmed_open=False, confirmed_reprice=None) -> CommandAccepted:
        require(isinstance(adapter_id, str) and bool(adapter_id.strip()), "ADAPTER_ID_REQUIRED", "Orders needs a Runner-attested adapter identity.")
        command, spec, close_permit = self._validate(command, spec, issuer, close_permit, replacement_receipt,
            confirmed_reprice=confirmed_reprice is not None)
        require(type(guardian_instance_id) is str and 0 < len(guardian_instance_id) <= 128 and guardian_instance_id == guardian_instance_id.strip(),
                "WRITER_REQUEST_INVALID", "A verified current Guardian instance is required.")
        group, target = command.order_group, command.order_group.execution_target
        require(confirmed_open == (group.action == "OPEN" and group.reservation_id is None)
                and (not confirmed_open or replacement_receipt is None)
                and (confirmed_reprice is None or confirmed_open),
                "ORDER_AUTHORITY_INVALID", "Unreserved openings require the confirmed-order endpoint.")
        key, identity = account_key(target), group.order_group_id
        async with self.sessions() as session:
            await lock_account(session, target)
            prior = await row(session, "SELECT * FROM option_order_group WHERE account_key=:key AND command_id=:command",
                {"key": key, "command": group.command_id})
            if prior:
                require(prior["payload_hash"] == command.payload_hash, "IDEMPOTENCY_CONFLICT", "Command ID has different group contents.")
                return CommandAccepted.model_validate(payload(prior["accepted_receipt"]))
            if issuer == "EMERGENCY":
                from .options_emergency import active
                emergency = await active(session, target, group.protection_session_id)
                require(emergency is not None and emergency.details.close_authorization is not None
                        and emergency.details.close_authorization.command == command and emergency.details.spec == spec,
                        "EMERGENCY_AUTHORIZATION_REQUIRED", "Only Orders' retained emergency authority may admit this close.")
            terminal = await row(session, "SELECT receipt_hash FROM option_terminal_reconciliation WHERE account_key=:key AND session_id=:id LIMIT 1",
                {"key": key, "id": group.protection_session_id})
            if terminal is not None:
                from .options_recovery import allow_terminal_close
                await allow_terminal_close(session, group)
            if not confirmed_open:
                await self.leases.assert_writer(session, target, group.protection_session_id, group.guardian_epoch, owner=guardian_instance_id)
            now = await self.leases._now(session)
            require(now < utc_datetime(command.expires_at).replace(tzinfo=None), "QUOTE_EXPIRED", "Order command's quote validity expired.")
            if close_permit:
                permit_expiry = utc_datetime(close_permit.expires_at).replace(tzinfo=None)
                require(now < permit_expiry, "CLOSE_PERMIT_EXPIRED", "Risk close permit expired.")
                require(permit_expiry <= now + timedelta(seconds=10), "CLOSE_PERMIT_INVALID", "Normal close permits cannot exceed a ten-second validity window.")
            existing_session = await row(session, "SELECT basket_id,round_id,plan_hash FROM option_order_group WHERE session_id=:id LIMIT 1",
                {"id": group.protection_session_id})
            require(existing_session is None or (existing_session["basket_id"], existing_session["round_id"], existing_session["plan_hash"]) ==
                    (group.basket_id, group.round_id, group.plan_hash), "PROTECTION_SESSION_CONFLICT", "Protection session is bound to another frozen round.")
            projection = await project_ownership(session, target)
            scoped_close = group.action != 'OPEN' and await has_confirmed_opening(session, group)
            if scoped_close:
                unresolved = await row(session, """SELECT group_id FROM option_order_group WHERE account_key=:key
                    AND session_id=:id AND (status NOT IN ('FILLED','CANCELED','REJECTED','EXPIRED')
                        OR JSON_LENGTH(progress_reasons)>0) LIMIT 1""", {"key": key, "id": group.protection_session_id})
                require(unresolved is None, "ORDER_RECONCILIATION_REQUIRED", "Prior orders in this round must be terminal.")
            elif not confirmed_open:
                require(not projection.reasons, "OWNERSHIP_REVIEW_REQUIRED", "Financial ownership requires reconciliation before new groups.")
                unresolved = await row(session, """SELECT receipt_id FROM option_order_raw_inbox
                    WHERE account_key=:key AND processing_state<>'APPLIED' LIMIT 1""", {"key": key})
                unallocated = await row(session, """SELECT group_id FROM option_order_group WHERE account_key=:key
                    AND progress_reasons IS NOT NULL AND JSON_LENGTH(progress_reasons)>0 LIMIT 1""", {"key": key})
                require(unresolved is None and unallocated is None, "ORDER_RECONCILIATION_REQUIRED", "Unresolved broker evidence blocks new group admission.")
            if group.action == "OPEN":
                from .options_recovery import require_entry_clear
                if not confirmed_open:
                    await require_entry_clear(session, target)
                if replacement_receipt is not None:
                    from .options_replacement import transfer_open_slot
                    await transfer_open_slot(session, command, spec, replacement_receipt)
                if confirmed_reprice is not None:
                    from .options_reprice import transfer_confirmed_open
                    await transfer_confirmed_open(session, command, confirmed_reprice)
                occupied = await row(session, "SELECT group_id FROM option_order_group WHERE open_round_key=:round",
                    {"round": digest([key, group.round_id])})
                require(occupied is None, "ROUND_OPEN_ALREADY_ACCEPTED", "A new command cannot open the same round again.")
                for leg in group.legs:
                    require(not any(lot.basket_id != group.basket_id and lot.contract_id == leg.contract_id and
                        lot.signed_remaining * (1 if leg.side == "BUY" else -1) < 0 for lot in projection.lots.values()),
                        "CROSS_BASKET_OPPOSITE_EXPOSURE", "Opening would offset another basket's owned exposure.")
                    opposite = await row(session, """SELECT l.group_id FROM option_order_leg l JOIN option_order_group g ON g.group_id=l.group_id
                        WHERE g.account_key=:key AND g.basket_id<>:basket AND g.action='OPEN'
                        AND g.status NOT IN ('FILLED','CANCELED','REJECTED','EXPIRED') AND l.contract_id=:contract AND l.side<>:side LIMIT 1""",
                        {"key": key, "basket": group.basket_id, "contract": leg.contract_id, "side": leg.side})
                    require(opposite is None, "CROSS_BASKET_OPPOSITE_EXPOSURE", "Another basket has an opposite opening order in flight.")
            else:
                opening = await row(session, """SELECT group_id FROM option_order_group WHERE account_key=:key
                    AND session_id=:id AND action='OPEN' AND JSON_EXTRACT(request,'$.order_group.reservation_id') = 'null'
                    AND status NOT IN ('FILLED','CANCELED','REJECTED','EXPIRED') LIMIT 1""",
                    {"key": key, "id": group.protection_session_id})
                require(opening is None, "OPENING_STILL_WORKING", "The remaining opening must terminate before a closing order.")
                attempts = await row(session, """SELECT COUNT(*) AS n FROM option_order_group
                    WHERE account_key=:key AND intent_id=:intent AND admission_phase='AUTHORIZED'""", {"key": key, "intent": group.intent_id})
                require(attempts["n"] < spec.order_policy.max_attempts, "MAX_ORDER_ATTEMPTS", "The exit intent exhausted its native attempt limit.")
                if replacement_receipt is not None:
                    from .options_replacement import transfer_close_slot
                    await transfer_close_slot(session, command, replacement_receipt)
                occupied = await row(session, "SELECT group_id FROM option_order_group WHERE active_close_key=:id", {"id": group.protection_session_id})
                require(occupied is None, "ACTIVE_CLOSE_EXISTS", "An existing closing group still holds this session's slot.")
                for allocation in command.closing_lot_allocations:
                    lot = await row(session, """SELECT l.*,g.session_id,g.plan_hash FROM option_owned_lot l
                        JOIN option_order_group g ON g.group_id=l.group_id WHERE l.lot_id=:id""", {"id": allocation.lot_id})
                    leg = next(leg for leg in group.legs if leg.leg_id == allocation.leg_id)
                    require(lot is not None and (lot["account_key"], lot["basket_id"], lot["round_id"], lot["leg_id"],
                        lot["contract_id"], lot["session_id"], lot["plan_hash"], lot["direction"]) ==
                        (key, group.basket_id, group.round_id, leg.leg_id, leg.contract_id, group.protection_session_id,
                         group.plan_hash, 1 if leg.side == "SELL" else -1), "CLOSE_OWNERSHIP_CONFLICT", "Closing lot belongs to another frozen leg or owner.")
                    require(int(lot["open_contracts"]) - int(lot["closed_contracts"]) - int(lot["reserved_close_contracts"]) >= allocation.contracts,
                            "CLOSE_QUANTITY_EXCEEDED", "Requested close exceeds the unreserved owned quantity.")
                if group.action == "REDUCE_RESIDUAL":
                    long_close = sum(group.groups * leg.ratio_qty for leg in group.legs if leg.side == "SELL")
                    short_close = sum(group.groups * leg.ratio_qty for leg in group.legs if leg.side == "BUY")
                    owned = [lot for lot in projection.lots.values() if (lot.basket_id, lot.round_id) == (group.basket_id, group.round_id)]
                    # P0 same-expiry single-leg/vertical scope. Never sell a
                    # protective long while leaving an uncovered owned short.
                    longs = sum(max(0, lot.signed_remaining) for lot in owned)
                    shorts = sum(max(0, -lot.signed_remaining) for lot in owned)
                    require(not long_close or longs - long_close >= shorts - short_close,
                            "RESIDUAL_CLOSE_WOULD_UNCOVER_SHORT", "Close the short exposure before removing its protective long.")
            receipt = CommandAccepted(command_id=group.command_id, status="ACCEPTED", resource_id=identity, resource_version=1,
                status_url="/internal/options/v1/order-groups/" + quote(identity, safe=""), correlation_id=digest([key, group.command_id]))
            creation = uuid4().hex
            await session.execute("""INSERT INTO option_order_group
                (group_id,creation_token,account_key,command_id,intent_id,basket_id,round_id,session_id,plan_hash,payload_hash,action,
                 active_close_key,open_round_key,request,frozen_spec,close_permit,accepted_receipt,expires_at,created_at,updated_at)
                VALUES (:id,:creation,:key,:command,:intent,:basket,:round,:session,:plan,:hash,:action,:close_key,:open_key,
                 :request,:spec,:permit,:receipt,:expires,:now,:now) ON DUPLICATE KEY UPDATE group_id=group_id""",
                {"id": identity, "creation": creation, "key": key, "command": group.command_id, "intent": group.intent_id,
                 "basket": group.basket_id, "round": group.round_id, "session": group.protection_session_id,
                 "plan": group.plan_hash, "hash": command.payload_hash, "action": group.action,
                 "close_key": group.protection_session_id if group.action != "OPEN" else None,
                 "open_key": digest([key, group.round_id]) if group.action == "OPEN" else None,
                 "request": canonical_bytes(command.model_dump(mode="json")).decode(), "spec": canonical_bytes(spec.model_dump(mode="json")).decode(),
                 "permit": canonical_bytes(close_permit.model_dump(mode="json")).decode() if close_permit else None,
                 "receipt": canonical_bytes(receipt.model_dump(mode="json")).decode(),
                 "expires": utc_datetime(command.expires_at).replace(tzinfo=None), "now": now})
            state = await row(session, "SELECT * FROM option_order_group WHERE group_id=:id", {"id": identity})
            require(state is not None and state["creation_token"] == creation, "GROUP_ID_CONFLICT", "Group ID is permanently bound to an earlier command.")
            if confirmed_open:
                # The initial writer exists for journal referential integrity.
                # Orders owns the opening command. A closing writer may claim
                # this session immediately without revoking the pending send.
                await session.execute("""UPDATE option_writer_lease SET expires_at=UTC_TIMESTAMP(6)
                    WHERE session_id=:session AND owner=:owner AND epoch=:epoch""",
                    {"session": group.protection_session_id, "owner": guardian_instance_id, "epoch": group.guardian_epoch})
            contracts = {leg.leg_id: leg.contract for leg in spec.legs}
            bindings = {binding.leg_id: binding for binding in command.bindings}
            for leg in group.legs:
                contract, binding = contracts[leg.leg_id], bindings[leg.leg_id]
                metadata = empty_adapter_metadata()
                metadata["extensions"]["options_v9"] = {"order_group_id": identity, "leg_id": leg.leg_id, "multiplier": contract.multiplier, "journal_version": 1}
                inserted = await session.execute("""INSERT INTO orders
                    (command_id,adapter_id,adapter_metadata,instrument_id,asset_class,execution_target_id,account,symbol,sec_type,
                     side,quantity_decimal,order_type,status,position_effect,local_symbol,underlying_symbol,order_source)
                    VALUES (:command,:adapter,:metadata,:contract,'US_OPTION',:key,:account,:symbol,'OPT',:side,:quantity,'LMT',
                     'PendingSubmit',:effect,:local,:symbol,'options')""",
                    {"command": group.command_id, "adapter": adapter_id, "metadata": canonical_bytes(metadata).decode(),
                     "contract": leg.contract_id, "key": key, "account": target.account_id, "symbol": contract.underlying,
                     "side": leg.side, "quantity": Decimal(group.groups * leg.ratio_qty),
                     "effect": "OPEN" if group.action == "OPEN" else "CLOSE", "local": binding.local_symbol})
                await session.execute("""INSERT INTO option_order_leg
                    (group_id,leg_id,order_id,contract_id,side,ratio_qty,target_contracts,binding)
                    VALUES (:group,:leg,:order,:contract,:side,:ratio,:quantity,:binding)""",
                    {"group": identity, "leg": leg.leg_id, "order": inserted.lastrowid, "contract": leg.contract_id,
                     "side": leg.side, "ratio": leg.ratio_qty, "quantity": Decimal(group.groups * leg.ratio_qty),
                     "binding": canonical_bytes(binding.model_dump(mode="json")).decode()})
            for allocation in command.closing_lot_allocations:
                await session.execute("INSERT INTO option_close_allocation (group_id,lot_id,leg_id,contracts) VALUES (:group,:lot,:leg,:quantity)",
                    {"group": identity, "lot": allocation.lot_id, "leg": allocation.leg_id, "quantity": Decimal(allocation.contracts)})
            if replacement_receipt is not None:
                await session.execute("""INSERT INTO option_order_replacement (previous_group_id,next_group_id,receipt_hash,created_at)
                    VALUES (:previous,:next,:hash,UTC_TIMESTAMP(6))""", {"previous": replacement_receipt.request.order_group_id,
                     "next": identity, "hash": replacement_receipt.receipt_hash})
            if replacement_receipt is not None:
                await session.execute("""UPDATE option_reprice_request SET phase=:phase,successor_group_id=:next
                    WHERE account_key=:key AND group_id=:previous AND phase='PENDING'""",
                    {"key": key, "previous": replacement_receipt.request.order_group_id, "next": identity,
                     "phase": "REPLACED" if replacement_receipt.reprice_request is not None else "SUPERSEDED"})
            await ensure_client_reference(session, target, identity)
            await project_ownership(session, target)
            event = ("CONFIRMED_REPRICE_ACCEPTED" if confirmed_reprice is not None else
                "CONFIRMED_OPEN_ACCEPTED" if confirmed_open else "CLAIM_RESERVATION" if group.action == "OPEN" else "VERIFY_CLOSE_PERMIT")
            await self._event(session, state, event,
                {"command": command.model_dump(mode="json"), "guardian_instance_id": guardian_instance_id, "issuer": issuer})
            return receipt

    async def details(self, target, identity):
        async with self.sessions() as session:
            account = await row(session, "SELECT * FROM option_order_account WHERE account_key=:key FOR UPDATE", {"key": account_key(target)})
            state = await row(session, "SELECT * FROM option_order_group WHERE group_id=:id AND account_key=:key",
                {"id": identity, "key": account_key(target)}) if account else None
            if state is None:
                raise OptionDomainError("ORDER_GROUP_NOT_FOUND", "Order group was not found in this account.", status=404)
            command = payload(state["request"])
            legs = await rows(session, "SELECT * FROM option_order_leg WHERE group_id=:id ORDER BY leg_id", {"id": identity})
            reference = await row(session, "SELECT client_order_ref FROM option_order_client_ref WHERE group_id=:id", {"id": identity})
            return {"order_group": {**command["order_group"], "status": state["status"]}, "admission_phase": state["admission_phase"],
                "client_order_ref": reference["client_order_ref"] if reference else None,
                "progress_reasons": payload(state["progress_reasons"]) or [],
                "resource_version": state["resource_version"], "active_close_key": state["active_close_key"],
                "leg_progress": [{"leg_id": leg["leg_id"], "order_id": leg["order_id"], "target_contracts": int(leg["target_contracts"]),
                    "filled_contracts": int(leg["filled_contracts"])} for leg in legs],
                "ownership_sequence": account["ownership_sequence"], "quality_reasons": payload(account["ownership_reasons"]) or []}
