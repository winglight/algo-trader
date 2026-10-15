import asyncio
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest
from ati_shared_sdk.app_logging import LoggingConfig
from src.server.log_changes import log_changes
from src.server.routes import system
from tests.orders.test_options_journal_push import until


@pytest.mark.asyncio
async def test_log_sse_reads_only_initial_catchup_and_actual_native_file_changes(tmp_path,monkeypatch):
    config = LoggingConfig(module_name='gateway',log_dir=str(tmp_path/'gateway'))
    path = config.resolve_log_path()
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text('initial\n')
    request = N(app=N(state=N(resources=N(logging_config=config))),is_disconnected=AsyncMock(return_value=False))
    tail = AsyncMock(return_value={'entries':[],'has_more':False,'latest_sequence':1})
    monkeypatch.setattr(system,'stream_logs',tail)
    response = await system.log_events(request,after_sequence=0,limit=10,levels=[],start=None,end=None,search=None,module=None)
    frames = response.body_iterator
    await anext(frames)
    await anext(frames)  # One startup catch-up after native watcher attachment.
    pending = asyncio.create_task(anext(frames))
    await asyncio.sleep(.1)
    assert tail.await_count == 2 and not pending.done()
    path.write_text('initial\nreal append\n')
    await asyncio.wait_for(pending,2)
    assert tail.await_count == 3
    await frames.aclose()


@pytest.mark.asyncio
async def test_native_watcher_explicitly_disallows_polling_backend_and_ignores_other_modules(tmp_path,monkeypatch):
    config = LoggingConfig(module_name='gateway',log_dir=str(tmp_path/'gateway'))
    config.resolve_log_path().parent.mkdir(parents=True,exist_ok=True)
    request = N(app=N(state=N(resources=N(logging_config=config))))
    async with log_changes(request) as changes:
        task = asyncio.create_task(changes.wait())
        (tmp_path/'unrelated.log').write_text('other module\n')
        await asyncio.sleep(.1)
        assert not task.done()
        config.resolve_log_path().write_text('source\n')
        await asyncio.wait_for(task,2)
