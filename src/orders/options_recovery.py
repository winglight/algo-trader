"""Durable late-exposure discovery beside the existing Orders financial projection."""

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.recovery import OptionRecovery, OptionRecoveryPage

from .options_leases import OptionWriterLeaseRepository
from .options_store import lock_account, row


def retained(state):
    from .options_ownership import payload
    wire = payload(state["payload"])
    result = OptionRecovery.model_validate(wire)
    require(digest(wire) == state["payload_hash"] and (result.recovery_id, result.phase,
        result.protection_session_id, account_key(result.context)) ==
        (state["recovery_id"], state["phase"], state["session_id"], state["account_key"]),
        "RECOVERY_EVIDENCE_CHANGED", "The retained recovery identity or state changed.")
    return result


async def save(session, notice):
    wire = notice.model_dump(mode="json")
    await session.execute("""UPDATE option_protection_recovery SET phase=:phase,payload=:payload,payload_hash=:hash,
        resolved_at=CASE WHEN :phase='CLOSED' THEN UTC_TIMESTAMP(6) ELSE NULL END WHERE recovery_id=:id""",
        {"id": notice.recovery_id, "phase": notice.phase, "payload": canonical_bytes(wire).decode(), "hash": digest(wire)})


async def discover(session, target, account, groups, projection):
    from .options_ownership import rows
    scopes = {group.protection_session_id: group for group in groups.values()}
    exposed = {(lot.basket_id, lot.round_id) for lot in projection.lots.values() if lot.signed_remaining}
    for identity, group in scopes.items():
        if (group.basket_id, group.round_id) not in exposed:
            continue
        terminal = await row(session, """SELECT receipt_hash FROM option_terminal_reconciliation
            WHERE account_key=:key AND session_id=:id ORDER BY created_at DESC,receipt_hash DESC LIMIT 1""",
            {"key": account_key(target), "id": identity})
        if terminal is None:
            continue
        pending = await row(session, """SELECT recovery_id FROM option_protection_recovery
            WHERE account_key=:key AND session_id=:id AND phase<>'CLOSED' LIMIT 1""",
            {"key": account_key(target), "id": identity})
        if pending is not None:
            continue
        notice = OptionRecovery(context=target, recovery_id=digest([terminal["receipt_hash"], account["account_sequence"]]),
            protection_session_id=identity, basket_id=group.basket_id, round_id=group.round_id, plan_hash=group.plan_hash,
            terminal_receipt_hash=terminal["receipt_hash"], financial_sequence=account["account_sequence"], phase="PENDING")
        wire = notice.model_dump(mode="json")
        await session.execute("""INSERT INTO option_protection_recovery
            (recovery_id,account_key,session_id,terminal_receipt_hash,phase,payload,payload_hash,created_at)
            VALUES (:id,:key,:session,:terminal,'PENDING',:payload,:hash,UTC_TIMESTAMP(6))""",
            {"id": notice.recovery_id, "key": account_key(target), "session": identity,
             "terminal": terminal["receipt_hash"], "payload": canonical_bytes(wire).decode(), "hash": digest(wire)})


async def require_entry_clear(session, target):
    emergency = await row(session, "SELECT command_id FROM option_emergency_exit WHERE account_key=:key AND phase='ACTIVE' LIMIT 1",
        {"key": account_key(target)})
    require(emergency is None, "EMERGENCY_ENTRY_FROZEN", "Emergency reconciliation blocks new openings in this account.")
    pending = await row(session, "SELECT recovery_id FROM option_protection_recovery WHERE account_key=:key AND phase<>'CLOSED' LIMIT 1",
        {"key": account_key(target)})
    require(pending is None, "ACCOUNT_RECOVERY_REQUIRED", "Late option exposure blocks new openings.")


async def allow_terminal_close(session, group):
    state = await row(session, """SELECT * FROM option_protection_recovery
        WHERE account_key=:key AND session_id=:id AND phase='ACTIVE' LIMIT 1""",
        {"key": account_key(group.execution_target), "id": group.protection_session_id})
    require(state is not None and retained(state).close_intent_id == group.intent_id and group.action != "OPEN",
            "PROTECTION_CLOSED", "A closed round requires an activated recovery exit before new closing orders.")


async def pending(service, target):
    from .options_ownership import rows
    await service.ownership.guard.guard(target)
    async with service.ownership.repository.sessions() as session:
        states = await rows(session, """SELECT * FROM option_protection_recovery
            WHERE account_key=:key AND phase<>'CLOSED' ORDER BY created_at,recovery_id LIMIT 100""", {"key": account_key(target)})
    notices = [retained(state) for state in states]
    require(all(item.context == target for item in notices), "EXECUTION_TARGET_CHANGED", "Recovery needs the original protected context.")
    return OptionRecoveryPage(context=target, items=notices)


async def activate(service, request, details):
    require(details.recovery is not None and details.recovery.recovery_id == request.recovery_id
            and details.session.execution_target == request.context and details.session.status != "CLOSED"
            and details.active_close_intent_id == request.close_intent_id,
            "RECOVERY_NOT_PREPARED", "Risk must restore the protected recovery intent before Orders activation.")
    source = service.ownership.repository
    await service.ownership.guard.guard(request.context)
    async with source.sessions() as session:
        await lock_account(session, request.context)
        state = await row(session, "SELECT * FROM option_protection_recovery WHERE account_key=:key AND recovery_id=:id",
            {"key": account_key(request.context), "id": request.recovery_id})
        require(state is not None, "RECOVERY_NOT_FOUND", "Recovery notice does not exist in this account.")
        notice = retained(state)
        await OptionWriterLeaseRepository(source.sessions).assert_writer(session, request.context, notice.protection_session_id,
            request.guardian_epoch, owner=request.guardian_instance_id)
        require(notice.phase in {"PENDING", "ACTIVE"} and notice.close_intent_id in {None, request.close_intent_id},
                "RECOVERY_INTENT_CONFLICT", "Recovery is already completed or belongs to another exit.")
        result = OptionRecovery.model_validate({**notice.model_dump(mode="json"), "phase": "ACTIVE", "close_intent_id": request.close_intent_id})
        await save(session, result)
        return result


async def finish(session, target, identity):
    from .options_ownership import rows
    states = await rows(session, "SELECT * FROM option_protection_recovery WHERE account_key=:key AND session_id=:id AND phase<>'CLOSED'",
        {"key": account_key(target), "id": identity})
    for state in states:
        notice = retained(state)
        await save(session, OptionRecovery.model_validate({**notice.model_dump(mode="json"), "phase": "CLOSED"}))
