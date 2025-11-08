"""Routes aggregating Market Data service APIs for the main application."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from typing import Any, Mapping, Sequence

from ..account import (
    AccountServiceClient,
    AccountServiceResponseError,
    AccountServiceUnavailable,
)
from ..market_data import (
    BackfillManager,
    MarketDataAvailability,
    MarketDataKlineResponse,
    MarketDataPriceResponse,
    MarketDataRangeResponse,
    MarketDataServiceClient,
    MarketDataServiceResponseError,
    MarketDataServiceUnavailable,
    MarketDataSubscriptionConfig,
    MarketDataSubscriptionResponse,
    MarketDataSubscriptionStartRequest,
    MarketDataSubscriptionStopRequest,
    MarketDataSubscriptionStopResponse,
    MarketDataSubscriptionSubscriber,
    MarketLatestBarResponse,
    MarketLatestDOMResponse,
    MarketLatestTickerResponse,
)
from ..market_subscriptions import MarketSubscriptionCoordinator
from ..security import AuthenticatedUser, get_current_user
from .account import _get_account_client

__all__ = ["router", "compat_router"]

LOGGER = logging.getLogger(__name__)

router = APIRouter(prefix="/market", tags=["market-data"])
compat_router = APIRouter(prefix="/api", tags=["market-data"], include_in_schema=False)


def _get_market_client(request: Request) -> MarketDataServiceClient:
    client = getattr(request.app.state, "market_data_client", None)
    if client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Market data service client is not configured",
        )
    return client


def _handle_response_error(exc: MarketDataServiceResponseError) -> HTTPException:
    return HTTPException(
        status_code=exc.status_code,
        detail=exc.detail or "Market data service returned an error",
    )


def _get_backfill_manager(request: Request) -> BackfillManager | None:
    manager = getattr(request.app.state, "backfill_manager", None)
    if isinstance(manager, BackfillManager):
        return manager
    return None


class ActiveMarketSubscriptionStreamSummary(BaseModel):
    """Per-stream summary enriched with coordinator state."""

    stream_type: str = Field(..., description="Canonical stream identifier")
    enabled: bool | None = Field(
        None, description="Whether the stream is currently enabled downstream"
    )
    owner_count: int | None = Field(
        None, description="Distinct owners attached to the stream"
    )
    total_references: int | None = Field(
        None, description="Total reference count reported for the stream"
    )
    metadata: dict[str, Any] | None = Field(
        None, description="Additional metadata reported for the stream"
    )
    subscribers: list[MarketDataSubscriptionSubscriber] = Field(
        default_factory=list,
        description="Subscribers attached to the specific stream",
    )
    request_id: str | None = Field(
        None, description="Most recent downstream request identifier"
    )
    features: dict[str, Any] | None = Field(
        None, description="Feature flags specific to the stream"
    )


class ActiveMarketSubscriptionSummary(BaseModel):
    """Aggregated subscription metadata including local coordinator details."""

    subscription_id: str
    symbol: str
    sec_type: str | None = None
    timeframe: str | None = None
    enable_dom: bool | None = None
    enable_ticker: bool | None = None
    enable_bars: bool | None = None
    started_at: datetime | None = None
    owner_count: int | None = None
    owners: list[str] | None = None
    metadata: dict[str, Any] | None = None
    sources: list[str] = Field(
        default_factory=list,
        description="Services contributing to this subscription record",
    )
    subscribers: list[MarketDataSubscriptionSubscriber] = Field(
        default_factory=list,
        description="Flattened subscribers across all streams",
    )
    streams: list[ActiveMarketSubscriptionStreamSummary] = Field(
        default_factory=list,
        description="Per-stream rollup including coordinator annotations",
    )
    features: dict[str, Any] | None = Field(
        None, description="Feature flags advertised for the subscription"
    )


@router.post(
    "/subscription/start",
    response_model=MarketDataSubscriptionResponse,
    summary="Start or update a streaming market data subscription",
)
async def start_market_subscription(
    request: Request,
    payload: MarketDataSubscriptionStartRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> MarketDataSubscriptionResponse:
    client = _get_market_client(request)
    coordinator = getattr(request.app.state, "market_subscription_coordinator", None)
    if isinstance(coordinator, MarketSubscriptionCoordinator):
        try:
            await coordinator.ensure_symbol_supported(payload.symbol)
        except MarketDataServiceResponseError as exc:
            raise _handle_response_error(exc) from exc
    try:
        return await client.start_subscription(payload)
    except MarketDataServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except MarketDataServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.post(
    "/subscription/stop",
    response_model=MarketDataSubscriptionStopResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Stop an existing streaming subscription",
)
async def stop_market_subscription(
    request: Request,
    payload: MarketDataSubscriptionStopRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> MarketDataSubscriptionStopResponse:
    client = _get_market_client(request)
    try:
        return await client.stop_subscription(payload)
    except MarketDataServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except MarketDataServiceResponseError as exc:
        LOGGER.warning(
            (
                "Downstream subscription stop failed "
                "(status=%s detail=%s subscription_id=%s owner_id=%s context=%s)"
            ),
            exc.status_code,
            exc.detail,
            payload.subscription_id,
            payload.owner_id,
            exc.context,
        )
        raise _handle_response_error(exc) from exc


@router.get(
    "/subscription",
    response_model=list[MarketDataSubscriptionConfig],
    summary="List active streaming subscriptions",
)
async def list_market_subscriptions(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> list[MarketDataSubscriptionConfig]:
    client = _get_market_client(request)
    try:
        return await client.list_subscriptions()
    except MarketDataServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except MarketDataServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/subscription/active",
    response_model=list[ActiveMarketSubscriptionSummary],
    summary="List active streaming subscriptions with local coordinator metadata",
)
async def list_active_market_subscriptions(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> list[ActiveMarketSubscriptionSummary]:
    client = _get_market_client(request)
    try:
        configs = await client.list_subscriptions()
    except MarketDataServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except MarketDataServiceResponseError as exc:
        raise _handle_response_error(exc) from exc

    coordinator = getattr(request.app.state, "market_subscription_coordinator", None)
    summary_map: dict[str, ActiveMarketSubscriptionSummary] = {}
    subscription_order: list[str] = []
    summary_stream_blocks: dict[str, dict[str, dict[str, Any]]] = {}
    summary_features: dict[str, dict[str, Any]] = {}

    def _extract_timeframe_from_entry(entry: Mapping[str, Any] | None) -> str | None:
        if not isinstance(entry, Mapping):
            return None
        candidates: list[Any] = []
        metadata = entry.get("metadata")
        if isinstance(metadata, Mapping):
            candidates.append(metadata)
        payload = entry.get("payload")
        if isinstance(payload, Mapping):
            candidates.append(payload)
        for candidate in candidates:
            value = candidate.get("timeframe") if isinstance(candidate, Mapping) else None
            if isinstance(value, str):
                normalized = value.strip()
                if normalized:
                    return normalized
        return None

    def _extract_timeframe_from_snapshots(
        snapshots: Mapping[str, Any] | None,
    ) -> str | None:
        if not isinstance(snapshots, Mapping):
            return None
        for key in ("bars", "historical", "ticker", "dom"):
            entry = snapshots.get(key)
            hint = _extract_timeframe_from_entry(entry)
            if hint:
                return hint
        return None

    def _normalize_stream_name(value: Any) -> str | None:
        if not isinstance(value, str):
            return None
        token = value.strip().lower()
        if not token:
            return None
        mapping = {
            "bar": "bars",
            "bars": "bars",
            "candle": "bars",
            "candles": "bars",
            "depth": "dom",
            "order_book": "dom",
            "book": "dom",
            "l2": "dom",
            "dom": "dom",
            "ticker": "ticker",
            "tick": "ticker",
            "price": "ticker",
            "quotes": "ticker",
        }
        return mapping.get(token, token)

    def _parse_stream_block(
        value: Any,
    ) -> tuple[dict[str, Any], dict[str, Any], list[Mapping[str, Any]]]:
        block: dict[str, Any] = {}
        feature_payload: dict[str, Any] = {}
        subscriber_entries: list[Mapping[str, Any]] = []
        if not isinstance(value, Mapping):
            return block, feature_payload, subscriber_entries

        enabled = value.get("enabled")
        if isinstance(enabled, bool):
            block["enabled"] = enabled
        elif isinstance(enabled, (int, float)) and not isinstance(enabled, bool):
            block["enabled"] = bool(enabled)

        owner_count = value.get("owner_count")
        if isinstance(owner_count, (int, float)) and not isinstance(owner_count, bool):
            block["owner_count"] = int(owner_count)

        total_references = value.get("total_references")
        if isinstance(total_references, (int, float)) and not isinstance(
            total_references, bool
        ):
            block["total_references"] = int(total_references)

        metadata = value.get("metadata")
        if isinstance(metadata, Mapping):
            block["metadata"] = dict(metadata)

        request_id = value.get("request_id")
        if isinstance(request_id, str):
            request_str = request_id.strip()
            if request_str:
                block["request_id"] = request_str
        elif isinstance(request_id, (int, float)) and not isinstance(request_id, bool):
            if isinstance(request_id, float) and not request_id.is_integer():
                block["request_id"] = str(request_id)
            else:
                block["request_id"] = str(int(request_id))

        features_value = value.get("features")
        if isinstance(features_value, Mapping):
            feature_payload = {key: features_value[key] for key in features_value}

        subscribers_value = value.get("subscribers")
        if isinstance(subscribers_value, Mapping):
            subscriber_entries.append(subscribers_value)
        elif isinstance(subscribers_value, Sequence) and not isinstance(
            subscribers_value, (str, bytes, bytearray)
        ):
            for entry in subscribers_value:
                if isinstance(entry, Mapping):
                    subscriber_entries.append(entry)

        return block, feature_payload, subscriber_entries

    def _merge_feature_entry(target: dict[str, Any], key: Any, payload: Any) -> None:
        if isinstance(key, str):
            normalized = _normalize_stream_name(key) or key.strip() or None
        else:
            normalized = None
        if not normalized:
            return
        if isinstance(payload, Mapping):
            existing = target.get(normalized)
            if isinstance(existing, Mapping):
                merged = dict(existing)
                for feature_key, feature_value in payload.items():
                    merged[feature_key] = feature_value
                target[normalized] = merged
            else:
                target[normalized] = {key: value for key, value in payload.items()}
        elif payload is not None:
            target[normalized] = payload

    def _prepare_account_stream_entry(
        value: Any, *, stream_hint: str | None = None
    ) -> dict[str, Any] | None:
        mapping_candidate: Mapping[str, Any] | None = None
        if isinstance(value, Mapping):
            mapping_candidate = value
        elif stream_hint is not None and isinstance(value, Mapping):  # pragma: no cover
            mapping_candidate = value
        entry: dict[str, Any]
        if mapping_candidate is not None:
            entry = {key: mapping_candidate[key] for key in mapping_candidate}
            stream_value: Any = None
            for key in ("stream_type", "stream", "name", "type"):
                candidate = entry.get(key)
                if isinstance(candidate, str):
                    stream_value = candidate
                    break
            if stream_value is None and stream_hint:
                stream_value = stream_hint
            normalized = (
                _normalize_stream_name(stream_value)
                if isinstance(stream_value, str)
                else None
            )
            if not normalized:
                return None
            entry["stream_type"] = normalized
            return entry
        if isinstance(value, str):
            normalized = _normalize_stream_name(value)
            if not normalized:
                return None
            return {"stream_type": normalized}
        if stream_hint:
            normalized = _normalize_stream_name(stream_hint)
            if not normalized:
                return None
            return {"stream_type": normalized}
        return None

    def _merge_metadata_payload(
        *payloads: Mapping[str, Any] | None,
    ) -> dict[str, Any] | None:
        merged: dict[str, Any] = {}
        for payload in payloads:
            if not isinstance(payload, Mapping):
                continue
            for key, value in payload.items():
                if key not in merged:
                    merged[key] = value
        return merged or None

    for config in configs:
        timeframe: str | None = (
            config.timeframe.strip() if isinstance(config.timeframe, str) else None
        )
        started_at: datetime | None = None
        owner_count: int | None = None
        owners: list[str] | None = None
        record_snapshots: Mapping[str, Any] | None = None
        config_snapshots: Mapping[str, Any] | None = None
        features_map: dict[str, Any] = {}

        raw_features = getattr(config, "features", None)
        if isinstance(raw_features, Mapping):
            for key, value in raw_features.items():
                _merge_feature_entry(features_map, key, value)

        snapshots_obj = getattr(config, "snapshots", None)
        if snapshots_obj is not None:
            if isinstance(snapshots_obj, Mapping):
                config_snapshots = snapshots_obj
            elif hasattr(snapshots_obj, "model_dump") and callable(
                getattr(snapshots_obj, "model_dump")
            ):
                try:
                    config_snapshots = snapshots_obj.model_dump(
                        mode="python", exclude_none=True
                    )
                except TypeError:
                    config_snapshots = snapshots_obj.model_dump()

        record: Any | None = None
        if isinstance(coordinator, MarketSubscriptionCoordinator):
            record = await coordinator.get_subscription_record(config.subscription_id)
            if record is not None:
                started_at = record.started_at
                owner_count = len(record.owners)
                if record.owners:
                    try:
                        owners = sorted(record.owners.keys())
                    except Exception:
                        owners = list(record.owners.keys())
                timeframe = record.timeframe or timeframe
                record_snapshots = getattr(record, "snapshots", None)

        subscribers: list[MarketDataSubscriptionSubscriber] = []
        seen_subscribers: set[tuple[str | None, str | None, str | None]] = set()

        def _append_subscriber(
            candidate: MarketDataSubscriptionSubscriber | Mapping[str, Any]
        ) -> None:
            try:
                if isinstance(candidate, MarketDataSubscriptionSubscriber):
                    model = candidate.model_copy(deep=True)
                else:
                    model = MarketDataSubscriptionSubscriber.model_validate(candidate)
            except Exception:
                return
            key = (model.stream, model.owner_id, model.source)
            if key in seen_subscribers:
                return
            seen_subscribers.add(key)
            subscribers.append(model)

        stream_blocks: dict[str, dict[str, Any]] = {}
        raw_streams = getattr(config, "streams", None)
        if isinstance(raw_streams, Mapping):
            for key, value in raw_streams.items():
                normalized_stream = _normalize_stream_name(key)
                if not normalized_stream:
                    continue
                block, block_features, block_subscribers = _parse_stream_block(value)
                if block:
                    stream_blocks[normalized_stream] = block
                else:
                    stream_blocks.setdefault(normalized_stream, {})
                if block_features:
                    _merge_feature_entry(features_map, normalized_stream, block_features)
                for entry in block_subscribers:
                    _append_subscriber(entry)
        summary_stream_blocks[config.subscription_id] = stream_blocks

        for subscriber in config.subscribers:
            _append_subscriber(subscriber)

        if record is not None:
            record_subscribers = getattr(record, "subscribers", None)
            if isinstance(record_subscribers, Sequence) and not isinstance(
                record_subscribers, (str, bytes, bytearray)
            ):
                for entry in record_subscribers:
                    if isinstance(entry, Mapping):
                        _append_subscriber(entry)
            record_features = getattr(record, "features", None)
            if isinstance(record_features, Mapping):
                for key, value in record_features.items():
                    _merge_feature_entry(features_map, key, value)

        summary_features[config.subscription_id] = dict(features_map)

        if owner_count is None and subscribers:
            owner_ids = {
                subscriber.owner_id for subscriber in subscribers if subscriber.owner_id
            }
            if owner_ids:
                owner_count = len(owner_ids)
                owners = sorted(owner_ids)
        timeframe_hint: str | None = None
        if timeframe_hint is None and config_snapshots:
            timeframe_hint = _extract_timeframe_from_snapshots(config_snapshots)
        if timeframe_hint is None and record_snapshots:
            timeframe_hint = _extract_timeframe_from_snapshots(record_snapshots)
        if timeframe_hint is None and isinstance(config.metadata, Mapping):
            tf_candidate = config.metadata.get("timeframe")
            if isinstance(tf_candidate, str) and tf_candidate.strip():
                timeframe_hint = tf_candidate.strip()
        if timeframe_hint is None:
            for subscriber in subscribers:
                metadata = subscriber.metadata or {}
                if isinstance(metadata, Mapping):
                    tf_candidate = metadata.get("timeframe")
                    if isinstance(tf_candidate, str) and tf_candidate.strip():
                        timeframe_hint = tf_candidate.strip()
                        break
        if timeframe is None and timeframe_hint:
            timeframe = timeframe_hint
        metadata_copy = (
            dict(config.metadata) if isinstance(config.metadata, Mapping) else None
        )
        sources: list[str] = []
        for subscriber in subscribers:
            if subscriber.source and subscriber.source not in sources:
                sources.append(subscriber.source)
        if not sources:
            sources.append("market-data-service")
        summary_map[config.subscription_id] = ActiveMarketSubscriptionSummary(
            subscription_id=config.subscription_id,
            symbol=config.symbol,
            sec_type=config.sec_type,
            timeframe=timeframe,
            enable_dom=config.enable_dom,
            enable_ticker=config.enable_ticker,
            enable_bars=config.enable_bars,
            started_at=started_at,
            owner_count=owner_count,
            owners=owners,
            metadata=metadata_copy,
            sources=sources,
            subscribers=subscribers,
        )
        subscription_order.append(config.subscription_id)

    account_client: AccountServiceClient | None = None
    try:
        account_client, _ = await _get_account_client(request)
    except Exception:  # pragma: no cover - defensive fallback
        account_client = None

    account_items = []
    if isinstance(account_client, AccountServiceClient):
        try:
            response = await account_client.fetch_market_subscriptions()
            account_items = response.items
        except AccountServiceUnavailable as exc:
            LOGGER.warning(
                "Account service unavailable when listing subscriptions", exc_info=exc
            )
        except AccountServiceResponseError as exc:
            LOGGER.warning(
                "Account service responded with error when listing subscriptions",
                extra={
                    "account_service.status_code": exc.status_code,
                    "account_service.detail": exc.detail,
                },
            )

    for record in account_items:
        subscription_key = record.subscription_id or record.symbol or ""
        if not subscription_key:
            subscription_key = (
                f"account::{record.symbol}" if record.symbol else "account::unknown"
            )
        summary = summary_map.get(subscription_key)
        stream_blocks = summary_stream_blocks.setdefault(subscription_key, {})
        feature_snapshot = summary_features.setdefault(subscription_key, {})
        metadata = record.metadata or {}
        sanitized_metadata = dict(metadata)
        summary_symbol = record.symbol or (summary.symbol if summary else subscription_key)
        timeframe_hint = None
        tf_candidate = sanitized_metadata.get("timeframe")
        if isinstance(tf_candidate, str) and tf_candidate.strip():
            timeframe_hint = tf_candidate.strip()
        account_source = (
            record.source
            or sanitized_metadata.get("source")
            or "account-service"
        )
        subscriber_metadata_base = {
            key: value
            for key, value in sanitized_metadata.items()
            if key not in {"source", "sec_type"}
        }

        if summary is None:
            summary = ActiveMarketSubscriptionSummary(
                subscription_id=subscription_key,
                symbol=summary_symbol,
                sec_type=sanitized_metadata.get("sec_type"),
                timeframe=timeframe_hint,
                enable_dom=None,
                enable_ticker=None,
                enable_bars=None,
                metadata=sanitized_metadata or None,
                sources=[account_source],
            )
            summary_map[subscription_key] = summary
            subscription_order.append(subscription_key)
            summary_stream_blocks[subscription_key] = stream_blocks
            summary_features[subscription_key] = feature_snapshot
        else:
            summary.symbol = summary_symbol
            if summary.metadata is None and sanitized_metadata:
                summary.metadata = dict(sanitized_metadata)
            elif sanitized_metadata:
                merged = dict(summary.metadata or {})
                for key, value in sanitized_metadata.items():
                    merged.setdefault(key, value)
                summary.metadata = merged or None
            if summary.sec_type is None and sanitized_metadata.get("sec_type"):
                summary.sec_type = sanitized_metadata.get("sec_type")
            if summary.timeframe is None and timeframe_hint:
                summary.timeframe = timeframe_hint
            if account_source and account_source not in summary.sources:
                summary.sources.append(account_source)

        raw_stream_spec = record.streams
        account_stream_entries: list[dict[str, Any]] = []
        if isinstance(raw_stream_spec, Mapping):
            for key, value in raw_stream_spec.items():
                entry = _prepare_account_stream_entry(value, stream_hint=str(key))
                if entry:
                    account_stream_entries.append(entry)
        elif isinstance(raw_stream_spec, Sequence) and not isinstance(
            raw_stream_spec, (str, bytes, bytearray)
        ):
            for item in raw_stream_spec:
                entry = _prepare_account_stream_entry(item)
                if entry:
                    account_stream_entries.append(entry)
        else:
            entry = _prepare_account_stream_entry(raw_stream_spec)
            if entry:
                account_stream_entries.append(entry)

        if not account_stream_entries:
            account_stream_entries.append({"stream_type": "ticker"})

        for entry in account_stream_entries:
            stream_type = entry.get("stream_type")
            if not isinstance(stream_type, str):
                continue
            normalized_stream = _normalize_stream_name(stream_type)
            if not normalized_stream:
                continue
            stream_type = normalized_stream
            stream_block = stream_blocks.setdefault(stream_type, {})

            owner_count_value = entry.get("owner_count")
            if isinstance(owner_count_value, (int, float)) and not isinstance(
                owner_count_value, bool
            ):
                parsed_owner_count = int(owner_count_value)
                existing_owner_count = stream_block.get("owner_count")
                if not isinstance(existing_owner_count, int) or (
                    parsed_owner_count > existing_owner_count
                ):
                    stream_block["owner_count"] = parsed_owner_count

            total_refs_value = entry.get("total_references")
            if isinstance(total_refs_value, (int, float)) and not isinstance(
                total_refs_value, bool
            ):
                parsed_refs = int(total_refs_value)
                if parsed_refs >= 0:
                    stream_block["total_references"] = parsed_refs

            enabled_value = entry.get("enabled")
            if isinstance(enabled_value, bool):
                stream_block["enabled"] = enabled_value
            elif isinstance(enabled_value, (int, float)) and not isinstance(
                enabled_value, bool
            ):
                stream_block["enabled"] = bool(enabled_value)

            entry_request_id = entry.get("request_id")
            if isinstance(entry_request_id, str):
                request_normalized = entry_request_id.strip()
                if request_normalized:
                    stream_block["request_id"] = request_normalized

            entry_metadata = entry.get("metadata")
            if isinstance(entry_metadata, Mapping):
                existing_metadata = stream_block.get("metadata")
                merged_metadata = _merge_metadata_payload(
                    existing_metadata if isinstance(existing_metadata, Mapping) else None,
                    entry_metadata,
                )
                if merged_metadata is not None:
                    stream_block["metadata"] = merged_metadata
                if timeframe_hint is None:
                    tf_candidate = entry_metadata.get("timeframe")
                    if isinstance(tf_candidate, str) and tf_candidate.strip():
                        timeframe_hint = tf_candidate.strip()

            entry_features = entry.get("features")
            if isinstance(entry_features, Mapping):
                _merge_feature_entry(feature_snapshot, stream_type, entry_features)

            if isinstance(entry, Mapping):
                extra_features = entry.get("feature")
                if isinstance(extra_features, Mapping):  # pragma: no cover - backward compat
                    _merge_feature_entry(feature_snapshot, stream_type, extra_features)

            raw_subscribers = entry.get("subscribers") if isinstance(entry, Mapping) else None
            subscriber_candidates: list[Any] = []
            if isinstance(raw_subscribers, Mapping):
                subscriber_candidates.append(raw_subscribers)
            elif isinstance(raw_subscribers, Sequence) and not isinstance(
                raw_subscribers, (str, bytes, bytearray)
            ):
                for candidate in raw_subscribers:
                    if isinstance(candidate, (Mapping, str)):
                        subscriber_candidates.append(candidate)

            entry_owner_id = entry.get("owner_id") if isinstance(entry, Mapping) else None
            if isinstance(entry_owner_id, str):
                entry_owner_id = entry_owner_id.strip() or None
            default_owner_id = entry_owner_id or (
                record.owner_id.strip() if isinstance(record.owner_id, str) else None
            )

            entry_source = entry.get("source") if isinstance(entry, Mapping) else None
            if isinstance(entry_source, str):
                entry_source = entry_source.strip() or None
            default_source = entry_source or account_source

            if not subscriber_candidates and default_owner_id:
                default_metadata = _merge_metadata_payload(
                    subscriber_metadata_base,
                    entry_metadata if isinstance(entry_metadata, Mapping) else None,
                )
                payload: dict[str, Any] = {
                    "stream": stream_type,
                    "owner_id": default_owner_id,
                    "source": default_source,
                }
                if default_metadata:
                    payload["metadata"] = default_metadata
                subscriber_candidates.append(payload)

            stream_owner_ids: set[str] = set()
            for candidate in subscriber_candidates:
                if isinstance(candidate, Mapping):
                    candidate_payload = {key: candidate[key] for key in candidate}
                elif isinstance(candidate, str):
                    candidate_payload = {"owner_id": candidate}
                else:
                    continue
                candidate_payload.setdefault("stream", stream_type)
                candidate_payload.setdefault("source", default_source)
                if not candidate_payload.get("owner_id") and default_owner_id:
                    candidate_payload["owner_id"] = default_owner_id
                owner_value = candidate_payload.get("owner_id")
                if isinstance(owner_value, str):
                    owner_value = owner_value.strip()
                    candidate_payload["owner_id"] = owner_value or None
                metadata_payload = candidate_payload.get("metadata")
                merged_metadata = _merge_metadata_payload(
                    subscriber_metadata_base,
                    entry_metadata if isinstance(entry_metadata, Mapping) else None,
                    metadata_payload if isinstance(metadata_payload, Mapping) else None,
                )
                if merged_metadata is not None:
                    candidate_payload["metadata"] = merged_metadata
                else:
                    candidate_payload.pop("metadata", None)
                try:
                    subscriber_model = MarketDataSubscriptionSubscriber.model_validate(
                        candidate_payload
                    )
                except Exception:
                    continue
                existing = next(
                    (
                        sub
                        for sub in summary.subscribers
                        if sub.owner_id == subscriber_model.owner_id
                        and sub.source == subscriber_model.source
                        and _normalize_stream_name(sub.stream or "")
                        == _normalize_stream_name(subscriber_model.stream or "")
                    ),
                    None,
                )
                if existing is None:
                    summary.subscribers.append(subscriber_model)
                    current_model = subscriber_model
                else:
                    current_model = existing
                if current_model.owner_id:
                    stream_owner_ids.add(current_model.owner_id)
                if timeframe_hint is None and isinstance(
                    current_model.metadata, Mapping
                ):
                    tf_candidate = current_model.metadata.get("timeframe")
                    if isinstance(tf_candidate, str) and tf_candidate.strip():
                        timeframe_hint = tf_candidate.strip()
            if stream_owner_ids:
                existing_owner_count = stream_block.get("owner_count")
                if not isinstance(existing_owner_count, int) or (
                    len(stream_owner_ids) > existing_owner_count
                ):
                    stream_block["owner_count"] = len(stream_owner_ids)

        if summary.timeframe is None and timeframe_hint:
            summary.timeframe = timeframe_hint

    stream_priority = ("dom", "ticker", "bars")

    def _extract_feature_enabled(value: Any) -> bool | None:
        if isinstance(value, Mapping):
            candidate = value.get("enabled")
            if isinstance(candidate, bool):
                return candidate
            if isinstance(candidate, (int, float)) and not isinstance(candidate, bool):
                return bool(candidate)
        elif isinstance(value, bool):
            return value
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            return bool(value)
        return None

    for subscription_id, summary in summary_map.items():
        owner_ids: set[str] = set(summary.owners or [])
        for subscriber in summary.subscribers:
            if subscriber.owner_id:
                owner_ids.add(subscriber.owner_id)
            if subscriber.source and subscriber.source not in summary.sources:
                summary.sources.append(subscriber.source)
        owner_ids.discard("")
        if owner_ids:
            summary.owners = sorted(owner_ids)
            summary.owner_count = len(summary.owners)
        else:
            summary.owners = None
            if not summary.owner_count:
                summary.owner_count = None

        raw_stream_blocks = summary_stream_blocks.get(subscription_id, {})
        raw_features = summary_features.get(subscription_id, {})

        normalized_features: dict[str, Any] = {}
        for key, value in raw_features.items():
            normalized_key = _normalize_stream_name(key) if isinstance(key, str) else None
            if normalized_key is None and isinstance(key, str):
                normalized_key = key.strip() or None
            if not normalized_key:
                continue
            if isinstance(value, Mapping):
                normalized_features[normalized_key] = dict(value)
            else:
                normalized_features[normalized_key] = value
        features_map = normalized_features

        for stream_name, attr in (
            ("dom", "enable_dom"),
            ("ticker", "enable_ticker"),
            ("bars", "enable_bars"),
        ):
            feature_enabled = _extract_feature_enabled(features_map.get(stream_name))
            if feature_enabled is not None:
                setattr(summary, attr, feature_enabled)
            else:
                current = getattr(summary, attr)
                if current is not None:
                    setattr(summary, attr, bool(current))

        available_streams: list[str] = []
        seen_streams: set[str] = set()

        def _register_stream_name(name: Any) -> None:
            normalized = _normalize_stream_name(name) if isinstance(name, str) else None
            if not normalized and isinstance(name, str):
                normalized = name.strip().lower() or None
            if normalized and normalized not in seen_streams:
                seen_streams.add(normalized)
                available_streams.append(normalized)

        for stream_key in raw_stream_blocks.keys():
            _register_stream_name(stream_key)
        for feature_key in features_map.keys():
            _register_stream_name(feature_key)
        for subscriber in summary.subscribers:
            _register_stream_name(subscriber.stream)

        ordered_streams: list[str] = []
        for preferred in stream_priority:
            if preferred in seen_streams:
                ordered_streams.append(preferred)
        for stream_name in available_streams:
            if stream_name not in ordered_streams:
                ordered_streams.append(stream_name)

        stream_summaries: list[ActiveMarketSubscriptionStreamSummary] = []
        for stream_name in ordered_streams:
            block = raw_stream_blocks.get(stream_name, {})
            block_owner_count = block.get("owner_count")
            if not isinstance(block_owner_count, int):
                block_owner_count = None
            block_total_refs = block.get("total_references")
            if not isinstance(block_total_refs, int):
                block_total_refs = None
            metadata_obj = block.get("metadata") if isinstance(block, Mapping) else None
            metadata_payload = (
                dict(metadata_obj)
                if isinstance(metadata_obj, Mapping)
                else None
            )
            request_id_value = block.get("request_id") if isinstance(block, Mapping) else None
            request_id = request_id_value if isinstance(request_id_value, str) else None
            stream_subscribers = [
                subscriber.model_copy(deep=True)
                for subscriber in summary.subscribers
                if _normalize_stream_name(subscriber.stream) == stream_name
            ]
            stream_owner_ids = {
                subscriber.owner_id
                for subscriber in stream_subscribers
                if subscriber.owner_id
            }
            if stream_owner_ids:
                unique_owner_count = len(stream_owner_ids)
                if (
                    block_owner_count is None
                    or unique_owner_count > block_owner_count
                ):
                    block_owner_count = unique_owner_count
            enabled_flag: bool | None
            enabled_value = block.get("enabled") if isinstance(block, Mapping) else None
            if isinstance(enabled_value, bool):
                enabled_flag = enabled_value
            elif isinstance(enabled_value, (int, float)) and not isinstance(enabled_value, bool):
                enabled_flag = bool(enabled_value)
            else:
                enabled_flag = _extract_feature_enabled(features_map.get(stream_name))
                if enabled_flag is None:
                    attr = {
                        "dom": "enable_dom",
                        "ticker": "enable_ticker",
                        "bars": "enable_bars",
                    }.get(stream_name)
                    if attr is not None:
                        enabled_flag = getattr(summary, attr)
            features_entry = features_map.get(stream_name)
            features_payload = (
                dict(features_entry) if isinstance(features_entry, Mapping) else None
            )

            stream_summaries.append(
                ActiveMarketSubscriptionStreamSummary(
                    stream_type=stream_name,
                    enabled=enabled_flag if enabled_flag is not None else None,
                    owner_count=block_owner_count,
                    total_references=block_total_refs,
                    metadata=metadata_payload,
                    subscribers=stream_subscribers,
                    request_id=request_id,
                    features=features_payload,
                )
            )

        stream_summary_map = {entry.stream_type: entry for entry in stream_summaries}
        for stream_name, attr in (
            ("dom", "enable_dom"),
            ("ticker", "enable_ticker"),
            ("bars", "enable_bars"),
        ):
            stream_entry = stream_summary_map.get(stream_name)
            if stream_entry is None:
                continue
            if stream_entry.enabled is not None:
                setattr(summary, attr, bool(stream_entry.enabled))
            elif getattr(summary, attr) is None and (
                (stream_entry.owner_count or 0) > 0
                or (stream_entry.subscribers or [])
            ):
                setattr(summary, attr, True)

        summary.streams = stream_summaries
        summary.features = features_map or None
        if summary.sources:
            summary.sources = list(dict.fromkeys(summary.sources))

    return [summary_map[key] for key in subscription_order if key in summary_map]

@router.get(
    "/bar/latest",
    response_model=MarketLatestBarResponse,
    summary="Fetch the most recent bar for a subscription",
)
async def get_latest_bar(
    request: Request,
    subscription_id: str = Query(..., min_length=1),
    force_refresh: bool = Query(
        False, description="Force refresh from IB for the latest bar"
    ),
    user: AuthenticatedUser = Depends(get_current_user),
) -> MarketLatestBarResponse:
    client = _get_market_client(request)
    try:
        return await client.fetch_latest_bar(subscription_id, force_refresh=force_refresh)
    except MarketDataServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except MarketDataServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/ticker/latest",
    response_model=MarketLatestTickerResponse,
    summary="Fetch the most recent ticker snapshot for a subscription",
)
async def get_latest_ticker(
    request: Request,
    subscription_id: str = Query(..., min_length=1),
    user: AuthenticatedUser = Depends(get_current_user),
) -> MarketLatestTickerResponse:
    client = _get_market_client(request)
    try:
        return await client.fetch_latest_ticker(subscription_id)
    except MarketDataServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except MarketDataServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/dom/latest",
    response_model=MarketLatestDOMResponse,
    summary="Fetch the most recent DOM snapshot for a subscription",
)
async def get_latest_dom(
    request: Request,
    subscription_id: str = Query(..., min_length=1),
    user: AuthenticatedUser = Depends(get_current_user),
) -> MarketLatestDOMResponse:
    client = _get_market_client(request)
    try:
        return await client.fetch_latest_dom(subscription_id)
    except MarketDataServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except MarketDataServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/price",
    response_model=MarketDataPriceResponse,
    summary="Return a simplified price snapshot derived from the latest ticker",
)
async def get_latest_price(
    request: Request,
    subscription_id: str = Query(..., min_length=1),
    user: AuthenticatedUser = Depends(get_current_user),
) -> MarketDataPriceResponse:
    client = _get_market_client(request)
    try:
        return await client.fetch_latest_price(subscription_id)
    except MarketDataServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except MarketDataServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/historical",
    response_model=MarketDataRangeResponse,
    summary="Get cached historical market data",
)
async def get_historical_market_data(
    request: Request,
    symbol: str = Query(..., min_length=1, description="Symbol identifier"),
    timeframe: str | None = Query(None, description="Source timeframe to query"),
    start: datetime | None = Query(None, description="Inclusive start timestamp"),
    end: datetime | None = Query(None, description="Inclusive end timestamp"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> MarketDataRangeResponse:
    client = _get_market_client(request)
    try:
        return await client.fetch_historical(
            symbol=symbol,
            timeframe=timeframe,
            start=start,
            end=end,
        )
    except MarketDataServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except MarketDataServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/kline",
    response_model=MarketDataKlineResponse,
    summary="Aggregate historical market data",
)
async def get_kline_market_data(
    request: Request,
    symbol: str = Query(..., min_length=1, description="Symbol identifier"),
    interval_seconds: int = Query(..., gt=0, description="Aggregation interval in seconds"),
    duration_seconds: int = Query(..., gt=0, description="Total duration to cover in seconds"),
    timeframe: str | None = Query(None, description="Source timeframe to query"),
    end: datetime | None = Query(None, description="End timestamp for aggregation"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> MarketDataKlineResponse:
    client = _get_market_client(request)
    try:
        return await client.fetch_kline(
            symbol=symbol,
            interval_seconds=interval_seconds,
            duration_seconds=duration_seconds,
            timeframe=timeframe,
            end=end,
        )
    except MarketDataServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except MarketDataServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/availability",
    response_model=MarketDataAvailability,
    summary="Get cached market data availability",
)
async def get_market_availability(
    request: Request,
    symbol: str = Query(..., min_length=1, description="Symbol identifier"),
    timeframe: str | None = Query(None, description="Source timeframe to query"),
    refresh: bool = Query(
        False,
        description="Force downstream index refresh before responding",
    ),
    user: AuthenticatedUser = Depends(get_current_user),
) -> MarketDataAvailability:
    client = _get_market_client(request)
    try:
        availability = await client.fetch_availability(
            symbol=symbol,
            timeframe=timeframe,
            refresh=refresh,
        )
    except MarketDataServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except MarketDataServiceResponseError as exc:
        raise _handle_response_error(exc) from exc

    needs_backfill = (
        availability.status == "missing"
        and availability.suggested_start is not None
        and availability.suggested_end is not None
    )
    if needs_backfill:
        manager = _get_backfill_manager(request)
        if manager is not None:
            try:
                job = await manager.find_job(
                    symbol,
                    availability.data_type,
                    availability.suggested_start,
                    availability.suggested_end,
                )
                if job is None:
                    job = await manager.enqueue_backfill(
                        symbol,
                        availability.data_type,
                        availability.suggested_start,
                        availability.suggested_end,
                        metadata={"source": "market-availability"},
                    )
            except ValueError as exc:
                LOGGER.warning(
                    "Failed to enqueue backfill for %s (%s): %s",
                    symbol,
                    availability.data_type,
                    exc,
                )
            else:
                availability = availability.model_copy(
                    update={
                        "pending_backfill": True,
                        "backfill_job_id": job.id,
                    }
                )

    return availability


compat_router.include_router(router)
