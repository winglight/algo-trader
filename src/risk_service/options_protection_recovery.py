"""Restore protection and retained funds from an Orders late-exposure notice."""

from contextlib import asynccontextmanager
from copy import copy

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import utc_datetime
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.orders_control import WriterLease
from ati_shared_sdk.common.options.protection import ProtectionOrdersEvidence
from ati_shared_sdk.common.options.recovery import OptionRecovery

from .exposure_repository import AccountScope


async def restore_exposure(repository, notice, orders, lease):
    notice = OptionRecovery.model_validate(notice.model_dump(mode="json"))
    orders = ProtectionOrdersEvidence.model_validate(orders.model_dump(mode="json"))
    lease = WriterLease.model_validate(lease.model_dump(mode="json"))
    target, identity = notice.context, notice.protection_session_id
    key = account_key(target)
    async with repository.sessions() as session:
        await repository.exposure._lock(session, key)
        details = await repository._read(session, identity, target)
        now = await repository._now(session)
        state = details.session
        require(notice.phase in {"PENDING", "ACTIVE"}
                and (notice.basket_id, notice.round_id, notice.plan_hash) == (details.spec.basket_id, state.round_id, state.plan_hash)
                and (orders.query.context, orders.query.protection_session_id, orders.query.round_id, orders.query.plan_hash) ==
                    (target, identity, state.round_id, state.plan_hash)
                and orders.financial_sequence >= notice.financial_sequence
                and 0 <= (now - utc_datetime(orders.ownership.as_of)).total_seconds() <= 5,
                "RECOVERY_SCOPE_CONFLICT", "Recovery must use current Orders facts for the exact protected round.")
        require(lease.execution_target == target and lease.protection_session_id == identity
                and lease.guardian_epoch >= state.guardian_epoch and now < utc_datetime(lease.expires_at),
                "WRITER_FENCED", "Recovery needs the current Orders writer lease.")
        if details.recovery is not None and details.recovery.recovery_id == notice.recovery_id:
            require(state.status != "CLOSED", "RECOVERY_ALREADY_CLOSED", "This recovery already completed.")
            return details
        # This is not a new admission decision. Existing exposure must be
        # recorded even when the account is halted or its funds are insufficient.
        # Retain at least the original claim and freeze all further admission.
        if details.reservation_id is not None:
            @asynccontextmanager
            async def bound_session():
                yield session
            exposure = copy(repository.exposure)
            exposure.sessions = bound_session
            scope = AccountScope(broker=target.broker, environment=target.environment, account_id=target.account_id)
            previous = await exposure.get(scope, details.reservation_id)
            require(previous is not None and previous["owner_domain"] == "OPTIONS" and previous["owner_id"] == state.round_id
                    and previous["bound_order_group_id"] is not None,
                    "RECOVERY_RESERVATION_MISSING", "Late fills must retain their original bound option reservation.")
            await session.execute("""UPDATE account_exposure_claims SET status='COMMITTED',remaining_bp_cash=held_bp_cash,
                remaining_cash=held_cash,expires_at=NULL,release_evidence_ref=NULL,reflection_evidence_ref=NULL,
                resource_version=resource_version+1 WHERE account_key=:key AND reservation_id=:id""",
                {"key": key, "id": details.reservation_id})
        await session.execute("UPDATE account_exposure_budget SET option_recovery_required=1 WHERE account_key=:key", {"key": key})
        actual = {leg.leg_id: 0 for leg in details.spec.legs}
        for lot in orders.lots:
            require(lot.leg_id in actual, "RECOVERY_SCOPE_CONFLICT", "Recovered lot differs from the frozen plan.")
            actual[lot.leg_id] += lot.signed_remaining_contracts
        intent = notice.close_intent_id or "recover-" + notice.recovery_id
        restored = repository._change(details,
            session=dict(status="RECOVERING", actual_legs=[dict(leg_id=leg, signed_contracts=quantity) for leg, quantity in actual.items()],
                guardian_owner=lease.guardian_instance_id, guardian_epoch=lease.guardian_epoch, lease_expires_at=lease.expires_at,
                orders_checkpoint=orders.checkpoint, active_close_group_id=next((item.order_group.order_group_id for item in orders.groups if item.active_close), None)),
            recovery={**notice.model_dump(mode="json"), "close_intent_id": intent}, residual_exit=True,
            active_close_intent_id=intent, close_reason="RESIDUAL", requested_groups=None,
            orders_evidence=orders.model_dump(mode="json"), close_authorization=None, replacement_receipt=None,
            health_reasons=["LATE_EXPOSURE_RECONCILIATION_REQUIRED"])
        result = await repository._save(session, restored, "LATE_EXPOSURE_RESTORED")
        if details.reservation_id is not None:
            await exposure._event(session, key, details.reservation_id, "RESERVATION_RESTORED",
                {"recovery": notice.model_dump(mode="json"), "previous_reservation": previous,
                 "reservation": await exposure.get(scope, details.reservation_id)})
        return result
