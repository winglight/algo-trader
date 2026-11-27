"""Sequence IB callback and reconciled statement fees under the account lock.

Execution revisions and fee revisions are independent. A later statement can
correct commission without manufacturing another execution or native revision.
"""
from hashlib import sha256

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.order_events import BROKER_FACT, BrokerFactBatch, LegFeeFact
from src.broker_runner.options_journal import _payload, _row
from .options_flex_trades import family_prefix


def checked(row):
    value = _payload(row["payload"])
    require(digest(value) == row["payload_hash"], "IB_FEE_REVISION_CONFLICT", "Retained fee authority changed.")
    return LegFeeFact.model_validate(value)


async def current(session, target, execution):
    return await _row(session, """SELECT * FROM broker_option_fee_revision
        WHERE account_key=:key AND execution_family=:execution
        ORDER BY financial_revision DESC,generated_local DESC,observation_hash LIMIT 1""",
        {"key": account_key(target), "execution": execution})


async def legacy(session, target, execution):
    # Existing immutable journals may predate the fee sequencer. Preserve their
    # numbering and source evidence rather than rewriting historical facts.
    records = (await session.execute("""SELECT raw_payload,raw_hash,normalized,normalized_hash FROM broker_option_raw_event
        WHERE account_key=:key AND source='IB_OPTION_CALLBACK' AND native_event_id LIKE :prefix ESCAPE '='
        AND normalized IS NOT NULL LIMIT 1001""", {"key": account_key(target), "prefix": family_prefix(execution)})).mappings().all()
    require(len(records) <= 1000, "IB_FEE_HISTORY_LIMIT", "Fee history needs bounded reconciliation.")
    found = []
    for record in records:
        require(sha256(record["raw_payload"]).hexdigest() == record["raw_hash"]
            and digest(_payload(record["normalized"])) == record["normalized_hash"], "RAW_AUTHORITY_CONFLICT", "Fee source changed.")
        native = _payload(record["raw_payload"])
        if native.get("kind") != "commissionReport":
            continue
        facts = BROKER_FACT.validate_python(_payload(record["normalized"]))
        for fact in facts.facts if facts.kind == "BATCH" else [facts]:
            if fact.kind == "FEE" and fact.broker_execution_id == execution:
                found.append(dict(payload=fact.model_dump(mode="json"), native_revision=int(native["execution"]["execId"].rpartition(".")[2]),
                    generated_local=None, source="IB_CALLBACK", financial_revision=fact.revision))
    if not found:
        return None
    winner = max(found, key=lambda item: item["financial_revision"])
    winner["payload_hash"] = digest(winner["payload"])
    return winner


def same_parent_only_callback(previous, incoming):
    """IB may redeliver a single-option fee after losing the parent frame."""
    original, repeated = previous.correlation, incoming.correlation
    parent, sep, contract = (repeated.broker_order_id or '').partition(':')
    if (not sep or not parent.isdecimal() or not contract.isdecimal()
            or parent != original.broker_order_id
            or original.broker_order_session_key != 'IBKR_PERM_ID'
            or repeated.broker_order_session_key != original.broker_order_session_key
            or not original.client_order_ref or repeated.client_order_ref != original.client_order_ref):
        return False
    return incoming.model_copy(update={'correlation': original, 'revision': previous.revision}) == previous


async def sequence(session, target, fact, *, source, source_id, native_revision, generated=None):
    params = dict(key=account_key(target), execution=fact.broker_execution_id, observation=digest([source, source_id]))
    input_hash = digest(fact.model_dump(mode="json"))
    existing = await _row(session, """SELECT * FROM broker_option_fee_revision
        WHERE account_key=:key AND execution_family=:execution AND observation_hash=:observation""", params)
    if existing:
        previous = checked(existing)
        require(existing["input_hash"] == input_hash or (
                source == existing['source'] == 'IB_CALLBACK' and existing['native_revision'] == native_revision
                and same_parent_only_callback(previous, fact)),
                "IB_FEE_REVISION_CONFLICT", "The same fee observation changed contents.")
        return previous
    latest = await current(session, target, fact.broker_execution_id) or await legacy(session, target, fact.broker_execution_id)
    previous = checked(latest) if latest else None
    output = fact
    authority_source, authority_generated, authority_native = source, generated, native_revision
    if latest:
        require(previous.contract_id == fact.contract_id and previous.correlation.broker_order_id == fact.correlation.broker_order_id
                and (native_revision > latest["native_revision"] or previous.effective_at == fact.effective_at),
                "IB_FEE_REVISION_CONFLICT", "Fee changed execution identity.")
        reuse = native_revision < latest["native_revision"]
        if native_revision == latest["native_revision"]:
            if source == "IB_CALLBACK":
                if latest["source"] == "IB_CALLBACK":
                    require(previous.fee_cash == fact.fee_cash, "IB_FEE_REVISION_CONFLICT", "A callback lacks fee correction authority.")
                reuse = True
            elif latest["source"] == "IB_FLEX_STATEMENT":
                if generated == latest["generated_local"]:
                    require(previous.fee_cash == fact.fee_cash, "IB_FEE_REVISION_CONFLICT", "Equal-generation statements disagree.")
                reuse = generated <= latest["generated_local"] or previous.fee_cash == fact.fee_cash
        if reuse:
            output = previous
            authority_source, authority_native, authority_generated = latest["source"], latest["native_revision"], latest["generated_local"]
            if source == "IB_FLEX_STATEMENT" and native_revision == authority_native and generated > (authority_generated or generated):
                authority_generated = generated
        else:
            output = LegFeeFact.model_validate(dict(fact.model_dump(mode="json"), revision=previous.revision + 1))
    else:
        output = LegFeeFact.model_validate(dict(fact.model_dump(mode="json"), revision=1))
    wire = output.model_dump(mode="json")
    await session.execute("""INSERT INTO broker_option_fee_revision
        (account_key,execution_family,observation_hash,input_hash,financial_revision,native_revision,source,generated_local,payload,payload_hash)
        VALUES (:key,:execution,:observation,:input,:revision,:native,:source,:generated,:payload,:hash)""",
        {**params, "input": input_hash, "revision": output.revision, "native": authority_native, "source": authority_source,
         "generated": authority_generated, "payload": canonical_bytes(wire).decode(), "hash": digest(wire)})
    return output


async def callback_fees(session, target, facts):
    if target.broker != "IBKR":
        return facts
    mapped, redundant_links = [], []
    for fact in facts.facts:
        if fact.kind == "FEE":
            original = fact
            fact = await sequence(session, target, original, source="IB_CALLBACK",
                source_id=fact.broker_execution_id + ":" + str(fact.revision), native_revision=fact.revision)
            if same_parent_only_callback(fact, original):
                redundant_links.append((original.correlation, original.contract_id))
        mapped.append(fact)
    if redundant_links and all(fact.kind in {'LINK','LEG_LINK','FEE'} for fact in facts.facts):
        mapped = [fact for fact in mapped if fact.kind != 'LEG_LINK'
                  or (fact.correlation, fact.contract_id) not in redundant_links]
    return BrokerFactBatch(kind="BATCH", facts=mapped)
