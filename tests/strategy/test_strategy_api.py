import asyncio
from datetime import datetime, timezone

from fastapi import FastAPI, status
from fastapi.testclient import TestClient

from src.database.engine import create_async_engine, create_session_factory
from src.database.settings import DatabaseSettings
from src.strategy.orders_client import StrategyOrderExecutor
from src.strategy.registry import StrategyConfigModel
from src.strategy.repository import (
    STRATEGIES_SCHEMA,
    STRATEGY_RISK_SETTINGS_SCHEMA,
    StrategyRepository,
)
from src.strategy.resources import StrategyServiceResources
from src.strategy.routes import include_routes
from src.strategy_service.config import StrategyServiceSettings

class _StubPubSub:
    async def listen(self, channel: str):
        async def _generator():
            try:
                while True:
                    await asyncio.sleep(3600)
                    if False:  # pragma: no cover - generator placeholder
                        yield {}
            except asyncio.CancelledError:
                raise
        return _generator()


def _create_app(settings: StrategyServiceSettings) -> tuple[TestClient, StrategyServiceResources, FastAPI]:
    db_settings = DatabaseSettings(dsn="sqlite+memory://")
    engine = create_async_engine(db_settings)
    session_factory = create_session_factory(engine)

    async def _prepare() -> None:
        async with session_factory() as session:
            await session.execute(STRATEGIES_SCHEMA)
            await session.execute(STRATEGY_RISK_SETTINGS_SCHEMA)
            await session.execute(
                """
                CREATE TABLE IF NOT EXISTS orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ib_order_id TEXT,
                    client_order_id TEXT,
                    symbol TEXT,
                    action TEXT,
                    side TEXT,
                    quantity REAL,
                    order_type TEXT,
                    price REAL,
                    limit_price REAL,
                    stop_price REAL,
                    status TEXT NOT NULL,
                    created_at TEXT DEFAULT (datetime('now')),
                    updated_at TEXT DEFAULT (datetime('now')),
                    executed_at TEXT,
                    fill_price REAL,
                    filled_quantity REAL,
                    remaining_quantity REAL,
                    order_source TEXT,
                    strategy TEXT,
                    strategy_name TEXT,
                    rule_id TEXT,
                    parent_order_id TEXT,
                    exchange TEXT,
                    sec_type TEXT,
                    notes TEXT,
                    commission REAL,
                    pnl REAL,
                    realized_pnl REAL,
                    unrealized_pnl REAL,
                    rejection_reason TEXT,
                    account TEXT,
                    is_deleted INTEGER DEFAULT 0
                )
                """
            )

    asyncio.run(_prepare())

    repository = StrategyRepository(session_factory)
    resources = StrategyServiceResources(repository=repository)
    resources.initialise(settings)
    resources.set_market_data_dependencies(pubsub=_StubPubSub())
    app = FastAPI()
    include_routes(app)

    runner = resources.create_runner()

    app.state.strategy_manager = resources.manager
    app.state.strategy_registry = resources.registry
    app.state.strategy_runner = runner
    app.state.strategy_performance = resources.performance_service
    app.state.strategy_metrics_scheduler = resources.metrics_scheduler
    app.state.strategy_repository = repository
    app.state.strategy_risk_repository = resources.risk_repository
    app.state.strategy_settings = settings
    app.state.strategy_resources = resources
    app.state.strategy_runtime_telemetry = resources.runtime_telemetry
    app.state.strategy_engine = engine

    client = TestClient(app)
    return client, resources, app


