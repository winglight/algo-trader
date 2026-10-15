"""Match authoritative statement commissions to the retained actual execution."""
from hashlib import sha256
from typing import Annotated, Literal

from pydantic import Field, field_validator

from ati_shared_sdk.common.options.account_evidence import EvidenceModel, account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, decimal_string, decimal_value, digest
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.order_events import LegFeeFact
from .options_fee_revisions import sequence
from .options_flex import generated_time
from .options_flex_trades import matching_execution, target_of
from src.broker_runner.options_journal import RunnerOptionJournal, _payload, _row

SOURCE = "IB_FLEX_STATEMENT_FEE"


class FlexCommission(EvidenceModel):
    original_execution_id: str = Field(min_length=1, max_length=128)
    execution_family: str = Field(min_length=1, max_length=128)
    native_revision: Annotated[int, Field(ge=1, le=2**53 - 2)]
    native_contract_id: str = Field(min_length=1, max_length=128)
    side: Literal["BUY", "SELL"]
    contracts: Annotated[int, Field(ge=1, le=2**53 - 1)]
    price: str
    multiplier: Literal[100]
    fee_cash: str
    currency: Literal["USD"]
    row: Annotated[int, Field(ge=0, lt=10000)]

    @field_validator("price", "fee_cash")
    @classmethod
    def amount(cls, value):
        return decimal_string(decimal_value(value))


class FlexTradeFees:
    def __init__(self, sessions):
        self.sessions, self.journal = sessions, RunnerOptionJournal(sessions)

    async def retain(self, scope, raw, metadata, proofs):
        target, file_hash = target_of(scope), sha256(raw).hexdigest()
        generated = generated_time(metadata["whenGenerated"])
        # Generation is a report-local ordering value, never an execution UTC timestamp.
        require(generated.date().isoformat() > metadata["_to_date"], "FLEX_FEE_STATEMENT_NOT_CLOSED", "Fee finality needs a statement generated after its coverage day.")
        async with self.sessions() as session:
            account = await self.journal._lock(session, target)
            original = await _row(session, "SELECT raw_payload FROM broker_option_lifecycle_evidence WHERE account_key=:key AND raw_hash=:file",
                {"key": account_key(target), "file": file_hash})
            require(original is not None and bytes(original["raw_payload"]) == raw, "FLEX_FILE_INVALID", "Fee needs the retained original statement.")
            for wire in proofs:
                proof = FlexCommission.model_validate(wire)
                require(proof.original_execution_id == proof.execution_family.rpartition(".")[0] + f".{proof.native_revision:02d}",
                        "FLEX_FEE_INVALID", "Fee changed the native execution family.")
                identity = digest([account_key(target), file_hash, proof.original_execution_id])
                previous = await _row(session, "SELECT proof_hash FROM broker_option_flex_fee WHERE account_key=:key AND observation_id=:id",
                    {"key": account_key(target), "id": identity})
                if previous:
                    require(previous["proof_hash"] == digest(wire), "FLEX_FEE_CONFLICT", "Retained statement fee changed.")
                    continue
                receipt = await self.journal.receive_in_transaction(session, target, account, source=SOURCE, raw_payload=raw, native_event_id=identity)
                await session.execute("""INSERT INTO broker_option_flex_fee
                    (account_key,observation_id,receipt_id,file_hash,generated_local,proof_payload,proof_hash)
                    VALUES (:key,:id,:receipt,:file,:generated,:proof,:hash)""", dict(key=account_key(target), id=identity,
                    receipt=receipt.raw.receipt_id, file=file_hash, generated=generated, proof=canonical_bytes(wire).decode(), hash=digest(wire)))
        return await self.pending(scope)

    async def pending(self, scope):
        async with self.sessions() as session:
            rows = (await session.execute("""SELECT observation_id FROM broker_option_flex_fee
                WHERE account_key=:key AND published_revision IS NULL ORDER BY observation_id LIMIT 1000""",
                {"key": scope.execution_target})).mappings().all()
        return tuple("FLEX_FEE_PENDING:" + value["observation_id"] for value in rows)

    async def process(self, target, receipt_id):
        require(target.broker == "IBKR", "FLEX_BROKER_INVALID", "Statement fee belongs to IB.")
        async with self.sessions() as session:
            account = await self.journal._lock(session, target)
            saved = await _row(session, "SELECT * FROM broker_option_flex_fee WHERE account_key=:key AND receipt_id=:receipt",
                {"key": account_key(target), "receipt": receipt_id})
            require(saved is not None, "FLEX_FEE_INVALID", "No retained fee proof.")
            proof = FlexCommission.model_validate(_payload(saved["proof_payload"]))
            require(digest(proof.model_dump(mode="json")) == saved["proof_hash"], "FLEX_FEE_CONFLICT", "Fee proof changed.")
            raw = await _row(session, "SELECT * FROM broker_option_raw_event WHERE receipt_id=:id AND account_key=:key",
                {"id": receipt_id, "key": account_key(target)})
            require(raw is not None and raw["source"] == SOURCE and raw["native_event_id"] == saved["observation_id"]
                and sha256(raw["raw_payload"]).hexdigest() == raw["raw_hash"] == saved["file_hash"],
                "RAW_AUTHORITY_CONFLICT", "Statement fee source changed.")
            if saved["published_revision"] is not None:
                require(raw["normalized_hash"] is not None, "FLEX_FEE_CONFLICT", "Fee publication is missing.")
                return True
            original = await matching_execution(session, target, proof, allow_later=True)
            fact = LegFeeFact(kind="FEE", correlation=original.correlation, broker_execution_id=original.broker_execution_id,
                contract_id=original.contract_id, leg_id=original.leg_id, revision=1, fee_cash=proof.fee_cash, currency="USD",
                status="FINAL", effective_at=original.effective_at)
            fact = await sequence(session, target, fact, source="IB_FLEX_STATEMENT", source_id=saved["observation_id"],
                native_revision=proof.native_revision, generated=saved["generated_local"])
            await self.journal.normalize_in_transaction(session, target, account, receipt_id, fact)
            await session.execute("""UPDATE broker_option_flex_fee SET published_revision=:revision
                WHERE account_key=:key AND observation_id=:id""", {"key": account_key(target), "id": saved["observation_id"], "revision": fact.revision})
        return True
