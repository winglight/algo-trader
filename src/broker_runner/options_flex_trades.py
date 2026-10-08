"""Match explicit Flex trade cancellation to retained TWS execution evidence."""

from hashlib import sha256
from typing import Annotated, Literal

from pydantic import Field, field_validator

from ati_shared_sdk.common.options.account_evidence import EvidenceModel, account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, decimal_string, decimal_value, digest
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.order_events import BROKER_FACT, LegExecutionFact

from .options_journal import RunnerOptionJournal, _payload, _row

SOURCE = "IB_FLEX_TRADE_CANCEL"


class FlexCancellation(EvidenceModel):
    original_execution_id: str = Field(min_length=1, max_length=128)
    execution_family: str = Field(min_length=1, max_length=128)
    native_revision: Annotated[int, Field(ge=1, le=2**53 - 2)]
    native_contract_id: str = Field(min_length=1, max_length=128)
    side: Literal["BUY", "SELL"]
    contracts: Annotated[int, Field(ge=1, le=2**53 - 1)]
    price: str
    multiplier: Literal[100]
    original_trade_date: str
    original_trade_id: str = Field(min_length=1, max_length=128)
    cancellation_row: Annotated[int, Field(ge=0, lt=10000)]
    original_row: Annotated[int, Field(ge=0, lt=10000)]

    @field_validator("price")
    @classmethod
    def premium(cls, value):
        price = decimal_value(value)
        require(price >= 0, "FLEX_TRADE_CANCEL_INVALID", "Original premium must be nonnegative.")
        return decimal_string(price)


def target_of(scope):
    return ExecutionTarget(broker="IBKR", environment=scope.environment.upper(), account_id=scope.account,
        profile_id=scope.profile_id, expected_generation=scope.expected_generation)


def family_prefix(family):
    return family.rpartition(".")[0].replace("=", "==").replace("%", "=%").replace("_", "=_") + ".%"


