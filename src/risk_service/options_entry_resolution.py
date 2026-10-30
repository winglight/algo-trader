"""Permanent no-preparation fence, serialized with actual Risk preparation."""

from datetime import datetime, timezone
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, strict_json_loads, utc_datetime
from ati_shared_sdk.common.options.entry_client import OptionEntryOutcome, OptionEntryPrepared
from ati_shared_sdk.common.options.entry_authorization import option_reservation_id
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.schedule import entry_day, entry_window
from .account_evidence_errors import AccountEvidenceIncomplete, refusal_reasons


def prepared(service, request, saved):
    payload = strict_json_loads(saved["request_payload"])
    require(saved["operation"] == "PREPARE" and saved["request_hash"] == digest(request.model_dump(mode="json"))
            and payload.get("entry_request") == request.model_dump(mode="json"),
            "IDEMPOTENCY_CONFLICT", "This command prepared another entry request.")
    receipt = strict_json_loads(saved["receipt"])
    require(saved["receipt_hash"] == digest(receipt), "PROTECTION_STATE_CONFLICT", "Preparation receipt changed.")
    return OptionEntryOutcome.create(request, "PREPARED",
        preparation=OptionEntryPrepared.model_validate(service.public_receipt(request, receipt)).check(request))


async def terminal(repository, session, request):
    item = await repository.exposure._row(session, """SELECT * FROM option_entry_resolution
        WHERE account_key=:key AND (command_id=:id OR round_id=:round) LIMIT 1""",
        {"key": account_key(request.context), "id": request.command_id, "round": request.round_id})
    if item is None:
        return None
    outcome = OptionEntryOutcome.model_validate(strict_json_loads(item["payload"]))
    require(outcome.request == request and outcome.state in {"REJECTED","CANCELED"}
            and item["request_hash"] == digest(request.model_dump(mode="json"))
            and item["round_id"] == request.round_id
            and item["payload_hash"] == digest(outcome.model_dump(mode="json")),
            "ENTRY_OUTCOME_INVALID", "Retained entry fence differs from the request.")
    return outcome


async def resolve(service, request, *, state=None, reasons=None):
    repository, key = service.repository, account_key(request.context)
    async with repository.sessions() as session:
        await repository.exposure._lock(session, key)
        previous = await repository.exposure._row(session, """SELECT * FROM option_protection_command
            WHERE account_key=:key AND command_id=:id""", {"key": key, "id": request.command_id})
        if previous is not None:
            return prepared(service, request, previous)
        previous = await terminal(repository, session, request)
        if previous is not None or state is None:
            return previous
        claim = await repository.exposure._row(session, """SELECT reservation_id FROM account_exposure_claims
            WHERE reservation_id=:id OR (account_key=:key AND owner_domain='OPTIONS' AND owner_id=:round) LIMIT 1""",
            {"id": option_reservation_id(request.context, request.command_id), "key": key, "round": request.round_id})
        protection = await repository.exposure._row(session, "SELECT session_id FROM option_protection_session WHERE session_id=:id",
            {"id": repository.session_id(request.context, request.round_id)})
        require(claim is None and protection is None, "ENTRY_RESOLUTION_REQUIRES_RECONCILIATION",
                "Existing reservation or protection cannot be classified as an unprepared entry.")
        result = OptionEntryOutcome.create(request, state, reasons=reasons)
        wire = result.model_dump(mode="json")
        await session.execute("""INSERT INTO option_entry_resolution
            (account_key,command_id,round_id,request_hash,payload,payload_hash)
            VALUES (:key,:id,:round,:request,:payload,:hash)""", {"key": key, "id": request.command_id, "round": request.round_id,
            "request": digest(request.model_dump(mode="json")), "payload": canonical_bytes(wire).decode(), "hash": digest(wire)})
        return result


async def outcome(service, request, *, cancel=False):
    if cancel:
        return await resolve(service, request, state="CANCELED", reasons=["ENTRY_CANCELED_BEFORE_PREPARATION"])
    previous = await resolve(service, request)
    if previous is not None:
        return previous
    try:
        receipt = await service.prepare(request)
        return OptionEntryOutcome.create(request, "PREPARED", preparation=OptionEntryPrepared.model_validate(receipt).check(request))
    except OptionDomainError as exc:
        if exc.status >= 500:
            raise
        if isinstance(exc, AccountEvidenceIncomplete) or exc.code in {
                "ENTRY_INPUTS_UNAVAILABLE", "ACCOUNT_EVIDENCE_UNAVAILABLE", "GUARDIAN_ORDERS_UNAVAILABLE",
                "ADMISSION_WRITERS_INCOMPLETE", "ADMISSION_EVIDENCE_EXPIRED", "ACCOUNT_CAPABILITIES_EXPIRED",
                "BASELINE_RISK_EVIDENCE_UNAVAILABLE", "BASELINE_RISK_EVIDENCE_STALE",
                "BROKER_PREVIEW_UNAVAILABLE", "EXPOSURE_ESTIMATE_EXPIRED", "FEE_ESTIMATE_UNAVAILABLE",
                "ENTRY_TRIGGER_NOT_MET", "ENTRY_UNDERLYING_TRIGGER_NOT_MET",
                "ENTRY_QUOTE_INVALID", "GREEKS_MISSING", "GREEKS_STALE", "MODEL_INPUT_STALE", "MODEL_QUOTE_TIME_SKEW", "QUOTE_MISSING",
                "UNDERLYING_QUOTE_MISSING", "UNDERLYING_QUOTE_STALE", "ACCOUNT_SNAPSHOT_STALE", "GUARDIAN_MARKET_NOT_READY", "SESSION_QUOTE_REQUIRED",
                'ENTRY_BREAKOUT_NOT_CONFIRMED','CLOSED_BAR_EVIDENCE_REQUIRED','CLOSED_BAR_STALE','CLOSED_BAR_GAP'}:
            # Recover concurrent preparation/cancellation first; waiting is
            # not a permanent fence and never consumes the command identity.
            # Missing current facts within a confirmed monitoring window wait
            # for a new observation. Expired windows/targets still reject.
            # Account incompleteness is typed: a generic reconciliation error
            # may mean another target and must not be downgraded to waiting.
            previous = await resolve(service,request)
            if previous is not None:
                return previous
            now = datetime.now(timezone.utc)
            try:
                end = entry_window(request.spec, entry_day(request.spec, now))[1]
                if request.entry_expires_at: end = min(end, utc_datetime(request.entry_expires_at))
                require(now < end, 'ENTRY_WINDOW_CLOSED', 'The confirmed monitoring window has expired.')
                require(request.model_policy is None or now < utc_datetime(request.model_policy.target_at),
                    'TARGET_EXPIRED', 'The frozen model target has expired.')
            except OptionDomainError as expired:
                return await resolve(service, request, state='REJECTED', reasons=[expired.code])
            return OptionEntryOutcome.create(request,"WAITING",reasons=refusal_reasons(exc))
        # Under the same account lock, a concurrent successful prepare wins;
        # otherwise this fence prevents its delayed transaction from committing.
        return await resolve(service, request, state="REJECTED", reasons=refusal_reasons(exc))

