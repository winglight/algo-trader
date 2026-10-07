"""Reconcile released-close consumption without rewriting its original release."""

from contextlib import asynccontextmanager
from copy import copy
from datetime import timezone

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.allocation_reconciliation import (
    ALLOCATION_CHANGED, ProtectionAllocationReceipt, require_allocation_reconciliation)
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, utc_string
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.protection import ProtectionTerminalRequest

from .options_leases import OptionWriterLeaseRepository
from .options_store import lock_account, row


def effective_consumption(allocation):
    reconciled = allocation.get("reconciled_consumed_contracts")
    require((reconciled is None) == (allocation.get("consumption_receipt_hash") is None),
            "ALLOCATION_AUTHORITY_CONFLICT", "Reconciled consumption requires its immutable proof.")
    return reconciled if reconciled is not None else allocation.get("released_consumed_contracts")


async def verify_consumption(session, allocation, *, target, receipts):
    """A mutable projection value alone can never clear a correction fence."""
    from .options_ownership import payload
    baseline = effective_consumption(allocation)
    reference = allocation.get("consumption_receipt_hash")
    if reference is None:
        return baseline
    if reference not in receipts:
        stored = await row(session, "SELECT payload FROM option_allocation_reconciliation WHERE account_key=:key AND receipt_hash=:hash",
            {"key": account_key(target), "hash": reference})
        require(stored is not None, "ALLOCATION_AUTHORITY_CONFLICT", "Consumption proof is missing.")
        proof = ProtectionAllocationReceipt.model_validate(payload(stored["payload"]))
        require(proof.receipt_hash == reference and account_key(proof.request.query.context) == account_key(target),
                "ALLOCATION_AUTHORITY_CONFLICT", "Consumption proof belongs to another account.")
        receipts[reference] = proof
    proof = receipts[reference]
    change = next((item for item in proof.changes if (item.group_id, item.lot_id) ==
        (allocation["group_id"], allocation["lot_id"])), None)
    require(allocation["released"] and change is not None and
        (change.leg_id, change.contracts, change.released_consumed_contracts, change.reconciled_consumed_contracts) ==
        (allocation["leg_id"], allocation["contracts"], allocation["released_consumed_contracts"], baseline),
        "ALLOCATION_AUTHORITY_CONFLICT", "Consumption projection differs from its exact retained proof.")
    return baseline


async def reconcile(service, request):
    from .options_ownership import group_event, ownership_projection, payload, project_ownership, rows
    from .options_terminal import terminal_groups

    request = ProtectionTerminalRequest.model_validate(request.model_dump(mode="json"))
    require(request.unaccepted_command is None, "ALLOCATION_SCOPE_CONFLICT", "Reconciliation needs actual retained orders.")
    query, ownership = request.query, service.ownership
    require(service.account is not None, "ACCOUNT_EVIDENCE_UNAVAILABLE", "Consumption changes need independent Account evidence.")
    account = await service.account.snapshot(query.context, refresh=True)
    current = await ownership.protection_snapshot(query)
    source, key = ownership.repository, account_key(query.context)
    async with source.sessions() as session:
        await lock_account(session, query.context)
        await OptionWriterLeaseRepository(source.sessions).assert_writer(session, query.context, query.protection_session_id,
            request.guardian_epoch, owner=request.guardian_instance_id)
        @asynccontextmanager
        async def bound_session():
            yield session
        repository = copy(source)
        repository.sessions = bound_session
        orders = await repository.snapshot(query.context, observed_runner_head=await repository._cursor(session, key), protection_query=query)
        require((orders.financial_sequence, orders.raw_sequence) == (current.financial_sequence, current.raw_sequence),
                "ALLOCATION_EVIDENCE_CHANGED", "Orders changed while independent reconciliation was collected.")
        if ALLOCATION_CHANGED not in orders.ownership.quality_reasons:
            return None
        now = (await row(session, "SELECT UTC_TIMESTAMP(6) AS now", {}))["now"].replace(tzinfo=timezone.utc)
        require_allocation_reconciliation(current, account, now=now)
        require_allocation_reconciliation(orders, account, now=now)
        terminal = await terminal_groups(session, orders, account)
        _, states, _, _, facts, allocations = await ownership_projection(session, query.context)
        selected = {item.order_group.order_group_id for item in orders.groups}
        changes = []
        for allocation in allocations:
            if allocation["group_id"] not in selected or not allocation["released"]:
                continue
            baseline = effective_consumption(allocation)
            require(baseline is not None and allocation["released_consumed_contracts"] is not None,
                    "ALLOCATION_BASELINE_MISSING", "Original release quantities must be retained before reconciliation.")
            if baseline == allocation["consumed_contracts"]:
                continue
            changes.append(dict(group_id=allocation["group_id"], lot_id=allocation["lot_id"], leg_id=allocation["leg_id"],
                contracts=int(allocation["contracts"]), released_consumed_contracts=int(allocation["released_consumed_contracts"]),
                previous_consumed_contracts=int(baseline), reconciled_consumed_contracts=int(allocation["consumed_contracts"]),
                previous_receipt_hash=allocation.get("consumption_receipt_hash")))
        if not changes:
            return None  # Another session's correction does not authorize this one.
        changed_groups = {item["group_id"] for item in changes}
        fills = [payload(item["payload"]) for item in facts.values() if item["linked_group"] in changed_groups]
        wire = dict(request=request.model_dump(mode="json"), orders=orders.model_dump(mode="json"), account=account.model_dump(mode="json"),
            terminal_groups=terminal, changes=sorted(changes, key=lambda item: (item["group_id"], item["lot_id"])),
            current_fills=sorted(fills, key=lambda item: item["fill_id"]), checked_at=utc_string(now))
        receipt = ProtectionAllocationReceipt.model_validate({**wire, "receipt_hash": digest(wire)})
        await session.execute("""INSERT INTO option_allocation_reconciliation (receipt_hash,account_key,session_id,payload,created_at)
            VALUES (:hash,:key,:id,:payload,UTC_TIMESTAMP(6))""", {"hash": receipt.receipt_hash, "key": key,
            "id": query.protection_session_id, "payload": canonical_bytes(receipt.model_dump(mode="json")).decode()})
        for item in receipt.changes:
            await session.execute("""UPDATE option_close_allocation SET reconciled_consumed_contracts=:quantity,
                consumption_receipt_hash=:hash WHERE group_id=:group AND lot_id=:lot""",
                {"quantity": item.reconciled_consumed_contracts, "hash": receipt.receipt_hash, "group": item.group_id, "lot": item.lot_id})
        # Recompute the ordinary projection. No fills, original allocations,
        # release quantities or earlier replacement receipts are changed.
        await project_ownership(session, query.context)
        for identity in sorted(changed_groups):
            state = await row(session, "SELECT * FROM option_order_group WHERE group_id=:id", {"id": identity})
            state["resource_version"] += 1
            await session.execute("UPDATE option_order_group SET resource_version=:version,updated_at=UTC_TIMESTAMP(6) WHERE group_id=:id",
                {"version": state["resource_version"], "id": identity})
            await group_event(session, state, "ALLOCATION_RECONCILED", {"receipt_hash": receipt.receipt_hash,
                "financial_sequence": orders.financial_sequence})
    await ownership.guard.guard(query.context)
    return receipt
