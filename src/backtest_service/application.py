"""FastAPI application factory for the backtest service."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from importlib.util import find_spec
from typing import Any, Callable, Mapping, Sequence

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from ..database.engine import AsyncEngine, create_async_engine
from ..database.engine import create_session_factory as build_session_factory
from ..database.settings import DatabaseSettings
from ..redis_client.manager import RedisClientManager
from ..redis_client.pubsub import PubSubChannel
from ..redis_client.settings import RedisSettings
from ..server.middleware import RequestIdMiddleware
from src.market_data.query import MarketDataQueryService
from src.market_data.storage import HistoricalDataProvider
from .metrics import BacktestPerformanceRepository, MetricsEngine
from .data import DataLoader
from .market import BacktestMarketManager
from .matching import OrderMatcher
from .orders import BacktestOrdersRegistry, CompositeOrdersPublisher
from .persistence import PersistenceManager
from .publisher import RedisRunStatePublisher, RunStatePublisher
from .repository import RunRepository
from .service import BacktestService
from .settings import BacktestAppSettings
from .state import RunStateMachine
from .tasks import BacktestTaskRegistry
from .routes import router, get_backtest_service_dependency
from .models import RunRecord
from src.strategy.metrics import InMemoryMetricsStore, StrategyPerformanceService
from .accounts import AccountLedgerRegistry, AccountEventPublisher
from src.strategy.repository import StrategyRepository

if find_spec("src.shared.metrics") is not None:
    from src.shared.metrics import ObservabilityMetrics, get_metrics
elif find_spec("shared.metrics") is not None:  # pragma: no cover
    from shared.metrics import ObservabilityMetrics, get_metrics
else:  # pragma: no cover - fallback when executed within the src package
    from src.shared.metrics import ObservabilityMetrics, get_metrics

LOGGER = logging.getLogger(__name__)

__all__ = ["create_app"]


def create_app(
    *,
    settings: BacktestAppSettings | None = None,
    database_settings: DatabaseSettings | None = None,
    redis_settings: RedisSettings | None = None,
    engine: AsyncEngine | None = None,
    session_factory: Callable[[], Any] | None = None,
    redis_manager: RedisClientManager | None = None,
    repository: RunRepository | None = None,
    state_machine: RunStateMachine | None = None,
    task_registry: BacktestTaskRegistry | None = None,
    state_publisher: RunStatePublisher | None = None,
    service: BacktestService | None = None,
    performance_service: StrategyPerformanceService | None = None,
    metrics_engine: MetricsEngine | None = None,
    persistence_manager: PersistenceManager | None = None,
    pubsub_channel: PubSubChannel | None = None,
    data_loader: DataLoader | None = None,
    market_manager: BacktestMarketManager | None = None,
) -> FastAPI:
    """Create and configure a FastAPI application instance."""

    resolved_settings = settings or BacktestAppSettings.from_env()
    db_settings = database_settings or resolved_settings.database
    redis_conf = redis_settings or resolved_settings.redis

    def _coerce_float(value: object, default: float = 0.0) -> float:
        try:
            return float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return default

    def _resolve_initial_cash(config: Mapping[str, object]) -> float:
        candidate = config.get("initial_cash")
        return _coerce_float(candidate, default=0.0)

    def _resolve_initial_positions(config: Mapping[str, object]) -> dict[str, tuple[float, float]]:
        raw = config.get("initial_positions") or config.get("positions")
        positions: dict[str, tuple[float, float]] = {}

        def _parse_entry(entry: object) -> tuple[float, float]:
            if isinstance(entry, Mapping):
                qty = _coerce_float(entry.get("quantity") or entry.get("qty"))
                price = _coerce_float(
                    entry.get("avg_price")
                    or entry.get("average_price")
                    or entry.get("price")
                    or entry.get("entry_price"),
                )
                return qty, price
            if isinstance(entry, (list, tuple)):
                values = list(entry)
                if not values:
                    return 0.0, 0.0
                first = values[0]
                second = values[1] if len(values) > 1 else 0.0
                return _coerce_float(first), _coerce_float(second)
            qty_value = _coerce_float(entry)
            return qty_value, 0.0

        if isinstance(raw, Mapping):
            for symbol, data in raw.items():
                symbol_name = str(symbol).strip()
                if not symbol_name:
                    continue
                quantity, price = _parse_entry(data)
                if quantity == 0.0:
                    continue
                positions[symbol_name] = (quantity, price)
        elif isinstance(raw, Sequence):
            for item in raw:
                if not isinstance(item, Mapping):
                    continue
                symbol_name = str(item.get("symbol", "")).strip()
                if not symbol_name:
                    continue
                quantity, price = _parse_entry(item)
                if quantity == 0.0:
                    continue
                positions[symbol_name] = (quantity, price)
        return positions

    def _resolve_price_from_payload(data: Mapping[str, object] | None) -> float | None:
        if not isinstance(data, Mapping):
            return None
        for key in ("close", "price", "last", "last_price", "mark_price"):
            candidate = data.get(key)
            try:
                price = float(candidate)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
            return price
        return None

    app = FastAPI(
        title="Backtest Service",
        version="0.1.0",
        docs_url=resolved_settings.docs_url,
        openapi_url=resolved_settings.openapi_url,
    )

    if engine is None:
        engine = create_async_engine(db_settings)
    if session_factory is None:
        session_factory = build_session_factory(engine)
    if repository is None:
        repository = RunRepository(session_factory, retry_policy=db_settings.retry_policy)
    if state_machine is None:
        state_machine = RunStateMachine()
    observability: ObservabilityMetrics | None = None
    if service is not None:
        observability = getattr(service, "_observability", None)
    if observability is None:
        observability = get_metrics()

    if task_registry is None:
        task_registry = BacktestTaskRegistry(observability=observability)
    elif hasattr(task_registry, "attach_observability"):
        task_registry.attach_observability(observability)

    if metrics_engine is None and service is not None:
        metrics_engine = getattr(service, "_metrics", None)
    if persistence_manager is None and service is not None:
        persistence_manager = getattr(service, "_persistence", None)

    if performance_service is None and metrics_engine is not None:
        performance_service = getattr(metrics_engine, "_service", None)

    metrics_store = None
    performance_repository = None
    if performance_service is None or metrics_engine is None:
        metrics_store = InMemoryMetricsStore()
        performance_repository = BacktestPerformanceRepository(
            session_factory, retry_policy=db_settings.retry_policy
        )
    if performance_service is None:
        if metrics_store is None or performance_repository is None:
            metrics_store = metrics_store or InMemoryMetricsStore()
            performance_repository = performance_repository or BacktestPerformanceRepository(
                session_factory, retry_policy=db_settings.retry_policy
            )
        performance_service = StrategyPerformanceService(
            metrics_store, performance_repository
        )
    if metrics_store is None and performance_service is not None:
        metrics_store = getattr(performance_service, "_store", None)
    if performance_repository is None and performance_service is not None:
        performance_repository = getattr(performance_service, "_repository", None)
    if metrics_engine is None:
        metrics_engine = MetricsEngine(performance_service)
    if persistence_manager is None:
        persistence_manager = PersistenceManager(resolved_settings.artifacts_root)

    internal_redis_manager = redis_manager
    resolved_channel = pubsub_channel
    if state_publisher is None:
        if internal_redis_manager is None:
            internal_redis_manager = RedisClientManager(redis_conf)
        if resolved_channel is None:
            resolved_channel = PubSubChannel(internal_redis_manager)
        state_publisher = RedisRunStatePublisher(
            resolved_channel, prefix=resolved_settings.redis_channel_prefix
        )
    elif resolved_channel is None and internal_redis_manager is not None:
        resolved_channel = PubSubChannel(internal_redis_manager)

    account_registry = AccountLedgerRegistry()
    publish_func = None
    if resolved_channel is not None:
        publish_func = resolved_channel.publish
    account_publisher = AccountEventPublisher(account_registry, publish_func)
    orders_registry = BacktestOrdersRegistry()

    resolved_loader = data_loader
    if resolved_loader is None:
        try:
            provider = HistoricalDataProvider()
        except Exception:  # noqa: BLE001 - optional dependency failures
            LOGGER.warning("Historical data provider unavailable", exc_info=True)
            provider = None
        if provider is not None:
            query_service = MarketDataQueryService(provider)
            resolved_loader = DataLoader(query_service)

    resolved_market_manager = market_manager
    if resolved_market_manager is None and resolved_loader is not None:
        resolved_market_manager = BacktestMarketManager(
            resolved_loader,
            redis_channel=resolved_channel,
        )

    async def run_executor(record: RunRecord) -> None:
        positions = _resolve_initial_positions(record.config)
        try:
            ledger = await account_registry.create_ledger(
                record.run_id,
                account_publisher,
                initial_cash=_resolve_initial_cash(record.config),
                positions=positions or None,
            )
        except Exception:
            LOGGER.exception(
                "Failed to initialise account ledger for run %s", record.run_id
            )
            raise

        service_ref = service
        publisher = CompositeOrdersPublisher(
            record.run_id,
            publish_func,
            service_ref,
        )
        matcher = OrderMatcher(
            session_factory,
            publisher,
        )
        await orders_registry.register(record.run_id, matcher, ledger, publisher)
        if resolved_market_manager is None:
            LOGGER.info("Market replay is not configured for run %s", record.run_id)
            return
        await resolved_market_manager.replay_run(record.run_id, record.config)

    if service is None:
        strategy_repository = StrategyRepository(session_factory, retry_policy=db_settings.retry_policy)
        service = BacktestService(
            repository,
            state_machine,
            task_registry,
            state_publisher,
            metrics_engine=metrics_engine,
            persistence_manager=persistence_manager,
            observability=observability,
            run_executor=run_executor,
            orders_registry=orders_registry,
            strategy_repository=strategy_repository,
        )
    else:
        setattr(service, "_run_executor", run_executor)
        setattr(service, "_orders_registry", orders_registry)

    if resolved_market_manager is not None:
        async def _handle_market_account_update(payload: Mapping[str, object]) -> None:
            run_id_obj = payload.get("run_id")
            if not isinstance(run_id_obj, str):
                return
            symbol = payload.get("symbol")
            data = payload.get("data") if isinstance(payload, Mapping) else None
            price = _resolve_price_from_payload(data if isinstance(data, Mapping) else None)
            if symbol and price is not None:
                await account_registry.mark_to_market(run_id_obj, {str(symbol): price})
                await orders_registry.update_price(run_id_obj, str(symbol), price)

        async def _websocket_broadcast(payload: Mapping[str, object]) -> None:
            run_id = payload.get("run_id")
            if run_id is None:
                return
            if payload.get("type") == "market_bar":
                await _handle_market_account_update(payload)
            await service.broadcast_market_event(str(run_id), payload)

        resolved_market_manager.set_websocket_broadcast(_websocket_broadcast)

    @asynccontextmanager
    async def lifespan(app_: FastAPI):
        try:
            yield
        finally:
            if internal_redis_manager is not None:
                try:
                    await internal_redis_manager.close()
                except Exception:  # pragma: no cover - defensive cleanup
                    LOGGER.exception("Failed to close Redis client manager")
            if engine is not None:
                try:
                    await engine.dispose()
                except Exception:  # pragma: no cover - defensive cleanup
                    LOGGER.exception("Failed to dispose database engine")

    app.router.lifespan_context = lifespan  # type: ignore[assignment]

    app.state.settings = resolved_settings
    app.state.database_settings = db_settings
    app.state.redis_settings = redis_conf
    app.state.db_engine = engine
    app.state.session_factory = session_factory
    app.state.redis_manager = internal_redis_manager
    app.state.run_repository = repository
    app.state.state_machine = state_machine
    app.state.task_registry = task_registry
    app.state.observability = observability
    app.state.state_publisher = state_publisher
    app.state.redis_channel = resolved_channel
    app.state.backtest_service = service
    app.state.performance_service = performance_service
    app.state.metrics_engine = metrics_engine
    app.state.metrics_store = metrics_store
    app.state.metrics_repository = performance_repository
    app.state.persistence_manager = persistence_manager
    app.state.data_loader = resolved_loader
    app.state.market_manager = resolved_market_manager
    app.state.account_registry = account_registry
    app.state.account_publisher = account_publisher
    app.state.orders_registry = orders_registry

    app.dependency_overrides[get_backtest_service_dependency] = lambda: service

    app.add_middleware(
        RequestIdMiddleware,
        header_name=resolved_settings.request_id_header,
    )
    # 启用 CORS：允许来自任意来源的跨域请求（开发环境友好）。
    # 如需收紧范围，可在后续扩展 settings 增加 allow_origins 配置。
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
        allow_credentials=False,
    )
    # AuthMiddleware removed: backtest service endpoints are now publicly accessible

    app.include_router(router)

    return app
