"""Compatibility helpers for interacting with :mod:`anyio` when available."""

from __future__ import annotations

import asyncio
import inspect
import sys
from typing import Any, Callable

try:  # pragma: no cover - optional dependency
    import anyio
except ImportError:  # pragma: no cover - optional dependency
    anyio = None  # type: ignore[assignment]

_bridge_loop: asyncio.AbstractEventLoop | None = None
_original_run: Callable[..., Any] | None = None

if anyio is not None:  # pragma: no cover - behaviour depends on external package
    _original_run = anyio.from_thread.run

    def _bridged_run(func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        try:
            return _original_run(func, *args, **kwargs)  # type: ignore[misc]
        except anyio.NoEventLoopError as exc:  # type: ignore[attr-defined]
            last_error = exc
        else:
            return

        loop = _bridge_loop
        if loop is None:
            raise RuntimeError("No asyncio loop registered for anyio bridging")

        result = func(*args, **kwargs)
        if inspect.iscoroutine(result):
            return asyncio.run_coroutine_threadsafe(result, loop).result()
        if isinstance(result, asyncio.Future):
            if result.get_loop() is not loop:
                raise anyio.NoEventLoopError(  # type: ignore[attr-defined]
                    "Future is bound to a different event loop"
                )
            return asyncio.run_coroutine_threadsafe(
                asyncio.shield(result),
                loop,
            ).result()
        return result

    anyio.from_thread.run = _bridged_run  # type: ignore[attr-defined]


def register_asyncio_loop(loop: asyncio.AbstractEventLoop) -> None:
    """Register the running asyncio loop for cross-thread helpers."""

    global _bridge_loop
    _bridge_loop = loop


if __name__ == "server.anyio_compat":  # pragma: no cover - import hook
    sys.modules.setdefault("src.server.anyio_compat", sys.modules[__name__])
elif __name__ == "src.server.anyio_compat":  # pragma: no cover - import hook
    sys.modules.setdefault("server.anyio_compat", sys.modules[__name__])