def test_strategy_routes_crud_flow(strategy_settings_factory):
    settings = strategy_settings_factory({"publish_status_events": False})
    client, resources, app = _create_app(settings)
    runner = app.state.strategy_runner

    with client:
        templates = client.get("/strategies/templates")
        assert templates.status_code == 200
        template_ids = [item["identifier"] for item in templates.json()["templates"]]
        assert "dom_momentum" in template_ids
        assert "test_dom_1" in template_ids

        files_response = client.get("/strategies/files")
        assert files_response.status_code == 200
        files_payload = files_response.json()
        assert "files" in files_payload
        assert isinstance(files_payload["files"], list)
        assert any(
            isinstance(entry.get("metadata"), dict)
            and isinstance(entry["metadata"].get("description"), str)
            and entry["metadata"]["description"].strip()
            for entry in files_payload["files"]
        )

        create_payload = {
            "strategy_type": "test_dom_1",
            "title": "DOM Strategy",
            "enabled": True,
            "parameters": {"trend_threshold": 0.8},
            "auto_start": True,
            "ignore_schedule": True,
        }
        created = client.post("/strategies", json=create_payload)
        assert created.status_code == 201
        strategy = created.json()["strategy"]
        assert strategy["name"] == "DOM Strategy"
        persisted_id = strategy["id"]

        detail_initial = client.get(f"/strategies/{persisted_id}")
        assert detail_initial.status_code == 200
        config_initial = detail_initial.json()["config"]
        assert isinstance(config_initial["id"], int)
        persisted_id = config_initial["id"]

        parameters_initial = config_initial["parameter_definitions"]
        assert isinstance(parameters_initial, list) and parameters_initial
        parameter_map = {entry["name"]: entry for entry in parameters_initial}
        assert parameter_map["trend_threshold"]["value"] == 0.8

        update = client.post(
            f"/strategies/{persisted_id}/parameters",
            json={"parameters": {"cooldown_seconds": 30.0}},
        )
        assert update.status_code == 200
        assert update.json()["parameters"]["cooldown_seconds"] == 30.0

        detail_updated = client.get(f"/strategies/{persisted_id}")
        assert detail_updated.status_code == 200
        config_updated = detail_updated.json()["config"]
        assert config_updated["id"] == persisted_id
        parameters_updated = config_updated["parameter_definitions"]
        updated_map = {entry["name"]: entry for entry in parameters_updated}
        assert updated_map["cooldown_seconds"]["value"] == 30.0

        perf = client.get(f"/strategies/{persisted_id}/performance")
        assert perf.status_code == 200
        assert "summary" in perf.json()

        delete = client.delete(f"/strategies/{persisted_id}")
        assert delete.status_code == 200

    asyncio.run(runner.shutdown())
    asyncio.run(resources.metrics_scheduler.shutdown())
    asyncio.run(app.state.strategy_engine.dispose())


class _RecordingChildController:
    def __init__(self) -> None:
        self.calls: list[tuple[object, list[object]]] = []
        self.children: list[object] = ["child-initial"]
        self.awaited = False

    async def sync_children(self, parent, selections, metadata=None):
        self.awaited = True
        self.calls.append((parent, list(selections)))
        self.children = list(selections)


def test_stop_scanner_strategy_syncs_children(strategy_settings_factory):
    settings = strategy_settings_factory({"publish_status_events": False})
    client, resources, app = _create_app(settings)
    runner = app.state.strategy_runner

    controller = _RecordingChildController()
    app.state.child_strategy_controller = controller

    with client:
        payload = {
            "strategy_type": "scanner_high_demand_low_supply",
            "title": "Sync Scanner",
            "enabled": True,
            "parameters": {},
            "auto_start": True,
            "ignore_schedule": True,
        }

        created = client.post("/strategies", json=payload)
        assert created.status_code == status.HTTP_201_CREATED
        strategy = created.json()["strategy"]
        strategy_id = strategy["id"]
        runtime_name = strategy["name"]

        controller.children = ["child-a", "child-b"]

        stopped = client.post(f"/strategies/{strategy_id}/stop")
        assert stopped.status_code == status.HTTP_200_OK

        assert controller.awaited is True
        assert controller.calls, "Controller should be invoked to synchronise children"
        parent, selections = controller.calls[-1]
        assert selections == []
        assert controller.children == []
        assert getattr(parent, "name", None) == runtime_name

    asyncio.run(runner.shutdown())
    asyncio.run(resources.metrics_scheduler.shutdown())
    asyncio.run(app.state.strategy_engine.dispose())


