"""Transactional group state from actual leg fills and retained broker facts."""

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.order_events import client_order_reference, project_group_progress

from .options_store import row


async def ensure_client_reference(session, target, group_id):
    reference = client_order_reference(target, group_id)
    await session.execute("""INSERT INTO option_order_client_ref (group_id,account_key,client_order_ref)
        SELECT g.group_id,g.account_key,:ref FROM option_order_group g WHERE g.group_id=:id AND g.account_key=:key
        ON DUPLICATE KEY UPDATE group_id=option_order_client_ref.group_id""", {"ref": reference, "id": group_id, "key": account_key(target)})
    record = await row(session, "SELECT * FROM option_order_client_ref WHERE group_id=:id", {"id": group_id})
    require(record is not None and record["client_order_ref"] == reference and record["account_key"] == account_key(target),
            "CLIENT_ORDER_REF_CONFLICT", "Stable client reference cannot be rebound.")
    return reference


async def project_progress(session, target):
    # Local import keeps financial/ownership modules independent of orchestration.
    from ati_shared_sdk.common.options.canonical import canonical_bytes
    from .options_ownership import group_event, payload, rows

    states = await rows(session, """SELECT group_id,account_key,round_id,status,progress_reasons,resource_version
        FROM option_order_group WHERE account_key=:key""", {"key": account_key(target)})
    legs_by_group, facts_by_group = {}, {}
    for leg in await rows(session, """SELECT l.group_id,l.leg_id,l.target_contracts,l.filled_contracts FROM option_order_leg l
            JOIN option_order_group g ON g.group_id=l.group_id WHERE g.account_key=:key""", {'key':account_key(target)}):
        legs_by_group.setdefault(leg['group_id'], []).append(leg)
    for fact in await rows(session, """SELECT DISTINCT f.group_id,f.status FROM option_order_status_fact f
            JOIN option_order_group g ON g.group_id=f.group_id WHERE g.account_key=:key""", {'key':account_key(target)}):
        facts_by_group.setdefault(fact['group_id'], set()).add(fact['status'])
    for state in states:
        legs = legs_by_group.get(state['group_id'], [])
        progress = project_group_progress(state["status"], {leg["leg_id"]: int(leg["target_contracts"]) for leg in legs},
            {leg["leg_id"]: int(leg["filled_contracts"]) for leg in legs}, facts_by_group.get(state['group_id'], set()))
        reasons = sorted(progress.reasons)
        if state["status"] == progress.status and (payload(state["progress_reasons"]) or []) == reasons:
            continue
        require(state["resource_version"] < 2**53 - 1, "SEQUENCE_EXHAUSTED", "Group event version exhausted.")
        state["resource_version"] += 1
        await session.execute("""UPDATE option_order_group SET status=:status,progress_reasons=:reasons,
            resource_version=:version,updated_at=UTC_TIMESTAMP(6) WHERE group_id=:id""",
            {"status": progress.status, "reasons": canonical_bytes(reasons).decode(),
             "version": state["resource_version"], "id": state["group_id"]})
        await group_event(session, state, "PROGRESS_UPDATED", {"status": progress.status, "reasons": reasons})
