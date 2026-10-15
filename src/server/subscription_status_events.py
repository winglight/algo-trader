"""Subscription status snapshots on joins; live changes come from runtime events."""
from __future__ import annotations

import asyncio
import json
import logging
from contextlib import suppress
from typing import Any, Awaitable, Callable, Mapping

LOGGER = logging.getLogger(__name__)


class SubscriptionStatusRelay:
    def __init__(self, load: Callable[[], Awaitable[list[dict[str, Any]]]], hub: Any,
                 topic: str = "strategy_spec.subscription_status") -> None:
        self._load = load
        self._hub = hub
        self._topic = topic
        self._task: asyncio.Task | None = None
        self._versions: dict[int, int] = {}
        self._signatures: dict[int, str] = {}

    @staticmethod
    def _deployment_id(payload: Mapping[str, Any]) -> int:
        try:
            return int(payload.get("deploymentId") or payload.get("deployment_id") or 0)
        except (TypeError, ValueError):
            return 0

    async def _deliver(self, payload: Mapping[str, Any], *, force: bool = False) -> None:
        if not self._hub.has_subscribers(self._topic):
            return
        deployment_id = self._deployment_id(payload)
        signature = json.dumps({key: value for key, value in payload.items()
                                if key not in {"publishedAt", "source"}},
                               sort_keys=True, separators=(",", ":"), default=str)
        if not force and deployment_id > 0 and self._signatures.get(deployment_id) == signature:
            return
        await self._hub.broadcast(self._topic, dict(payload))
        if deployment_id > 0:
            self._signatures[deployment_id] = signature

    async def publish(self, payload: Mapping[str, Any]) -> None:
        deployment_id = self._deployment_id(payload)
        self._versions[deployment_id] = self._versions.get(deployment_id, 0) + 1
        await self._deliver(payload)

    async def subscription_changed(self) -> None:
        if not self._hub.has_subscribers(self._topic):
            await self.close()
        elif self._task is None or self._task.done():
            self._task = asyncio.create_task(self._capture(), name="strategy-spec-subscription-status-join")

    async def _capture(self) -> None:
        versions = dict(self._versions)
        try:
            for payload in await self._load():
                deployment_id = self._deployment_id(payload)
                # A committed runtime event received during the read takes precedence.
                if self._versions.get(deployment_id, 0) == versions.get(deployment_id, 0):
                    await self._deliver(payload, force=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.exception("Strategy Spec subscription status snapshot failed; awaiting source or join")

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None
