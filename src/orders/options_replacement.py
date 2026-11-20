"""Transfer a terminal close slot to one reconciled remaining-quantity order."""

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.errors import require
from .options_retained_reconciliation import retained_reconciliation

from .options_ownership import group_event, payload, rows
from .options_store import row
from .options_allocation_reconciliation import effective_consumption


async def check_replacement_lots(session, receipt):
    query = receipt.orders.query
    current = await rows(session, """SELECT lot_id,leg_id,contract_id,direction,open_contracts,closed_contracts,
        reserved_close_contracts FROM option_owned_lot
        WHERE account_key=:key AND basket_id=:basket AND round_id=:round""",
        {"key": account_key(query.context), "basket": query.basket_id, "round": query.round_id})
    observed = {item['lot_id']: (item['leg_id'], item['contract_id'],
        item['direction'] * (item['open_contracts'] - item['closed_contracts']), item['reserved_close_contracts'])
        for item in current}
    require(observed == {lot.lot_id: (lot.leg_id, lot.contract_id, lot.signed_remaining_contracts,
        lot.reserved_close_contracts) for lot in receipt.orders.lots},
        "REPLACEMENT_EVIDENCE_CHANGED", "The original round's remaining quantities changed.")


async def transfer_close_slot(session, command, receipt):
    receipt = retained_reconciliation(receipt)
    group, previous = command.order_group, receipt.previous_group
    key = account_key(group.execution_target)
    flatten = receipt.request.purpose == "FLATTEN"
    require(group.action != "OPEN" and receipt.request.query.context == group.execution_target
            and (previous.basket_id, previous.round_id, previous.plan_hash, previous.protection_session_id) ==
                (group.basket_id, group.round_id, group.plan_hash, group.protection_session_id)
            and (flatten or (previous.intent_id == group.intent_id and group.groups <= receipt.remaining_groups)),
            "REPLACEMENT_SCOPE_CONFLICT", "The successor must continue the reconciled protected round.")
    proof = await row(session, "SELECT payload FROM option_close_reconciliation WHERE receipt_hash=:hash AND account_key=:key AND group_id=:id",
        {"hash": receipt.receipt_hash, "key": key, "id": previous.order_group_id})
    require(proof is not None and payload(proof["payload"]) == receipt.model_dump(mode="json"),
            "REPLACEMENT_EVIDENCE_INVALID", "The exact reconciliation receipt must be retained by Orders.")
    await check_replacement_lots(session, receipt)
    state = await row(session, "SELECT * FROM option_order_group WHERE account_key=:key AND group_id=:id", {"key": key, "id": previous.order_group_id})
    require(state is not None and state["active_close_key"] == (None if previous.action == "OPEN" else group.protection_session_id)
            and state["status"] in ({"FILLED", "CANCELED", "REJECTED", "EXPIRED"} if flatten else {"CANCELED", "REJECTED", "EXPIRED"}),
            "REPLACEMENT_NOT_READY", "The terminal predecessor changed its original close slot.")
    linked = await row(session, "SELECT next_group_id FROM option_order_replacement WHERE previous_group_id=:id", {"id": previous.order_group_id})
    require(linked is None, "REPLACEMENT_ALREADY_ACCEPTED", "This prior group already has a replacement.")
    allocations = await rows(session, "SELECT * FROM option_close_allocation WHERE group_id=:id", {"id": previous.order_group_id})
    expected = {item.lot_id: item for item in receipt.allocations}
    require({item["lot_id"] for item in allocations} == set(expected) and all(item["released"] and
        (int(item["contracts"]), int(item["consumed_contracts"]), effective_consumption(item)) ==
        (expected[item["lot_id"]].contracts, expected[item["lot_id"]].consumed_contracts, expected[item["lot_id"]].consumed_contracts)
        for item in allocations), "REPLACEMENT_EVIDENCE_CHANGED", "Closing allocation quantities changed after reconciliation.")
    state["resource_version"] += 1
    await session.execute("UPDATE option_order_group SET active_close_key=NULL,resource_version=:version,updated_at=UTC_TIMESTAMP(6) WHERE group_id=:id",
        {"id": previous.order_group_id, "version": state["resource_version"]})
    await group_event(session, state, "EXIT_SUCCESSOR_ACCEPTED" if flatten else "CLOSE_REPLACED", {"next_group_id": group.order_group_id, "receipt_hash": receipt.receipt_hash})


async def transfer_open_slot(session, command, spec, receipt):
    from ati_shared_sdk.common.options.canonical import digest
    from ati_shared_sdk.common.options.reprice import opening_terms
    terms = opening_terms(spec, receipt)
    group, previous = command.order_group, receipt.previous_group
    key = account_key(group.execution_target)
    require(group.action == "OPEN" and (group.execution_target, group.basket_id, group.round_id, group.plan_hash,
            group.protection_session_id, group.intent_id, group.reservation_id) ==
            (previous.execution_target, previous.basket_id, previous.round_id, previous.plan_hash,
            previous.protection_session_id, previous.intent_id, previous.reservation_id)
            and group.groups == terms.remaining_groups and group.signed_limit == terms.signed_limit,
            "REPLACEMENT_SCOPE_CONFLICT", "Opening successor differs from the reconciled remaining entry.")
    proof = await row(session, "SELECT payload FROM option_close_reconciliation WHERE receipt_hash=:hash AND account_key=:key AND group_id=:id",
        {"hash": receipt.receipt_hash, "key": key, "id": previous.order_group_id})
    financial = await row(session, "SELECT account_sequence FROM option_order_account WHERE account_key=:key", {"key": key})
    require(proof is not None and payload(proof["payload"]) == receipt.model_dump(mode="json")
            and financial["account_sequence"] == receipt.orders.financial_sequence,
            "REPLACEMENT_EVIDENCE_CHANGED", "Opening quantities changed after retained terminal reconciliation.")
    state = await row(session, "SELECT * FROM option_order_group WHERE group_id=:id", {"id": previous.order_group_id})
    linked = await row(session, "SELECT next_group_id FROM option_order_replacement WHERE previous_group_id=:id", {"id": previous.order_group_id})
    require(state is not None and state["open_round_key"] == digest([key, group.round_id])
            and state["status"] in {"CANCELED", "REJECTED", "EXPIRED"} and linked is None,
            "REPLACEMENT_NOT_READY", "The terminal opening must still own the round slot.")
    state["resource_version"] += 1
    await session.execute("UPDATE option_order_group SET open_round_key=NULL,resource_version=:version,updated_at=UTC_TIMESTAMP(6) WHERE group_id=:id",
        {"id": previous.order_group_id, "version": state["resource_version"]})
    await group_event(session, state, "OPEN_REPLACED", {"next_group_id": group.order_group_id, "receipt_hash": receipt.receipt_hash})
