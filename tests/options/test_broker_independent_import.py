"""Definition review and draft creation work without any broker transport."""
from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.options_service.imports import LocalImportService, ReviewImport, AcceptImport
from tests.options.test_bound_cloud_import import fixture


@pytest.mark.asyncio
async def test_review_and_accept_definition_with_disconnected_broker(monkeypatch):
    _, delivery, now = fixture()
    bundle = delivery.payload
    current = dict(import_id='import', subject='owner', bundle=bundle.model_dump(mode='json', by_alias=True),
        context=None, status='RECEIVED', resource_version=1, review=None, receipt_revision=0, reasons=[])
    session = N(execute=AsyncMock())

    @asynccontextmanager
    async def sessions():
        yield session

    def version(payload, expected):
        assert payload['resource_version'] == expected

    repo = N(sessions=sessions, version=version, now=AsyncMock(return_value=now), basket=AsyncMock())
    guard = N(current=AsyncMock(side_effect=RuntimeError('broker offline')),
        guard=AsyncMock(side_effect=RuntimeError('broker offline')))
    market = N(capabilities=AsyncMock(side_effect=RuntimeError('broker unsupported')),
        resolve=AsyncMock(side_effect=RuntimeError('broker unsupported')))
    service = LocalImportService(repo, reader=None, market=market, guard=guard, feed=None)
    service.read = AsyncMock(side_effect=lambda *args, **kwargs: deepcopy(current))
    service.read_retained = lambda _: bundle
    service.previous = AsyncMock(return_value=None)
    service.receipt = AsyncMock()
    service.stage_receipt = AsyncMock()

    async def save(_, payload):
        current.update(deepcopy(payload), resource_version=payload['resource_version']+1)
        return deepcopy(current)

    service.save = save
    result = await service.request_review('import', ReviewImport(expected_version=1), 'owner', 'review')
    assert result['context']['broker'] == 'RESEARCH'
    await service.review('import')
    review = current['review']
    assert current['status'] == 'REVIEWED'
    assert review['items'][0]['basis'] == 'ECONOMIC_DEFINITION'
    assert review['items'][0]['bindings'] == []
    assert review['items'][0]['quotes'] is None

    async def missing_origin(*args, **kwargs):
        return None

    monkeypatch.setattr('src.options_service.import_acceptance.row', missing_origin)
    result = await service.accept('import', AcceptImport(expected_version=current['resource_version'],
        review_version=review['review_version'], review_hash=review['review_hash'],
        item_ids=[bundle.selections[0].selection_id]), 'owner', 'accept')
    assert result['results'][0]['status'] == 'ACCEPTED_AS_DRAFT'
    assert current['status'] == 'ACCEPTED'
    inserts = [(str(call.args[0]), call.args[1]) for call in session.execute.call_args_list]
    origin = next(params for sql, params in inserts if 'INSERT INTO option_local_origin' in sql)
    assert origin['basket'].startswith('basket_')
    guard.current.assert_not_awaited()
    guard.guard.assert_not_awaited()
    market.capabilities.assert_not_awaited()
    market.resolve.assert_not_awaited()


@pytest.mark.asyncio
async def test_old_broker_blocked_review_can_still_create_draft(monkeypatch):
    # Old review rows may retain a broker qualification refusal. It must not
    # become a permanent veto on an otherwise valid economic definition.
    from src.options_service.import_acceptance import accept_import
    _, delivery, now = fixture()
    selection = delivery.payload.selections[0]
    context = ExecutionTarget(broker='IBKR', environment='PAPER', account_id='old', profile_id='old', expected_generation=1)
    review = dict(review_version=2, review_hash='a'*64, expires_at=utc_string(now.replace(minute=1)),
        items=[dict(selection_id=selection.selection_id, status='BLOCKED',
            reason_codes=['CONTRACT_QUALIFICATION_REQUIRED'], bindings=[])])
    current = dict(context=context.model_dump(mode='json'), review=review, receipt_revision=1, resource_version=2)
    session = N(execute=AsyncMock())
    @asynccontextmanager
    async def sessions():
        yield session
    service = N(sessions=sessions, read=AsyncMock(return_value=current), previous=AsyncMock(return_value=None),
        read_retained=lambda _:delivery.payload, identity=LocalImportService.identity,
        guard=N(guard=AsyncMock(side_effect=RuntimeError('broker offline'))), qualify=AsyncMock(),
        repository=N(version=lambda *_:None, now=AsyncMock(return_value=now), basket=AsyncMock()),
        save=AsyncMock(), receipt=AsyncMock())
    monkeypatch.setattr('src.options_service.import_acceptance.row', AsyncMock(return_value=None))
    result = await accept_import(service,'import',AcceptImport(expected_version=2, review_version=2,
        review_hash='a'*64,item_ids=[selection.selection_id]),'owner','accept')
    assert result['results'][0]['status']=='ACCEPTED_AS_DRAFT'
    service.guard.guard.assert_not_awaited()
    service.qualify.assert_not_awaited()
