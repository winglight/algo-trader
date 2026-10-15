import asyncio
from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.canonical import digest, utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.exchange import ExchangeAudience
from ati_shared_sdk.common.options.exchange_client import ImportReceiptAck
from ati_shared_sdk.common.options.models import Consent, ImportReceipt
from ati_shared_sdk.common.options.research_exchange import ResearchConsentAck, ResearchBatchAck
from src.options_service.repository import LocalOptionsRepository, wire
from src.options_service.events import LocalReceiptDelivery
from src.options_service.research import LocalResearchService
from tests.risk_service.test_exposure_repository_mariadb import database

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.integration


def test_receipt_and_research_replays_drain_failed_and_later_identities_once_per_event():
    async def scenario():
        async with database() as (_, scope, _, sessions):
            sql = (ROOT/'data/algo_trader.sql').read_text()
            async with sessions() as session:
                for suffix in ('LOCAL_ORCHESTRATION', 'LOCAL_IMPORTS'):
                    block = sql.split(f'-- ATI_OPTIONS_V9_{suffix}_BEGIN')[1].split(f'-- ATI_OPTIONS_V9_{suffix}_END')[0]
                    for statement in block.split(';'):
                        if statement.strip():
                            await session.execute(statement)
            repository = LocalOptionsRepository(sessions)
            receipts = []
            async with sessions() as session:
                for index in range(102):
                    value = dict(schema='option.import-receipt/v1', receipt_id=f'{scope.account_id}-{101-index:03}', bundle_id='bundle',
                        instance_id='local', environment='LIVE', revision=index+1, content_hash='0'*64,
                        created_at=utc_string(datetime.now(timezone.utc)), results=[dict(selection_id='selection', selection_hash=digest('selection'),
                            status='RECEIVED', basket_id=None, reason_codes=[], review_hash=None)])
                    value['content_hash'] = content_hash('ImportReceipt', value)
                    receipt = ImportReceipt.model_validate(value)
                    receipts.append(receipt)
                    await session.execute("INSERT INTO option_local_outbox (event_id,kind,payload,payload_hash,created_at) VALUES (:id,'IMPORT_RECEIPT',:payload,:hash,'2026-10-01 00:00:00')",
                        dict(id=receipt.receipt_id, payload=wire(value), hash='0'*64 if index == 1 else digest(value)))
            attempted = []
            async def deliver(receipt):
                attempted.append(receipt.receipt_id)
                if receipt.revision == 1:
                    raise ConnectionError('First receipt unavailable')
                return ImportReceiptAck(receipt_id=receipt.receipt_id, revision=receipt.revision, content_hash=receipt.content_hash, status='ACCEPTED')
            transport = N(base_url='http://synthetic-exchange', deliver_receipt=AsyncMock(side_effect=deliver))
            research = LocalResearchService(N(repository=repository), transport, ExchangeAudience('tenant', 'local', 'LIVE', 'audience'), scope.account_id)
            visited = []
            fixture = json.loads((ROOT.parent/'ati-shared-sdk/tests/options/fixtures/golden-lifecycle.json').read_text())
            async def produce(identity, consent):
                visited.append(identity)
                if identity.endswith('-001'):
                    raise ConnectionError('Old source unavailable')
                sample = deepcopy(fixture['sample'])
                sample.update(instance_id=consent.instance_id, environment=consent.environment, round_id=identity,
                    source_event_id='sample_'+digest(identity), consent_revision=consent.revision)
                sample['content_hash'] = content_hash('OptionExecutionSample', sample)
                details = deepcopy(fixture['sample_details'])
                details['sample_ref'] = {key:sample[key] for key in ('instance_id','source_event_id','revision','content_hash')}
                event = dict(sample=sample, details=details)
                return event, digest(event)
            research.produce = AsyncMock(side_effect=produce)
            async def consent_ack(consent):
                return ResearchConsentAck(instance_id=consent.instance_id, environment=consent.environment, revision=consent.revision,
                    content_hash=digest(consent.model_dump(mode='json')), status='ACCEPTED')
            transport.research_consent = AsyncMock(side_effect=consent_ack)
            async def sample_ack(batch):
                return ResearchBatchAck(batch_id=batch.batch_id, digest=batch.digest, results=[dict(instance_id=event.sample.instance_id,
                    source_event_id=event.sample.source_event_id, revision=event.sample.revision, content_hash=event.sample.content_hash,
                    status='ACCEPTED', projection_revision=1, committed_at=utc_string(datetime.now(timezone.utc))) for event in batch.events])
            transport.deliver_research = AsyncMock(side_effect=sample_ack)
            try:
                delivery = LocalReceiptDelivery(repository, transport)
                await delivery.run_once(drain=True)
                assert attempted == [receipt.receipt_id for receipt in receipts if receipt.revision != 2]
                attempted.clear()
                await delivery.run_once(drain=True)
                assert attempted == [receipts[0].receipt_id]
                async with sessions() as session:
                    await session.execute("INSERT INTO option_local_basket (basket_id,subject,account_key,context,context_hash) VALUES (:id,:id,:key,'{}',:hash)",
                        dict(id=scope.account_id, key=scope.key, hash=digest({})))
                    await session.execute("INSERT INTO option_local_origin (source_key,basket_id,payload,payload_hash) VALUES (:source,:id,'{}',:hash)",
                        dict(id=scope.account_id, source=digest(scope.account_id), hash=digest({})))
                    for index in (1, 2):
                        value = dict(preparation={})
                        await session.execute("INSERT INTO option_local_round (round_id,basket_id,trade_date,round_no,state,payload,payload_hash) VALUES (:id,:basket,'2026-10-15',:n,'CLOSED',:payload,:hash)",
                            dict(id=f'{scope.account_id}-{index:03}', basket=scope.account_id, n=index, payload=wire(value), hash=digest(value)))
                await research.update(Consent(expected_version=0, enabled=True, scopes=['ROUND_FACTS']), scope.account_id, 'consent')
                async with sessions() as session:
                    await session.execute("""INSERT INTO option_local_research_outbox
                        (batch_id,scope_hash,round_id,revision,consent_revision,payload,payload_hash)
                        VALUES (:batch,:scope,:round,1,1,'{}',:hash)""",
                        dict(batch=digest(scope.account_id), scope=research.scope, round=f'{scope.account_id}-001', hash=digest({})))
                await research.run_once(drain=True)
                assert visited == [f'{scope.account_id}-001', f'{scope.account_id}-002']
                transport.deliver_research.assert_awaited_once()
                async with sessions() as session:
                    values = (await session.execute('SELECT round_id,state FROM option_local_research_outbox WHERE scope_hash=:scope', dict(scope=research.scope))).mappings().all()
                    assert {(item['round_id'], item['state']) for item in values} == {
                        (f'{scope.account_id}-001', 'PENDING'), (f'{scope.account_id}-002', 'ACKED')}
                visited.clear()
                await research.run_once(drain=True)
                assert len(visited) == 2 and transport.research_consent.await_count == 1
                transport.deliver_research.assert_awaited_once()
                await research.update(Consent(expected_version=1, enabled=False, scopes=[]), scope.account_id, 'revoke')
                visited.clear()
                await research.run_once(drain=True)
                assert not visited and transport.research_consent.await_count == 2
            finally:
                async with sessions() as session:
                    for table in ('option_local_research_outbox', 'option_local_research_round', 'option_local_research_consent_version', 'option_local_research_consent'):
                        await session.execute(f'DELETE FROM {table} WHERE scope_hash=:scope', dict(scope=research.scope))
                    await session.execute('DELETE FROM option_local_event WHERE subject=:subject', dict(subject=scope.account_id))
                    await session.execute('DELETE FROM option_local_event_cursor WHERE subject=:subject', dict(subject=scope.account_id))
                    for table in ('option_local_round', 'option_local_origin', 'option_local_basket'):
                        await session.execute(f'DELETE FROM {table} WHERE basket_id=:id', dict(id=scope.account_id))
                    for receipt in receipts:
                        await session.execute('DELETE FROM option_local_delivery WHERE event_id=:id', dict(id=receipt.receipt_id))
                        await session.execute('DELETE FROM option_local_outbox WHERE event_id=:id', dict(id=receipt.receipt_id))
    asyncio.run(scenario())
