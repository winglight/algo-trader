import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.strategy_spec_service.deployment_events import DeploymentChanges, wait_for_deployment_change
from src.strategy_spec_service.repository import StrategySpecRepository
from src.strategy_spec_service.service import StrategySpecService


@pytest.mark.asyncio
async def test_scoped_commits_only_wake_their_deployment():
    changes = DeploymentChanges()
    cursor = await changes.open()
    task = asyncio.create_task(wait_for_deployment_change(cursor, 7))
    changes.notify('strategy_spec.deployment', '8')
    for _ in range(10): await asyncio.sleep(0)
    assert not task.done()
    changes.notify('strategy_spec.deployment', '7')
    assert await task


@pytest.mark.asyncio
async def test_repository_notifies_after_commit_only():
    changes = DeploymentChanges()
    cursor = await changes.open()
    callbacks = []
    class Session:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass
        async def execute(self, *a): return SimpleNamespace(rowcount=1)
        def after_commit(self, callback): callbacks.append(callback)
        async def commit(self):
            assert not cursor.pending
            for callback in callbacks: callback()
    repository = StrategySpecRepository(lambda: Session())
    repository.changes = changes
    await repository._execute_change('UPDATE synthetic', change_deployment_id=7)
    assert await cursor.wait() == {('strategy_spec.deployment', '7')}


@pytest.mark.asyncio
async def test_one_shot_idle_does_not_read_and_finishes_after_position_commit():
    changes, reads, updates = DeploymentChanges(), [], []
    deployment = {'status': 'running', 'one_shot_state': 'WAITING_FOR_ENTRY',
                  'assigned_at': datetime.now(timezone.utc).isoformat()}
    groups = []
    class Repository:
        signals = None
        async def get_deployment(self, deployment_id):
            reads.append(deployment_id)
            return dict(deployment)
        async def list_position_groups(self, **kw): return list(groups)
        async def update_one_shot_state(self, deployment_id, state, **kw):
            updates.append(state)
            deployment['one_shot_state'] = state
    repository = Repository()
    repository.changes = changes
    service = StrategySpecService(repository=repository)
    service.stop_deployment = AsyncMock()
    task = asyncio.create_task(service._monitor_one_shot(7))
    for _ in range(10): await asyncio.sleep(0)
    assert reads == [7]
    changes.notify('strategy_spec.deployment', '8')
    for _ in range(10): await asyncio.sleep(0)
    assert reads == [7]
    groups.append({'net_quantity': 1})
    changes.notify('strategy_spec.deployment', '7')
    for _ in range(10): await asyncio.sleep(0)
    assert updates == ['IN_POSITION']
    groups[0]['net_quantity'] = 0
    changes.notify('strategy_spec.deployment', '7')
    await asyncio.wait_for(task, 1)
    assert updates == ['IN_POSITION', 'COMPLETING', 'COMPLETED']
    service.stop_deployment.assert_awaited_once_with(7)


@pytest.mark.asyncio
async def test_one_shot_restart_remembers_previous_position_without_entry_timeout():
    repository = SimpleNamespace(
        get_deployment=AsyncMock(return_value={'status': 'running', 'one_shot_state': 'IN_POSITION',
            'assigned_at': (datetime.now(timezone.utc)-timedelta(hours=1)).isoformat()}),
        list_position_groups=AsyncMock(return_value=[{'net_quantity': 0}]),
        update_one_shot_state=AsyncMock())
    service = StrategySpecService(repository=repository)
    service.stop_deployment = AsyncMock()
    await service._monitor_one_shot(7)
    assert [call.args[1] for call in repository.update_one_shot_state.await_args_list] == ['COMPLETING', 'COMPLETED']


@pytest.mark.asyncio
async def test_missing_bar_channels_wait_for_real_deployment_change(monkeypatch):
    service = StrategySpecService(repository=object(), redis_manager=object())
    calls = []
    async def channels(_):
        calls.append(1)
        return []
    service._bar_wakeup_channels_for_deployment = channels
    task = asyncio.create_task(service._run_deployment_bar_wakeup_loop(7))
    for _ in range(10): await asyncio.sleep(0)
    assert calls == [1]
    service._deployment_changes.notify('strategy_spec.deployment', '7')
    for _ in range(10): await asyncio.sleep(0)
    assert calls == [1, 1]
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