def test_create_scanner_strategy_without_symbol(strategy_settings_factory):
    settings = strategy_settings_factory({"publish_status_events": False})
    client, resources, app = _create_app(settings)
    runner = app.state.strategy_runner

    with client:
        payload = {
            "strategy_type": "scanner_high_demand_low_supply",
            "title": "High Demand Scanner",
            "enabled": True,
            "parameters": {},
            "auto_start": False,
            "ignore_schedule": True,
        }

        created = client.post("/strategies", json=payload)
        assert created.status_code == status.HTTP_201_CREATED
        strategy = created.json()["strategy"]
        assert strategy["name"] == "High Demand Scanner"

        detail = client.get(f"/strategies/{strategy['id']}")
        assert detail.status_code == status.HTTP_200_OK
        config = detail.json()["config"]
        definitions = {entry["name"]: entry for entry in config["parameter_definitions"]}
        assert "symbol" not in definitions
        filter_definitions = config["scanner_filter_definitions"]
        assert isinstance(filter_definitions, dict)
        assert "volumeAbove" in filter_definitions
        assert filter_definitions["volumeAbove"]["label"] == "Minimum Daily Volume"
        assert filter_definitions["volumeAbove"]["value"] == 500000

    asyncio.run(runner.shutdown())
    asyncio.run(resources.metrics_scheduler.shutdown())
    asyncio.run(app.state.strategy_engine.dispose())


def test_update_scanner_schedule_and_template(strategy_settings_factory):
    settings = strategy_settings_factory({"publish_status_events": False})
    client, resources, app = _create_app(settings)
    runner = app.state.strategy_runner

    with client:
        payload = {
            "strategy_type": "scanner_high_demand_low_supply",
            "title": "Scanner Template Test",
            "enabled": True,
            "parameters": {},
            "auto_start": False,
            "ignore_schedule": True,
        }

        created = client.post("/strategies", json=payload)
        assert created.status_code == status.HTTP_201_CREATED
        created_payload = created.json()["strategy"]
        strategy_id = created_payload["id"]
        runtime_name = created_payload["name"]

        schedule_patch = {
            "frequency": "weekly",
            "time_of_day": "15:30:00",
            "timezone": "Europe/London",
            "weekdays": [1, "fri"],
            "offset_seconds": 90,
        }
        schedule_response = client.patch(
            f"/strategies/{strategy_id}/scanner/schedule", json=schedule_patch
        )
        assert schedule_response.status_code == status.HTTP_200_OK
        schedule_payload = schedule_response.json()
        updated_schedule = schedule_payload["scanner_schedule"]
        assert updated_schedule["frequency"] == "weekly"
        assert updated_schedule["timezone"] == "Europe/London"
        assert set(updated_schedule["weekdays"]) == {1, 4}

        runtime_strategy = resources.manager.get(runtime_name)
        runtime_schedule = getattr(runtime_strategy, "schedule", None)
        assert runtime_schedule is not None
        described_schedule = runtime_schedule.describe()
        assert described_schedule["frequency"] == "weekly"
        assert described_schedule["timezone"] == "Europe/London"
        assert set(described_schedule.get("weekdays", [])) == {1, 4}

        invalid_schedule = client.patch(
            f"/strategies/{strategy_id}/scanner/schedule",
            json={"frequency": "monthly", "day_of_month": 0},
        )
        assert invalid_schedule.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY

        invalid_weekdays = client.patch(
            f"/strategies/{strategy_id}/scanner/schedule",
            json={"weekdays": "mon"},
        )
        assert invalid_weekdays.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY

        template_patch = {
            "child_strategy_type": "dom_momentum",
            "child_parameters": {"order_quantity": 3},
            "max_children": 7,
        }
        template_response = client.patch(
            f"/strategies/{strategy_id}/scanner/template", json=template_patch
        )
        assert template_response.status_code == status.HTTP_200_OK
        template_payload = template_response.json()
        merged_parameters = template_payload["child_parameters"]
        assert merged_parameters["order_quantity"] == 3
        assert "symbol" in merged_parameters
        assert template_payload["max_children"] == 7
        assert template_payload["selection_limit"] == 7

        runtime_parameters = getattr(runtime_strategy, "child_parameters", {})
        assert runtime_parameters["order_quantity"] == 3
        assert getattr(runtime_strategy, "max_children") == 7
        assert getattr(runtime_strategy, "selection_limit") == 7

        mismatch_response = client.patch(
            f"/strategies/{strategy_id}/scanner/template",
            json={"max_children": 9, "selection_limit": 4},
        )
        assert mismatch_response.status_code == status.HTTP_200_OK
        mismatch_payload = mismatch_response.json()
        assert mismatch_payload["max_children"] == 9
        assert mismatch_payload["selection_limit"] == 9
        assert getattr(runtime_strategy, "max_children") == 9
        assert getattr(runtime_strategy, "selection_limit") == 9

        invalid_template = client.patch(
            f"/strategies/{strategy_id}/scanner/template",
            json={"selection_limit": 0},
        )
        assert invalid_template.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY

        detail_response = client.get(f"/strategies/{strategy_id}")
        assert detail_response.status_code == status.HTTP_200_OK
        config_payload = detail_response.json()["config"]
        assert config_payload["scanner_schedule"]["frequency"] == "weekly"
        assert set(config_payload["scanner_schedule"]["weekdays"]) == {1, 4}
        assert "volumeAbove" in config_payload["scanner_filter_definitions"]
        assert config_payload["child_parameters"]["order_quantity"] == 3
        assert config_payload["selection_limit"] == 9

    asyncio.run(runner.shutdown())
    asyncio.run(resources.metrics_scheduler.shutdown())
    asyncio.run(app.state.strategy_engine.dispose())


