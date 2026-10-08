"""Retain non-trade lifecycle/fee bytes separately from order executions."""

from hashlib import sha256

from algo_trader_broker_sdk import dataclass_to_payload
from ati_shared_sdk.common.options.canonical import canonical_bytes
from ati_shared_sdk.common.options.errors import require
from .options_flex import FlexStatements


class OptionLifecycleArchive:
    def __init__(self, sessions):
        self.sessions = sessions

    def flex_state(self, scope):
        return FlexRequestState(self.sessions, scope)

    def revision_state(self, scope):
        from .options_lifecycle_revisions import LifecycleRevisions
        return LifecycleRevisions(self.sessions, scope)

    async def retain(self, scope, raw):
        require(type(raw) is bytes and 0 < len(raw) <= 8 * 1024 * 1024,
                "RAW_PAYLOAD_INVALID", "Lifecycle source must contain bounded original bytes.")
        reference = sha256(raw).hexdigest()
        async with self.sessions() as session:
            await session.execute("""INSERT IGNORE INTO broker_option_lifecycle_evidence
                (account_key,raw_hash,observed_scope,raw_payload) VALUES (:key,:hash,:scope,:raw)""",
                {"key": scope.execution_target, "hash": reference, "scope": canonical_bytes(dataclass_to_payload(scope)).decode(), "raw": raw})
            saved = (await session.execute("""SELECT raw_payload FROM broker_option_lifecycle_evidence
                WHERE account_key=:key AND raw_hash=:hash""", {"key": scope.execution_target, "hash": reference})).mappings().first()
            require(saved is not None and bytes(saved["raw_payload"]) == raw,
                    "RAW_AUTHORITY_CONFLICT", "Lifecycle archive differs from original evidence.")
        return reference


class FlexRequestState(FlexStatements):
    """The pending broker reference survives an adapter/Runner restart."""

    def __init__(self, sessions, scope):
        self.sessions, self.scope = sessions, scope

    async def load(self, source_key):
        async with self.sessions() as session:
            row = (await session.execute("""SELECT reference_code FROM broker_option_flex_request
                WHERE account_key=:key AND source_key=:source""",
                {"key": self.scope.execution_target, "source": source_key})).mappings().first()
        reference = row["reference_code"] if row else None
        require(reference is None or (reference.isdecimal() and 0 < len(reference) <= 128),
                "FLEX_REFERENCE_INVALID", "Stored Flex reference is invalid.")
        return reference

    async def save(self, source_key, reference):
        require(type(source_key) is str and len(source_key) == 64 and
                (reference is None or (type(reference) is str and reference.isdecimal() and 0 < len(reference) <= 128)),
                "FLEX_REFERENCE_INVALID", "Flex reference is invalid.")
        async with self.sessions() as session:
            await session.execute("""INSERT INTO broker_option_flex_request
                (account_key,source_key,reference_code) VALUES (:key,:source,:reference)
                ON DUPLICATE KEY UPDATE reference_code=VALUES(reference_code),updated_at=UTC_TIMESTAMP(6)""",
                {"key": self.scope.execution_target, "source": source_key, "reference": reference})
