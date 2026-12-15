"""FastAPI application factory for the broker runner service."""

from __future__ import annotations

import asyncio
import logging
import math
import os
from contextlib import asynccontextmanager, suppress
from datetime import datetime
from time import time
from typing import Any, Awaitable, Callable, Literal, Mapping
from uuid import uuid4

from algo_trader_broker_sdk.submission_gate import FUTURE_PRE_SEND_SECONDS, FUTURE_SEND_DEADLINE_PARAM
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import AliasChoices, AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from ati_shared_sdk.app_logging.environment import build_logging_config
from ati_shared_sdk.app_logging.setup import setup_logging
from src.broker_adapters.profile_management import deployment_profile_settings, execution_mode_environment, validate_mode_activation
from src.broker_runner.plugin_loader import load_adapter
from src.broker_runner.active_selection import RedisActiveAdapterSelectionStore
from src.broker_runner.profile_models import AdapterProfileError
from src.broker_runner.profile_registry import AdapterProfileRegistry
from src.broker_runner.settings import BrokerRunnerSettings
from src.broker_runner.stream_manager import BrokerStreamManager
from src.broker_runner.account_repository import BrokerAccountRepository
from src.broker_runner.account_binding_recovery import recover_account_binding
from src.broker_runner.account_service import (
    BrokerAccountManagementError,
    BrokerAccountProfileService,
)
from src.broker_runner.database_registry import DatabaseProfileAdapterFactory
from src.broker_runner.fund_collector import InactiveProfileFundCollector
from src.broker_runner.account_routes import router as broker_account_admin_router
from src.broker_runner.options_routes import router as broker_options_router
from src.broker_runner.admission_control import RunnerAdmissionControl, ordinary_entry
from src.broker_runner.ordinary_context import OrdinaryAccountAuthority
from src.broker_runner.options_stream_routes import router as option_stream_router
from src.broker_runner.options_bar_stream_routes import router as option_bar_stream_router, capability_router as option_bar_capability_router
from src.broker_runner.option_underlying_routes import router as option_underlying_router
from src.broker_runner.options_context import RunnerOptionContext
from src.broker_runner.options_calendar_rules import BrokerCalendarRules
from src.broker_runner.options_lifecycle import OptionLifecycleArchive
from src.broker_runner.underlying_reference_store import UnderlyingReferenceStore
from src.broker_runner.options_normalization import RunnerOptionNormalizer
from src.broker_runner.options_activity_worker import RunnerOptionActivityWorker
from src.broker_runner.options_context_repository import OptionContextRepository
from src.broker_runner.options_journal import RunnerOptionJournal
from src.broker_runner.dispatch_routes import router as broker_dispatch_router
from src.broker_runner.stock_dispatch import GuardedStockDispatch, StockDispatchRepository
from src.broker_runner.stock_control import GuardedStockControl, StockControlRepository
from src.broker_runner.option_dispatch import GuardedOptionDispatch, OptionDispatchRepository
from src.broker_runner.option_dispatch_routes import router as option_dispatch_router
from ati_shared_sdk.common.options.dispatch_client import OrdersDispatchClient, RiskDispatchClient
from ati_shared_sdk.common.service_clients import DiscoveredServiceClientBootstrap, DiscoveredServiceClientSpec, stop_discovered_service_clients
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.http_errors import option_error_response
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
from ati_shared_sdk.common.broker_switch.gate import BrokerSwitchGateError, BrokerSwitchGateReader
from ati_shared_sdk.database import DatabaseSettings, create_async_engine, create_session_factory
from ati_shared_sdk.common.broker.dto import (
    AccountSummaryItem,
    BrokerHistoricalNewsRequest,
    FutureOrderRequest,
    OptionOrderRequest,
    ScreenerDiscoveryRequest,
    StockOrderRequest,
    dataclass_from_payload,
    dataclass_to_payload,
    trade_update_to_payload,
)
from ati_shared_sdk.common.broker.errors import (
    BrokerCapabilityError,
    BrokerConnectionError,
    BrokerError,
    BrokerOrderError,
    IBError,
    BrokerContractError,
)
from ati_shared_sdk.common.schemas import (
    BrokerOrderRequestV2,
    BrokerOrderUpdateV2,
    FundingLedgerEntryV1,
    MarketDataObjectEnvelopeV1,
    PerpetualPositionRiskV1,
)
from ati_shared_sdk.common.broker.errors import IBConnectionError, IBMarketDataError, IBOrderError
from ati_shared_sdk.common.service_config import (
    ServiceConfigMetadata,
    ServiceRedisConfig,
    ServiceRestConfig,
    build_service_metadata,
    resolve_service_base_url,
)
from ati_shared_sdk.redis_client.manager import RedisClientManager
from ati_shared_sdk.redis_client.pubsub import PubSubChannel
from ati_shared_sdk.redis_client.service_registry import ServiceRegistrar, ServiceRegistrationConfig
from ati_shared_sdk.common.broker_switch import BrokerSwitchStore, BrokerSwitchStoreError
from ati_shared_sdk.common.docs_ui import configure_redoc_docs
from ati_shared_sdk.common.request_id_middleware import RequestIdMiddleware

LOGGER = logging.getLogger(__name__)


def _contains_authoritative_equity(summary: list[Any]) -> bool:
    """Return whether an account callback can form a valid fund snapshot."""

    return any(
        str(getattr(item, "tag", "") or "").strip().lower()
        in {"netliquidation", "equity"}
        for item in summary
    )