def test_create_strategy_infers_description_from_file(strategy_settings_factory):
    settings = strategy_settings_factory({"publish_status_events": False})
    client, resources, app = _create_app(settings)
    runner = app.state.strategy_runner

    expected_description = "基于15分钟开盘区间和1分钟FVG确认的顺势突破策略，自动计算风险与目标R倍数"

    with client:
        payload = {
            "strategy_type": "test_dom_1",
            "title": "ORB File Strategy",
            "file_path": "orb_fvg.py",
            "enabled": True,
            "parameters": {},
            "auto_start": False,
            "ignore_schedule": True,
        }
        created = client.post("/strategies", json=payload)
        assert created.status_code == 201
        strategy_payload = created.json()["strategy"]
        assert strategy_payload["description"] == expected_description
        persisted_id = strategy_payload["id"]

        detail_response = client.get(f"/strategies/{persisted_id}")
        assert detail_response.status_code == 200
        config_payload = detail_response.json()["config"]
        assert config_payload["description"] == expected_description

        record = asyncio.run(resources.repository.get_record(persisted_id))
        assert record is not None
        assert record.description == expected_description

    asyncio.run(runner.shutdown())
    asyncio.run(resources.metrics_scheduler.shutdown())
    asyncio.run(app.state.strategy_engine.dispose())


def test_strategy_risk_controls_apply_without_restart(strategy_settings_factory):
    settings = strategy_settings_factory({"publish_status_events": False})
    client, resources, app = _create_app(settings)
    runner = app.state.strategy_runner

    class _RecordingOrdersClient:
        def __init__(self) -> None:
            self.submissions: list[object] = []

        async def submit_order(self, submission):  # pragma: no cover - simple stub
            self.submissions.append(submission)
            return {"status": "accepted"}

    with client:
        create_payload = {
            "strategy_type": "test_dom_1",
            "title": "DOM Strategy",
            "enabled": True,
            "parameters": {"symbol": "ES"},
            "auto_start": False,
        }
        created = client.post("/strategies", json=create_payload)
        assert created.status_code == 201
        created_strategy = created.json()["strategy"]
        persisted_id = created_strategy["id"]
        runtime_name = created_strategy["name"]

        risk_payload = {"max_position": 0}
        risk_response = client.post(
            f"/strategies/{persisted_id}/risk-settings", json=risk_payload
        )
        assert risk_response.status_code == 200

        strategy = resources.manager.get(runtime_name)
        assert strategy.identifier == persisted_id

        risk_manager = resources.risk_manager
        assert risk_manager is not None

        recording_client = _RecordingOrdersClient()
        executor = StrategyOrderExecutor(recording_client, risk_manager=risk_manager)
        orders = [{"side": "buy", "quantity": 1, "symbol": "ES"}]

        asyncio.run(executor.handle_orders(strategy, orders))

        assert recording_client.submissions == []

    asyncio.run(runner.shutdown())
    asyncio.run(resources.metrics_scheduler.shutdown())
    asyncio.run(app.state.strategy_engine.dispose())


