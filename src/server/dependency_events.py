"""Observe readiness once, then only after an actual dependency notification."""
import asyncio


async def wait_for_dependency(read, ready, *, signals=None, services=(), timeout=60):
    cursor = await signals.open() if signals is not None else None
    services = frozenset(services)
    last_error = None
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
                if cursor is None:
                    raise TimeoutError('Readiness is unavailable; no dependency event transport is configured')
                while True:
                    hints = await cursor.wait()
                    if any(topic == 'runtime.resync'
                           or topic == 'service.registry' and subject in services
                           or 'broker-runner' in services and topic in {'runner.options.context','runner.connection'}
                           for topic,subject in hints):
                        break
    except TimeoutError as exc:
        raise TimeoutError('Dependency did not become ready from actual source notifications') from (last_error or exc)
