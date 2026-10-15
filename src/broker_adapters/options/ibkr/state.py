from .options_flex import FlexStatements
from ati_shared_sdk.common.options.errors import require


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