def test_strategy_detail_includes_parameter_definitions_for_persisted_record(
    strategy_settings_factory,
) -> None:
    settings = strategy_settings_factory({"publish_status_events": False})
    db_settings = DatabaseSettings(dsn="sqlite+memory://")
    engine = create_async_engine(db_settings)
    session_factory = create_session_factory(engine)

    async def _prepare() -> None:
        async with session_factory() as session:
            await session.execute(STRATEGIES_SCHEMA)

    asyncio.run(_prepare())

    repository = StrategyRepository(session_factory)
    resources = StrategyServiceResources(repository=repository)
    resources.initialise(settings)
    runner = resources.create_runner()

    app = FastAPI()
    include_routes(app)

    app.state.strategy_manager = resources.manager
    app.state.strategy_registry = resources.registry
    app.state.strategy_runner = runner
    app.state.strategy_performance = resources.performance_service
    app.state.strategy_metrics_scheduler = resources.metrics_scheduler
    app.state.strategy_repository = repository
    app.state.strategy_settings = settings
    app.state.strategy_resources = resources
    app.state.strategy_runtime_telemetry = resources.runtime_telemetry

    client = TestClient(app)

    persisted_config = StrategyConfigModel(
        strategy_type="dom_momentum",
        title="Persisted Only",
        description="Persisted strategy",
        enabled=True,
        parameters={
            "symbol": "ES",
            "pressure_threshold": 125.0,
            "order_quantity": 2.0,
        },
    )
    persisted_record = asyncio.run(repository.save(persisted_config))
    assert isinstance(persisted_record.id, int)
    persisted_id = persisted_record.id

    with client:
        detail = client.get(f"/strategies/{persisted_id}")
        assert detail.status_code == 200
        payload = detail.json()
        assert payload["config"]["id"] == persisted_id
        parameter_definitions = payload["config"].get("parameter_definitions")
        assert isinstance(parameter_definitions, list) and parameter_definitions
        param_map = {entry["name"]: entry for entry in parameter_definitions}
        assert param_map["pressure_threshold"]["value"] == 125.0
        assert param_map["order_quantity"]["value"] == 2.0

    asyncio.run(runner.shutdown())
    asyncio.run(resources.metrics_scheduler.shutdown())
    asyncio.run(engine.dispose())


def test_strategy_detail_falls_back_to_persisted_parameters_when_template_errors(
    strategy_settings_factory,
) -> None:
    settings = strategy_settings_factory({"publish_status_events": False})
    client, resources, app = _create_app(settings)
    runner = app.state.strategy_runner

    persisted_config = StrategyConfigModel(
        strategy_type="dom_momentum",
        title="Persisted Unknown Parameter",
        description="Persisted with unknown parameter",
        enabled=True,
        parameters={
            "unknown_parameter": 42.0,
        },
    )
    persisted_record = asyncio.run(resources.repository.save(persisted_config))
    assert isinstance(persisted_record.id, int)
    persisted_id = persisted_record.id

    with client:
        detail = client.get(f"/strategies/{persisted_id}")
        assert detail.status_code == 200
        payload = detail.json()
        parameter_definitions = payload["config"].get("parameter_definitions")
        assert isinstance(parameter_definitions, list) and parameter_definitions
        param_map = {entry["name"]: entry for entry in parameter_definitions}
        assert param_map["unknown_parameter"]["value"] == 42.0

    asyncio.run(runner.shutdown())
    asyncio.run(resources.metrics_scheduler.shutdown())
    asyncio.run(app.state.strategy_engine.dispose())


def test_create_strategy_warns_when_auto_start_blocked_by_weekend(strategy_settings_factory):
    settings = strategy_settings_factory({"publish_status_events": False})
    client, resources, app = _create_app(settings)
    runner = app.state.strategy_runner
    manager = app.state.strategy_manager
    original_clock = getattr(manager, "_clock", datetime.now)

    try:
        with client:
            manager._clock = lambda: datetime(2024, 3, 16, 10, 0, 0, tzinfo=timezone.utc)
            create_payload = {
                "strategy_type": "test_dom_1",
                "title": "DOM Strategy",
                "enabled": True,
                "parameters": {"trend_threshold": 0.8},
                "auto_start": True,
            }
            created = client.post("/strategies", json=create_payload)
            assert created.status_code == 201
            payload = created.json()
            assert payload["strategy"]["name"] == "DOM Strategy"
            warnings = payload.get("warnings")
            assert warnings, "Expected auto-start warnings to be returned"
            assert warnings[0]["code"] == "auto_start_weekend_blocked"
            assert warnings[0]["message"] == "周末不能执行策略"
    finally:
        manager._clock = original_clock
        asyncio.run(runner.shutdown())
        asyncio.run(resources.metrics_scheduler.shutdown())
        asyncio.run(app.state.strategy_engine.dispose())


