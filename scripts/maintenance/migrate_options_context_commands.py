"""Apply only the additive Local Risk command constraint from canonical SQL.

This migrates schema, never account/budget/order rows. Run in the existing
Local container; credentials remain in the existing service configuration.
"""
import argparse
import asyncio
import re
from pathlib import Path
from urllib.parse import urlparse

from dotenv import dotenv_values
from ati_shared_sdk.database import DatabaseSettings, create_async_engine


async def main(apply=False):
    root=Path(__file__).resolve().parents[2]
    env={**dotenv_values(root/'.env'),**dotenv_values(root/'config/risk_service.env')}
    url=env['MARIADB_URL']
    target=urlparse(url)
    if target.hostname not in {'mariadb','middle-mariadb-1','host.docker.internal','127.0.0.1','localhost'}:
        raise RuntimeError('This migration is restricted to the configured local development database.')
    source=(root/'data/algo_trader.sql').read_text()
    statement=re.search(r'ALTER TABLE risk_exposure_command\s+DROP CONSTRAINT.*?;',source,re.S).group()
    expected=set(re.findall(r"'([A-Z_]+)'",statement))
    assert 'RECONCILE' in expected and len(expected)==8
    engine=create_async_engine(DatabaseSettings(url))
    try:
        async with engine.session_factory()() as session:
            rows=(await session.execute("""SELECT CHECK_CLAUSE AS clause FROM information_schema.CHECK_CONSTRAINTS
                WHERE CONSTRAINT_SCHEMA=DATABASE() AND TABLE_NAME='risk_exposure_command'
                AND CONSTRAINT_NAME IN ('CONSTRAINT_1','ck_exposure_command_operation')""")).mappings().all()
            assert len(rows)==1,'Expected exactly one existing command-operation constraint.'
            current={v.upper() for v in re.findall(r"'([A-Za-z_]+)'",rows[0]['clause'])}
            assert current <= expected and expected-current <= {'RECONCILE'},'Unexpected schema; preserve it for review.'
            if current==expected:
                print('ALREADY_CURRENT: Risk command constraint supports RECONCILE.')
            elif apply:
                await session.execute(statement)
                print('APPLIED: additive RECONCILE command constraint; no account, budget or order rows changed.')
            else:
                print('PENDING: additive RECONCILE command constraint. Use --apply to migrate.')
    finally:
        await engine.dispose()


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply',action='store_true')
    asyncio.run(main(parser.parse_args().apply))
