"""Adapter-attested interpretations of immutable historical execution facts."""

from hashlib import sha256

from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options_events import OptionExecutionOrigin, OptionNativeOrderIdentity
from algo_trader_broker_sdk.options import option_from_payload
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.broker_journal import JournalPage
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.execution_identity_evidence import NativeIdentityEvidence
from ati_shared_sdk.common.options.order_events import BrokerFactBatch

from .options_journal import _payload, _row


def identity_notice(adapter, target, event):
    decode = getattr(adapter, 'decode_option_identity', None)
    notice = decode(event) if callable(decode) else None
    if notice is None:
        return None
    require(adapter.manifest().provider_id == target.broker,
            'BROKER_EVIDENCE_SCOPE_MISMATCH', 'Native identity changed its provider.')
    return identity_facts(notice, target, event)


def identity_facts(notice, target, event):
    require(type(notice) is OptionNativeOrderIdentity, 'BROKER_OPTIONS_RESPONSE_INVALID', 'Invalid native identity notice.')
    notice = option_from_payload(OptionNativeOrderIdentity, dataclass_to_payload(notice))
    require(notice.scope == event.scope and notice.provider_id == target.broker,
            'BROKER_EVIDENCE_SCOPE_MISMATCH', 'Native identity changed its provider or captured scope.')
    return BrokerFactBatch(kind='BATCH',facts=[dict(kind='LINK',leg_id=None,correlation=dict(
        client_order_ref=notice.client_order_ref,broker_order_id=notice.order_id,broker_order_session_key=notice.session_key))])


def check_native_origins(adapter, target, interpretation, source):
    for item in interpretation.executions + interpretation.fees:
        revision = item.revision
        if revision is not None:
            require(adapter.manifest().provider_id == target.broker == revision.provider_id and
                    revision.order_namespace == interpretation.session_key and revision.native_execution_id == item.execution_id,
                    "EXECUTION_ALIAS_INVALID", "Native revision declaration changed its provider, order or delivered execution.")
    for execution in interpretation.executions:
        origin = execution.origin
        if origin is not None:
            require(adapter.manifest().provider_id == target.broker == origin.provider_id and
                    origin.source == source and origin.order_namespace == interpretation.session_key and bool(origin.match_candidate),
                    "EXECUTION_ALIAS_INVALID", "Decoder must attest its provider, source, order namespace and execution candidate.")


async def identity_page(journal, adapter, page):
    """Supplement legacy facts; never rewrite journal payloads or event IDs."""
    interpret = getattr(adapter, "normalize_option_execution_identity", None)
    if not callable(interpret) or adapter.manifest().provider_id != page.context.broker:
        return page
    proofs = list(page.identity_evidence or [])
    async with journal.sessions() as session:
        for event in page.events:
            if event.kind != "NORMALIZED":
                continue
            facts = event.fact.facts if event.fact.kind == "BATCH" else [event.fact]
            for fact in facts:
                if fact.kind != "EXECUTION" or fact.native_evidence is None:
                    continue
                origin = fact.native_evidence
                if origin.provider_id and origin.order_namespace and origin.match_candidate:
                    continue
                raw = await _row(session, """SELECT * FROM broker_option_raw_event
                    WHERE account_key=:key AND receipt_id=:id""",
                    {"key": account_key(page.context), "id": event.receipt_id})
                require(raw is not None and raw["source"] == origin.source and
                        raw["raw_hash"] == event.raw_hash == sha256(raw["raw_payload"]).hexdigest() and
                        raw["normalized_hash"] == digest(_payload(raw["normalized"])) ==
                        digest(event.fact.model_dump(mode="json")),
                        "RAW_AUTHORITY_CONFLICT", "Identity interpretation requires the original retained bytes and fact.")
                identity = interpret(origin, fact.broker_execution_id, fact.correlation.broker_order_session_key)
                require(type(identity) is OptionExecutionOrigin,
                        "EXECUTION_ALIAS_INVALID", "Adapter returned invalid execution identity evidence.")
                require(identity.provider_id == page.context.broker and identity.source == origin.source and
                        (identity.order_id, identity.native_contract_id, identity.local_symbol) ==
                        (origin.order_id, origin.native_contract_id, origin.local_symbol) and
                        identity.order_namespace == fact.correlation.broker_order_session_key and bool(identity.match_candidate),
                        "EXECUTION_ALIAS_INVALID", "Adapter identity changed its retained provider, order or contract.")
                body = dict(account_key=account_key(page.context), runner_receipt_id=event.receipt_id,
                            raw_hash=event.raw_hash, fact_hash=digest(fact.model_dump(mode="json")),
                            identity=dataclass_to_payload(identity))
                proofs.append(NativeIdentityEvidence(**body, evidence_hash=digest(body)))
    if not proofs:
        return page
    return JournalPage.model_validate({**page.model_dump(mode="json"),
                                      "identity_evidence": [p.model_dump(mode="json") for p in proofs]})