def test_start_strategy_returns_400_when_outside_schedule(strategy_settings_factory):
    settings = strategy_settings_factory({"publish_status_events": False})
    client, resources, app = _create_app(settings)
    runner = app.state.strategy_runner
    manager = app.state.strategy_manager
    original_clock = getattr(manager, "_clock", datetime.now)

    try:
        with client:
            manager._clock = lambda: datetime(2024, 3, 16, 10, 0, 0, tzinfo=timezone.utc)
            create_payload = {
                "strategy_type": "test_dom_1",
                "title": "DOM Strategy",
                "enabled": False,
                "parameters": {"trend_threshold": 0.8},
                "auto_start": False,
            }
            created = client.post("/strategies", json=create_payload)
            assert created.status_code == 201
            strategy = created.json()["strategy"]
            strategy_id = strategy["id"]

            response = client.post(f"/strategies/{strategy_id}/start")
            assert response.status_code == status.HTTP_400_BAD_REQUEST
            assert response.json()["detail"] == "周末不能执行策略"

            detail = client.get(f"/strategies/{strategy_id}")
            assert detail.status_code == status.HTTP_200_OK
            payload = detail.json()
            config = payload.get("config", {})
            assert config.get("enabled") is False
    finally:
        manager._clock = original_clock
        asyncio.run(runner.shutdown())
        asyncio.run(resources.metrics_scheduler.shutdown())
        asyncio.run(app.state.strategy_engine.dispose())


def test_strategy_runtime_endpoint_prefers_dom_telemetry(strategy_settings_factory):
    settings = strategy_settings_factory({"publish_status_events": False})
    client, resources, app = _create_app(settings)
    runner = app.state.strategy_runner
    telemetry = resources.runtime_telemetry
    assert telemetry is not None
    telemetry.reset()

    with client:
        create_payload = {
            "strategy_type": "test_dom_1",
            "title": "DOM Strategy",
            "enabled": True,
            "parameters": {"symbol": "ES"},
            "auto_start": False,
        }
        created = client.post("/strategies", json=create_payload)
        assert created.status_code == 201
        created_strategy = created.json()["strategy"]
        persisted_id = created_strategy["id"]
        runtime_name = created_strategy["name"]

        created_detail = client.get(f"/strategies/{persisted_id}")
        assert created_detail.status_code == 200
        created_config = created_detail.json()["config"]
        assert isinstance(created_config["id"], int)

        telemetry.start_session(
            runtime_name,
            subscription_id="ES",
            symbol="ES",
        )
        telemetry.record_dom_snapshot(
            runtime_name,
            timestamp=datetime(2024, 1, 1, 12, 0, tzinfo=timezone.utc),
            subscription_id="ES",
            symbol="ES",
        )
        telemetry.record_threshold_hit(runtime_name)
        telemetry.record_signal(runtime_name, "BUY")

        response = client.get(f"/strategies/{persisted_id}/runtime")
        assert response.status_code == 200
        payload = response.json()
        assert payload["id"] == persisted_id
        assert payload["name"] == runtime_name
        summary = payload["snapshot"]["summary"]
        assert summary["processed_count"] == 1
        assert summary["threshold_hits"] == 1
        assert summary["buy_signals"] == 1
        assert summary["data_label"] == "DOM"
        assert summary["data_label_display"] == "DOM"

        data_push = payload["snapshot"]["data_push"]
        assert data_push["subscription"] == "ES"
        assert data_push["symbol"] == "ES"
        assert data_push["data_label"] == "DOM"
        assert data_push["data_label_display"] == "DOM"
        assert payload["snapshot"]["refreshed_at"]

        refreshed = client.get(
            f"/strategies/{persisted_id}/runtime", params={"refresh": "true"}
        )
        assert refreshed.status_code == 200
        refreshed_summary = refreshed.json()["snapshot"]["summary"]
        assert refreshed_summary["processed_count"] == 1

    asyncio.run(runner.shutdown())
    asyncio.run(resources.metrics_scheduler.shutdown())
    asyncio.run(app.state.strategy_engine.dispose())


