"""Event broadcasting helpers for scanner strategies."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any, Mapping, Sequence

from ..types import StrategyIdentifier, normalize_strategy_identifier
from .hierarchy import StrategyOwnerContext
from ...redis_client.pubsub import PubSubChannel

__all__ = ["ScannerEventPublisher"]


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ScannerEventPublisher:
    """Publish scanner lifecycle events to Redis channels."""

    def __init__(
        self,
        pubsub: PubSubChannel,
        *,
        children_channel: str,
        results_channel: str,
        channel_prefix: str = "",
        logger: logging.Logger | None = None,
    ) -> None:
        self._pubsub = pubsub
        self._children_channel = self._apply_prefix(channel_prefix, children_channel)
        self._results_channel = self._apply_prefix(channel_prefix, results_channel)
        self._logger = logger or logging.getLogger(__name__)

    @staticmethod
    def _apply_prefix(prefix: str, channel: str) -> str:
        if prefix and channel:
            return f"{prefix}{channel}"
        return channel

    @staticmethod
    def _normalise_identifier(value: StrategyIdentifier | str | None) -> str | None:
        identifier = normalize_strategy_identifier(value)
        if identifier is not None:
            return str(identifier)
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    @staticmethod
    def _serialize_child(context: StrategyOwnerContext) -> dict[str, Any]:
        metadata: Mapping[str, Any]
        try:
            metadata = dict(context.metadata)
        except Exception:  # pragma: no cover - defensive copy
            metadata = {}
        payload: dict[str, Any] = {
            "key": context.key,
            "strategy_id": ScannerEventPublisher._normalise_identifier(
                context.strategy_id
            ),
            "metrics_owner_id": ScannerEventPublisher._normalise_identifier(
                context.metrics_owner_id
            ),
            "parent_key": context.parent_key,
            "parent_id": ScannerEventPublisher._normalise_identifier(context.parent_id),
            "symbol": context.symbol,
            "metadata": metadata,
        }
        return payload

    async def publish_children(
        self,
        parent: Mapping[str, Any],
        contexts: Sequence[StrategyOwnerContext],
    ) -> None:
        if not self._children_channel:
            return
        payload = {
            "type": "scanner_children",
            "timestamp": _iso_now(),
            "parent": dict(parent),
            "children": [self._serialize_child(context) for context in contexts],
        }
        await self._safe_publish(self._children_channel, payload)

    async def publish_results(
        self, strategy_id: StrategyIdentifier | str, snapshot: Mapping[str, Any]
    ) -> None:
        if not self._results_channel:
            return
        scanner_state = snapshot.get("scanner")
        if not isinstance(scanner_state, Mapping):
            return
        payload = {
            "type": "scanner_results",
            "timestamp": _iso_now(),
            "strategy_id": self._normalise_identifier(strategy_id),
            "scanner": dict(scanner_state),
        }
        refreshed_at = snapshot.get("refreshed_at")
        if isinstance(refreshed_at, str):
            payload["refreshed_at"] = refreshed_at
        await self._safe_publish(self._results_channel, payload)

    async def _safe_publish(self, channel: str, payload: Mapping[str, Any]) -> None:
        try:
            await self._pubsub.publish(channel, payload)
        except Exception:  # pragma: no cover - network failures should not bubble
            self._logger.exception(
                "Failed to publish scanner event on channel %s", channel
            )
