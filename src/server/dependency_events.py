"""Observe readiness once, then only after an actual dependency notification."""
import asyncio
import httpx


async def wait_for_dependency(read, ready, *, signals=None, services=(), timeout=60, startup_connect_grace=0):
    cursor = await signals.open() if signals is not None else None
    services = frozenset(services)
    last_error = None
    connect_until = asyncio.get_running_loop().time() + startup_connect_grace
    try:
        async with asyncio.timeout(timeout):
            while True:
                try:
                    value = await read()
                    if ready(value):
                        return value
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    last_error = exc
                    # Registration is committed during ASGI startup, before
                    # the server binds its HTTP listener. No later identity
                    # change is guaranteed. Retry only refused startup sockets
                    # for a bounded grace; a reachable but unready dependency
                    # still requires its real source notification.
                    if isinstance(exc, httpx.ConnectError) and asyncio.get_running_loop().time() < connect_until:
                        await asyncio.sleep(min(.25, connect_until-asyncio.get_running_loop().time()))
                        continue
                if cursor is None:
                    raise TimeoutError('Readiness is unavailable; no dependency event transport is configured')
                while True:
                    hints = await cursor.wait()
                    if any(topic == 'runtime.resync'
                           or topic in {'service.registry', 'service.ready'} and subject in services
                           or 'broker-runner' in services and topic in {'runner.options.context','runner.connection'}
                           for topic,subject in hints):
                        break
    except TimeoutError as exc:
        raise TimeoutError('Dependency did not become ready from actual source notifications') from (last_error or exc)