def test_strategy_risk_logs_require_logging_config(strategy_settings_factory):
    settings = strategy_settings_factory({"publish_status_events": False})
    client, resources, app = _create_app(settings)
    runner = app.state.strategy_runner

    with client:
        create_payload = {
            "strategy_type": "test_dom_1",
            "title": "DOM Strategy",
            "enabled": True,
            "parameters": {"symbol": "ES"},
            "auto_start": False,
        }
        created = client.post("/strategies", json=create_payload)
        assert created.status_code == 201
        strategy = created.json()["strategy"]
        persisted_id = strategy["id"]

        # Without logging_config, risk-logs endpoint should return 503
        response = client.get(f"/strategies/{persisted_id}/risk-logs")
        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert response.json()["detail"] == "Logging is not configured"

    asyncio.run(runner.shutdown())
    asyncio.run(resources.metrics_scheduler.shutdown())
    asyncio.run(app.state.strategy_engine.dispose())


def test_strategy_risk_logs_404_when_log_missing(strategy_settings_factory):
    from pathlib import Path
    from src.app_logging.config import LoggingConfig

    settings = strategy_settings_factory({"publish_status_events": False})
    client, resources, app = _create_app(settings)
    runner = app.state.strategy_runner

    # Configure logging to a temporary directory without creating the file
    tmp_dir = Path(__file__).parent / "tmp_risk_logs"
    resources.logging_config = LoggingConfig(module_name="risk_test", log_dir=tmp_dir)

    with client:
        create_payload = {
            "strategy_type": "test_dom_1",
            "title": "DOM Strategy",
            "enabled": True,
            "parameters": {"symbol": "ES"},
            "auto_start": False,
        }
        created = client.post("/strategies", json=create_payload)
        assert created.status_code == 201
        strategy = created.json()["strategy"]
        persisted_id = strategy["id"]

        # No log file should produce 404
        response = client.get(f"/strategies/{persisted_id}/risk-logs")
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.json()["detail"] == "Risk log file not found"

    asyncio.run(runner.shutdown())
    asyncio.run(resources.metrics_scheduler.shutdown())
    asyncio.run(app.state.strategy_engine.dispose())


def test_strategy_risk_logs_parsing_and_pagination(strategy_settings_factory):
    import json
    from pathlib import Path
    import shutil
    from src.app_logging.config import LoggingConfig

    settings = strategy_settings_factory({"publish_status_events": False})
    client, resources, app = _create_app(settings)
    runner = app.state.strategy_runner

    tmp_dir = Path(__file__).parent / "tmp_risk_logs_parse"
    # Ensure a clean directory
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir)
    tmp_dir.mkdir(parents=True, exist_ok=True)

    resources.logging_config = LoggingConfig(module_name="risk_parse", log_dir=tmp_dir)
    log_path = resources.logging_config.resolve_log_path()

    with client:
        # Create a strategy to obtain identifiers used for filtering
        create_payload = {
            "strategy_type": "test_dom_1",
            "title": "DOM Strategy",
            "enabled": True,
            "parameters": {"symbol": "ES"},
            "auto_start": False,
        }
        created = client.post("/strategies", json=create_payload)
        assert created.status_code == 201
        strategy_payload = created.json()["strategy"]
        sid = strategy_payload["id"]
        name = strategy_payload["name"]

        # Craft JSON log lines including both matching and non-matching events
        lines = [
            {
                "timestamp": "2024-01-01T12:00:00Z",
                "level": "INFO",
                "logger": "src.strategy",
                "message": "Order blocked due to max_position",
                "event": "strategy.order.blocked",
                "strategy_id": sid,
                "payload": {"rule": "max_position"},
            },
            {
                "timestamp": "2024-01-01T12:05:00Z",
                "level": "WARN",
                "logger": "src.strategy",
                "message": "Protective stop triggered",
                "event": "strategy.protective_stop.triggered",
                "payload": {"strategy_id": name, "risk_status": "COMPLETED"},
            },
            {
                "timestamp": "2024-01-01T11:50:00Z",
                "level": "INFO",
                "logger": "src.strategy",
                "message": "Normal info event",
                "event": "strategy.start",
            },
            {
                "timestamp": "2024-01-01T12:10:00Z",
                "level": "ERROR",
                "logger": "src.strategy",
                "message": "Other strategy risk",
                "event": "strategy.protective_stop.failed",
                "strategy_id": "other",
            },
        ]

        with log_path.open("w", encoding="utf-8") as handle:
            for entry in lines:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")

        # Page 1: should return the newest matching entry (12:05)
        page1 = client.get(
            f"/strategies/{sid}/risk-logs",
            params={"page": 1, "page_size": 1},
        )
        assert page1.status_code == 200
        payload1 = page1.json()
        assert payload1["total"] == 2
        assert payload1["has_next"] is True
        assert payload1["page"] == 1
        assert payload1["page_size"] == 1
        assert isinstance(payload1.get("generated_at"), str)
        assert len(payload1["entries"]) == 1

        first = payload1["entries"][0]
        assert first["action"] == "protective_stop"
        assert first["status"] == "completed"  # from payload risk_status override
        assert first["level"] == "WARN"
        assert first["message"] == "Protective stop triggered"
        assert isinstance(first.get("context"), dict)
        assert first["context"]["event"] == "strategy.protective_stop.triggered"

        # Page 2: should return the older matching entry (12:00)
        page2 = client.get(
            f"/strategies/{sid}/risk-logs",
            params={"page": 2, "page_size": 1},
        )
        assert page2.status_code == 200
        payload2 = page2.json()
        assert payload2["total"] == 2
        assert payload2["has_next"] is False
        assert len(payload2["entries"]) == 1

        second = payload2["entries"][0]
        assert second["action"] == "order_block"
        assert second["status"] == "blocked"
        assert second["level"] == "INFO"
        assert second["message"] == "Order blocked due to max_position"
        assert second["context"]["event"] == "strategy.order.blocked"

    # Cleanup resources and temp files
    asyncio.run(runner.shutdown())
    asyncio.run(resources.metrics_scheduler.shutdown())
    asyncio.run(app.state.strategy_engine.dispose())
    try:
        shutil.rmtree(tmp_dir)
    except Exception:
        pass


