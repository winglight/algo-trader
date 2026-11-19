"""Transaction helpers shared by Orders option financial and control records."""

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.errors import require


async def row(session, sql, params):
    result = await session.execute(sql, params)
    value = result.mappings().first()
    return dict(value) if value is not None else None


async def has_confirmed_opening(session, group):
    return await row(session, """SELECT group_id FROM option_order_group
        WHERE account_key=:key AND session_id=:id AND action='OPEN'
        AND JSON_EXTRACT(request,'$.order_group.reservation_id') = 'null' LIMIT 1""",
        {"key": account_key(group.execution_target), "id": group.protection_session_id}) is not None


async def lock_account(session, target):
    """Every option mutation locks stable account first, then its own records."""
    key = account_key(target)
    await session.execute("""INSERT INTO option_order_account
        (account_key,broker,environment,account_id,account_sequence,updated_at)
        VALUES (:key,:broker,:environment,:account,0,UTC_TIMESTAMP(6))
        ON DUPLICATE KEY UPDATE account_key=account_key""",
        {"key": key, "broker": target.broker, "environment": target.environment, "account": target.account_id})
    account = await row(session, "SELECT * FROM option_order_account WHERE account_key=:key FOR UPDATE", {"key": key})
    require((account["broker"], account["environment"], account["account_id"]) ==
            (target.broker, target.environment, target.account_id),
            "EXECUTION_TARGET_CHANGED", "Stored financial account identity differs.")
    return account
