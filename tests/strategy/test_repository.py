import json
from dataclasses import dataclass
from datetime import datetime, timezone

import pytest

from src.database.engine import create_async_engine, create_session_factory
from src.database.settings import DatabaseSettings
from src.strategy.registry import (
    StrategyConfigModel,
    StrategyRegistry,
    StrategyScheduleModel,
    TimeWindowModel,
)
from src.strategy.repository import (
    STRATEGIES_SCHEMA,
    STRATEGY_RISK_SETTINGS_SCHEMA,
    StrategyRecord,
    StrategyRepository,
    StrategyRiskSettingsModel,
    StrategyRiskSettingsRepository,
)
from src.strategy.routes import _serialize_risk_settings, _serialize_strategy_record
from src.strategies.candle import CandleSubscriptionStrategy


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_strategy_repository_persistence_roundtrip(anyio_backend: str) -> None:
    settings = DatabaseSettings(dsn="sqlite+memory://")
    engine = create_async_engine(settings)
    session_factory = create_session_factory(engine)

    async with session_factory() as session:
        await session.execute(STRATEGIES_SCHEMA)
        await session.execute(STRATEGY_RISK_SETTINGS_SCHEMA)

    repository = StrategyRepository(session_factory)

    schedule = StrategyScheduleModel(
        skip_weekends=False,
        windows=[TimeWindowModel(start="09:30:00", end="16:00:00")],
    )
    last_triggered = datetime(2024, 4, 1, tzinfo=timezone.utc)
    config = StrategyConfigModel(
        strategy_type="dom_momentum",
        strategy_origin="external",
        title="Alpha DOM",
        description="DOM strategy",
        enabled=True,
        parameters={"pressure_threshold": 120.0, "order_quantity": 2.0},
        schedule=schedule,
        file_path="strategies/custom_alpha.py",
        primary_symbol="MNQ",
        data_source="md-feed",
        scanner_profile={
            "instrument": "STK",
            "location_code": "STK.US.MAJOR",
            "scan_code": "TOP_PERC_GAIN",
        },
        scanner_schedule={
            "frequency": "daily",
            "time_of_day": "13:30:00",
            "timezone": "UTC",
        },
        scanner_filter_definitions={
            "volumeAbove": {
                "type": "int",
                "label": "Volume Above",
                "description": "Minimum daily volume.",
                "default": 100_000,
                "min": 0,
                "max": 50_000_000,
            }
        },
        child_strategy_type="mean_reversion",
        child_parameters={"lookback": 20, "threshold": 1.5},
        max_children=5,
        selection_limit=3,
        trigger_count=5,
        last_triggered_at=last_triggered,
    )

    record = await repository.save(config)
    assert isinstance(record.id, int)
    assert record.id > 0
    assert record.schedule is not None
    assert record.parameters["pressure_threshold"] == 120.0
    assert record.strategy_origin == "external"
    assert record.file_path == "strategies/custom_alpha.py"
    assert record.primary_symbol == "MNQ"
    assert record.data_source == "md-feed"
    assert record.scanner_profile == {
        "instrument": "STK",
        "location_code": "STK.US.MAJOR",
        "scan_code": "TOP_PERC_GAIN",
    }
    assert record.scanner_schedule == {
        "frequency": "daily",
        "time_of_day": "13:30:00",
        "timezone": "UTC",
    }
    assert record.scanner_filter_definitions == {
        "volumeAbove": {
            "type": "int",
            "label": "Volume Above",
            "description": "Minimum daily volume.",
            "default": 100_000,
            "min": 0,
            "max": 50_000_000,
        }
    }
    assert record.child_strategy_type == "mean_reversion"
    assert record.child_parameters == {"lookback": 20, "threshold": 1.5}
    assert record.max_children == 5
    assert record.selection_limit == 3
    assert record.trigger_count == 5
    assert record.last_triggered_at == last_triggered
    assert record.id == record.db_id

    fetched_record = await repository.get_record(record.id)
    assert fetched_record is not None
    fetched = fetched_record.to_config()
    assert isinstance(fetched.id, int)
    assert fetched.id == record.id
    assert fetched.schedule is not None
    assert fetched.schedule.windows[0].start == "09:30:00"
    assert fetched.primary_symbol == "MNQ"
    assert fetched.strategy_origin == "external"
    assert fetched.file_path == "strategies/custom_alpha.py"
    assert fetched.scanner_profile == {
        "instrument": "STK",
        "location_code": "STK.US.MAJOR",
        "scan_code": "TOP_PERC_GAIN",
    }
    assert fetched.scanner_filter_definitions == {
        "volumeAbove": {
            "type": "int",
            "label": "Volume Above",
            "description": "Minimum daily volume.",
            "default": 100_000,
            "min": 0,
            "max": 50_000_000,
        }
    }
    assert fetched.child_strategy_type == "mean_reversion"
    assert fetched.child_parameters == {"lookback": 20, "threshold": 1.5}
    assert fetched.max_children == 5
    assert fetched.selection_limit == 3

    updated = fetched.model_copy(
        update={
            "enabled": False,
            "parameters": {"pressure_threshold": 150.0, "order_quantity": 3.0},
            "strategy_origin": "internal",
            "primary_symbol": "ES",
            "data_source": "alt-feed",
            "trigger_count": 12,
            "last_triggered_at": datetime(2024, 5, 1, tzinfo=timezone.utc),
            "file_path": "strategies/custom_alpha_updated.py",
            "scanner_profile": {
                "instrument": "FUT",
                "location_code": "FUT.CME",
                "scan_code": "HOT_BY_VOLUME",
            },
            "scanner_schedule": {
                "frequency": "weekly",
                "time_of_day": "14:00:00",
                "timezone": "America/New_York",
            },
            "scanner_filter_definitions": {
                "volumeAbove": {
                    "type": "int",
                    "label": "Volume Above",
                    "description": "Updated volume floor.",
                    "default": 200_000,
                    "min": 0,
                    "max": 60_000_000,
                },
                "priceAbove": {
                    "type": "float",
                    "label": "Price Above",
                    "description": "Minimum price.",
                    "default": 2.5,
                    "min": 0.0,
                    "max": 1000.0,
                },
            },
            "child_strategy_type": "momentum_child",
            "child_parameters": {"lookback": 10, "threshold": 2.0},
            "max_children": 4,
            "selection_limit": 2,
        }
    )
    await repository.save(updated)

    refreshed_record = await repository.get_record(record.id)
    assert refreshed_record is not None
    refreshed = refreshed_record.to_config()
    assert refreshed.enabled is False
    assert refreshed.parameters["order_quantity"] == 3.0
    assert refreshed.strategy_origin == "internal"
    assert refreshed.primary_symbol == "ES"
    assert refreshed.data_source == "alt-feed"
    assert refreshed.scanner_profile == {
        "instrument": "FUT",
        "location_code": "FUT.CME",
        "scan_code": "HOT_BY_VOLUME",
    }
    assert refreshed.scanner_schedule == {
        "frequency": "weekly",
        "time_of_day": "14:00:00",
        "timezone": "America/New_York",
    }
    assert refreshed.scanner_filter_definitions == {
        "volumeAbove": {
            "type": "int",
            "label": "Volume Above",
            "description": "Updated volume floor.",
            "default": 200_000,
            "min": 0,
            "max": 60_000_000,
        },
        "priceAbove": {
            "type": "float",
            "label": "Price Above",
            "description": "Minimum price.",
            "default": 2.5,
            "min": 0.0,
            "max": 1000.0,
        },
    }
    assert refreshed.child_strategy_type == "momentum_child"
    assert refreshed.child_parameters == {"lookback": 10, "threshold": 2.0}
    assert refreshed.max_children == 4
    assert refreshed.selection_limit == 2
    assert refreshed.trigger_count == 12
    assert refreshed.last_triggered_at == datetime(2024, 5, 1, tzinfo=timezone.utc)
    assert refreshed.file_path == "strategies/custom_alpha_updated.py"

    records = await repository.list()
    assert len(records) == 1
    assert records[0].id == record.id

    removed = await repository.delete(record.id)
    assert removed is True
    assert await repository.get(record.id) is None

    await engine.dispose()


