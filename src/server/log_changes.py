"""Native filesystem notifications for log SSE; no timed file reads."""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from watchfiles import awatch


@asynccontextmanager
async def log_changes(request, module=None):
    from .routes.system import _prepare_log_readers, _normalize_module_param
    config = request.app.state.resources.logging_config
    selected = {reader.path.resolve() for _,reader in _prepare_log_readers(config,module)}
    root = Path(config.log_dir).resolve().parent
    while not root.exists():
        root = root.parent
    all_modules = _normalize_module_param(module) == ['all']
    def relevant(_change, path):
        path = Path(path)
        return '.log' in path.name if all_modules else any(
            path == candidate or path.parent == candidate.parent and path.name.startswith(candidate.name+'.')
            for candidate in selected)
    changes = awatch(root,watch_filter=relevant,force_polling=False,yield_on_timeout=False,
        debounce=30,step=10,rust_timeout=500)
    pending = asyncio.create_task(anext(changes),name='gateway-native-log-change')
    # awatch attaches RustNotify synchronously before its first await. A
    # catch-up snapshot after this handoff closes the initial snapshot gap.
    await asyncio.sleep(0)

    class Cursor:
        async def wait(self):
            nonlocal pending
            await pending
            pending = asyncio.create_task(anext(changes),name='gateway-native-log-change')
    try:
        if pending.done() and pending.exception() is not None:
            raise pending.exception()
        yield Cursor()
    finally:
        pending.cancel()
        await asyncio.gather(pending,return_exceptions=True)
        await changes.aclose()
