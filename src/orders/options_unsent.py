"""Local cancellation while the account lock still excludes any native send."""

from datetime import timezone

from ati_shared_sdk.common.options.cancel import OptionUnsentCancellation
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, utc_string
from ati_shared_sdk.common.options.errors import require

from .options_ownership import group_event, payload, project_ownership
from .options_store import row


async def require_no_native_effect(session, state):
    counts = await row(session, """SELECT
        (SELECT COUNT(*) FROM option_broker_order_link WHERE group_id=:id) AS native_count,
        (SELECT COUNT(*) FROM option_order_status_fact WHERE group_id=:id) AS status_count,
        (SELECT COUNT(*) FROM order_fills f JOIN option_order_leg l ON l.order_id=f.order_id
            WHERE l.group_id=:id) AS fill_count""", {"id": state["group_id"]})
    check_no_native_effect(state, counts)


def check_no_native_effect(state, counts):
    require(state["dispatch_receipt"] is None, "ORDER_MAY_HAVE_BEEN_SENT", "A submission receipt prevents local cancellation.")
    require(counts["native_count"] == counts["status_count"] == counts["fill_count"] == 0,
            "ORDER_MAY_HAVE_BEEN_SENT", "Native links, status facts or executions require broker reconciliation.")


async def cancel_unsent(session, state, original, request, *, issuer, details, accepted, request_hash,
                        proved_unsent=False, entry_preflight=None):
    require(proved_unsent or state["status"] == "PENDING" and state["admission_phase"] == "PENDING",
            "ORDER_MAY_HAVE_BEEN_SENT", "Only an order that never entered sending can be canceled locally.")
    await require_no_native_effect(session, state)
    now = (await row(session, "SELECT UTC_TIMESTAMP(6) AS now", {}))["now"].replace(tzinfo=timezone.utc)
    group = original.order_group
    owner, epoch = ('orders-confirmed-open', group.guardian_epoch) if details is None else (
        details.session.guardian_owner, details.session.guardian_epoch)
    proof = OptionUnsentCancellation(request=request, original=original, issuer=issuer,
        guardian_instance_id=owner, guardian_epoch=epoch,
        canceled_at=utc_string(now))
    wire = canonical_bytes(proof.model_dump(mode="json")).decode()
    await session.execute("""INSERT INTO option_cancel_command
        (account_key,command_id,group_id,request_hash,command_hash,command_payload,accepted_receipt,phase,
         receipt_payload,receipt_hash,created_at,updated_at)
        VALUES (:key,:id,:group,:request_hash,:hash,:proof,:accepted,'ACKNOWLEDGED',:proof,:hash,UTC_TIMESTAMP(6),UTC_TIMESTAMP(6))""",
        {"key": state["account_key"], "id": request.command_id, "group": state["group_id"], "request_hash": request_hash,
         "hash": proof.command_hash, "proof": wire, "accepted": canonical_bytes(accepted.model_dump(mode="json")).decode()})
    state["resource_version"] += 1
    await session.execute("""UPDATE option_order_group SET status='CANCELED',admission_phase='ABORTED',
        resource_version=:version,updated_at=UTC_TIMESTAMP(6) WHERE group_id=:id""",
        {"id": state["group_id"], "version": state["resource_version"]})
    # Keep closing allocations/slot until independent terminal reconciliation.
    event = {"command_id": request.command_id, "proof_hash": proof.command_hash, "reason": request.reason}
    if entry_preflight is not None:
        event['entry_preflight'] = entry_preflight.model_dump(mode='json')
    await group_event(session, state, "CANCELED_NOT_SENT", event)
    await project_ownership(session, request.context)


async def retained_unsent_cancellation(session, state):
    await require_no_native_effect(session, state)
    retained = await row(session, "SELECT * FROM option_cancel_command WHERE account_key=:key AND group_id=:id",
        {"key": state["account_key"], "id": state["group_id"]})
    return check_unsent_cancellation(state, retained)


def check_unsent_cancellation(state, retained):
    require(state["admission_phase"] == "ABORTED" and state["status"] == "CANCELED",
            "UNSENT_CANCELLATION_INVALID", "The original command must remain locally aborted.")
    require(retained is not None and retained["phase"] == "ACKNOWLEDGED", "UNSENT_CANCELLATION_INVALID", "The local cancellation proof is missing.")
    proof = OptionUnsentCancellation.model_validate(payload(retained["receipt_payload"]))
    require(proof.original.model_dump(mode="json") == payload(state["request"])
            and proof.original.payload_hash == state["payload_hash"]
            and proof.command_hash == retained["receipt_hash"] == retained["command_hash"]
            and proof.model_dump(mode="json") == payload(retained["command_payload"])
            and proof.request.command_id == retained["command_id"]
            and digest([state["group_id"], proof.issuer, proof.request.model_dump(mode="json")]) == retained["request_hash"],
            "UNSENT_CANCELLATION_INVALID", "Local cancellation must retain its exact original command and request.")
    return proof
