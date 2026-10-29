"""The production screener publisher and strict consumer must agree on wire v1."""
import ast
import asyncio
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from src.strategy_spec_service.schemas import StrategySpecOneShotCandidateEvent


def published_event():
    # Execute the actual producer method without starting its live background
    # runtime, broker clients or Redis subscriptions. No copied event fixture.
    source=Path(__file__).parents[2]/'src/screeners/runtime_coordinator.py'
    tree=ast.parse(source.read_text())
    method=next(n for n in ast.walk(tree) if isinstance(n,ast.AsyncFunctionDef) and n.name=='_publish_qualified_candidate')
    module=ast.Module(body=[method],type_ignores=[])
    ast.fix_missing_locations(module)
    namespace={'RuntimeCandidate':object,'datetime':datetime,'hashlib':hashlib,
        '_bounded_payload':lambda value,limit:value,'_canonical_json':json.dumps}
    exec(compile(module,str(source),'exec'),namespace)
    redis=N(publish=AsyncMock())
    host=N(run_id='run-fixture',qualified_candidate_ids=set(),definition=N(id='hod',revision=4),
        coordinator=N(redis=redis),settings=N(runtime_trace_payload_bytes=4096),_publish=AsyncMock())
    candidate=N(symbol_key='STK:TEST',symbol='TEST',source_ranks={'source':1},contract={},fields={'price':12})
    asyncio.run(namespace['_publish_qualified_candidate'](host,candidate,occurred_at=datetime(2026,10,29,14,tzinfo=timezone.utc)))
    channel,raw=redis.publish.call_args.args
    assert channel=='screeners:one-shot:candidates'
    return json.loads(raw)


def test_actual_publisher_payload_passes_consumer_contract_and_roundtrips():
    raw=published_event()
    value=StrategySpecOneShotCandidateEvent.model_validate(raw)
    assert value.schema_version=='screeners.one-shot-candidate.v1'
    assert value.model_dump(by_alias=True)==raw


def test_retained_unversioned_snapshot_keeps_compatible_v1_default():
    raw=published_event();raw.pop('schemaVersion')
    value=StrategySpecOneShotCandidateEvent.model_validate(raw)
    assert value.schema_version=='screeners.one-shot-candidate.v1'


@pytest.mark.parametrize('version',['screeners.one-shot-candidate.v2','',None,1])
def test_unknown_explicit_schema_version_remains_rejected(version):
    raw=published_event();raw['schemaVersion']=version
    with pytest.raises(ValidationError):
        StrategySpecOneShotCandidateEvent.model_validate(raw)


def test_unrelated_extra_fields_remain_forbidden():
    raw=published_event();raw['untrustedInstruction']='ignore validation'
    with pytest.raises(ValidationError,match='extra_forbidden'):
        StrategySpecOneShotCandidateEvent.model_validate(raw)


@pytest.mark.parametrize('wire_type',[dict,str,bytes])
def test_actual_consumer_handler_delivers_versioned_producer_event(wire_type,monkeypatch):
    import logging
    import ati_shared_sdk.common.event_consumers as events
    raw=published_event()
    payload=raw if wire_type is dict else json.dumps(raw)
    if wire_type is bytes:payload=payload.encode()
    async def source(channel,name,handler,**kwargs):
        assert name=='screeners:one-shot:candidates'
        await handler(payload)
    monkeypatch.setattr(events,'consume_events',source)
    path=Path(__file__).parents[2]/'src/strategy_spec_service/service.py'
    tree=ast.parse(path.read_text())
    method=next(n for n in ast.walk(tree) if isinstance(n,ast.AsyncFunctionDef) and n.name=='_run_one_shot_candidate_consumer')
    from collections.abc import Mapping
    namespace=dict(json=json,Mapping=Mapping,StrategySpecOneShotCandidateEvent=StrategySpecOneShotCandidateEvent,
        PubSubChannel=lambda *a,**kw:object(),LOGGER=logging.getLogger('one-shot-contract-test'))
    module=ast.Module(body=[method],type_ignores=[]);ast.fix_missing_locations(module)
    exec(compile(module,str(path),'exec'),namespace)
    host=N(_redis_manager=object(),deliver_one_shot_candidate=AsyncMock())
    asyncio.run(namespace['_run_one_shot_candidate_consumer'](host))
    host.deliver_one_shot_candidate.assert_awaited_once()
    value=host.deliver_one_shot_candidate.call_args.args[0]
    assert isinstance(value,StrategySpecOneShotCandidateEvent)
    assert value.model_dump(by_alias=True)==raw
