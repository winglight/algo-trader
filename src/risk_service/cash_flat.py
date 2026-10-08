"""Release original position risk only after independently proved owned exits."""

from datetime import timedelta

from ati_shared_sdk.common.options.account_client import AccountEvidenceSnapshot
from ati_shared_sdk.common.options.cash_reduction import CashFlatEvidence, CashFlatQuery
from ati_shared_sdk.common.options.canonical import decimal_value, utc_datetime
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.exposure import AccountExposureClaim


async def release_flat(service, stored, reservation_id, request, body):
    target, scope = request.context, service.scope(request.context)
    require(stored["status"] == "REFLECTED" and stored["bound_legacy_order_id"] is not None
            and service.terminal_orders is not None and service.account is not None,
            "EXPOSURE_UNRESOLVED", "Flat release requires an independently reflected original cash position.")
    claim = AccountExposureClaim.model_validate(stored["source_claim"])
    require(claim.opening_or_reducing == "OPENING" and claim.owner_domain in {"LEGACY", "MANUAL"},
            "CASH_OWNERSHIP_INVALID", "Only an original cash entry uses owned-position release.")
    query = CashFlatQuery(context=target, entry_order_id=int(stored["bound_legacy_order_id"]))
    proof = CashFlatEvidence.model_validate((await service.terminal_orders.cash_flat(query)).model_dump(mode="json"))
    require(proof.query == query and proof.evidence_ref == request.orders_evidence_ref
            and proof.entry.query.reservation_id == reservation_id
            and proof.entry.order_payload_hash == stored["order_payload_hash"]
            and proof.entry.native_evidence.command.original.intent.claim_hash == stored["claim_hash"],
            "CASH_OWNERSHIP_INVALID", "Flat proof changed the original reservation or executions.")
    account = AccountEvidenceSnapshot.model_validate((await service.account.snapshot(target, refresh=True)).model_dump(mode="json"))
    require(account.complete and account.observation.execution_target == target,
            "ACCOUNT_RECONCILIATION_REQUIRED", "Flat release requires an independent complete Account checkpoint.")
    for execution in [proof.entry, *(item.closing for item in proof.settlements)]:
        execution.require_account_executions(account.observation)
        require(utc_datetime(account.observation.as_of) >= utc_datetime(execution.native_evidence.state.observed_at),
                "ACCOUNT_CHECKPOINT_CHANGED", "Account must observe funds after all terminal executions.")
    current = CashFlatEvidence.model_validate((await service.terminal_orders.cash_flat(query)).model_dump(mode="json"))
    require(current.evidence_ref == proof.evidence_ref, "CASH_OWNERSHIP_INVALID", "Owned executions changed during Account refresh.")

    async def execute(repo):
        require(utc_datetime(current.checked_at) <= repo.clock() < utc_datetime(current.checked_at) + timedelta(seconds=2),
                "CASH_OWNERSHIP_INVALID", "Closing proof expired before position-risk release.")
        close_reservations = []
        for settlement in current.settlements:
            closing = await repo.get(scope, settlement.closing.query.reservation_id)
            require(closing is not None, "CASH_OWNERSHIP_INVALID", "Closing reservation is missing.")
            service.wire(closing, target)
            close_claim = AccountExposureClaim.model_validate(closing["source_claim"])
            require(closing["status"] in {"REFLECTED", "RELEASED"} and closing["bound_legacy_order_id"] == str(settlement.allocation.order_id)
                    and closing["reflection_evidence_ref"] == settlement.closing.query.evidence_ref
                    and closing["order_payload_hash"] == settlement.allocation.order_payload_hash
                    and close_claim.opening_or_reducing == "REDUCING"
                    and close_claim.reduction_ref == settlement.allocation.reduction_ref
                    and close_claim.owner_domain == claim.owner_domain
                    and (claim.owner_domain == "MANUAL" or close_claim.owner_id == claim.owner_id)
                    and decimal_value(close_claim.incremental_max_loss_cash) == 0,
                    "CASH_OWNERSHIP_INVALID", "Only independently admitted and reflected closes can release original risk.")
            close_reservations.append(closing)
        await repo.refresh_account(account)
        terminal = dict(owned_position=current.model_dump(mode="json"), account=account.model_dump(mode="json"))
        for closing in close_reservations:
            if closing["status"] == "REFLECTED":
                await repo.release(scope, closing["reservation_id"], expected_version=closing["resource_version"],
                    confirmed_no_exposure=True, orders_evidence_ref=current.evidence_ref, terminal_evidence=terminal)
        released = await repo.release(scope, reservation_id, expected_version=request.expected_version,
            confirmed_no_exposure=True, orders_evidence_ref=current.evidence_ref,
            terminal_evidence=terminal)
        return service.wire(released, target)
    return await service.repository.public_command(scope, request.command_id, "RELEASE", body, execute)
