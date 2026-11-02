"""UI acknowledgements cannot change events, trade controls or another owner."""
import asyncio
from pathlib import Path

import pytest

from ati_shared_sdk.common.options.errors import OptionDomainError
from src.options_service.notifications import NotificationQuery, notifications_page, mark_read
from src.options_service.repository import LocalOptionsRepository
from tests.risk_service.test_exposure_repository_mariadb import database


@pytest.mark.integration
def test_notifications_keep_owner_scope_exact_read_state_and_new_event_after_read_all():
    async def scenario():
        async with database() as (_,scope,_,sessions):
            source=(Path(__file__).resolve().parents[2]/'data/algo_trader.sql').read_text()
            sql=source.split('-- ATI_OPTIONS_V9_LOCAL_IMPORTS_BEGIN')[1].split('-- ATI_OPTIONS_V9_LOCAL_IMPORTS_END')[0]
            async with sessions() as session:
                for statement in sql.split(';'):
                    if statement.strip():await session.execute(statement)
                from scripts.env.install_options_schema import schema_statements
                for statement in schema_statements(source):
                    if statement.startswith('CREATE TABLE IF NOT EXISTS option_local_notification_read '):
                        await session.execute(statement)
            repo=LocalOptionsRepository(sessions);owner=scope.account_id;other=owner+'-other'
            async def append(subject):
                async with sessions() as session:
                    await repo.events.append(session,subject=subject,aggregate_type='LocalBasket',aggregate_id='basket',
                        aggregate_version=1,target=None,event_type='command.confirm',command_id='source',payload={'status':'READY'})
            try:
                for _ in range(3):await append(owner)
                await append(other)
                first=await notifications_page(repo,owner,NotificationQuery(limit=1))
                assert first['unread_count']==3 and first['head_sequence']==3 and first['items'][0]['sequence']==3
                assert set(first['items'][0])=={'sequence','is_read','event_type','event_time','aggregate_type','aggregate_id','execution_target'}
                next_page=await notifications_page(repo,owner,NotificationQuery(cursor=first['next_cursor'],limit=1))
                assert next_page['items'][0]['sequence']==2
                with pytest.raises(OptionDomainError,match='NOTIFICATION_CURSOR_INVALID'):
                    await notifications_page(repo,other,NotificationQuery(cursor=first['next_cursor']))
                with pytest.raises(OptionDomainError,match='NOTIFICATION_CURSOR_INVALID'):
                    await notifications_page(repo,owner,NotificationQuery(cursor=first['next_cursor'],unread_only=True))
                with pytest.raises(OptionDomainError,match='NOTIFICATION_NOT_FOUND'):
                    await mark_read(repo,other,3)
                await mark_read(repo,owner,2);await mark_read(repo,owner,2)
                unseen=await notifications_page(repo,owner,NotificationQuery(unread_only=True))
                assert [v['sequence'] for v in unseen['items']]==[3,1] and unseen['unread_count']==2
                # A source commit after the observed head is not acknowledged.
                await append(owner)
                await mark_read(repo,owner,through=first['head_sequence'])
                await mark_read(repo,owner,through=1) # An old retry cannot regress read-through.
                unseen=await notifications_page(repo,owner,NotificationQuery(unread_only=True))
                assert [v['sequence'] for v in unseen['items']]==[4]
                assert (await notifications_page(repo,other,NotificationQuery()))['unread_count']==1
                with pytest.raises(OptionDomainError,match='NOTIFICATION_CURSOR_INVALID'):
                    await mark_read(repo,owner,through=5)
                async with sessions() as session:
                    facts=(await session.execute('SELECT payload,payload_hash FROM option_local_event WHERE subject=:subject',dict(subject=owner))).mappings().all()
                    assert len(facts)==4 and all('"status":"READY"' in v['payload'] for v in facts)
            finally:
                async with sessions() as session:
                    for subject in [owner,other]:
                        for table in ['option_local_notification_read','option_local_event','option_local_event_cursor']:
                            await session.execute('DELETE FROM '+table+' WHERE subject=:subject',dict(subject=subject))
    asyncio.run(scenario())