def test_row_to_record_handles_sqlalchemy_style_rows() -> None:
    class FakeRow:
        def __init__(self, mapping: dict[str, object]):
            self._mapping = mapping

        def keys(self) -> list[str]:
            return list(self._mapping.keys())

        def __getitem__(self, key: str) -> object:
            return self._mapping[key]

    schedule_payload = {
        "skip_weekends": False,
        "windows": [{"start": "09:00:00", "end": "10:00:00"}],
    }
    fake_row = FakeRow(
        {
            "id": 5,
            "slug": "gamma",
            "strategy_type": "dom_momentum",
            "strategy_origin": "internal",
            "title": "Gamma",
            "description": None,
            "file_path": "strategies/gamma.py",
            "enabled": 1,
            "parameters": json.dumps({"threshold": 1}),
            "schedule": json.dumps(schedule_payload),
            "primary_symbol": "GC",
            "data_source": "historical",
            "trigger_count": 7,
            "last_triggered_at": datetime(2024, 2, 2, tzinfo=timezone.utc),
            "created_at": datetime(2024, 1, 1, tzinfo=timezone.utc),
            "updated_at": datetime(2024, 1, 2, tzinfo=timezone.utc),
        }
    )

    record = StrategyRepository._row_to_record(fake_row)

    assert record.id == 5
    assert record.enabled is True
    assert record.schedule is not None
    assert record.schedule.windows[0].start == "09:00:00"
    assert record.primary_symbol == "GC"
    assert record.data_source == "historical"
    assert record.trigger_count == 7
    assert record.last_triggered_at == datetime(2024, 2, 2, tzinfo=timezone.utc)
    assert record.file_path == "strategies/gamma.py"


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_strategy_risk_settings_repository_roundtrip(anyio_backend: str) -> None:
    settings = DatabaseSettings(dsn="sqlite+memory://")
    engine = create_async_engine(settings)
    session_factory = create_session_factory(engine)

    async with session_factory() as session:
        await session.execute(STRATEGIES_SCHEMA)
        await session.execute(STRATEGY_RISK_SETTINGS_SCHEMA)

    strategy_repository = StrategyRepository(session_factory)
    config = StrategyConfigModel(
        strategy_type="dom_momentum",
        title="Risk Alpha",
    )
    strategy_record = await strategy_repository.save(config)

    repository = StrategyRiskSettingsRepository(session_factory)

    settings_model = StrategyRiskSettingsModel(
        strategy_ref_id=strategy_record.id,
        max_position=10,
        forbid_pyramiding=True,
        loss_threshold=2500.5,
        loss_duration_minutes=30,
        notify_on_breach=False,
    )

    saved = await repository.save(settings_model)
    assert isinstance(saved.id, int)
    assert saved.id > 0
    assert saved.strategy_ref_id == strategy_record.id
    assert saved.strategy_id == strategy_record.id
    assert saved.max_position == 10
    assert saved.forbid_pyramiding is True
    assert saved.loss_threshold == 2500.5
    assert saved.loss_duration_minutes == 30
    assert saved.notify_on_breach is False
    assert saved.db_id is not None

    fetched = await repository.get(strategy_record.id)
    assert fetched is not None
    assert fetched.max_position == 10
    assert fetched.forbid_pyramiding is True
    assert fetched.loss_threshold == 2500.5
    assert fetched.loss_duration_minutes == 30
    assert fetched.notify_on_breach is False
    assert fetched.created_at is not None
    assert fetched.updated_at is not None
    assert fetched.db_id == saved.db_id
    assert fetched.strategy_ref_id == strategy_record.id
    assert fetched.strategy_id == strategy_record.id

    updated_model = settings_model.model_copy(
        update={
            "max_position": None,
            "forbid_pyramiding": False,
            "loss_threshold": 1000.0,
            "loss_duration_minutes": None,
            "notify_on_breach": True,
        }
    )

    await repository.save(updated_model)

    refreshed = await repository.get(strategy_record.id)
    assert refreshed is not None
    assert refreshed.max_position is None
    assert refreshed.forbid_pyramiding is False
    assert refreshed.loss_threshold == 1000.0
    assert refreshed.loss_duration_minutes is None
    assert refreshed.notify_on_breach is True

    removed = await repository.delete(strategy_record.id)
    assert removed is True
    assert await repository.get(strategy_record.id) is None

    await engine.dispose()


