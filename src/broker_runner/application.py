"""FastAPI application factory for the broker runner service."""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager, suppress
from datetime import datetime
from typing import Any, Mapping

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from src.app_logging.environment import build_logging_config
from src.app_logging.setup import setup_logging
from src.broker_runner.plugin_loader import load_adapter
from src.broker_runner.settings import BrokerRunnerSettings
from src.broker_runner.stream_manager import BrokerStreamManager
from src.common.broker.dto import (
    FutureOrderRequest,
    OptionOrderRequest,
    StockOrderRequest,
    dataclass_from_payload,
    dataclass_to_payload,
    trade_update_to_payload,
)
from src.common.broker.errors import (
    BrokerCapabilityError,
    BrokerConnectionError,
    BrokerError,
    IBError,
    BrokerContractError,
)
from src.ib.exceptions import IBConnectionError, IBMarketDataError, IBOrderError
from src.common.service_config import (
    ServiceConfigMetadata,
    ServiceRedisConfig,
    ServiceRestConfig,
    build_service_metadata,
    resolve_service_base_url,
)
from src.redis_client.manager import RedisClientManager
from src.redis_client.pubsub import PubSubChannel
from src.redis_client.service_registry import ServiceRegistrar, ServiceRegistrationConfig
from src.server.docs_ui import configure_redoc_docs
from src.server.middleware import RequestIdMiddleware

LOGGER = logging.getLogger(__name__)


