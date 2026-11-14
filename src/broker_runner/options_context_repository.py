"""Stable option account identity and durable, monotonically increasing fences.

Only Runner-verified connection proofs enter this repository. Profile-local
account IDs are aliases, never financial identities. Retired connection tokens
cannot reclaim a newer fence, even after an HTTP retry or process restart.
"""

from typing import Callable, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ati_shared_sdk.common.options.canonical import digest, utc_datetime
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.models import ExecutionTarget


class VerifiedOptionConnection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    broker: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")
    environment: Literal["PAPER", "LIVE"]
    native_identity_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    profile_id: str = Field(min_length=1, max_length=128)
    profile_account_id: str = Field(min_length=1, max_length=128)
    profile_revision: int = Field(ge=1, le=2**53 - 1)
    connection_revision: int | None = Field(default=None, ge=1, le=2**53 - 1)
    runner_instance_id: str = Field(min_length=1, max_length=128)
    connection_nonce: str = Field(min_length=1, max_length=128)
    connected_at: str

    @field_validator("connected_at")
    @classmethod
    def aware_time(cls, value):
        utc_datetime(value)
        return value

    @property
    def connection_id(self) -> str:
        return digest(self.model_dump(mode="json", exclude_none=True))


class OptionContextRepository:
    def __init__(self, session_factory: Callable):
        self.sessions = session_factory

    @staticmethod
    async def _row(session, sql, params):
        result = await session.execute(sql, params)
        row = result.mappings().first()
        return dict(row) if row is not None else None

    @staticmethod
    def _target(account, connection):
        return ExecutionTarget(account_id=account["account_id"], broker=account["broker"],
            environment=account["environment"], profile_id=connection["profile_id"],
            expected_generation=connection["generation"])

    async def activate(self, proof: VerifiedOptionConnection) -> ExecutionTarget:
        identity = {"broker": proof.broker, "environment": proof.environment, "hash": proof.native_identity_hash}
        async with self.sessions() as session:
            await session.execute("""INSERT INTO option_broker_account_identity
                (account_id,broker,environment,native_identity_hash) VALUES (:id,:broker,:environment,:hash)
                ON DUPLICATE KEY UPDATE account_id=account_id""", {**identity, "id": "oa_" + str(uuid4())})
            account = await self._row(session, """SELECT * FROM option_broker_account_identity
                WHERE broker=:broker AND environment=:environment AND native_identity_hash=:hash FOR UPDATE""", identity)
            previous = await self._row(session, "SELECT * FROM option_broker_connection WHERE connection_id=:id", {"id": proof.connection_id})
            if previous:
                require(account["active_connection_id"] == proof.connection_id,
                        "CONNECTION_FENCED", "A retired connection cannot reactivate itself.")
                return self._target(account, previous)
            generation = account["generation"] + 1
            require(generation <= 2**53 - 1, "GENERATION_EXHAUSTED", "Connection generation exhausted.")
            await session.execute("""INSERT INTO option_broker_connection
                (connection_id,account_id,generation,profile_id,profile_account_id,profile_revision,
                 runner_instance_id,connected_at,created_at)
                VALUES (:id,:account,:generation,:profile,:alias,:revision,:runner,:connected,UTC_TIMESTAMP(6))""",
                {"id": proof.connection_id, "account": account["account_id"], "generation": generation,
                 "profile": proof.profile_id, "alias": proof.profile_account_id, "revision": proof.profile_revision,
                 "runner": proof.runner_instance_id, "connected": utc_datetime(proof.connected_at).replace(tzinfo=None)})
            await session.execute("""UPDATE option_broker_account_identity SET generation=:generation,
                active_connection_id=:connection,updated_at=UTC_TIMESTAMP(6) WHERE account_id=:account""",
                {"generation": generation, "connection": proof.connection_id, "account": account["account_id"]})
            return ExecutionTarget(account_id=account["account_id"], broker=proof.broker, environment=proof.environment,
                profile_id=proof.profile_id, expected_generation=generation)

    async def guard(self, target: ExecutionTarget, connection_id: str) -> None:
        async with self.sessions() as session:
            row = await self._row(session, """SELECT a.broker,a.environment,a.generation,a.active_connection_id,c.profile_id
                FROM option_broker_account_identity a JOIN option_broker_connection c ON c.connection_id=a.active_connection_id
                WHERE a.account_id=:account""", {"account": target.account_id})
            require(row is not None, "EXECUTION_TARGET_UNAVAILABLE", "No active verified option account connection.")
            require(row["active_connection_id"] == connection_id and row["generation"] == target.expected_generation and
                    row["profile_id"] == target.profile_id and row["broker"] == target.broker and row["environment"] == target.environment,
                    "CONNECTION_FENCED", "Connection, profile, generation or account no longer matches.")

    async def invalidate(self, connection_id: str) -> None:
        async with self.sessions() as session:
            await session.execute("""UPDATE option_broker_account_identity SET active_connection_id=NULL,
                updated_at=UTC_TIMESTAMP(6) WHERE active_connection_id=:id""", {"id": connection_id})

    async def historical_context(self, original, current):
        from ati_shared_sdk.common.options.connection_recovery import check_recovery_targets
        check_recovery_targets(original, current)
        async with self.sessions() as session:
            saved = await self._row(session, """SELECT profile_id FROM option_broker_connection
                WHERE account_id=:account AND generation=:generation""",
                {'account': original.account_id, 'generation': original.expected_generation})
        require(saved is not None and saved['profile_id'] == original.profile_id,
            'RECOVERY_CONTEXT_INVALID', 'The original financial scope must exist in the native connection history.')