class FlexTradeCancellations:
    def __init__(self, sessions):
        self.sessions, self.journal = sessions, RunnerOptionJournal(sessions)

    async def retain(self, scope, raw, proofs):
        target, file_hash = target_of(scope), sha256(raw).hexdigest()
        async with self.sessions() as session:
            account = await self.journal._lock(session, target)
            original = await _row(session, """SELECT raw_payload FROM broker_option_lifecycle_evidence
                WHERE account_key=:key AND raw_hash=:file""", {"key": account_key(target), "file": file_hash})
            require(original is not None and bytes(original["raw_payload"]) == raw,
                    "FLEX_FILE_INVALID", "Cancellation needs the original retained statement.")
            for wire in proofs:
                proof = FlexCancellation.model_validate(wire)
                require(proof.original_execution_id == proof.execution_family.rpartition(".")[0] + f".{proof.native_revision:02d}",
                        "FLEX_TRADE_CANCEL_INVALID", "Cancellation changed the native execution family.")
                # One cancellation of the exact native execution, independent
                # of overlapping files and their row order.
                identity = digest([account_key(target), proof.original_execution_id])
                economics = proof.model_dump(exclude={"cancellation_row", "original_row"}, mode="json")
                previous = await _row(session, """SELECT proof_hash FROM broker_option_flex_trade_cancel
                    WHERE account_key=:key AND cancellation_id=:id""", {"key": account_key(target), "id": identity})
                if previous:
                    require(previous["proof_hash"] == digest(economics), "FLEX_TRADE_CANCEL_CONFLICT", "Cancellation economics changed.")
                    continue
                received = await self.journal.receive_in_transaction(session, target, account,
                    source=SOURCE, raw_payload=raw, native_event_id=identity)
                await session.execute("""INSERT INTO broker_option_flex_trade_cancel
                    (account_key,cancellation_id,receipt_id,file_hash,execution_family,native_revision,proof_payload,proof_hash)
                    VALUES (:key,:id,:receipt,:file,:family,:revision,:proof,:hash)""",
                    {"key": account_key(target), "id": identity, "receipt": received.raw.receipt_id,
                     "file": file_hash, "family": proof.execution_family, "revision": proof.native_revision,
                     "proof": canonical_bytes(proof.model_dump(mode="json")).decode(), "hash": digest(economics)})
        return await self.pending(scope)

    async def pending(self, scope):
        async with self.sessions() as session:
            rows = (await session.execute("""SELECT cancellation_id FROM broker_option_flex_trade_cancel
                WHERE account_key=:key AND published_revision IS NULL ORDER BY cancellation_id LIMIT 1000""",
                {"key": scope.execution_target})).mappings().all()
        return tuple("FLEX_TRADE_CANCEL_PENDING:" + value["cancellation_id"] for value in rows)

    async def process(self, target, receipt_id):
        require(target.broker == "IBKR", "FLEX_BROKER_INVALID", "Cancellation belongs to IB.")
        async with self.sessions() as session:
            account = await self.journal._lock(session, target)
            saved = await _row(session, """SELECT * FROM broker_option_flex_trade_cancel
                WHERE account_key=:key AND receipt_id=:receipt""", {"key": account_key(target), "receipt": receipt_id})
            require(saved is not None, "FLEX_TRADE_CANCEL_INVALID", "No retained native cancellation proof.")
            proof = FlexCancellation.model_validate(_payload(saved["proof_payload"]))
            require(saved["proof_hash"] == digest(proof.model_dump(exclude={"cancellation_row", "original_row"}, mode="json"))
                    and (saved["execution_family"], saved["native_revision"]) == (proof.execution_family, proof.native_revision),
                    "FLEX_TRADE_CANCEL_CONFLICT", "Cancellation proof changed.")
            raw = await _row(session, "SELECT * FROM broker_option_raw_event WHERE receipt_id=:id AND account_key=:key",
                {"id": receipt_id, "key": account_key(target)})
            require(raw is not None and raw["source"] == SOURCE and raw["native_event_id"] == saved["cancellation_id"]
                    and sha256(raw["raw_payload"]).hexdigest() == raw["raw_hash"] == saved["file_hash"],
                    "RAW_AUTHORITY_CONFLICT", "Cancellation source changed.")
            if saved["published_revision"] is not None:
                require(raw["normalized_hash"] is not None, "FLEX_TRADE_CANCEL_CONFLICT", "Cancellation publication is missing.")
                return True
            observations = (await session.execute("""SELECT raw_payload,raw_hash,normalized,normalized_hash FROM broker_option_raw_event
                WHERE account_key=:key AND source='IB_OPTION_CALLBACK' AND native_event_id LIKE :prefix ESCAPE '='
                ORDER BY received_at,receipt_id LIMIT 1001""",
                {"key": account_key(target), "prefix": family_prefix(proof.execution_family)})).mappings().all()
            require(len(observations) <= 1000, "FLEX_TRADE_CANCEL_REVIEW", "Execution history needs bounded reconciliation.")
            candidates = []
            for record in observations:
                require(sha256(record["raw_payload"]).hexdigest() == record["raw_hash"],
                        "RAW_AUTHORITY_CONFLICT", "Original execution bytes changed.")
                native = _payload(record["raw_payload"])
                if native.get("kind") != "execDetails":
                    continue
                execution_id = native["execution"]["execId"]
                # Pending native corrections must not be skipped in favor of
                # an older normalized execution.
                suffix = execution_id.rpartition(".")[2]
                require(suffix.isascii() and suffix.isdecimal() and int(suffix) <= proof.native_revision,
                        "FLEX_TRADE_CANCEL_REVIEW", "A later native revision requires reconciliation.")
                if record["normalized"] is None:
                    continue
                require(digest(_payload(record["normalized"])) == record["normalized_hash"],
                        "RAW_AUTHORITY_CONFLICT", "Execution interpretation changed.")
                batch = BROKER_FACT.validate_python(_payload(record["normalized"]))
                for fact in batch.facts if batch.kind == "BATCH" else [batch]:
                    if fact.kind == "EXECUTION" and fact.broker_execution_id == proof.execution_family and fact.revision == proof.native_revision:
                        require(execution_id == proof.original_execution_id and str(native["contract"]["conId"]) == proof.native_contract_id
                            and fact.side == proof.side and fact.contracts == proof.contracts and fact.price == proof.price
                            and fact.multiplier == proof.multiplier and not fact.is_bust
                            and fact.correlation.broker_order_session_key == "IBKR_PERM_ID",
                            "FLEX_TRADE_CANCEL_CONFLICT", "Cancellation differs from exact retained execution.")
                        candidates.append(fact)
            require(candidates and len({digest(item.model_dump(mode="json")) for item in candidates}) == 1,
                    "FLEX_TRADE_CANCEL_PENDING", "Cancellation needs a unique original TWS execution.")
            original = candidates[0]
            # Restate the original execution at its original economic time.
            # The report's local generation date is never relabelled UTC.
            wire = original.model_dump(mode="json")
            wire.update(revision=proof.native_revision + 1, is_bust=True, contracts=None, price=None)
            bust = LegExecutionFact.model_validate(wire)
            await self.journal.normalize_in_transaction(session, target, account, receipt_id, bust)
            await session.execute("""UPDATE broker_option_flex_trade_cancel SET published_revision=:revision
                WHERE account_key=:key AND cancellation_id=:id""",
                {"key": account_key(target), "id": saved["cancellation_id"], "revision": bust.revision})
        return True


async def check_native_cancellation(session, target, facts):
    if target.broker != "IBKR":
        return
    for fact in facts.facts:
        if fact.kind != "EXECUTION":
            continue
        pending = await _row(session, """SELECT MIN(native_revision) AS native_revision FROM broker_option_flex_trade_cancel
            WHERE account_key=:key AND execution_family=:family""",
            {"key": account_key(target), "family": fact.broker_execution_id})
        require(pending["native_revision"] is None or fact.revision <= pending["native_revision"],
                "FLEX_TRADE_CANCEL_REVIEW", "A native revision after explicit cancellation needs reconciliation.")