def create_app(settings: BrokerRunnerSettings | None = None) -> FastAPI:
    env_map = dict(os.environ)
    settings = settings or BrokerRunnerSettings.from_env(env_map)
    logging_config = build_logging_config(
        module_name="broker_runner",
        app_name=settings.app_name,
        fallback_module_name="broker_runner",
    )

    adapter = load_adapter(settings.adapter_entrypoint, settings.adapter_settings(env_map))
    redis_manager: RedisClientManager | None = None
    publisher: PubSubChannel | None = None
    stream_manager: BrokerStreamManager | None = None

    redis_settings = settings.redis_settings()
    if redis_settings is not None:
        redis_manager = RedisClientManager(redis_settings)
        publisher = PubSubChannel(redis_manager)

    async def _publish(channel_name: str, payload: Mapping[str, Any]) -> None:
        if publisher is not None:
            await publisher.publish(f"{settings.event_channel_prefix}.{channel_name}", payload)

    async def _handle_trade_update(update: Any) -> None:
        if str(getattr(update, "adapter_id", "")) != adapter.adapter_id:
            LOGGER.error(
                "Rejected trade update with mismatched adapter identity",
                extra={
                    "broker.active_adapter_id": adapter.adapter_id,
                    "broker.update_adapter_id": getattr(update, "adapter_id", None),
                },
            )
            raise BrokerContractError("trade update adapter_id does not match active adapter")
        await _publish("trade_updates", trade_update_to_payload(update))

    def _validated_order_payload(result: Any) -> dict[str, Any]:
        if str(getattr(result, "adapter_id", "")) != adapter.adapter_id:
            raise BrokerContractError("order result adapter_id does not match active adapter")
        return dataclass_to_payload(result)

    def _validated_trade_payloads(results: list[Any]) -> list[dict[str, Any]]:
        payloads: list[dict[str, Any]] = []
        for result in results:
            if str(getattr(result, "adapter_id", "")) != adapter.adapter_id:
                raise BrokerContractError(
                    "trade update adapter_id does not match active adapter"
                )
            payloads.append(trade_update_to_payload(result))
        return payloads

    async def _handle_positions(positions: list[Any]) -> None:
        await _publish("position_snapshots", {"positions": dataclass_to_payload(positions)})

    async def _handle_account_summary(summary: list[Any]) -> None:
        await _publish("account_summaries", {"summary": dataclass_to_payload(summary)})

    def _handle_connection(state: str, payload: Mapping[str, Any]) -> None:
        asyncio.create_task(
            _publish(
                "connection_state",
                {"state": state, "payload": dataclass_to_payload(dict(payload))},
            )
        )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logger_handle = setup_logging(logging_config)
        app.state.logger = logger_handle
        registrar: ServiceRegistrar | None = None
        nonlocal stream_manager
        if redis_manager is not None:
            await redis_manager.init_pool()
            if settings.service_registry_enabled:
                registration = ServiceRegistrationConfig(
                    name=settings.service_registry_name,
                    registry_key=settings.service_registry_key,
                    url=settings.service_registry_url,
                    scheme=settings.service_registry_scheme,
                    host=settings.service_registry_host,
                    port=settings.service_registry_port,
                    heartbeat_interval=settings.service_registry_heartbeat,
                    metadata=_registration_metadata(settings),
                )
                registrar = ServiceRegistrar(
                    redis_manager,
                    registration,
                    retry_attempts=settings.service_registry_registration_attempts,
                )
                await registrar.start()
        adapter.set_trade_update_handler(_handle_trade_update)
        adapter.set_position_update_handler(_handle_positions)
        account_setter = getattr(adapter, "set_account_update_handler", None)
        if callable(account_setter):
            account_setter(_handle_account_summary)
        adapter.add_connection_listener(_handle_connection)
        stream_manager = BrokerStreamManager(
            adapter_id=adapter.adapter_id,
            channel_prefix=settings.event_channel_prefix,
            publisher=publisher,
        )
        app.state.adapter = adapter
        app.state.stream_manager = stream_manager
        # A broker gateway can be temporarily unavailable at process start.
        # Keep the HTTP service alive so health checks and callers can receive
        # an explicit connection error instead of a restart loop or 500.
        adapter_start_task = asyncio.create_task(
            adapter.start(), name="broker-runner.adapter-start"
        )
        app.state.adapter_start_task = adapter_start_task

        def _log_adapter_start_failure(task: asyncio.Task[Any]) -> None:
            if task.cancelled():
                return
            error = task.exception()
            if error is not None:
                LOGGER.error(
                    "Broker adapter startup failed",
                    exc_info=(type(error), error, error.__traceback__),
                )

        adapter_start_task.add_done_callback(_log_adapter_start_failure)
        try:
            yield
        finally:
            if stream_manager is not None:
                await stream_manager.stop_all()
            adapter.remove_connection_listener(_handle_connection)
            adapter.set_trade_update_handler(None)
            adapter.set_position_update_handler(None)
            account_setter = getattr(adapter, "set_account_update_handler", None)
            if callable(account_setter):
                account_setter(None)
            adapter_start_task.cancel()
            with suppress(asyncio.CancelledError):
                await adapter_start_task
            await adapter.close()
            if registrar is not None:
                await registrar.stop()
            if redis_manager is not None:
                await redis_manager.close()

    app = FastAPI(
        title=settings.app_name,
        version=settings.version,
        debug=settings.debug,
        docs_url=settings.docs_url,
        redoc_url=settings.redoc_url,
        openapi_url=settings.openapi_url,
        lifespan=lifespan,
    )
    configure_redoc_docs(
        app,
        docs_url=settings.redoc_url,
        openapi_url=settings.openapi_url,
        title=settings.app_name,
    )
    app.add_middleware(RequestIdMiddleware)

    @app.exception_handler(BrokerError)
    async def _broker_error_handler(_request: Request, exc: BrokerError):
        if isinstance(exc, BrokerConnectionError):
            status_code = 503
        elif isinstance(exc, BrokerCapabilityError):
            status_code = 409
        else:
            status_code = 400
        return JSONResponse(status_code=status_code, content=exc.to_payload())

    @app.exception_handler(IBError)
    async def _ib_error_handler(_request: Request, exc: IBError):
        """Expose expected IB adapter failures as actionable HTTP responses.

        The IB client deliberately raises its own compatibility exceptions.  If
        they escape the adapter unchanged, FastAPI treats routine gateway
        disconnects and market-data timeouts as unhandled exceptions (500).
        """
        if isinstance(exc, IBConnectionError):
            status_code = 503
            code = "broker_connection_error"
        elif isinstance(exc, IBMarketDataError):
            status_code = 503
            code = "broker_market_data_error"
        elif isinstance(exc, IBOrderError):
            status_code = 422
            code = "broker_order_error"
        else:
            status_code = 502
            code = "broker_adapter_error"
        return JSONResponse(
            status_code=status_code,
            content={"code": code, "message": str(exc), "details": {}},
        )

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {"status": "ok", "service": "broker-runner"}

    @app.get("/readyz")
    async def readyz() -> dict[str, Any]:
        state = adapter.connection_state_snapshot()
        return {"status": "ready", "connection": dataclass_to_payload(state)}

    @app.get("/broker/manifest")
    async def manifest() -> dict[str, Any]:
        return dataclass_to_payload(adapter.manifest())

    @app.get("/broker/capabilities")
    async def capabilities() -> dict[str, Any]:
        return dataclass_to_payload(adapter.capabilities())

    @app.get("/broker/connection")
    async def connection() -> dict[str, Any]:
        return dataclass_to_payload(adapter.connection_state_snapshot())

    @app.post("/broker/connect")
    async def connect() -> dict[str, Any]:
        await adapter.connect()
        return dataclass_to_payload(adapter.connection_state_snapshot())

    @app.post("/broker/disconnect")
    async def disconnect(payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        await adapter.disconnect(reason=(payload or {}).get("reason"))
        return dataclass_to_payload(adapter.connection_state_snapshot())

    @app.post("/broker/reconnect")
    async def reconnect(payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        await adapter.reconnect(reason=(payload or {}).get("reason"))
        return dataclass_to_payload(adapter.connection_state_snapshot())

    @app.get("/broker/account/summary")
    async def account_summary(account: str | None = None) -> list[dict[str, Any]]:
        return dataclass_to_payload(await adapter.get_account_summary(account))

    @app.get("/broker/account/pnl")
    async def account_pnl(
        account: str | None = None,
        model_code: str | None = None,
        timeout: float = 5.0,
    ) -> dict[str, Any] | None:
        return await adapter.get_account_pnl(account, model_code=model_code, timeout=timeout)

    @app.get("/broker/account/positions")
    async def positions() -> list[dict[str, Any]]:
        return dataclass_to_payload(await adapter.get_positions())

    @app.post("/broker/orders/stock")
    async def stock_order(payload: Mapping[str, Any]) -> dict[str, Any]:
        request = dataclass_from_payload(StockOrderRequest, payload)
        return _validated_order_payload(await adapter.place_stock_order(request))

    @app.post("/broker/orders/future")
    async def future_order(payload: Mapping[str, Any]) -> dict[str, Any]:
        request = dataclass_from_payload(FutureOrderRequest, payload)
        return _validated_order_payload(await adapter.place_future_order(request))

    @app.post("/broker/orders/option")
    async def option_order(payload: Mapping[str, Any]) -> dict[str, Any]:
        request = dataclass_from_payload(OptionOrderRequest, payload)
        return _validated_order_payload(await adapter.place_option_order(request))

    @app.post("/broker/orders/{order_id}/cancel")
    async def cancel_order(order_id: str) -> dict[str, Any]:
        await adapter.cancel_order(order_id)
        return {"status": "ok"}

    @app.get("/broker/orders/open")
    async def open_orders() -> list[dict[str, Any]]:
        return _validated_trade_payloads(await adapter.request_open_orders())

    @app.get("/broker/orders/executions")
    async def executions(since: str | None = None) -> list[dict[str, Any]]:
        return _validated_trade_payloads(await adapter.request_executions(since))

    @app.get("/broker/orders/completed")
    async def completed_orders() -> list[dict[str, Any]]:
        return _validated_trade_payloads(await adapter.request_completed_orders())

    @app.post("/broker/contracts/qualify")
    async def qualify_contract(payload: Mapping[str, Any]) -> dict[str, Any]:
        return await adapter.qualify_contract(payload)

    @app.post("/broker/contracts/details")
    async def contract_details(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
        return await adapter.request_contract_details(payload)

    @app.get("/broker/scanner/parameters")
    async def scanner_parameters() -> dict[str, Any]:
        return {"xml": await adapter.request_scanner_parameters()}

    @app.post("/broker/scanner/data")
    async def scanner_data(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
        return await adapter.request_scanner_data(
            payload.get("payload", payload),
            tag_filters=payload.get("tag_filters"),
            stream_seconds=payload.get("stream_seconds"),
        )

    @app.post("/broker/market/snapshot")
    async def market_snapshot(payload: Mapping[str, Any]) -> dict[str, Any]:
        return await adapter.request_market_snapshot(
            payload.get("contract", payload),
            generic_tick_list=str(payload.get("generic_tick_list") or ""),
            snapshot_timeout=payload.get("snapshot_timeout"),
        )

    @app.post("/broker/market/historical-bars")
    async def historical_bars(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
        return dataclass_to_payload(await adapter.get_historical_data(**_market_kwargs(payload)))

    @app.post("/broker/market/historical-ticks")
    async def historical_ticks(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
        return dataclass_to_payload(await adapter.get_historical_ticks(**_market_kwargs(payload)))

    @app.post("/broker/streams/historical-bars")
    async def historical_bar_stream(payload: Mapping[str, Any]) -> dict[str, Any]:
        manager = _stream_manager(app)
        market_kwargs = _market_kwargs(payload)

        async def stream_factory() -> Any:
            return await adapter.stream_historical_bars(**market_kwargs)

        stream = await stream_factory()
        handle = await manager.start_stream(
            "historical_bars",
            stream,
            req_id=getattr(stream, "req_id", None),
            retry_factory=stream_factory,
        )
        return dataclass_to_payload(handle)

    @app.post("/broker/streams/realtime-price")
    async def realtime_price_stream(payload: Mapping[str, Any]) -> dict[str, Any]:
        manager = _stream_manager(app)
        contract = payload.get("contract", payload)
        snapshot = bool(payload.get("snapshot", False))

        async def stream_factory() -> Any:
            return await adapter.stream_real_time_price(contract, snapshot=snapshot)

        stream = await stream_factory()
        handle = await manager.start_stream(
            "realtime_price",
            stream,
            req_id=getattr(stream, "req_id", None),
            retry_factory=stream_factory,
        )
        return dataclass_to_payload(handle)

    @app.post("/broker/streams/tick-by-tick")
    async def tick_by_tick_stream(payload: Mapping[str, Any]) -> dict[str, Any]:
        manager = _stream_manager(app)
        contract = payload.get("contract", payload)
        tick_type = str(payload.get("tick_type") or "BidAsk")
        number_of_ticks = int(payload.get("number_of_ticks") or 0)
        ignore_size = bool(payload.get("ignore_size", False))

        async def stream_factory() -> Any:
            return await adapter.stream_tick_by_tick_data(
                contract,
                tick_type=tick_type,
                number_of_ticks=number_of_ticks,
                ignore_size=ignore_size,
            )

        stream = await stream_factory()
        handle = await manager.start_stream(
            "tick_by_tick",
            stream,
            req_id=getattr(stream, "req_id", None),
            retry_factory=stream_factory,
        )
        return dataclass_to_payload(handle)

    @app.post("/broker/streams/dom")
    async def dom_stream(payload: Mapping[str, Any]) -> dict[str, Any]:
        stream = await adapter.stream_market_depth(
            payload.get("contract", payload),
            depth=payload.get("depth"),
        )
        manager = _stream_manager(app)
        handle = await manager.start_stream("dom", stream, req_id=getattr(stream, "req_id", None))
        return dataclass_to_payload(handle)

    @app.delete("/broker/streams/{stream_id}")
    async def stop_stream(stream_id: str) -> dict[str, Any]:
        stopped = await _stream_manager(app).stop_stream(stream_id)
        return {"stopped": stopped}

    return app


def _stream_manager(app: FastAPI) -> BrokerStreamManager:
    manager = getattr(app.state, "stream_manager", None)
    if manager is None:
        raise HTTPException(status_code=503, detail="stream manager is not ready")
    return manager


def _market_kwargs(payload: Mapping[str, Any]) -> dict[str, Any]:
    kwargs = dict(payload)
    kwargs["contract"] = payload.get("contract", payload)
    return kwargs


def _registration_metadata(settings: BrokerRunnerSettings) -> dict[str, Any]:
    rest_config = ServiceRestConfig(
        base_url=resolve_service_base_url(
            settings.service_registry_url,
            settings.service_registry_scheme,
            settings.service_registry_host,
            settings.service_registry_port,
        )
    )
    redis_config = ServiceRedisConfig(
        channel_prefix=settings.event_channel_prefix,
        channels={
            "trade_updates": f"{settings.event_channel_prefix}.trade_updates",
            "account_summaries": f"{settings.event_channel_prefix}.account_summaries",
            "position_snapshots": f"{settings.event_channel_prefix}.position_snapshots",
            "connection_state": f"{settings.event_channel_prefix}.connection_state",
        },
        channel_patterns={"streams": f"{settings.event_channel_prefix}.stream.*"},
    )
    extra: dict[str, Any] = {}
    if settings.service_registry_restart_mode:
        extra["restart_mode"] = settings.service_registry_restart_mode
    if settings.service_registry_docker_container:
        extra["docker_container"] = settings.service_registry_docker_container
    if settings.service_registry_docker_host:
        extra["docker_host"] = settings.service_registry_docker_host
    return build_service_metadata(
        version=settings.version,
        docs_url=settings.docs_url,
        openapi_url=settings.openapi_url,
        config=ServiceConfigMetadata(rest=rest_config, redis=redis_config),
        extra_metadata=extra or None,
    )
