"""Freeze an unsent cash amendment before Risk CAS, then apply its exact receipt."""

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, strict_json_loads
from ati_shared_sdk.common.options.cash_exposure import CashExposureEstimate
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.exposure import ExposureAdjust
from ati_shared_sdk.common.options.models import Reservation

from .options_store import lock_account, row


async def require_no_adjustment(session, target, order_id):
    pending = await row(session, "SELECT command_id FROM order_exposure_amendment WHERE account_key=:key AND order_id=:order AND phase='PENDING' LIMIT 1",
        {"key": account_key(target), "order": order_id})
    require(pending is None, "EXPOSURE_ADJUSTMENT_PENDING", "Resolve the retained amendment before claiming or sending.")


def read(saved):
    if saved is None:
        return None
    body = strict_json_loads(saved["payload"])
    require(digest(body) == saved["request_hash"], "CONTENT_HASH_CONFLICT", "Retained amendment changed.")
    receipt = strict_json_loads(saved["receipt"]) if saved["receipt"] is not None else None
    require(receipt is None or digest(receipt) == saved["receipt_hash"], "CONTENT_HASH_CONFLICT", "Amendment receipt changed.")
    return {"body": body, "phase": saved["phase"], "receipt": receipt}


async def revise_unsent(admission, order, submission, *, command_id, expected_version):
    from .exposure_dispatch import submission_hash
    require(bool(command_id) and len(command_id) <= 128 and type(expected_version) is int and expected_version >= 1,
            "EXPOSURE_ADJUSTMENT_INVALID", "Amendment requires a stable command and observed Orders version.")
    require(admission.risk is not None and admission.guard is not None, "EXPOSURE_ADMISSION_UNAVAILABLE", "Risk and current guard are required.")
    repository, payload_hash = admission.repository, submission_hash(submission)
    # Recover the retained request before reading a new policy or quote. A lost
    # successful Risk response must never acquire a new financial command.
    async with repository.sessions() as session:
        saved = read(await row(session, "SELECT * FROM order_exposure_amendment WHERE order_id=:order AND command_id=:command",
            {"order": order.id, "command": command_id}))
    if saved is None:
        replacement, estimate, policy = await admission.planner.replacement(order, submission)
        target = replacement.claim.execution_target
        await admission.guard.guard(target)
        state = await repository.get(target, order.id)
        require(state["version"] == expected_version, "VERSION_CONFLICT", "Orders admission version changed.")
        require(state["phase"] == "RESERVED" and state.get("native_dispatch") is None,
                "EXPOSURE_ADJUSTMENT_FORBIDDEN", "Reserve the unsent order before editing its exposure.")
        require(state.get("estimate") is not None and state.get("policy") is not None,
                "EXPOSURE_ESTIMATE_UNAVAILABLE", "Amendment requires the retained original cash calculation.")
        request = ExposureAdjust(context=target, command_id=command_id, expected_version=state["receipt"].resource_version,
            previous_claim_hash=state["receipt"].claim_hash, replacement=replacement)
        body = {"order_id": order.id, "command_id": command_id, "expected_version": expected_version,
            "request": request.model_dump(mode="json"), "estimate": estimate.model_dump(mode="json"),
            "policy": policy.model_dump(mode="json"), "previous_request": state["request"].model_dump(mode="json"),
            "previous_policy": state["policy"].model_dump(mode="json"),
            "previous_estimate": state["estimate"].model_dump(mode="json"), "previous_receipt": state["receipt"].model_dump(mode="json")}
        async with repository.sessions() as session:
            await lock_account(session, target)
            duplicate = read(await row(session, "SELECT * FROM order_exposure_amendment WHERE order_id=:order AND command_id=:command",
                {"order": order.id, "command": command_id}))
            if duplicate is not None:
                saved = duplicate
            else:
                await require_no_adjustment(session, target, order.id)
                current = repository._read(await row(session, "SELECT * FROM order_exposure_dispatch WHERE order_id=:order", {"order": order.id}))
                require(current["version"] == expected_version and current["phase"] == "RESERVED"
                        and current["request"] == state["request"] and current.get("native_dispatch") is None,
                        "VERSION_CONFLICT", "Order changed while preparing the amendment.")
                require(payload_hash == replacement.order_payload_hash == submission_hash(submission),
                        "CONTENT_HASH_CONFLICT", "Submission changed while calculating the amendment.")
                await session.execute("""INSERT INTO order_exposure_amendment
                    (account_key,order_id,command_id,phase,request_hash,payload) VALUES (:key,:order,:command,'PENDING',:hash,:payload)""",
                    dict(key=account_key(target), order=order.id, command=command_id, hash=digest(body), payload=canonical_bytes(body).decode()))
                saved = {"phase": "PENDING", "body": body, "receipt": None}
    body = saved["body"]
    request = ExposureAdjust.model_validate(body["request"])
    target, replacement = request.context, request.replacement
    require(body["expected_version"] == expected_version and replacement.order_payload_hash == payload_hash,
            "IDEMPOTENCY_CONFLICT", "Amendment command belongs to another version or submission.")
    if saved["phase"] == "APPLIED":
        return Reservation.model_validate(saved["receipt"])
    require(saved["phase"] == "PENDING", "EXPOSURE_ADJUSTMENT_FORBIDDEN", "Rejected amendments require another user command.")
    await admission.guard.guard(target)
    try:
        receipt = await admission.risk.adjust(body["previous_receipt"]["reservation_id"], request)
    except Exception as exc:
        # Independently proven unchanged authority can unblock the original
        # send. Otherwise keep PENDING and recover this exact financial request.
        if isinstance(exc, OptionDomainError) and 400 <= exc.status < 500:
            current = await admission.risk.get(body["previous_receipt"]["reservation_id"], target)
            if current.claim_hash == request.previous_claim_hash:
                async with repository.sessions() as session:
                    await lock_account(session, target)
                    await session.execute("UPDATE order_exposure_amendment SET phase='FAILED' WHERE order_id=:order AND command_id=:command AND phase='PENDING'",
                        dict(order=order.id, command=command_id))
        raise
    await admission.guard.guard(target)
    receipt_wire = receipt.model_dump(mode="json")
    async with repository.sessions() as session:
        await lock_account(session, target)
        latest = read(await row(session, "SELECT * FROM order_exposure_amendment WHERE order_id=:order AND command_id=:command",
            dict(order=order.id, command=command_id)))
        if latest["phase"] == "APPLIED":
            return Reservation.model_validate(latest["receipt"])
        require(latest["phase"] == "PENDING", "EXPOSURE_ADJUSTMENT_FORBIDDEN", "Amendment is no longer pending.")
        current = repository._read(await row(session, "SELECT * FROM order_exposure_dispatch WHERE order_id=:order", {"order": order.id}))
        require(current["version"] == expected_version and current["phase"] == "RESERVED", "VERSION_CONFLICT", "Pending order changed.")
        evidence = {"estimate": CashExposureEstimate.model_validate(body["estimate"]).model_dump(mode="json"), "policy": body["policy"]}
        await session.execute("""UPDATE order_exposure_dispatch SET request_hash=:request_hash,request_payload=:request,
            order_payload_hash=:order_hash,estimation_hash=:estimate_hash,estimation_evidence=:estimate,
            receipt_hash=:receipt_hash,reservation_receipt=:receipt,version=version+1,updated_at=UTC_TIMESTAMP(6) WHERE order_id=:order""",
            dict(order=order.id, request_hash=digest(replacement.model_dump(mode="json")), request=canonical_bytes(replacement.model_dump(mode="json")).decode(),
                order_hash=replacement.order_payload_hash, estimate_hash=digest(evidence), estimate=canonical_bytes(evidence).decode(),
                receipt_hash=digest(receipt_wire), receipt=canonical_bytes(receipt_wire).decode()))
        await session.execute("UPDATE order_exposure_amendment SET phase='APPLIED',receipt=:receipt,receipt_hash=:hash WHERE order_id=:order AND command_id=:command",
            dict(order=order.id, command=command_id, receipt=canonical_bytes(receipt_wire).decode(), hash=digest(receipt_wire)))
    return receipt
