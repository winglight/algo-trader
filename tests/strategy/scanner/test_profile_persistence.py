import pytest

from src.database.engine import create_async_engine, create_session_factory
from src.database.settings import DatabaseSettings
from src.strategy.registry import StrategyConfigModel
from src.strategy.repository import STRATEGIES_SCHEMA, StrategyRepository


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_scanner_tag_filters_persist_roundtrip(anyio_backend: str) -> None:
    settings = DatabaseSettings(dsn="sqlite+memory://")
    engine = create_async_engine(settings)
    session_factory = create_session_factory(engine)

    async with session_factory() as session:
        await session.execute(STRATEGIES_SCHEMA)

    repository = StrategyRepository(session_factory)

    config = StrategyConfigModel(
        strategy_type="scanner_generic",
        title="Scanner",
        enabled=True,
        scanner_profile={
            "instrument": "STK",
            "locationCode": "STK.US",
            "scanCode": "TOP_PERC_GAIN",
            "filters": {"volumeAbove": 250_000},
        },
        scanner_tag_filters={"volumeAbove": 250_000, "priceAbove": 5.5},
    )

    record = await repository.save(config)
    assert record.scanner_tag_filters == {"volumeAbove": 250_000, "priceAbove": 5.5}
    assert record.scanner_profile["filters"]["volumeAbove"] == 250_000

    fetched = await repository.get_record(record.id)
    assert fetched is not None
    assert fetched.scanner_tag_filters == {"volumeAbove": 250_000, "priceAbove": 5.5}
    assert fetched.to_config().scanner_tag_filters == {"volumeAbove": 250_000, "priceAbove": 5.5}
