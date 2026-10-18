"""Newest-first inbox pages preserve timestamp ties and exact owner/filter scope."""
import asyncio
from datetime import datetime
from pathlib import Path

import pytest

from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.options_service.inbox_queries import inbox_page
from src.options_service.queries import ListOptions
from src.options_service.repository import LocalOptionsRepository, wire
from tests.risk_service.test_exposure_repository_mariadb import database


@pytest.mark.integration
def test_inbox_reads_newest_first_without_skipping_tied_timestamps_or_exposing_other_owner():
    async def scenario():
        async with database() as (_,scope,_,sessions):
            source=(Path(__file__).resolve().parents[2]/'data/algo_trader.sql').read_text()
            sql='\n'.join(source.split('-- ATI_OPTIONS_V9_'+block+'_BEGIN')[1].split('-- ATI_OPTIONS_V9_'+block+'_END')[0] for block in ['LOCAL_ORCHESTRATION','LOCAL_IMPORTS'])
            owner=scope.account_id
            ids=[digest([owner,index]) for index in range(4)]
            async with sessions() as session:
                for statement in sql.split(';'):
                    if statement.strip():await session.execute(statement)
                for index,identity in enumerate(ids):
                    value=dict(bundle=dict(environment='PAPER',bundle_id=identity,selections=[dict(underlying='SPY')]),context=None)
                    await session.execute('''INSERT INTO option_local_import
                        (import_id,replay_key,subject,bundle_hash,payload,payload_hash,created_at)
                        VALUES (:id,:id,:owner,:id,:payload,:hash,:time)''',dict(id=identity,
                        owner=owner if index<3 else owner+'-other',payload=wire(value),hash=digest(value),
                        time=datetime(2026,10,18 if index else 17)))
            repo=LocalOptionsRepository(sessions)
            try:
                expected=sorted(ids[1:3],reverse=True)+[ids[0]]
                first=await inbox_page(repo,owner,ListOptions(limit=1))
                seen=first['items'];cursor=first['next_cursor']
                while cursor:
                    page=await inbox_page(repo,owner,ListOptions(limit=1,cursor=cursor))
                    seen+=page['items'];cursor=page['next_cursor']
                assert [item['import_id'] for item in seen]==expected
                assert len({item['import_id'] for item in seen})==3
                for who,query in [(owner+'-other',ListOptions(cursor=first['next_cursor'])),
                    (owner,ListOptions(cursor=first['next_cursor'],status='ACCEPTED'))]:
                    with pytest.raises(OptionDomainError,match='IMPORT_CURSOR_INVALID'):
                        await inbox_page(repo,who,query)
            finally:
                async with sessions() as session:
                    for identity in ids:await session.execute('DELETE FROM option_local_import WHERE import_id=:id',dict(id=identity))
    asyncio.run(scenario())
