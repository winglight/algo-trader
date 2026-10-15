"""Resolve adapter-attested execution references in the Orders transaction."""

from hashlib import sha256

from ati_shared_sdk.common.options.canonical import canonical_bytes, digest
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.execution_identity_evidence import NativeIdentityEvidence
from ati_shared_sdk.common.options.models import Fill, OptionExecutionSpec
from ati_shared_sdk.common.options.contract import content_hash

from .options_ownership import payload
from .options_store import row


async def resolve_execution_alias(session, target, account, receipt, fact, state, leg):
    origin = fact.native_evidence
    if origin is None: return fact
    if not (origin.provider_id and origin.order_namespace and origin.match_candidate):
        retained = payload(receipt["native_identity_evidence"]) if receipt["native_identity_evidence"] else []
        require(bool(retained) and digest(retained) == receipt["native_identity_evidence_hash"],
                "EXECUTION_ALIAS_CONFLICT", "Legacy execution needs its retained adapter identity proof.")
        proof = next((NativeIdentityEvidence.model_validate(wire) for wire in retained
                      if wire["fact_hash"] == digest(fact.model_dump(mode="json"))), None)
        mapping = await row(session, """SELECT runner_receipt_id FROM option_broker_feed_event
            WHERE account_key=:key AND event_kind='RAW' AND local_receipt_id=:id""",
            {"key": account["account_key"], "id": receipt["receipt_id"]})
        require(proof is not None and mapping is not None and proof.account_key == account["account_key"] and
                proof.runner_receipt_id == mapping["runner_receipt_id"] and proof.raw_hash == receipt["raw_hash"] and
                (proof.identity.source, proof.identity.order_id, proof.identity.native_contract_id, proof.identity.local_symbol) ==
                (origin.source, origin.order_id, origin.native_contract_id, origin.local_symbol),
                "EXECUTION_ALIAS_CONFLICT", "Adapter identity proof changed its original receipt or execution.")
        origin = proof.identity
    require(origin.provider_id == target.broker and receipt["source"] == origin.source and
            origin.order_namespace == fact.correlation.broker_order_session_key,
            "EXECUTION_ALIAS_CONFLICT", "Native execution source differs from its retained receipt.")
    candidate = origin.match_candidate
    binding = payload(leg["binding"])
    frozen_wire = payload(state["frozen_spec"])
    frozen = OptionExecutionSpec.model_validate(frozen_wire)
    require(content_hash("OptionExecutionSpec", frozen_wire) == state["plan_hash"] and
        any(value.leg_id == leg["leg_id"] and value.model_dump(mode="json") == binding for value in frozen.bindings),
        "EXECUTION_ALIAS_CONFLICT", "Execution binding differs from its frozen plan.")
    require((binding["provider_contract_id"], binding["local_symbol"]) == (origin.native_contract_id, origin.local_symbol),
            "EXECUTION_ALIAS_CONFLICT", "Native execution differs from the immutable qualified leg.")
    key = digest([account["account_key"], candidate, fact.contract_id])
    proof = dict(account_key=account["account_key"], order_id=origin.order_id, contract_id=fact.contract_id,
        native_contract_id=origin.native_contract_id, local_symbol=origin.local_symbol, side=fact.side,
        contracts=fact.contracts, price=fact.price, multiplier=fact.multiplier, group_id=state["group_id"], leg_id=leg["leg_id"])
    identity = await row(session, "SELECT * FROM option_execution_alias WHERE alias_key=:key", {"key": key})
    if identity:
        require((identity["account_key"], identity["match_candidate"], identity["contract_id"]) ==
            (account["account_key"], candidate, fact.contract_id), "EXECUTION_ALIAS_CONFLICT", "Alias lookup identity changed.")
        require(identity["identity_hash"] == digest([key, payload(identity["proof_payload"]),
            identity["financial_execution_id"], identity["financial_effective_at"]]),
            "EXECUTION_ALIAS_CONFLICT", "Financial alias identity changed.")
        require(identity["proof_hash"] == digest(payload(identity["proof_payload"])) == digest(proof),
                "EXECUTION_ALIAS_CONFLICT", "Candidate disagrees with retained execution economics or ownership.")
        financial_id, effective_at = identity["financial_execution_id"], identity["financial_effective_at"]
    else:
        financial_id, effective_at = fact.broker_execution_id, fact.effective_at
        # Before this feature, fills used the candidate directly. Preserve
        # that already-published financial identity; no bulk rewrite of fills.
        old = await row(session, """SELECT payload,payload_hash,raw_ref FROM option_execution_identity
            WHERE account_key=:key AND broker_execution_id=:native AND contract_id=:contract AND revision=1""",
            {"key": account["account_key"], "native": candidate, "contract": fact.contract_id})
        if old:
            wire = payload(old["payload"])
            require(digest(wire) == old["payload_hash"], "EXECUTION_ALIAS_CONFLICT", "Prior financial evidence changed.")
            fill = Fill.model_validate(wire)
            require(not fill.is_bust and (fill.order_group_id, fill.leg_id, fill.side, fill.contracts, fill.price, fill.multiplier) ==
                    (state["group_id"], leg["leg_id"], fact.side, fact.contracts, fact.price, fact.multiplier),
                    "EXECUTION_ALIAS_CONFLICT", "Prior WS execution differs from the REST candidate.")
            raw = await row(session, "SELECT source,raw_payload,raw_hash,normalized,normalized_hash FROM option_order_raw_inbox WHERE account_key=:key AND receipt_id=:id",
                {"key": account["account_key"], "id": old["raw_ref"]})
            require(raw is not None and sha256(raw["raw_payload"]).hexdigest() == raw["raw_hash"] and
                raw["normalized_hash"] == digest(payload(raw["normalized"])),
                "EXECUTION_ALIAS_CONFLICT", "Historical execution needs its retained native order proof.")
            normalized = payload(raw["normalized"])
            facts = normalized["facts"] if normalized["kind"] == "BATCH" else [normalized]
            require(any(value["kind"] == "EXECUTION" and value["broker_execution_id"] == candidate and
                value["contract_id"] == fact.contract_id and value["correlation"]["broker_order_id"] == origin.order_id and
                value["correlation"]["broker_order_session_key"] == origin.order_namespace for value in facts),
                "EXECUTION_ALIAS_CONFLICT", "Historical WS order differs from the activity leg.")
            financial_id, effective_at = fill.broker_execution_id, fill.effective_at
        await session.execute("""INSERT INTO option_execution_alias
            (alias_key,account_key,match_candidate,contract_id,proof_payload,proof_hash,financial_execution_id,financial_effective_at,identity_hash)
            VALUES (:key,:account,:candidate,:contract,:proof,:hash,:native,:time,:identity)""",
            {"key": key, "account": account["account_key"], "candidate": candidate, "contract": fact.contract_id,
             "proof": canonical_bytes(proof).decode(), "hash": digest(proof), "native": financial_id, "time": effective_at,
             "identity": digest([key, proof, financial_id, effective_at])})
    previous = await row(session, "SELECT * FROM option_execution_alias_source WHERE alias_key=:key AND source=:source",
        {"key": key, "source": origin.source})
    if previous:
        require(previous["account_key"] == account["account_key"], "EXECUTION_ALIAS_CONFLICT", "Alias source changed account.")
        require(previous["source_hash"] == digest([key, origin.source, previous["native_execution_id"],
            previous["evidence_receipt_id"], previous["observed_effective_at"]]), "EXECUTION_ALIAS_CONFLICT", "Retained alias source changed.")
        require(previous["observed_effective_at"] == fact.effective_at, "EXECUTION_ALIAS_CONFLICT", "One native source cannot revise its execution timestamp silently.")
    require(fact.broker_execution_id != financial_id or fact.effective_at == effective_at,
            "EXECUTION_ALIAS_CONFLICT", "Original financial execution timestamp changed.")
    require(previous is None or previous["native_execution_id"] == fact.broker_execution_id,
            "EXECUTION_ALIAS_CONFLICT", "Different full IDs within one source cannot be collapsed by UUID suffix.")
    if previous is None:
        await session.execute("""INSERT INTO option_execution_alias_source
            (alias_key,account_key,source,native_execution_id,evidence_receipt_id,observed_effective_at,source_hash)
            VALUES (:key,:account,:source,:native,:receipt,:time,:hash)""",
            {"key": key, "account": account["account_key"], "source": origin.source, "native": fact.broker_execution_id,
             "receipt": receipt["receipt_id"], "time": fact.effective_at,
             "hash": digest([key, origin.source, fact.broker_execution_id, receipt["receipt_id"], fact.effective_at])})
    # Keep the first published timestamp. Both original timestamps/IDs remain
    # source evidence; differing broker timestamp precision is not a revision.
    return fact.model_copy(update={"broker_execution_id": financial_id, "effective_at": effective_at})
