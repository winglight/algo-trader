"""A history read is repeated only after a committed cache change."""
import asyncio

from ati_shared_sdk.common.change_signals import ChangeSignals
from ati_shared_sdk.common.market_data.timeframes import coerce_supported_bar_timeframe


def history_subject(symbol, timeframe):
    return f'{str(symbol).strip().upper()}:{coerce_supported_bar_timeframe(timeframe) or timeframe}'


async def history_checks(redis_manager, subjects, timeout, *, signals=None):
    signals = signals or (ChangeSignals(redis_manager) if redis_manager is not None else None)
    subjects = frozenset(subjects)
    deadline = asyncio.get_running_loop().time() + timeout
    async with asyncio.timeout_at(deadline):
        cursor = await signals.open() if signals is not None else None
    yield None
    if cursor is None:
        return
    while True:
        async with asyncio.timeout_at(deadline):
            hints = await cursor.wait()
        if any(topic == 'runtime.resync'
               or topic == 'market.history' and (not subjects or subject in subjects)
               for topic, subject in hints):
            yield None