def test_serialize_strategy_record_exposes_db_id() -> None:
    timestamp = datetime(2024, 1, 1, tzinfo=timezone.utc)
    record = StrategyRecord(
        id=77,
        strategy_type="dom_momentum",
        strategy_origin="internal",
        title="Gamma",
        description=None,
        file_path="strategies/gamma.py",
        enabled=True,
        parameters={"threshold": 5},
        schedule=None,
        scanner_profile=None,
        scanner_schedule=None,
        scanner_filter_definitions=None,
        child_strategy_type=None,
        child_parameters={},
        max_children=None,
        selection_limit=None,
        primary_symbol="ES",
        data_source="live",
        trigger_count=0,
        last_triggered_at=None,
        created_at=timestamp,
        updated_at=timestamp,
        db_id=77,
    )

    payload = _serialize_strategy_record(record)
    assert payload["id"] == 77
    assert payload["db_id"] == 77
    assert "is_kline_strategy" not in payload
    assert "data_feed_mode" not in payload


def test_candle_strategy_describe_includes_kline_metadata() -> None:
    strategy = CandleSubscriptionStrategy(name="Test Candle")
    description = strategy.describe()
    assert description["is_kline_strategy"] is True
    assert description["data_feed_mode"] == "kline"


def test_serialize_strategy_record_marks_candle_templates() -> None:
    registry = StrategyRegistry()

    @dataclass
    class DummyCandleStrategy(CandleSubscriptionStrategy):
        name: str = "Dummy Candle"
        strategy_type = "dummy_candle"

    registry.register(DummyCandleStrategy)

    timestamp = datetime(2024, 6, 1, tzinfo=timezone.utc)
    record = StrategyRecord(
        id=101,
        strategy_type="dummy_candle",
        strategy_origin="internal",
        title="Dummy Candle",
        description="",
        file_path="strategies/dummy_candle.py",
        enabled=True,
        parameters={},
        schedule=None,
        scanner_profile=None,
        scanner_schedule=None,
        scanner_filter_definitions=None,
        child_strategy_type=None,
        child_parameters={},
        max_children=None,
        selection_limit=None,
        primary_symbol="ES",
        data_source="unified",
        trigger_count=0,
        last_triggered_at=None,
        created_at=timestamp,
        updated_at=timestamp,
        db_id=101,
    )

    payload = _serialize_strategy_record(record, registry)
    assert payload["is_kline_strategy"] is True
    assert payload["data_feed_mode"] == "kline"


def test_serialize_risk_settings_returns_integer_identifiers() -> None:
    timestamp = datetime(2024, 2, 2, tzinfo=timezone.utc)
    settings = StrategyRiskSettingsModel(
        id=11,
        strategy_ref_id=3,
        max_position=5,
        forbid_pyramiding=False,
        loss_threshold=1500.0,
        loss_duration_minutes=10,
        notify_on_breach=True,
        created_at=timestamp,
        updated_at=timestamp,
        db_id=11,
    )

    payload = _serialize_risk_settings(settings)
    assert payload is not None
    assert payload["id"] == 11
    assert payload["strategy_id"] == 3
    assert "db_id" not in payload
