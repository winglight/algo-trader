"""Retain lifecycle source bytes separately from the order execution journal."""

from hashlib import sha256

from algo_trader_broker_sdk import dataclass_to_payload
from ati_shared_sdk.common.options.canonical import canonical_bytes
from ati_shared_sdk.common.options.errors import require


class OptionLifecycleArchive:
    def __init__(self, sessions):
        self.sessions = sessions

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
