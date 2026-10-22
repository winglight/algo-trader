import asyncio
from types import SimpleNamespace as N
from unittest.mock import AsyncMock
import pytest
from src.options_service.service import LocalOptionsService


def service():
    repository=N(pending=AsyncMock(return_value=[]),sessions=None)
    actor=LocalOptionsService(repository,risk=None,orders=None,guard=None)
    actor.grants=N(pending=AsyncMock(return_value=[]),schedule_confirmed=AsyncMock())
    actor.controls=N(pending=AsyncMock(return_value=[]))
    return actor


@pytest.mark.asyncio
async def test_slow_native_round_does_not_starve_another_round_or_control():
    actor=service();entered=asyncio.Event();release=asyncio.Event();second=asyncio.Event();control=asyncio.Event()
    actor.repository.pending.return_value=['slow','fast']
    actor.controls.pending.return_value=['control']
    async def advance(identity):
        if identity=='slow':
            entered.set();await release.wait()
        else:second.set()
    async def process(_):control.set()
    actor.advance=advance;actor.reconcile=AsyncMock();actor.process_control=process
    task=asyncio.create_task(actor.run_once(include_exchange=False))
    try:
        await asyncio.wait_for(entered.wait(),1)
        await asyncio.wait_for(second.wait(),1)
        await asyncio.wait_for(control.wait(),1)
        assert not task.done()
    finally:
        release.set();await task
    assert actor.reconcile.await_count==2


@pytest.mark.asyncio
async def test_same_round_serializes_control_and_recovery_while_other_round_progresses():
    actor=service();entered=asyncio.Event();release=asyncio.Event();same=asyncio.Event();other=asyncio.Event()
    async def first():
        async with actor.worker_lock('round:first'):
            entered.set();await release.wait()
    async def wait_same():
        async with actor.worker_lock('round:first'):same.set()
    async def wait_other():
        async with actor.worker_lock('round:other'):other.set()
    one=asyncio.create_task(first());await entered.wait()
    two=asyncio.create_task(wait_same());three=asyncio.create_task(wait_other())
    try:
        await asyncio.wait_for(other.wait(),1)
        assert not same.is_set()
    finally:
        release.set();await asyncio.gather(one,two,three)
    assert same.is_set()
