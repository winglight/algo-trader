"""Apply the declared paper fee policy to retained executions; dry run by default."""
import argparse
import asyncio
import json

from ati_shared_sdk.database import DatabaseSettings, create_async_engine
from ati_shared_sdk.common.options.canonical import digest, strict_json_loads
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.models import ExecutionTarget, Fill
from src.orders.options_fills import OptionFillRepository
from src.orders.options_store import lock_account
from src.orders.options_paper_fees import apply_paper_fee, MODEL_REF


async def run(apply=False):
    engine = create_async_engine(DatabaseSettings.from_env())
    repository = OptionFillRepository(engine.session_factory())
    changed = 0
    try:
        async with repository.sessions() as session:
            records = (await session.execute("""SELECT e.payload,e.payload_hash,g.request,o.adapter_id,o.id AS order_id,f.id AS financial_id
                FROM option_execution_identity e JOIN order_fills f ON f.id=e.order_fill_id
                JOIN orders o ON o.id=f.order_id JOIN option_order_leg l ON l.order_id=o.id
                JOIN option_order_group g ON g.group_id=l.group_id
                WHERE o.adapter_id='alpaca_paper' AND NOT EXISTS
                  (SELECT 1 FROM option_execution_identity n WHERE n.order_fill_id=e.order_fill_id AND n.revision>e.revision)
                AND NOT EXISTS (SELECT 1 FROM option_fee_revision fee WHERE fee.account_key=e.account_key AND fee.fill_id=e.fill_id)
                ORDER BY e.account_key,e.fill_id""", {})).mappings().all()
        for record in records:
            wire = strict_json_loads(record['payload'])
            require(digest(wire)==record['payload_hash'], 'FILL_AUTHORITY_CONFLICT','Retained execution hash differs.')
            fill = Fill.model_validate(wire)
            target = ExecutionTarget.model_validate(strict_json_loads(record['request'])['order_group']['execution_target'])
            if (target.broker,target.environment)!=('ALPACA','PAPER') or fill.is_bust:
                continue
            if apply:
                async with repository.sessions() as session:
                    account = await lock_account(session,target)
                    await repository._view(session,account['account_key'],record['financial_id'])
                    changed += bool(await apply_paper_fee(repository,session,target,account,fill,adapter_id=record['adapter_id']))
            else:
                changed += 1
        print(json.dumps(dict(mode='apply' if apply else 'dry_run', fills=changed, fee_cash='0', source=MODEL_REF)))
    finally:
        await engine.dispose()


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply',action='store_true')
    asyncio.run(run(parser.parse_args().apply))
