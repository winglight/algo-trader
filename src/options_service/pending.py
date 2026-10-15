"""Finite keyset replay of pending Local work, scoped to committed hints."""
import logging
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import strict_json_loads
from ati_shared_sdk.common.options.models import ExecutionTarget


async def pending_ids(sessions, query, *, keys=None):
    after, identities = '', []
    async with sessions() as session:
        as_of = (await session.execute('SELECT UTC_TIMESTAMP(6) AS now')).mappings().one()['now']
    while True:
        async with sessions() as session:
            values = (await session.execute(query, dict(after=after, as_of=as_of))).mappings().all()
        for item in values:
            matches = keys is None or item.get('basket_id') in keys or item.get('subject') in keys
            if not matches and item.get('context') is not None:
                try:
                    target = ExecutionTarget.model_validate(strict_json_loads(item['context']))
                    matches = account_key(target) in keys
                except (ValueError, TypeError):
                    logging.getLogger(__name__).exception('Invalid pending scope awaits correction: %s', item['identity'])
            if matches:
                identities.append(item['identity'])
        if len(values) < 100:
            return identities
        after = values[-1]['identity']