async def _start_adapter_with_recovery(
    adapter: Any,
    *,
    initial_delay: float = 1.0,
    max_delay: float = 30.0,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Retry transient adapter startup failures without hiding diagnostics."""

    delay = max(0.01, float(initial_delay))
    attempt = 0
    while True:
        try:
            await adapter.start()
            return
        except asyncio.CancelledError:
            raise
        except (BrokerConnectionError, IBConnectionError, asyncio.TimeoutError) as exc:
            attempt += 1
            LOGGER.warning(
                "Broker adapter startup failed transiently; retrying",
                extra={
                    "event": "broker.adapter.startup_retry",
                    "broker.adapter_id": str(
                        getattr(adapter, "adapter_id", "unknown")
                    ),
                    "broker.error_code": str(
                        getattr(exc, "code", "broker_connection_error")
                    ),
                    "broker.error_type": type(exc).__name__,
                    "broker.retry_attempt": attempt,
                    "broker.retry_delay_seconds": delay,
                },
                exc_info=True,
            )
            await sleep(delay)
            delay = min(max(delay * 2.0, delay), max_delay)


class _ScreenerDiscoveryBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    source_key: str = Field(validation_alias=AliasChoices("source_key", "sourceKey"))
    instrument: str
    location_code: str = Field(validation_alias=AliasChoices("location_code", "locationCode"))
    max_rows: int = Field(
        default=50,
        ge=1,
        le=500,
        validation_alias=AliasChoices("max_rows", "maxRows"),
    )
    parameters: dict[str, Any] = Field(default_factory=dict)


class _ScannerStreamBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    owner_id: str = Field(validation_alias=AliasChoices("owner_id", "ownerId"))
    heartbeat_timeout_seconds: float = Field(
        default=90.0,
        gt=0,
        le=3600,
        validation_alias=AliasChoices(
            "heartbeat_timeout_seconds",
            "heartbeatTimeoutSeconds",
        ),
    )
    request: _ScreenerDiscoveryBody


class _StreamHeartbeatBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    owner_id: str = Field(validation_alias=AliasChoices("owner_id", "ownerId"))


class _LastStreamReplayBody(_StreamHeartbeatBody):
    first: int = Field(gt=0)
    last: int = Field(gt=0)


class _HistoricalNewsBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    contract_id: int = Field(validation_alias=AliasChoices("contract_id", "contractId"))
    provider_codes: list[str] = Field(
        validation_alias=AliasChoices("provider_codes", "providerCodes")
    )
    start_at: datetime = Field(validation_alias=AliasChoices("start_at", "startAt"))
    end_at: datetime = Field(validation_alias=AliasChoices("end_at", "endAt"))
    limit: int = Field(default=100, ge=1, le=1000)


class _FundamentalReportBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    contract: dict[str, Any]
    report_type: str = Field(validation_alias=AliasChoices("report_type", "reportType"))


def _execution_mode_from_manifest(manifest: Mapping[str, Any]) -> str | None:
    capabilities = manifest.get("capabilities")
    native = capabilities.get("native") if isinstance(capabilities, Mapping) else None
    value = native.get("executionMode") if isinstance(native, Mapping) else None
    normalized = str(value or "").strip()
    return normalized or None


class ExecutionPreparation(BaseModel):
    model_config = ConfigDict(extra='forbid')
    contract: dict[str, Any]
    instrument_id: str
    side: str
    position_effect: str
    preferences: dict[str, Any] | None = None
    explicit_entry_type: Literal["MKT", "LMT"] | None = None
    explicit_limit_price: float | None = Field(default=None, gt=0, allow_inf_nan=False)


def create_app(settings: BrokerRunnerSettings | None = None) -> FastAPI:
    env_map = dict(os.environ)
    settings = settings or BrokerRunnerSettings.from_env(env_map)
    logging_config = build_logging_config(
        module_name="broker_runner",
        app_name=settings.app_name,
        fallback_module_name="broker_runner",
    )

    profile_registry: AdapterProfileRegistry | None = None
    adapter: Any | None = None
    redis_manager: RedisClientManager | None = None
    publisher: PubSubChannel | None = None
    stream_manager: BrokerStreamManager | None = None
    database_engine: Any | None = None
    broker_account_profile_service: BrokerAccountProfileService | None = None
    database_adapter_factory: DatabaseProfileAdapterFactory | None = None
    fund_collector: InactiveProfileFundCollector | None = None
    fund_collector_task: asyncio.Task[Any] | None = None
    account_binding_lock = asyncio.Lock()
    account_observation_task: asyncio.Task[Any] | None = None

    def _active_adapter() -> Any:
        if adapter is None:
            raise HTTPException(status_code=503, detail="Broker adapter is not initialized")
        return adapter

    def _active_target_identity() -> dict[str, str]:
        active = _active_adapter()
        capabilities = active.capabilities()
        native = getattr(capabilities, "native", None)
        if not isinstance(native, Mapping):
            return {}
        execution_targets = native.get("executionTargets")
        if isinstance(execution_targets, Mapping) and len(execution_targets) > 1:
            # A multi-target adapter must preserve the target carried by each
            # event; injecting the legacy Spot default would cross-wire domains.
            return {}
        identity: dict[str, str] = {}
        for source, target in (
            ("executionTargetId", "executionTargetId"),
            ("marketDataTargetId", "marketDataTargetId"),
        ):
            value = str(native.get(source) or "").strip()
            if value:
                identity[target] = value
        return identity

    def _execution_target_for_asset_class(asset_class: str) -> str | None:
        capabilities = _active_adapter().capabilities()
        native = getattr(capabilities, "native", None)
        targets = native.get("executionTargets") if isinstance(native, Mapping) else None
        value = targets.get(asset_class) if isinstance(targets, Mapping) else None
        normalized = str(value or "").strip()
        return normalized or None

    redis_settings = settings.redis_settings()
    if redis_settings is not None:
        redis_manager = RedisClientManager(redis_settings)
        publisher = PubSubChannel(redis_manager)

    async def _publish(channel_name: str, payload: Mapping[str, Any]) -> None:
        if publisher is not None:
            event_payload = dict(payload)
            event_payload.setdefault("adapterId", _active_adapter().adapter_id)
            capabilities = _active_adapter().capabilities()
            native = getattr(capabilities, "native", None)
            execution_targets = (
                native.get("executionTargets") if isinstance(native, Mapping) else None
            )
            has_multiple_targets = (
                isinstance(execution_targets, Mapping)
                and len({str(value) for value in execution_targets.values() if value}) > 1
            )
            if not has_multiple_targets:
                for key, value in _active_target_identity().items():
                    event_payload.setdefault(key, value)
            await publisher.publish(
                f"{settings.event_channel_prefix}.{channel_name}", event_payload
            )
            journal = getattr(app.state,'option_journal',None)
            signals = getattr(journal,'signals',None)
            if channel_name == 'connection_state' and signals is not None:
                signals.notify('runner.connection')

    def _targeted_trade_payload(update: Any) -> dict[str, Any]:
        payload = trade_update_to_payload(update)
        metadata = payload.get("adapter_metadata")
        extensions = (
            metadata.get("extensions") if isinstance(metadata, Mapping) else None
        )
        target = (
            str(extensions.get("executionTargetId") or "").strip()
            if isinstance(extensions, Mapping)
            else ""
        )
        if target:
            payload["executionTargetId"] = target
        return payload

    async def _handle_trade_update(update: Any) -> None:
        active = _active_adapter()
        if str(getattr(update, "adapter_id", "")) != active.adapter_id:
            LOGGER.error(
                "Rejected trade update with mismatched adapter identity",
                extra={
                    "broker.active_adapter_id": active.adapter_id,
                    "broker.update_adapter_id": getattr(update, "adapter_id", None),
                },
            )
            raise BrokerContractError("trade update adapter_id does not match active adapter")
        from .trade_update_journal import record_and_publish_trade_update
        await record_and_publish_trade_update(_targeted_trade_payload(update),
            getattr(app.state, "trade_update_journal", None), _publish)

    def _validated_order_payload(result: Any) -> dict[str, Any]:
        active = _active_adapter()
        if str(getattr(result, "adapter_id", "")) != active.adapter_id:
            raise BrokerContractError("order result adapter_id does not match active adapter")
        return dataclass_to_payload(result)

    def _validated_trade_payloads(results: list[Any]) -> list[dict[str, Any]]:
        active = _active_adapter()
        payloads: list[dict[str, Any]] = []
        for result in results:
            if str(getattr(result, "adapter_id", "")) != active.adapter_id:
                raise BrokerContractError(
                    "trade update adapter_id does not match active adapter"
                )
            payloads.append(_targeted_trade_payload(result))
        return payloads

    def _v2_payload(model: Any) -> dict[str, Any]:
        return model.model_dump(by_alias=True, mode="json")

    def _v2_method(name: str) -> Callable[..., Any]:
        method = getattr(_active_adapter(), name, None)
        if not callable(method):
            raise BrokerCapabilityError(
                f"The active adapter does not implement {name}",
                details={"adapter_id": _active_adapter().adapter_id, "operation": name},
            )
        return method

    def _parse_v2(model: type[Any], payload: Mapping[str, Any]) -> Any:
        try:
            return model.model_validate(payload)
        except (ValidationError, ValueError) as exc:
            raise HTTPException(
                status_code=422,
                detail={"code": "broker_v2_contract_invalid", "message": str(exc)},
            ) from exc

    async def _handle_positions(positions: list[Any]) -> None:
        asset_classes = {
            (
                "CRYPTO_PERPETUAL"
                if str(getattr(item, "sec_type", "") or "").strip().upper()
                == "CRYPTO_PERPETUAL"
                else "CRYPTO_SPOT"
            )
            for item in positions
        }
        target = (
            _execution_target_for_asset_class(next(iter(asset_classes)))
            if len(asset_classes) == 1
            else None
        )
        await _publish(
            "position_snapshots",
            {
                "positions": dataclass_to_payload(positions),
                **({"executionTargetId": target} if target else {}),
            },
        )

    async def _refresh_active_account_binding() -> None:
        """Reload the binding at startup/rebind, never on every callback."""
        if broker_account_profile_service is None:
            return
        async with account_binding_lock:
            previous_binding = getattr(app.state, "active_account_binding", None)
            # A failed reload must leave an unavailable identity.
            app.state.active_account_binding = None
            app.state.active_broker_account_id = ""
            app.state.registered_account_bindings = {}
            profile_id = str(getattr(app.state, "active_profile_id", "") or "")
            try:
                profile = await broker_account_profile_service.repository.get_profile(profile_id)
                if profile is None or profile.adapter_type != _active_adapter().adapter_id:
                    return
                accounts = await broker_account_profile_service.repository.list_profile_accounts(profile.id)
                app.state.registered_account_bindings = {
                    str(item["broker_account_ref"]): str(item["id"])
                    for item in accounts if item.get("broker_account_ref")
                    and not item.get("deleted_at") and str(item.get("profile_id")) == profile.id
                }
                account_id = str(profile.current_broker_account_id or "")
                account = (
                    await broker_account_profile_service.repository.account_view(account_id)
                    if account_id else None
                )
            except Exception as exc:  # noqa: BLE001 - identity metadata is auxiliary
                LOGGER.warning(
                    "Broker account binding lookup unavailable; retaining raw account data",
                    extra={
                        "event": "broker.account.identity_lookup_failed",
                        "broker.error_type": type(exc).__name__,
                    },
                )
                return
            account_ref = (account or {}).get("broker_account_ref")
            if (
                not isinstance(account_ref, str) or not account_ref or account_ref != account_ref.strip()
                or str((account or {}).get("profile_id") or "") != profile.id
                or (account or {}).get("deleted_at") is not None
            ):
                return
            app.state.active_account_binding = (
                profile_id, profile.adapter_type, account_id, account_ref
            )
            app.state.active_broker_account_id = account_id
            if previous_binding != app.state.active_account_binding:
                # Payload is only an invalidation signal, never account data.
                try:
                    await _publish("account_binding.changed", {"event": "account_binding.changed"})
                except Exception:
                    LOGGER.exception("Unable to publish account binding invalidation")

    async def _account_summary_with_adapter_identity(
        summary: list[Any], *, requested_account: str | None = None
    ) -> list[Any]:
        active = _active_adapter()
        identity_tags = {"brokeradapterid", "brokerprofileid", "brokeraccountid", "brokeraccountidentityverified"}
        normalized = [
            item
            for item in summary
            if str(item.tag or "").strip().lower() not in identity_tags
        ]
        account_ids = sorted(
            {
                str(item.account).strip()
                for item in normalized
                if str(item.account or "").strip()
            }
        )
        broker_account_id = ""
        if broker_account_profile_service is not None:
            binding = getattr(app.state, "active_account_binding", None)
            if binding is None:
                # Bootstrap can create the first binding after this process starts.
                await _refresh_active_account_binding()
                binding = getattr(app.state, "active_account_binding", None)
            if binding is None:
                identity_error = "BROKER_ACCOUNT_IDENTITY_UNAVAILABLE"
            else:
                profile_id, adapter_type, logical_account_id, expected_account = binding
                matches_binding = (
                    profile_id == str(getattr(app.state, "active_profile_id", "") or "")
                    and adapter_type == active.adapter_id
                    and len(account_ids) == 1
                    and all(str(item.account or "").strip() for item in normalized)
                    and account_ids[0] == expected_account
                )
                broker_account_id = logical_account_id if matches_binding else ""
                identity_error = "" if matches_binding else "BROKER_ACCOUNT_IDENTITY_MISMATCH"
                # A Gateway can normally switch between registered Paper/Live
                # identities. Attribute observations to their own ledger without
                # changing the selected execution account or enabling strategies.
                if (not matches_binding and len(account_ids) == 1
                        and all(str(item.account or "").strip() for item in normalized)
                        and profile_id == str(getattr(app.state, "active_profile_id", "") or "")
                        and adapter_type == active.adapter_id):
                    observed_id = getattr(app.state, "registered_account_bindings", {}).get(account_ids[0])
                    if observed_id:
                        broker_account_id, identity_error = observed_id, ""
            if identity_error:
                LOGGER.warning(
                    "Broker logical account identity unavailable; retaining raw account data",
                    extra={
                        "event": "broker.account.identity_unavailable",
                        "broker.error_code": identity_error,
                    },
                )
        if not account_ids:
            account_ids = [str(requested_account or "")]
        normalized.extend(
            AccountSummaryItem(
                account=account_id,
                tag="BrokerAdapterId",
                value=str(active.adapter_id),
                currency="",
            )
            for account_id in account_ids
        )
        profile_id = str(getattr(app.state, "active_profile_id", "") or "")
        for account_id in account_ids:
            if profile_id:
                normalized.append(
                    AccountSummaryItem(
                        account=account_id,
                        tag="BrokerProfileId",
                        value=profile_id,
                        currency="",
                    )
                )
            if broker_account_id:
                normalized.append(
                    AccountSummaryItem(
                        account=account_id,
                        tag="BrokerAccountId",
                        value=broker_account_id,
                        currency="",
                    )
                )
        return normalized

    async def _reconcile_current_connection() -> None:
        """Observe the native connection, never switch based on a late callback."""
        try:
            active = _active_adapter()
            profile_id = str(getattr(app.state, "active_profile_id", ""))
            service = broker_account_profile_service
            profile = await service.repository.get_profile(profile_id)
            if profile is None or profile.adapter_type != active.adapter_id:
                return
            revision = profile.revision
            rows = list(await asyncio.wait_for(active.get_account_summary(None), timeout=15.0))
            if _active_adapter() is not active or str(getattr(app.state, "active_profile_id", "")) != profile_id:
                return
            account_id = await service.observe_connected_account(profile_id, rows, expected_revision=revision)
            if account_id:
                await _refresh_active_account_binding()
                await _handle_account_summary(rows)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOGGER.warning("Current broker account observation unavailable; retaining independent account history",
                           extra={"event": "broker.account.observation_unavailable", "broker.error_type": type(exc).__name__})

    async def _handle_account_summary(summary: list[Any]) -> None:
        nonlocal account_observation_task
        accounts = {
            str(item.account or "").strip()
            for item in summary
            if str(item.account or "").strip()
        }
        binding = getattr(app.state, "active_account_binding", None)
        if (broker_account_profile_service is not None
                and hasattr(broker_account_profile_service, "observe_connected_account")
                and _active_adapter().adapter_id == "ibkr_paper" and len(accounts) == 1
                and (not binding or accounts != {binding[3]})
                and (account_observation_task is None or account_observation_task.done())):
            # A callback only invalidates identity. A fresh native snapshot plus
            # profile revision CAS determines the new current account.
            account_observation_task = asyncio.create_task(_reconcile_current_connection(), name="broker-account-observation")
        target = (
            _execution_target_for_asset_class("CRYPTO_PERPETUAL")
            if accounts == {"okx-demo-perpetual"}
            else _execution_target_for_asset_class("CRYPTO_SPOT")
            if accounts == {"okx-demo"}
            else None
        )
        if (broker_account_profile_service is not None and len(accounts) == 1
                and not getattr(app.state, "active_broker_account_id", "")):
            try:
                await broker_account_profile_service.ensure_account_binding(
                    str(getattr(app.state, "active_profile_id", "")), summary
                )
                if getattr(app.state, "active_account_binding", None) is None:
                    await _refresh_active_account_binding()
            except Exception as exc:
                LOGGER.warning(
                    "Broker account registration unavailable; retaining raw account data",
                    extra={"event": "broker.account.registration_unavailable",
                           "broker.error_type": type(exc).__name__},
                )
        # Logical identity is optional metadata. Publish the actual account data
        # even when its mapping is unavailable or refers to a different account.
        account_summary = await _account_summary_with_adapter_identity(summary)
        # Fund ledger persistence remains auxiliary and follows publication.
        await _publish(
            "account_summaries",
            {
                "summary": dataclass_to_payload(account_summary),
                **({"executionTargetId": target} if target else {}),
            },
        )

        # A single-field callback cannot be normalised into a fund snapshot
        # unless it carries the authoritative equity value.  Previously every
        # IB account field attempted a write, producing hundreds of guaranteed
        # broker_account_snapshot_invalid failures per refresh and starving
        # latency-sensitive position callbacks.
        if broker_account_profile_service is not None and _contains_authoritative_equity(summary):
            try:
                await broker_account_profile_service.record_active_account_summary(
                    str(getattr(app.state, "active_profile_id", "")), summary
                )
            except Exception as exc:  # noqa: BLE001 - publishing remains compatible
                LOGGER.warning(
                    "Failed to persist active broker account fund snapshot",
                    extra={
                        "event": "broker.account.snapshot_persist_failed",
                        "broker.error_code": getattr(exc, "code", "broker_account_snapshot_failed"),
                        "broker.error_type": type(exc).__name__,
                    },
                )

    async def _handle_market_data_objects(rows: list[Mapping[str, Any]]) -> None:
        for row in rows:
            envelope = _parse_v2(MarketDataObjectEnvelopeV1, row)
            await _publish(
                "market_data_objects",
                _v2_payload(envelope),
            )

    def _handle_connection(state: str, payload: Mapping[str, Any]) -> None:
        ordinary = getattr(getattr(app.state, 'admission_control', None), 'ordinary_context', None)
        if ordinary is not None:
            ordinary.connection_notice(state, payload)
        option_context = getattr(app.state, "option_context", None)
        if option_context is not None:
            option_context.connection_notice(state, payload)
        journal = getattr(app.state, 'option_journal', None)
        if journal is not None and journal.signals is not None:
            journal.signals.notify('runner.options.journal')
            journal.signals.notify('runner.options.context')
        identity = {
            key: str(payload.get(key) or "").strip()
            for key in ("executionTargetId", "marketDataTargetId")
            if str(payload.get(key) or "").strip()
        }
        asyncio.create_task(
            _publish(
                "connection_state",
                {
                    "state": state,
                    "payload": dataclass_to_payload(dict(payload)),
                    **identity,
                },
            )
        )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logger_handle = setup_logging(logging_config)
        app.state.logger = logger_handle
        registrar: ServiceRegistrar | None = None
        nonlocal adapter, stream_manager, profile_registry
        nonlocal database_engine, broker_account_profile_service, database_adapter_factory
        nonlocal fund_collector, fund_collector_task
        active_broker_account_id = ""
        dispatch_bootstrap = dispatch_bootstrap_task = None
        option_activity_task = None
        selected_persisted_mode = None
        selected_ib_mode = None
        if redis_manager is not None:
            await redis_manager.init_pool()
        if settings.database_profile_registry_enabled:
            if redis_manager is None:
                raise AdapterProfileError(
                    "broker_active_selection_unavailable",
                    "Redis is required for database-backed active profile selection",
                )
            database_engine = create_async_engine(DatabaseSettings.from_env(env=env_map))
            from .trade_update_journal import TradeUpdateJournal
            app.state.trade_update_journal = TradeUpdateJournal(create_session_factory(database_engine))
            await app.state.trade_update_journal.ensure_schema()
            repository = BrokerAccountRepository(create_session_factory(database_engine))
            await repository.ensure_account_storage()
            database_adapter_factory = DatabaseProfileAdapterFactory(
                projectx_state_root=settings.profile_state_root,
                deployment_settings=deployment_profile_settings(settings, env_map),
                provider_env=env_map,
            )
            broker_account_profile_service = BrokerAccountProfileService(
                repository,
                adapter_factory=database_adapter_factory,
                allow_controlled=settings.controlled_profiles_enabled,
            )
            store = RedisActiveAdapterSelectionStore(
                redis_manager, settings.active_adapter_redis_key
            )
            selected = await store.read_active_profile_id()
            if selected is None:
                raise AdapterProfileError(
                    "broker_active_selection_unavailable",
                    "Database profile registry has no explicit active profile selection",
                )
            active_profile = await repository.get_profile(selected)
            if active_profile is None or not active_profile.enabled:
                raise AdapterProfileError(
                    "broker_active_selection_invalid",
                    f"Active broker profile is unavailable: {selected}",
                )
            catalog = await repository.get_adapter_type(active_profile.adapter_type)
            if catalog is None or not catalog.available:
                raise AdapterProfileError(
                    "broker_profile_plugin_unavailable",
                    f"Adapter type is not installed: {active_profile.adapter_type}",
                )
            secrets = await repository.get_profile_secrets(active_profile.id) or {}
            active_config = dict(active_profile.config)
            if active_profile.profile_id == active_profile.adapter_type == "ibkr_paper":
                from src.broker_adapters.ib_account_mode import ib_account_mode_store, ib_account_mode_config
                selected_ib_mode = await ib_account_mode_store(redis_manager, active_profile.profile_id).read_selection()
                if selected_ib_mode is not None:
                    active_config = ib_account_mode_config(active_config, selected_ib_mode, env_map)
                # The guarded writer verifies the selected account's MNQ cap, if set, at send time.
                active_config["ib_live_mnq_enabled"] = selected_ib_mode == "live"
            mode_store = BrokerSwitchStore(redis_manager)
            persisted_mode = await mode_store.read_execution_mode(active_profile.profile_id)
            if persisted_mode is not None:
                active_config["execution_mode"] = persisted_mode
                selected_persisted_mode = persisted_mode
            adapter = database_adapter_factory.load(
                active_profile.adapter_type,
                active_profile.profile_id,
                active_config,
                secrets,
            )
            active_profile_id = active_profile.profile_id
            active_broker_account_id = active_profile.current_broker_account_id
        elif not settings.profile_registry_enabled:
            adapter = load_adapter(
                settings.adapter_entrypoint,
                settings.adapter_settings(env_map),
            )
            active_profile_id = str(adapter.adapter_id)
        else:
            try:
                effective_env = dict(env_map)
                if redis_manager is not None:
                    mode_store = BrokerSwitchStore(redis_manager)
                    for profile_id in settings.enabled_adapter_ids:
                        persisted_mode = await mode_store.read_execution_mode(profile_id)
                        if persisted_mode is not None:
                            execution_mode_environment(profile_id, effective_env, persisted_mode)
                profile_registry = AdapterProfileRegistry(
                    settings.enabled_adapter_ids, effective_env
                )
                active_profile_id = str(settings.default_adapter_id or "")
                if redis_manager is not None:
                    store = RedisActiveAdapterSelectionStore(
                        redis_manager,
                        settings.active_adapter_redis_key,
                    )
                    selected = await store.read_active_profile_id()
                    if selected is not None:
                        active_profile_id = selected
                adapter = profile_registry.load(active_profile_id)
                if redis_manager is not None:
                    selected_persisted_mode = await mode_store.read_execution_mode(active_profile_id)
            except BrokerSwitchStoreError as exc:
                wrapped = AdapterProfileError(exc.code, str(exc))
                LOGGER.error(
                    "Broker execution-mode startup failed",
                    extra={
                        "event": "broker.execution_mode.startup_failed",
                        "broker.profile_error_code": exc.code,
                    },
                )
                if redis_manager is not None:
                    await redis_manager.close()
                raise wrapped from exc
            except AdapterProfileError as exc:
                LOGGER.error(
                    "Broker adapter profile startup failed",
                    extra={
                        "event": "broker.profile.startup_failed",
                        "broker.profile_error_code": exc.code,
                    },
                )
                if redis_manager is not None:
                    await redis_manager.close()
                raise
            if "BROKER_RUNNER_ADAPTER_ENTRYPOINT" in env_map:
                LOGGER.warning(
                    "BROKER_RUNNER_ADAPTER_ENTRYPOINT is ignored in profile registry mode",
                    extra={"event": "broker.profile.legacy_entrypoint_ignored"},
                )
        if selected_persisted_mode is not None and _execution_mode_from_manifest(dataclass_to_payload(adapter.manifest())) != selected_persisted_mode:
            raise AdapterProfileError("broker_execution_mode_profile_unsupported", "Native adapter did not expose its persisted execution mode.")
        app.state.active_profile_id = active_profile_id
        app.state.active_broker_account_id = active_broker_account_id
        await _refresh_active_account_binding()
        active_adapter = _active_adapter()
        if redis_manager is not None and settings.service_registry_enabled:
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
        active_adapter.set_trade_update_handler(_handle_trade_update)
        active_adapter.set_position_update_handler(_handle_positions)
        account_setter = getattr(active_adapter, "set_account_update_handler", None)
        if callable(account_setter):
            account_setter(_handle_account_summary)
        market_data_setter = getattr(
            active_adapter, "set_market_data_update_handler", None
        )
        if callable(market_data_setter):
            market_data_setter(_handle_market_data_objects)
        active_adapter.add_connection_listener(_handle_connection)
        stream_manager = BrokerStreamManager(
            adapter_id=active_adapter.adapter_id,
            channel_prefix=settings.event_channel_prefix,
            publisher=publisher,
            execution_target_id=_active_target_identity().get("executionTargetId"),
            market_data_target_id=_active_target_identity().get("marketDataTargetId"),
        )
        app.state.adapter = active_adapter
        app.state.profile_registry = profile_registry
        app.state.broker_account_profile_service = broker_account_profile_service
        app.state.stream_manager = stream_manager
        if database_engine is not None:
            app.state.option_journal = RunnerOptionJournal(create_session_factory(database_engine))
            if redis_manager is not None:
                from ati_shared_sdk.common.change_signals import ChangeSignals
                app.state.option_journal.signals = ChangeSignals(redis_manager)
                app.state.trade_update_journal.signals = app.state.option_journal.signals
                app.state.option_journal.signals.notify('runner.options.journal')
                app.state.option_journal.signals.notify('runner.options.context')
            app.state.option_lifecycle_archive = OptionLifecycleArchive(create_session_factory(database_engine))
            app.state.underlying_reference_store = UnderlyingReferenceStore(create_session_factory(database_engine))
            await app.state.underlying_reference_store.initialize()
        if database_engine is not None and broker_account_profile_service is not None:
            option_selection = RedisActiveAdapterSelectionStore(redis_manager, settings.active_adapter_redis_key)
            option_gate = BrokerSwitchGateReader(redis_manager, enabled=True)

            async def selected_option_profile():
                try:
                    return await option_selection.read_active_profile_id()
                except AdapterProfileError as exc:
                    raise OptionDomainError("EXECUTION_SELECTION_UNAVAILABLE", "Active profile selection cannot be verified.", status=503) from exc

            async def guard_option_switch():
                try:
                    await option_gate.ensure_side_effect_allowed()
                except BrokerSwitchGateError as exc:
                    status = 503 if exc.code.endswith("_unavailable") else 409
                    raise OptionDomainError("EXECUTION_SWITCH_UNAVAILABLE" if status == 503 else "EXECUTION_SWITCH_GATED",
                                            "Broker profile switch is active or cannot be verified.", status=status) from exc

            app.state.option_context = RunnerOptionContext(
                OptionContextRepository(create_session_factory(database_engine)),
                profile_service=broker_account_profile_service, active_adapter=_active_adapter,
                active_profile=lambda: app.state.active_profile_id, selected_profile=selected_option_profile,
                switch_guard=guard_option_switch, ib_account_mode=selected_ib_mode,
                journal=app.state.option_journal,
                normalizer=RunnerOptionNormalizer(app.state.option_journal),
                calendar_rules=BrokerCalendarRules.from_json(settings.options_calendar_rules_json),
            )
            dispatch = GuardedStockDispatch(StockDispatchRepository(create_session_factory(database_engine)),
                app.state.option_context, orders=None, risk=None)
            app.state.stock_dispatch_service = dispatch
            app.state.stock_control_service = GuardedStockControl(dispatch,
                StockControlRepository(create_session_factory(database_engine)), app.state.trade_update_journal)
            async def option_trading_gate(profile_id, adapter_id):
                from .trading_gate import check_option_trading_gate
                await check_option_trading_gate(redis_manager, broker_account_profile_service.repository,
                    profile_id=profile_id, adapter_id=adapter_id)

            from ati_shared_sdk.common.change_workers import notifying_sessions
            option_dispatch = GuardedOptionDispatch(OptionDispatchRepository(notifying_sessions(
                create_session_factory(database_engine), app.state.option_journal.signals)),
                app.state.option_context, trading_gate=option_trading_gate)
            app.state.option_dispatch_service = option_dispatch
            app.state.option_activity_worker = RunnerOptionActivityWorker(
                app.state.option_context, app.state.option_journal)
            option_activity_task = asyncio.create_task(app.state.option_activity_worker.run(),
                name="broker-runner.option-activities")
            token = app.state.options_service_auth.outbound_token("broker-runner")
            if token:
                def bind_dispatch_clients(_discovery, clients, _resolvers):
                    dispatch.orders = clients.get("dispatch_orders_client")
                    option_dispatch.orders = clients.get("dispatch_orders_client")
                    dispatch.risk = clients.get("dispatch_risk_client")
                dispatch_bootstrap = DiscoveredServiceClientBootstrap(redis_manager=redis_manager, app_state=app.state,
                    registry_key=settings.service_registry_key, on_update=bind_dispatch_clients,
                    specs=(
                        DiscoveredServiceClientSpec(service_name=env_map.get("ORDERS_SERVICE_NAME", "orders"), state_attr="dispatch_orders_client",
                            factory=lambda resolver: OrdersDispatchClient("", service_token=token, base_url_resolver=resolver.endpoint.resolve),
                            metadata_keys=("orders_base_url", "rest_base_url", "api_url", "url")),
                        DiscoveredServiceClientSpec(service_name=env_map.get("RISK_SERVICE_NAME", "risk"), state_attr="dispatch_risk_client",
                            factory=lambda resolver: RiskDispatchClient("", service_token=token, base_url_resolver=resolver.endpoint.resolve),
                            metadata_keys=("risk_base_url", "rest_base_url", "api_url", "url")),
                    ))
                await dispatch_bootstrap.ensure_once()
                dispatch_bootstrap_task = asyncio.create_task(dispatch_bootstrap.run_forever(), name="broker-runner.dispatch-authorities")
        # A broker gateway can be temporarily unavailable at process start.
        # Keep the HTTP service alive so health checks and callers can receive
        # an explicit connection error instead of a restart loop or 500.
        if database_engine is not None:
            app.state.admission_control = RunnerAdmissionControl(app.state.option_context,
                sessions=create_session_factory(database_engine),
                ordinary_context=OrdinaryAccountAuthority(app.state.option_context, ib_account_mode=selected_ib_mode),
                trading_gate=_check_trading_gate,
                redis_manager=redis_manager)
        adapter_start_task = asyncio.create_task(
            _start_adapter_with_recovery(active_adapter),
            name="broker-runner.adapter-start",
        )
        app.state.adapter_start_task = adapter_start_task
        account_binding_task = None
        if broker_account_profile_service is not None:
            async def recovered_account_snapshot(rows):
                await _refresh_active_account_binding()
                await _handle_account_summary(rows)

            account_binding_task = asyncio.create_task(
                recover_account_binding(
                    broker_account_profile_service, startup=adapter_start_task,
                    active_adapter=_active_adapter,
                    active_profile=lambda: app.state.active_profile_id,
                    binding_available=lambda: app.state.active_account_binding is not None,
                    recovered=recovered_account_snapshot,
                ),
                name="broker-runner.account-binding-recovery",
            )
        app.state.account_binding_recovery_task = account_binding_task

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
        if (
            broker_account_profile_service is not None
            and settings.inactive_profile_fund_collection_enabled
        ):
            fund_collector = InactiveProfileFundCollector(
                broker_account_profile_service,
                active_profile_id=active_profile_id,
                signals=getattr(app.state.option_journal, 'signals', None),
            )
            fund_collector_task = asyncio.create_task(
                fund_collector.run(), name="broker-runner.inactive-fund-collector"
            )
        try:
            yield
        finally:
            if account_observation_task is not None:
                account_observation_task.cancel()
                with suppress(asyncio.CancelledError):
                    await account_observation_task
            if account_binding_task is not None:
                account_binding_task.cancel()
                with suppress(asyncio.CancelledError):
                    await account_binding_task
            if option_activity_task is not None:
                option_activity_task.cancel()
                with suppress(asyncio.CancelledError):
                    await option_activity_task
            if fund_collector is not None:
                fund_collector.stop()
            if fund_collector_task is not None:
                fund_collector_task.cancel()
                with suppress(asyncio.CancelledError):
                    await fund_collector_task
                fund_collector_task = None
            if app.state.option_reference_collector is not None:
                await asyncio.to_thread(app.state.option_reference_collector.redis.close)
            app.state.stock_dispatch_service = None
            app.state.stock_control_service = None
            app.state.option_dispatch_service = None
            app.state.admission_control = None
            await stop_discovered_service_clients(dispatch_bootstrap_task, dispatch_bootstrap)
            if app.state.option_journal is not None and app.state.option_journal.signals is not None:
                await app.state.option_journal.signals.close()
            app.state.option_journal = None
            app.state.option_lifecycle_archive = None
            if app.state.underlying_reference_store is not None:
                await app.state.underlying_reference_store.aclose()
                app.state.underlying_reference_store = None
            if app.state.option_context is not None:
                try:
                    await app.state.option_context.close()
                except Exception:
                    LOGGER.exception("Unable to retire options connection during shutdown")
                app.state.option_context = None
            if stream_manager is not None:
                await stream_manager.stop_all()
            active_adapter.remove_connection_listener(_handle_connection)
            active_adapter.set_trade_update_handler(None)
            active_adapter.set_position_update_handler(None)
            account_setter = getattr(active_adapter, "set_account_update_handler", None)
            if callable(account_setter):
                account_setter(None)
            adapter_start_task.cancel()
            with suppress(asyncio.CancelledError):
                await adapter_start_task
            await active_adapter.close()
            adapter = None
            if registrar is not None:
                await registrar.stop()
            if redis_manager is not None:
                await redis_manager.close()
            if database_engine is not None:
                await database_engine.dispose()
                database_engine = None

    app = FastAPI(
        title=settings.app_name,
        version=settings.version,
        debug=settings.debug,
        docs_url=settings.docs_url,
        redoc_url=settings.redoc_url,
        openapi_url=settings.openapi_url,
        lifespan=lifespan,
    )
    app.state.broker_admin_api_token = settings.admin_api_token
    app.state.option_context = None
    app.state.admission_control = None
    app.state.stock_dispatch_service = None
    app.state.stock_control_service = None
    app.state.option_dispatch_service = None
    app.include_router(option_dispatch_router)
    app.state.option_journal = None
    app.state.option_lifecycle_archive = None
    app.state.underlying_reference_store = None
    app.state.options_service_auth = OptionServiceAuth.from_json(env_map.get("ATI_OPTIONS_SERVICE_TOKENS"))
    from .options_references import configured_collector
    app.state.option_reference_collector = configured_collector(env_map)
    app.add_exception_handler(OptionDomainError, option_error_response)
    app.state.active_account_binding = None
    app.state.refresh_active_account_binding = _refresh_active_account_binding
    configure_redoc_docs(
        app,
        docs_url=settings.redoc_url,
        openapi_url=settings.openapi_url,
        title=settings.app_name,
    )
    app.add_middleware(RequestIdMiddleware)
    app.include_router(broker_account_admin_router)
    app.include_router(broker_options_router)
    from .option_fee_routes import router as option_fee_router
    app.include_router(option_fee_router)
    app.include_router(option_stream_router)
    app.include_router(option_bar_stream_router)
    app.include_router(option_bar_capability_router)
    app.include_router(option_underlying_router)
    app.include_router(broker_dispatch_router)

    @app.exception_handler(BrokerAccountManagementError)
    async def _account_identity_error_handler(_request: Request, exc: BrokerAccountManagementError):
        from .performance_scope import PerformanceAccountScopeError
        return JSONResponse(
            status_code=exc.status_code,
            content=exc.detail if isinstance(exc, PerformanceAccountScopeError) else {"code": exc.code, "message": str(exc)},
        )

    @app.exception_handler(BrokerError)
    async def _broker_error_handler(_request: Request, exc: BrokerError):
        if isinstance(exc, BrokerConnectionError):
            status_code = 503
        elif isinstance(exc, BrokerCapabilityError):
            status_code = 409
        elif exc.code in {
            "broker_market_data_error",
            "screener_market_data_competing_session",
        }:
            status_code = 503
        elif exc.code.startswith("screener_"):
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
            code = exc.code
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
    async def readyz() -> JSONResponse:
        state = _active_adapter().connection_state_snapshot()
        connection = dataclass_to_payload(state)
        connected = bool(
            connection.get("connected")
            if isinstance(connection, Mapping)
            else getattr(state, "connected", False)
        )
        return JSONResponse(
            status_code=200 if connected else 503,
            content={
                "status": "ready" if connected else "not_ready",
                "connection": connection,
            },
        )

    @app.get("/broker/manifest")
    async def manifest() -> dict[str, Any]:
        payload = dataclass_to_payload(_active_adapter().manifest())
        payload["profile_id"] = str(
            getattr(app.state, "active_profile_id", payload.get("adapter_id") or "")
        )
        return payload

    @app.get("/broker/profiles")
    async def profiles(selector: bool = False) -> dict[str, Any]:
        active = _active_adapter()
        manifest_payload = dataclass_to_payload(active.manifest())
        active_profile_id = str(getattr(app.state, "active_profile_id", active.adapter_id))
        if broker_account_profile_service is not None:
            profile_views = await broker_account_profile_service.list_profiles(
                active_profile_id=active_profile_id,
                **({"selector": True} if selector else {}),
            )
            for view in profile_views:
                if view.get("active"):
                    if active_profile_id == active.adapter_id == "ibkr_paper":
                        view["environment"] = manifest_payload["environment"]
                        view["display_name"] = manifest_payload["display_name"]
                    view.update(
                        adapter_version=manifest_payload.get("adapter_version"),
                        protocol_version=manifest_payload.get("protocol_version"),
                        capabilities=_public_capabilities(
                            manifest_payload.get("capabilities")
                        ),
                        execution_mode=_execution_mode_from_manifest(manifest_payload),
                    )
        elif profile_registry is None:
            profile_views = [
                {
                    "profile_id": active_profile_id,
                    "display_name": manifest_payload.get("display_name"),
                    "environment": manifest_payload.get("environment"),
                    "enabled": True,
                    "installed": True,
                    "configured": True,
                    "configuration_status": "valid",
                    "active": True,
                    "adapter_version": manifest_payload.get("adapter_version"),
                    "protocol_version": manifest_payload.get("protocol_version"),
                    "capabilities": _public_capabilities(
                        manifest_payload.get("capabilities")
                    ),
                    "execution_mode": _execution_mode_from_manifest(manifest_payload),
                    "dry_run": _execution_mode_from_manifest(manifest_payload) == "dry_run"
                    if _execution_mode_from_manifest(manifest_payload)
                    else None,
                    "diagnostic_codes": [],
                }
            ]
        else:
            profile_views = profile_registry.views(active_profile_id, manifest_payload)
        return {
            "registry_mode": settings.profile_registry_enabled,
            "database_registry_mode": settings.database_profile_registry_enabled,
            "active_profile_id": active_profile_id,
            "profiles": profile_views,
        }

    @app.get("/broker/streams/status")
    async def stream_status() -> dict[str, Any]:
        counts = _stream_manager(app).active_stream_counts()
        scanner_count = int(counts.get("scanner_snapshot") or 0)
        return {
            "active_stream_count": _stream_manager(app).active_stream_count,
            "stream_counts": counts,
            "adapter_change_allowed": scanner_count == 0,
            "blocker": (
                None
                if scanner_count == 0
                else {
                    "code": "broker_switch_screener_running",
                    "message": "Active Screener subscriptions must be stopped before changing broker adapter",
                    "details": {"count": scanner_count},
                }
            ),
        }

    @app.post("/broker/profiles/{profile_id}/execution-mode/validate")
    async def validate_execution_mode(
        profile_id: str, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Validate a safe execution-mode target without persisting it."""

        if profile_registry is None and broker_account_profile_service is None:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "broker_profile_registry_disabled",
                    "message": "Broker profile registry is disabled",
                },
            )
        active_profile_id = str(getattr(app.state, "active_profile_id", ""))
        database_profile = None
        if broker_account_profile_service is not None:
            database_profile = await broker_account_profile_service.repository.get_profile(
                profile_id
            )
        current_manifest = dataclass_to_payload(_active_adapter().manifest())
        current_mode = _execution_mode_from_manifest(current_manifest)
        if active_profile_id != profile_id or current_mode not in {"dry_run", "read_only", "provider_api"}:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "broker_execution_mode_profile_unsupported",
                    "message": "Execution-mode changes require the active adapter to expose its execution mode",
                },
            )
        target_mode = str(payload.get("execution_mode") or "").strip().lower()
        provider_confirmation = payload.get("provider_activation_confirmation")
        if target_mode not in {"dry_run", "read_only", "provider_api"}:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "broker_execution_mode_target_invalid",
                    "message": "Execution mode must be dry_run, read_only, or provider_api",
                },
            )
        if target_mode == "provider_api" and not isinstance(
            provider_confirmation, Mapping
        ):
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "broker_provider_activation_confirmation_required",
                    "message": "provider_api validation requires its separate exact-scope activation confirmation",
                },
            )
        if current_mode == target_mode:
            return {
                "profile_id": profile_id,
                "current_execution_mode": current_mode,
                "target_execution_mode": target_mode,
                "valid": True,
                "already_active": True,
            }
        current_orders = await _active_adapter().request_open_orders()
        current_positions = await _active_adapter().get_positions()
        if current_orders or current_positions:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "broker_execution_mode_not_flat",
                    "message": "Execution mode cannot change while the active adapter has positions or working orders",
                },
            )

        candidate: Any | None = None
        try:
            if database_profile is not None:
                secrets = await broker_account_profile_service.repository.get_profile_secrets(
                    database_profile.id
                ) or {}
                candidate_config = dict(database_profile.config)
                candidate_config["execution_mode"] = target_mode
                candidate = database_adapter_factory.load(
                    database_profile.adapter_type,
                    database_profile.profile_id,
                    candidate_config,
                    secrets,
                )
            else:
                candidate_env = dict(env_map)
                execution_mode_environment(profile_id, candidate_env, target_mode)
                candidate_registry = AdapterProfileRegistry(
                    settings.enabled_adapter_ids, candidate_env
                )
                candidate = candidate_registry.load(profile_id)
            await candidate.start()
            candidate_manifest = dataclass_to_payload(candidate.manifest())
            candidate_mode = _execution_mode_from_manifest(candidate_manifest)
            if candidate_mode != target_mode:
                raise AdapterProfileError(
                    "broker_execution_mode_identity_mismatch",
                    "Validated adapter did not expose the requested execution mode",
                )
            connection = dataclass_to_payload(candidate.connection_state_snapshot())
            connected = bool(
                connection.get("connected")
                if isinstance(connection, Mapping)
                else False
            )
            candidate_orders = await candidate.request_open_orders()
            candidate_positions = await candidate.get_positions()
            if not connected:
                raise AdapterProfileError(
                    "broker_execution_mode_target_not_ready",
                    "Execution-mode target did not become connected",
                )
            if candidate_orders or candidate_positions:
                raise AdapterProfileError(
                    "broker_execution_mode_target_not_flat",
                    "Execution-mode target has positions or working orders",
                )
            if target_mode == "provider_api":
                validate_mode_activation(candidate, provider_confirmation)
            return {
                "profile_id": profile_id,
                "current_execution_mode": current_mode,
                "target_execution_mode": target_mode,
                "valid": True,
                "already_active": False,
                "connection": connection,
            }
        except AdapterProfileError as exc:
            raise HTTPException(
                status_code=409,
                detail={"code": exc.code, "message": str(exc)},
            ) from exc
        finally:
            if candidate is not None:
                await candidate.close()

    @app.get("/broker/dry-run/report")
    async def dry_run_report() -> dict[str, Any]:
        reporter = getattr(_active_adapter(), "dry_run_report", None)
        if not callable(reporter):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "broker_dry_run_not_active",
                    "message": "The active adapter does not provide local dry-run execution",
                },
            )
        return dict(reporter())

    @app.get("/broker/read-only/report")
    async def read_only_report() -> dict[str, Any]:
        reporter = getattr(_active_adapter(), "read_only_report", None)
        if not callable(reporter):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "broker_read_only_not_active",
                    "message": "The active adapter is not a provider read-only adapter",
                },
            )
        return dict(reporter())

    @app.post("/broker/dry-run/reset")
    async def reset_dry_run(payload: Mapping[str, Any]) -> dict[str, Any]:
        if payload.get("confirm") is not True:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "broker_dry_run_reset_confirmation_required",
                    "message": "confirm=true is required to reset local dry-run state",
                },
            )
        resetter = getattr(_active_adapter(), "reset_local_state", None)
        reporter = getattr(_active_adapter(), "dry_run_report", None)
        if not callable(resetter) or not callable(reporter):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "broker_dry_run_not_active",
                    "message": "The active adapter does not provide local dry-run execution",
                },
            )
        await resetter()
        return {"reset": True, "report": dict(reporter())}

    @app.get("/broker/provider/status")
    async def provider_status() -> dict[str, Any]:
        getter = getattr(_active_adapter(), "provider_status", None)
        if not callable(getter):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "broker_provider_api_not_active",
                    "message": "The active adapter is not in provider_api mode",
                },
            )
        return dict(getter())

    @app.post("/broker/provider/arm")
    async def arm_provider(payload: Mapping[str, Any]) -> dict[str, Any]:
        arm = getattr(_active_adapter(), "arm_provider_execution", None)
        if not callable(arm):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "broker_provider_api_not_active",
                    "message": "The active adapter is not in provider_api mode",
                },
            )
        return dict(await arm(payload))

    @app.post("/broker/provider/kill-switch")
    async def provider_kill_switch(payload: Mapping[str, Any]) -> dict[str, Any]:
        engage = getattr(_active_adapter(), "engage_kill_switch", None)
        if not callable(engage):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "broker_provider_api_not_active",
                    "message": "The active adapter is not in provider_api mode",
                },
            )
        return dict(await engage(reason=str(payload.get("reason") or "")))

    @app.post("/broker/orders/{order_id}/modify")
    async def modify_provider_order(order_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        adapter = _active_adapter()
        modify = getattr(adapter, "modify_order", None)
        if not callable(modify):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "broker_order_modify_not_supported",
                    "message": "The active adapter does not support order modification",
                },
            )
        allowed = {"quantity", "limit_price", "stop_price"}
        unknown = set(payload) - allowed
        if unknown:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "broker_order_modify_invalid",
                    "message": f"Unsupported modify fields: {sorted(unknown)}",
                },
            )
        async with ordinary_entry(app, adapter):
            await modify(
                order_id,
                quantity=payload.get("quantity"),
                limit_price=payload.get("limit_price"),
                stop_price=payload.get("stop_price"),
            )
        return {"modified": True, "order_id": order_id}

    @app.post("/broker/provider/flatten")
    async def flatten_provider_position(payload: Mapping[str, Any]) -> dict[str, Any]:
        adapter = _active_adapter()
        flatten = getattr(adapter, "flatten_position", None)
        if not callable(flatten):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "broker_provider_api_not_active",
                    "message": "The active adapter is not in provider_api mode",
                },
            )
        if payload.get("confirm") is not True:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "broker_provider_flatten_confirmation_required",
                    "message": "confirm=true is required",
                },
            )
        async with ordinary_entry(app, adapter):
            await flatten()
        return {"flatten_requested": True}

    @app.post("/broker/provider/partial-close")
    async def partial_close_provider_position(payload: Mapping[str, Any]) -> dict[str, Any]:
        adapter = _active_adapter()
        partial = getattr(adapter, "partial_close_position", None)
        if not callable(partial):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "broker_provider_api_not_active",
                    "message": "The active adapter is not in provider_api mode",
                },
            )
        async with ordinary_entry(app, adapter):
            await partial(int(payload.get("quantity") or 0))
        return {"partial_close_requested": True, "quantity": int(payload.get("quantity") or 0)}

    @app.get("/broker/capabilities")
    async def capabilities() -> dict[str, Any]:
        return dataclass_to_payload(_active_adapter().capabilities())

    @app.get("/broker/connection")
    async def connection(include_option_stream_identity: bool = False) -> dict[str, Any]:
        active = _active_adapter()
        payload = dataclass_to_payload(active.connection_state_snapshot())
        diagnostics = getattr(active, "connection_diagnostics", None)
        if callable(diagnostics):
            payload["diagnostics"] = dataclass_to_payload(diagnostics())
        if include_option_stream_identity:
            from .stream_diagnostics import option_stream_diagnostics
            payload['option_stream_diagnostics'] = await option_stream_diagnostics(
                active, getattr(app.state, 'option_context', None))
        return payload

    @app.post("/broker/connect")
    async def connect() -> dict[str, Any]:
        active = _active_adapter()
        await active.connect()
        return dataclass_to_payload(active.connection_state_snapshot())

    @app.post("/broker/disconnect")
    async def disconnect(payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        active = _active_adapter()
        await active.disconnect(reason=(payload or {}).get("reason"))
        return dataclass_to_payload(active.connection_state_snapshot())

    @app.post("/broker/reconnect")
    async def reconnect(payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        active = _active_adapter()
        await active.reconnect(reason=(payload or {}).get("reason"))
        return dataclass_to_payload(active.connection_state_snapshot())

    @app.get("/broker/account/summary")
    async def account_summary(account: str | None = None) -> list[dict[str, Any]]:
        active = _active_adapter()
        return dataclass_to_payload(
            await _account_summary_with_adapter_identity(
                list(await active.get_account_summary(account)),
                requested_account=account,
            )
        )

    from .account_routes import _authenticate_internal_service

    @app.get("/broker/account/performance-scope", dependencies=[Depends(_authenticate_internal_service)])
    async def performance_account_scope() -> dict[str, Any]:
        from .performance_scope import persisted_performance_scope

        profile_id = str(getattr(app.state, "active_profile_id", "") or "")
        adapter_id = str(_active_adapter().adapter_id)
        result = await persisted_performance_scope(broker_account_profile_service, profile_id, adapter_id)
        if (profile_id != str(getattr(app.state, "active_profile_id", "") or "")
                or adapter_id != str(_active_adapter().adapter_id)):
            raise HTTPException(409, detail={"code": "ACCOUNT_SCOPE_CHANGED", "reason": "ACTIVE_PROFILE_CHANGED",
                                             "message": "ACCOUNT_SCOPE_CHANGED: ACTIVE_PROFILE_CHANGED"})
        return result

    @app.get("/broker/account/pnl")
    async def account_pnl(
        account: str | None = None,
        model_code: str | None = None,
        timeout: float = 5.0,
    ) -> dict[str, Any] | None:
        return await _active_adapter().get_account_pnl(
            account, model_code=model_code, timeout=timeout
        )

    @app.get("/broker/account/positions")
    async def positions() -> list[dict[str, Any]]:
        try:
            async with asyncio.timeout(2.0):
                return dataclass_to_payload(await _active_adapter().get_positions())
        except TimeoutError as exc:
            raise BrokerConnectionError("Native positions read timed out") from exc

    async def _guard_execution_context(context: Any, adapter: Any) -> str | None:
        if context is None:
            if adapter.adapter_id != "ibkr_paper":
                return None
            # Legacy callers may have no logical registration yet. That is not
            # a new execution gate, but their native order must still be pinned
            # to this actual connection rather than IB's mutable default account.
            profile_id = str(getattr(app.state, "active_profile_id", ""))
            rows = await adapter.get_account_summary(None)
            actual = {str(item.account or "").strip() for item in rows}
            if len(actual) != 1 or not next(iter(actual), ""):
                raise HTTPException(status_code=409, detail="broker_execution_account_unavailable")
            if _active_adapter() is not adapter or str(getattr(app.state, "active_profile_id", "")) != profile_id:
                raise HTTPException(status_code=409, detail="Broker profile switched during order preparation")
            return next(iter(actual))
        if not isinstance(context, Mapping) or not context.get("profileId") or not context.get("accountId"):
            raise HTTPException(status_code=422, detail="Execution context requires profileId and accountId")
        profile_id = str(getattr(app.state, "active_profile_id", ""))
        if context["profileId"] != profile_id:
            raise HTTPException(status_code=409, detail="Active broker profile changed after order preparation")
        service = getattr(app.state, "broker_account_profile_service", None)
        if service is None:
            raise HTTPException(status_code=503, detail="Broker account context is unavailable")
        profile = await service.repository.get_profile(profile_id)
        if profile is None or str(profile.current_broker_account_id or "") != context["accountId"]:
            raise HTTPException(status_code=409, detail="Broker account changed after order preparation")
        target_account = None
        if profile.adapter_type == "ibkr_paper":
            account = await service.repository.account_view(context["accountId"])
            target_account = str((account or {}).get("broker_account_ref") or "").strip()
            rows = await adapter.get_account_summary(None)
            actual = {str(item.account or "").strip() for item in rows}
            if not target_account or actual != {target_account}:
                # Identity mismatch affects execution, never the independent
                # selected-account reset endpoint. Do not mislabel it as a halt.
                raise HTTPException(status_code=409, detail="broker_execution_account_mismatch")
        if _active_adapter() is not adapter or str(getattr(app.state, "active_profile_id", "")) != profile_id:
            raise HTTPException(status_code=409, detail="Broker profile switched during order preparation")
        return target_account

    async def _check_trading_gate():
        from .trading_gate import check_trading_gate
        service = getattr(app.state, 'broker_account_profile_service', None)
        return await check_trading_gate(redis_manager, service.repository if service else None,
            profile_id=str(getattr(app.state, 'active_profile_id', '') or ''),
            adapter_id=_active_adapter().adapter_id)

    @app.get('/broker/execution/trading-gate')
    async def trading_gate():
        return await _check_trading_gate()

    @app.post('/broker/execution/prepare')
    async def prepare_execution(payload: ExecutionPreparation):
        from .execution_policy import prepare_strategy_execution
        active = _active_adapter()
        service = getattr(app.state, 'broker_account_profile_service', None)
        if service is None:
            raise BrokerConnectionError('Execution settings storage is unavailable')
        profile_id = str(getattr(app.state, 'active_profile_id', '') or '')
        class NativeExecutionReader:
            async def get_manifest(self):
                return {**dataclass_to_payload(active.manifest()), 'profile_id': profile_id}
            async def request_market_snapshot(self, contract, **kwargs):
                return await active.request_market_snapshot(contract, **kwargs)
            async def request_contract_details(self, contract):
                return await active.request_contract_details(contract)
        try:
            result = await prepare_strategy_execution(service.repository, NativeExecutionReader(),
                **payload.model_dump(), expected_profile_id=profile_id, expected_adapter_id=active.adapter_id)
        except ValueError as exc:
            raise BrokerError(str(exc), code='execution_preparation_invalid') from exc
        except TimeoutError as exc:
            raise BrokerError('Execution pricing request timed out; no fresh quote is available.',
                code='execution_quote_unavailable', details={'recovery': 'WAIT_SOURCE'}) from exc
        if _active_adapter() is not active or app.state.active_profile_id != profile_id:
            raise BrokerConnectionError('Execution connection changed during preparation')
        return result

    async def _guard_ordinary_request(request: Any, adapter: Any) -> None:
        if getattr(request.position_effect, 'value', request.position_effect) not in {'CLOSE', 'REDUCE'}:
            await _check_trading_gate()
        from ati_shared_sdk.common.broker.asset_capability import require_broker_capability
        from algo_trader_broker_sdk import FutureOrderRequest, OptionOrderRequest
        asset = 'FUT' if isinstance(request, FutureOrderRequest) else 'OPT' if isinstance(request, OptionOrderRequest) else 'STK'
        require_broker_capability(dataclass_to_payload(adapter.capabilities()), asset_class=asset,
            order_type=getattr(request.order_type, 'value', request.order_type), time_in_force=request.tif)
        from .execution_purpose import verify_execution_purpose
        verify_execution_purpose(adapter, request.adapter_parameters.get('executionPurpose'))
        parameters = dict(request.adapter_parameters)
        parameters.pop("executionRequestTimeoutSeconds", None)
        context = parameters.pop("executionContext", None)
        account = await _guard_execution_context(context, adapter)
        if isinstance(context, Mapping) and context.get("copilotTask") is not None:
            if asset != "FUT":
                raise HTTPException(status_code=422, detail="Copilot automation requires native futures")
            parameters["executionContext"] = context
        if account:
            if request.account and request.account != account:
                raise HTTPException(status_code=409, detail="broker_execution_account_mismatch")
            # Pin the native order too: a Gateway switch after the check cannot
            # turn an account-less Paper request into an order on Live.
            request.account = account
        request.adapter_parameters = parameters

    def _native_order_parameters(request, active):
        from .execution_purpose import verify_execution_purpose
        parameters = dict(request.adapter_parameters)
        verify_execution_purpose(active, parameters.pop('executionPurpose', None))
        if type(request) is FutureOrderRequest:
            parameters.pop('managedStopAmendment', None)
        request.adapter_parameters = parameters
        return request

    def _native_v2_request(payload):
        # The instrument/asset class is a business parameter. Native execution
        # targets are resolved here, never selected by the caller.
        business = dict(payload)
        asset = business.pop('assetClass', None)
        instrument = str(business.get('instrumentId') or '')
        inferred = ('CRYPTO_PERPETUAL' if instrument.startswith('crypto-perpetual:') else
                    'CRYPTO_SPOT' if instrument.startswith('crypto-spot:') else None)
        if asset is not None and asset != inferred:
            raise BrokerError('Asset class does not match the instrument.', code='broker_v2_contract_invalid')
        target = _execution_target_for_asset_class(inferred)
        if not target:
            target = _active_target_identity().get('executionTargetId')
        if not target:
            raise BrokerConnectionError('Native execution target is unavailable')
        business['executionTargetId'] = target
        return _parse_v2(BrokerOrderRequestV2, business), inferred

    @app.post('/broker/execution/perpetual/prepare')
    async def prepare_perpetual(payload: Mapping[str, Any]):
        from .perpetual_admission import prepare_perpetual_order
        request, asset = _native_v2_request(payload)
        if asset != 'CRYPTO_PERPETUAL':
            raise BrokerError('A perpetual instrument is required.', code='broker_v2_contract_invalid')
        return await prepare_perpetual_order(_active_adapter(), request, request.execution_target_id)

    @app.post("/broker/execution/crypto-strategy-market")
    async def crypto_strategy_market(payload: Mapping[str, Any]) -> dict[str, Any]:
        from ati_shared_sdk.common.schemas.crypto_market import CryptoMarketContract
        from .crypto_strategy_admission import strategy_market_state

        market = _parse_v2(CryptoMarketContract, payload)
        target = _execution_target_for_asset_class(market.instrument.asset_class)
        active = _active_adapter()
        if not target:
            raise BrokerConnectionError("Crypto execution target is unavailable")
        state = await strategy_market_state(active, target, market)
        if _active_adapter() is not active:
            raise BrokerConnectionError("Execution connection changed during crypto market validation")
        return state

    @app.post("/broker/execution/crypto-strategy-order-recovery")
    async def recover_crypto_strategy_order(payload: Mapping[str, Any]) -> dict[str, Any]:
        from ati_shared_sdk.common.schemas.crypto_market import CryptoMarketContract
        from .crypto_strategy_admission import strategy_market_state

        market = _parse_v2(CryptoMarketContract, payload.get("market"))
        target = _execution_target_for_asset_class(market.instrument.asset_class)
        active = _active_adapter()
        if not target or target != payload.get("executionTargetId") or not payload.get("accountId"):
            raise BrokerError("The retained order belongs to another execution account", code="broker_order_origin_mismatch")
        before = await strategy_market_state(active, target, market)
        if before["accountId"] != payload["accountId"]:
            raise BrokerError("The retained order belongs to another execution account", code="broker_order_origin_mismatch")
        method = _v2_method("read_strategy_order")
        client_id = str(payload.get("clientOrderId") or "")
        updates = await method(target, market.instrument.instrument_id, client_id)
        after = await strategy_market_state(active, target, market)
        if (_active_adapter() is not active or after["accountId"] != before["accountId"]
                or after["metadataHash"] != before["metadataHash"] or not updates
                or updates[0].client_order_id != client_id
                or (payload.get("brokerOrderId") and updates[0].adapter_order_id != payload["brokerOrderId"])):
            raise BrokerError("The retained order identity changed during recovery", code="broker_order_origin_mismatch")
        for update in updates:
            await _handle_trade_update(update)
        return {"observations": len(updates)}

    @app.post("/broker/v2/orders")
    async def v2_order(payload: Mapping[str, Any], http_request: Request) -> dict[str, Any]:
        business = dict(payload)
        strategy_market = business.pop("expectedStrategyMarket", None)
        expected_state = business.pop("expectedStrategyState", None)
        request, asset = _native_v2_request(business)
        active = _active_adapter()
        method = _v2_method("place_order_v2")
        from .execution_purpose import verify_execution_purpose
        verify_execution_purpose(active, http_request.headers.get('X-Execution-Purpose'))
        if not request.reduce_only:
            await _check_trading_gate()
        await _guard_execution_context(None, active)
        async with ordinary_entry(app, active):
            verify_execution_purpose(active, http_request.headers.get('X-Execution-Purpose'))
            if strategy_market is not None:
                from ati_shared_sdk.common.schemas.crypto_market import CryptoMarketContract
                from .crypto_strategy_admission import strategy_market_state, verify_strategy_order

                market = _parse_v2(CryptoMarketContract, strategy_market)
                state = await strategy_market_state(active, request.execution_target_id, market)
                if not isinstance(expected_state, Mapping) or state["instrumentId"] != request.instrument_id or any(
                    state[key] != expected_state.get(key)
                    for key in ("accountId", "executionTargetId", "positionDecimal", "metadataHash")
                ):
                    raise BrokerError("Crypto strategy market or position changed before execution",
                                      code="crypto_strategy_state_changed")
                verify_strategy_order(request, market, state)
            if asset == 'CRYPTO_PERPETUAL':
                from .perpetual_admission import prepare_perpetual_order
                await prepare_perpetual_order(
                    active, request, request.execution_target_id, include_funding=False
                )
            result = await method(request.model_dump(by_alias=True, mode="json"))
        return _v2_payload(_parse_v2(BrokerOrderUpdateV2, result))

    @app.post("/broker/v2/orders/cancel")
    async def v2_cancel(payload: Mapping[str, Any]) -> dict[str, Any]:
        instrument = str(payload.get('instrumentId') or '')
        asset = 'CRYPTO_PERPETUAL' if instrument.startswith('crypto-perpetual:') else 'CRYPTO_SPOT'
        target = _execution_target_for_asset_class(asset) or _active_target_identity().get('executionTargetId')
        origin = str(payload.get('executionTargetId') or '').strip()
        if origin and origin != target:
            raise BrokerError('The retained order belongs to another native execution target.', code='broker_order_origin_mismatch')
        required = {
            "commandId": str(payload.get("commandId") or "").strip(),
            "executionTargetId": str(target or "").strip(),
            "brokerOrderId": str(payload.get("brokerOrderId") or "").strip(),
            "instrumentId": str(payload.get("instrumentId") or "").strip(),
        }
        if not all(required.values()):
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "broker_v2_contract_invalid",
                    "message": "commandId, executionTargetId, brokerOrderId, and instrumentId are required",
                },
            )
        adapter = _active_adapter()
        method = _v2_method("cancel_order_v2")
        async with ordinary_entry(app, adapter):
            result = await method(required)
        return _v2_payload(_parse_v2(BrokerOrderUpdateV2, result))

    @app.get("/broker/v2/market-metadata")
    async def v2_market_metadata(executionTargetId: str | None = None) -> list[dict[str, Any]]:
        method = _v2_method("market_metadata_v2")
        result = await method(executionTargetId) if executionTargetId else await method()
        return dataclass_to_payload(result)

    @app.get("/broker/v2/market-data-objects")
    async def v2_market_data_objects(marketDataTargetId: str | None = None) -> list[dict[str, Any]]:
        method = _v2_method("market_data_objects_v1")
        result = await method(marketDataTargetId) if marketDataTargetId else await method()
        return [
            _v2_payload(_parse_v2(MarketDataObjectEnvelopeV1, item))
            for item in result
        ]

    @app.get("/broker/v2/position-risk")
    async def v2_position_risk(executionTargetId: str | None = None) -> list[dict[str, Any]]:
        method = _v2_method("position_risk_v1")
        result = await method(executionTargetId) if executionTargetId else await method()
        return [
            _v2_payload(_parse_v2(PerpetualPositionRiskV1, item))
            for item in result
        ]

    @app.get("/broker/v2/funding-ledger")
    async def v2_funding_ledger(executionTargetId: str | None = None) -> list[dict[str, Any]]:
        method = _v2_method("funding_ledger_v1")
        result = await method(executionTargetId) if executionTargetId else await method()
        return [
            _v2_payload(_parse_v2(FundingLedgerEntryV1, item))
            for item in result
        ]

    @app.get('/broker/execution/quantity-limits')
    async def quantity_limits():
        from .position_limits import load_quantity_limits

        control = getattr(app.state, 'admission_control', None)
        if control is None or not getattr(app.state, 'active_broker_account_id', None):
            return {'configured': False, 'active': False, 'symbols': []}
        target = await control.ordinary_context.current_target()
        caps = await load_quantity_limits(control.redis_manager, target)
        if not caps:
            return {'configured': False, 'active': False, 'symbols': []}
        return {'configured': True, 'active': True,
                'profileId': target.profile_id, 'environment': target.environment,
                'symbols': [{'symbol': symbol, 'maxOrderQuantity': quantity, 'maxSymbolPosition': quantity}
                            for symbol, quantity in sorted(caps.items())]}

    @app.post("/broker/orders/stock")
    async def stock_order(payload: Mapping[str, Any]) -> dict[str, Any]:
        request = dataclass_from_payload(StockOrderRequest, payload)
        adapter = _active_adapter()
        await _guard_ordinary_request(request, adapter)
        async with ordinary_entry(app, adapter, request) as position_target:
            if position_target is not None:
                from .position_limits import place_guarded
                return _validated_order_payload(await place_guarded(app.state.admission_control, adapter, request, position_target))
            return _validated_order_payload(await adapter.place_stock_order(_native_order_parameters(request, adapter)))

    @app.post("/broker/orders/future")
    async def future_order(payload: Mapping[str, Any]) -> dict[str, Any]:
        request = dataclass_from_payload(FutureOrderRequest, payload)
        requested_deadline = request.adapter_parameters.pop(FUTURE_SEND_DEADLINE_PARAM, None)
        remaining = FUTURE_PRE_SEND_SECONDS
        if requested_deadline is not None:
            if type(requested_deadline) not in (int, float) or not math.isfinite(requested_deadline):
                raise BrokerOrderError("Invalid futures submission deadline", code="future_order_deadline_invalid")
            remaining = min(remaining, requested_deadline - time())
        loop = asyncio.get_running_loop()
        deadline = loop.time() + remaining
        budget = asyncio.timeout_at(deadline)
        stage = "runner_checks"

        def release_pre_send_budget(event: str) -> None:
            if loop.time() >= deadline:
                raise TimeoutError("Futures submission deadline passed before native handoff")
            budget.reschedule(None)
            LOGGER.info("Futures order reached %s", event, extra={
                "event": event, "orders.client_order_id": request.client_order_id,
            })

        try:
            if remaining <= 0:
                raise TimeoutError("Futures request arrived after its submission deadline")
            async with budget:
                adapter = _active_adapter()
                await _guard_ordinary_request(request, adapter)
                stage = "writer_admission"
                async with ordinary_entry(app, adapter, request) as position_target:
                    if position_target is not None:
                        from .position_limits import place_guarded
                        stage = "native_preparation"
                        result = await place_guarded(
                            app.state.admission_control, adapter, request, position_target,
                            before_native_send=lambda: release_pre_send_budget("future_order_native_send"),
                        )
                    else:
                        if request.adapter_parameters.get("executionContext") is not None:
                            raise BrokerOrderError("Guarded account binding unavailable", code="future_order_account_guard_required")
                        # Other adapters own their submission boundary once handed the request.
                        parameters = _native_order_parameters(request, adapter)
                        release_pre_send_budget("future_order_adapter_handoff")
                        result = await adapter.place_future_order(parameters)
                    return _validated_order_payload(result)
        except TimeoutError as exc:
            if budget.when() is None:
                raise BrokerOrderError(
                    "Futures order acknowledgement timed out. The original order is awaiting the broker callback.",
                    code="broker_order_outcome_unknown",
                ) from exc
            LOGGER.warning("Futures order stopped before native send", extra={
                "event": "future_order_pre_send_timeout", "stage": stage,
                "orders.client_order_id": request.client_order_id,
            })
            raise BrokerOrderError(
                "Futures order was not sent before its preparation deadline",
                code="future_order_pre_send_timeout", details={"stage": stage},
            ) from exc

    @app.post("/broker/orders/option")
    async def option_order(payload: Mapping[str, Any]) -> dict[str, Any]:
        request = dataclass_from_payload(OptionOrderRequest, payload)
        adapter = _active_adapter()
        await _guard_ordinary_request(request, adapter)
        async with ordinary_entry(app, adapter, request):
            return _validated_order_payload(await adapter.place_option_order(_native_order_parameters(request, adapter)))

    @app.post("/broker/orders/{order_id}/cancel")
    async def cancel_order(order_id: str) -> dict[str, Any]:
        adapter = _active_adapter()
        from .future_reduction import FutureReductionCancellation
        async with ordinary_entry(app, adapter, FutureReductionCancellation(order_id)):
            await adapter.cancel_order(order_id)
        return {"status": "ok"}

    @app.get("/broker/orders/open")
    async def open_orders() -> list[dict[str, Any]]:
        return _validated_trade_payloads(await _active_adapter().request_open_orders())

    @app.get("/broker/deployment/open-orders")
    async def deployment_open_orders() -> dict[str, int]:
        adapter = _active_adapter()
        count_orders = getattr(adapter, "count_open_orders_for_deployment", None)
        if not callable(count_orders):
            raise HTTPException(status_code=501, detail="Strict native open-order snapshot is unavailable")
        control = getattr(app.state, "admission_control", None)
        try:
            async with asyncio.timeout(6):
                count = (await control.inspect_open_orders_for_deployment(count_orders)
                         if control is not None else await count_orders())
                if _active_adapter() is not adapter:
                    raise BrokerConnectionError("Broker selection changed during the open-order read")
        except TimeoutError as exc:
            raise BrokerConnectionError("Native open-order snapshot timed out") from exc
        return {"open_orders": count}

    @app.get("/broker/orders/executions")
    async def executions(since: str | None = None) -> list[dict[str, Any]]:
        return _validated_trade_payloads(await _active_adapter().request_executions(since))

    @app.get("/broker/orders/completed")
    async def completed_orders() -> list[dict[str, Any]]:
        return _validated_trade_payloads(await _active_adapter().request_completed_orders())

    @app.post("/broker/contracts/qualify")
    async def qualify_contract(payload: Mapping[str, Any]) -> dict[str, Any]:
        adapter = _active_adapter()
        if not adapter.connection_state_snapshot().connected:
            # Runner owns native reconnection. A request arriving during an
            # outage should not compete with recovery or consume its deadline.
            raise BrokerConnectionError("Broker is disconnected; contract qualification is temporarily unavailable",
                details={"recovery_managed_by_runner": True})
        return await adapter.qualify_contract(payload)

    @app.post("/broker/contracts/details")
    async def contract_details(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
        return await _active_adapter().request_contract_details(payload)

    @app.post('/broker/contracts/session-calendar')
    async def session_calendar(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
        adapter = _active_adapter()
        native = getattr(adapter,'request_session_calendar',None)
        if not callable(native):
            raise BrokerCapabilityError('Active adapter does not declare a native session calendar',code='session_calendar_not_supported')
        try:
            moment = datetime.fromisoformat(str(payload.get('timestamp') or '').replace('Z','+00:00'))
            if moment.tzinfo is None or payload.get('session') not in {'RTH','ETH'} or not isinstance(payload.get('contract'),Mapping):
                raise ValueError('Invalid session calendar query')
        except ValueError as exc:
            raise BrokerContractError('Invalid session calendar query') from exc
        rows = await native(dict(payload['contract']),symbol=str(payload.get('symbol') or '').upper(),
            session=payload['session'],session_profile=payload.get('session_profile'),timestamp=moment)
        if _active_adapter() is not adapter:
            raise BrokerConnectionError('Active adapter changed during calendar capture')
        return rows

    @app.get("/broker/scanner/parameters")
    async def scanner_parameters() -> dict[str, Any]:
        return {"xml": await _active_adapter().request_scanner_parameters()}

    @app.post("/broker/scanner/data")
    async def scanner_data(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
        return await _active_adapter().request_scanner_data(
            payload.get("payload", payload),
            tag_filters=payload.get("tag_filters"),
            stream_seconds=payload.get("stream_seconds"),
        )

    @app.post("/broker/streams/scanner")
    async def scanner_stream(payload: _ScannerStreamBody) -> dict[str, Any]:
        active = _active_adapter()
        _require_screener_capability(active, "stream_scanner_data")
        request = _screener_discovery_request(payload.request.model_dump())
        owner_id = payload.owner_id.strip()
        if not owner_id:
            raise BrokerContractError("scanner stream requires owner_id")
        heartbeat_timeout = payload.heartbeat_timeout_seconds

        async def stream_factory() -> Any:
            stream = active.stream_scanner_data(request)
            return await stream if asyncio.iscoroutine(stream) else stream

        stream = await stream_factory()
        handle = await _stream_manager(app).start_stream(
            "scanner_snapshot",
            stream,
            req_id=getattr(stream, "req_id", None),
            retry_factory=stream_factory,
            owner_id=owner_id,
            heartbeat_timeout_seconds=heartbeat_timeout,
            require_owner_activation=True,
        )
        return dataclass_to_payload(handle)

    @app.post("/broker/streams/{stream_id}/heartbeat")
    async def stream_heartbeat(stream_id: str, payload: _StreamHeartbeatBody) -> dict[str, Any]:
        if _stream_manager(app).stream_metadata(stream_id) is not None:
            raise HTTPException(status_code=404, detail="Use the scoped option subscription API")
        owner_id = payload.owner_id.strip()
        accepted = _stream_manager(app).heartbeat(stream_id, owner_id)
        if not accepted:
            raise HTTPException(
                status_code=404,
                detail={"code": "broker_stream_owner_not_found", "message": "Stream owner was not found"},
            )
        return {"accepted": True, "stream_id": stream_id}

    @app.post("/broker/streams/{stream_id}/last-replay")
    async def last_stream_replay(stream_id: str, payload: _LastStreamReplayBody) -> dict[str, Any]:
        events = _stream_manager(app).replay(stream_id, payload.owner_id, payload.first, payload.last)
        if events is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "broker_last_replay_unavailable", "message": "The complete trade range is unavailable"},
            )
        return {"events": events}

    @app.get("/broker/news/providers")
    async def news_providers() -> dict[str, Any]:
        active = _active_adapter()
        _require_screener_capability(active, "request_news_providers")
        return {"items": dataclass_to_payload(await active.request_news_providers())}

    @app.post("/broker/news/historical")
    async def historical_news(payload: _HistoricalNewsBody) -> dict[str, Any]:
        active = _active_adapter()
        _require_screener_capability(active, "request_historical_news")
        request = BrokerHistoricalNewsRequest(
            contract_id=payload.contract_id,
            provider_codes=tuple(payload.provider_codes),
            start_at=payload.start_at,
            end_at=payload.end_at,
            limit=payload.limit,
        )
        return {"items": dataclass_to_payload(await active.request_historical_news(request))}

    @app.post("/broker/fundamentals/report")
    async def fundamental_report(payload: _FundamentalReportBody) -> dict[str, Any]:
        active = _active_adapter()
        _require_screener_capability(active, "request_fundamental_report")
        return dataclass_to_payload(
            await active.request_fundamental_report(
                payload.contract,
                report_type=payload.report_type,
            )
        )

    @app.post("/broker/market/snapshot")
    async def market_snapshot(payload: Mapping[str, Any]) -> dict[str, Any]:
        return await _active_adapter().request_market_snapshot(
            payload.get("contract", payload),
            generic_tick_list=str(payload.get("generic_tick_list") or ""),
            snapshot_timeout=payload.get("snapshot_timeout"),
        )

    @app.post("/broker/market/historical-bars")
    async def historical_bars(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
        return dataclass_to_payload(
            await _active_adapter().get_historical_data(**_market_kwargs(payload))
        )

    async def read_ibkr_history(name: str, contract: _IbkrHistoryContract, **options: Any) -> Any:
        active = _active_adapter()
        reader = getattr(active, name, None)
        if not callable(reader):
            raise HTTPException(503, detail={"code": "IBKR_HISTORY_RUNNER_UNAVAILABLE"})
        result = await reader(contract.model_dump(exclude_none=True), **options)
        if _active_adapter() is not active:
            raise HTTPException(503, detail={"code": "IBKR_HISTORY_RUNNER_CHANGED"})
        return result

    @app.get("/broker/market/ibkr-research/ready")
    async def ibkr_research_readiness() -> dict[str, bool | None]:
        active = _active_adapter()
        if not callable(getattr(active, "research_history_contracts", None)):
            return {"connected": None}
        return {"connected": bool(active.connection_state_snapshot().connected)}

    @app.post("/broker/market/ibkr-research/contracts")
    async def ibkr_research_contracts(payload: _IbkrResearchContract) -> dict[str, Any]:
        return {"items": await read_ibkr_history("research_history_contracts", payload.contract)}

    @app.post("/broker/market/ibkr-research/bars")
    async def ibkr_research_bars(payload: _IbkrResearchBars) -> dict[str, Any]:
        if payload.contract.conId is None:
            raise HTTPException(422, detail={"code": "IBKR_HISTORY_QUALIFIED_CONTRACT_REQUIRED"})
        items = await read_ibkr_history(
            "research_history_bars", payload.contract, end=payload.end,
            duration=payload.duration, bar_size=payload.bar_size,
            what_to_show=payload.what_to_show, use_rth=payload.use_rth,
        )
        return {"items": dataclass_to_payload(items)}

    @app.post("/broker/market/historical-ticks")
    async def historical_ticks(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
        return dataclass_to_payload(
            await _active_adapter().get_historical_ticks(**_market_kwargs(payload))
        )

    @app.post("/broker/streams/historical-bars")
    async def historical_bar_stream(payload: Mapping[str, Any]) -> dict[str, Any]:
        manager = _stream_manager(app)
        stream_payload = dict(payload)
        owner_id = str(stream_payload.pop("owner_id", "") or "").strip() or None
        raw_heartbeat_timeout = stream_payload.pop("heartbeat_timeout_seconds", None)
        heartbeat_timeout = (
            max(1.0, float(raw_heartbeat_timeout))
            if owner_id is not None and raw_heartbeat_timeout is not None
            else None
        )
        market_kwargs = _market_kwargs(stream_payload)

        async def stream_factory() -> Any:
            return await _active_adapter().stream_historical_bars(**market_kwargs)

        stream = await stream_factory()
        handle = await manager.start_stream(
            "historical_bars",
            stream,
            req_id=getattr(stream, "req_id", None),
            retry_factory=stream_factory,
            owner_id=owner_id,
            heartbeat_timeout_seconds=heartbeat_timeout,
            require_owner_activation=owner_id is not None,
        )
        return dataclass_to_payload(handle)

    @app.post("/broker/streams/realtime-price")
    async def realtime_price_stream(payload: Mapping[str, Any]) -> dict[str, Any]:
        manager = _stream_manager(app)
        contract = payload.get("contract", payload)
        snapshot = bool(payload.get("snapshot", False))
        owner_id = str(payload.get("owner_id", "") or "").strip() or None
        heartbeat_timeout = None
        if owner_id is not None:
            try:
                heartbeat_timeout = float(payload.get("heartbeat_timeout_seconds", 90.0))
                if not math.isfinite(heartbeat_timeout) or heartbeat_timeout <= 0:
                    raise ValueError()
            except (TypeError, ValueError):
                raise BrokerContractError("Price stream owner timeout must be finite and positive") from None
            heartbeat_timeout = max(1.0, heartbeat_timeout)

        async def stream_factory() -> Any:
            return await _active_adapter().stream_real_time_price(
                contract, snapshot=snapshot
            )

        stream = await stream_factory()
        handle = await manager.start_stream(
            "realtime_price",
            stream,
            req_id=getattr(stream, "req_id", None),
            retry_factory=stream_factory,
            owner_id=owner_id,
            heartbeat_timeout_seconds=heartbeat_timeout,
            require_owner_activation=owner_id is not None,
        )
        return dataclass_to_payload(handle)

    @app.post("/broker/streams/tick-by-tick")
    async def tick_by_tick_stream(payload: Mapping[str, Any]) -> dict[str, Any]:
        manager = _stream_manager(app)
        contract = payload.get("contract", payload)
        tick_type = str(payload.get("tick_type") or "BidAsk")
        number_of_ticks = int(payload.get("number_of_ticks") or 0)
        ignore_size = bool(payload.get("ignore_size", False))
        live_last = tick_type == "Last" and number_of_ticks == 0

        async def stream_factory() -> Any:
            return await _active_adapter().stream_tick_by_tick_data(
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
            retry_factory=None if live_last else stream_factory,
            owner_id=f"native-last:{uuid4().hex}" if live_last else None,
            heartbeat_timeout_seconds=90.0 if live_last else None,
            require_owner_activation=live_last,
            replayable=live_last,
        )
        return dataclass_to_payload(handle)

    @app.post("/broker/streams/dom")
    async def dom_stream(payload: Mapping[str, Any]) -> dict[str, Any]:
        stream = await _active_adapter().stream_market_depth(
            payload.get("contract", payload),
            depth=payload.get("depth"),
        )
        manager = _stream_manager(app)
        handle = await manager.start_stream("dom", stream, req_id=getattr(stream, "req_id", None))
        return dataclass_to_payload(handle)

    @app.delete("/broker/streams/{stream_id}")
    async def stop_stream(stream_id: str) -> dict[str, Any]:
        if _stream_manager(app).stream_metadata(stream_id) is not None:
            raise HTTPException(status_code=404, detail="Use the scoped option subscription API")
        stopped = await _stream_manager(app).stop_stream(stream_id)
        return {"stopped": stopped}

    return app


def _require_screener_capability(adapter: Any, method_name: str) -> None:
    capabilities = adapter.capabilities()
    if not bool(getattr(capabilities, "supports_screener", False)) or not callable(
        getattr(adapter, method_name, None)
    ):
        raise BrokerCapabilityError(
            "The active broker adapter does not support Screeners",
            code="screener_not_supported",
            details={"adapterId": str(getattr(adapter, "adapter_id", "") or "")},
        )


def _screener_discovery_request(payload: Any) -> ScreenerDiscoveryRequest:
    if not isinstance(payload, Mapping):
        raise BrokerContractError("scanner stream request must be an object")
    parameters = payload.get("parameters")
    return ScreenerDiscoveryRequest(
        source_key=str(payload.get("source_key") or payload.get("sourceKey") or ""),
        instrument=str(payload.get("instrument") or ""),
        location_code=str(payload.get("location_code") or payload.get("locationCode") or ""),
        max_rows=int(payload.get("max_rows") or payload.get("maxRows") or 50),
        parameters=(parameters if isinstance(parameters, Mapping) else {}),
    )


def _stream_manager(app: FastAPI) -> BrokerStreamManager:
    manager = getattr(app.state, "stream_manager", None)
    if manager is None:
        raise HTTPException(status_code=503, detail="stream manager is not ready")
    return manager


def _public_capabilities(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    return {
        str(key): item
        for key, item in value.items()
        if str(key).strip().lower() != "native"
    }


def _profile_private_reads_enabled(manifest: Mapping[str, Any]) -> bool:
    """Return false only when a profile explicitly declares private reads disabled."""

    capabilities = manifest.get("capabilities")
    native = capabilities.get("native") if isinstance(capabilities, Mapping) else None
    return not (
        isinstance(native, Mapping) and native.get("privateReadEnabled") is False
    )


class _IbkrHistoryContract(BaseModel):
    model_config = ConfigDict(extra='forbid')
    secType: Literal['STK', 'FUT'] | None = None
    symbol: str | None = Field(default=None, min_length=1, max_length=32)
    currency: str | None = Field(default=None, pattern=r'^[A-Z]{3}$')
    exchange: str = Field(min_length=1, max_length=32)
    conId: int | None = Field(default=None, gt=0)
    tradingClass: str | None = Field(default=None, min_length=1, max_length=32)
    includeExpired: bool = False
    localSymbol: str | None = Field(default=None, min_length=1, max_length=40)
    primaryExchange: str | None = Field(default=None, min_length=1, max_length=32)
    lastTradeDateOrContractMonth: str | None = Field(default=None, pattern=r'^\d{6}(?:\d{2})?$')


class _IbkrResearchContract(BaseModel):
    model_config = ConfigDict(extra='forbid')
    contract: _IbkrHistoryContract


class _IbkrResearchBars(_IbkrResearchContract):
    end: AwareDatetime
    duration: str = Field(pattern=r'^[1-9][0-9]{0,8} [SDWMY]$')
    bar_size: str = Field(pattern=r'^[1-9][0-9]? (?:secs?|mins?|hours?|days?|weeks?|months?)$')
    what_to_show: Literal['TRADES', 'MIDPOINT', 'BID', 'ASK', 'BID_ASK', 'ADJUSTED_LAST'] = 'TRADES'
    use_rth: bool = True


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
            "market_data_objects": f"{settings.event_channel_prefix}.market_data_objects",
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