def test_strategy_risk_logs_include_permitted_when_warning_level(strategy_settings_factory):
    import json
    from pathlib import Path
    import shutil
    from src.app_logging.config import LoggingConfig

    settings = strategy_settings_factory({"publish_status_events": False})
    client, resources, app = _create_app(settings)
    runner = app.state.strategy_runner

    tmp_dir = Path(__file__).parent / "tmp_risk_logs_override"
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir)
    tmp_dir.mkdir(parents=True, exist_ok=True)

    resources.logging_config = LoggingConfig(module_name="risk_override", log_dir=tmp_dir)
    log_path = resources.logging_config.resolve_log_path()

    with client:
        create_payload = {
            "strategy_type": "test_dom_1",
            "title": "DOM Strategy",
            "enabled": True,
            "parameters": {"symbol": "ES"},
            "auto_start": False,
        }
        created = client.post("/strategies", json=create_payload)
        assert created.status_code == 201
        strategy_payload = created.json()["strategy"]
        sid = strategy_payload["id"]
        name = strategy_payload["name"]

        entries = [
            {
                "timestamp": "2024-01-01T12:10:00Z",
                "level": "WARNING",
                "logger": "src.strategy",
                "message": "Risk evaluation summary (permitted)",
                "event": "strategy.risk.evaluated",
                "payload": {
                    "strategy_id": str(sid),
                    "strategy_name": name,
                    "risk_action": "risk_evaluate",
                    "risk_status": "permitted",
                },
                "risk_log_level": "INFO",
            },
            {
                "timestamp": "2024-01-01T12:05:00Z",
                "level": "WARNING",
                "logger": "src.strategy",
                "message": "Risk evaluation summary (blocked)",
                "event": "strategy.risk.evaluated",
                "payload": {
                    "strategy_id": str(sid),
                    "strategy_name": name,
                    "risk_action": "risk_evaluate",
                    "risk_status": "blocked",
                },
                "risk_log_level": "WARN",
            },
        ]

        with log_path.open("w", encoding="utf-8") as handle:
            for entry in entries:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")

        response = client.get(f"/strategies/{sid}/risk-logs")
        assert response.status_code == 200
        payload = response.json()
        assert payload["total"] == 2
        assert len(payload["entries"]) == 2

        permitted_entry = next(
            entry for entry in payload["entries"] if entry["status"] == "permitted"
        )
        blocked_entry = next(
            entry for entry in payload["entries"] if entry["status"] == "blocked"
        )

        assert permitted_entry["level"] == "INFO"
        assert blocked_entry["level"] == "WARN"
        context = permitted_entry.get("context") or {}
        assert "risk_log_level" not in context

    asyncio.run(runner.shutdown())
    asyncio.run(resources.metrics_scheduler.shutdown())
    asyncio.run(app.state.strategy_engine.dispose())
    try:
        shutil.rmtree(tmp_dir)
    except Exception:
        pass
