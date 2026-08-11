"""Durable side-effect boundary for Screener events."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from contextlib import suppress
from enum import StrEnum
from typing import Any, Mapping

import httpx

from ati_shared_sdk.redis_client.pubsub import PubSubChannel
from ati_shared_sdk.shared.service_config import ServiceConfigResolver

from .compiler import ScreenerDefinition
from .repository import ScreenersRepository


LOGGER = logging.getLogger(__name__)
NOTIFICATION_REQUEST_CHANNEL = "screeners.notification.request"
NOTIFICATION_RESULT_CHANNEL = "screeners.notification.result"


class ScreenerActionBlocked(RuntimeError):
    def __init__(self, code: str, detail: Any = None) -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail


class ScreenerActionType(StrEnum):
    BROWSER_NOTIFICATION = "BROWSER_NOTIFICATION"
    TELEGRAM_NOTIFICATION = "TELEGRAM_NOTIFICATION"
    CREATE_DEPLOYMENT = "CREATE_DEPLOYMENT"


class ScreenerActionCoordinator:
    """Persist before dispatch and consume explicit delivery outcomes."""

    def __init__(
        self,
        *,
        repository: ScreenersRepository,
        pubsub: PubSubChannel | None,
        strategy_spec_resolver: ServiceConfigResolver,
        request_timeout_seconds: float = 10.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.repository = repository
        self.pubsub = pubsub
        self.strategy_spec_resolver = strategy_spec_resolver
        self.request_timeout_seconds = request_timeout_seconds
        self.request_timeout_seconds = request_timeout_seconds
        self._client = http_client
        self._owns_client = http_client is None
        self._result_task: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    async def start(self) -> None:
        if self.pubsub is not None and self._result_task is None:
            self._result_task = asyncio.create_task(
                self._listen_notification_results(),
                name="screeners-notification-results",
            )
        for action in await self.repository.recoverable_screener_actions():
            if action["status"] == "RUNNING":
                await self.repository.update_screener_action(
                    str(action["action_id"]), status="PENDING"
                )
                action["status"] = "PENDING"
            self._schedule(self._execute(action))

    async def close(self) -> None:
        if self._result_task is not None:
            self._result_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._result_task
            self._result_task = None
        for task in tuple(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        if self._owns_client and self._client is not None:
            await self._client.aclose()

    async def handle_event(
        self, definition: ScreenerDefinition, event: Mapping[str, Any]
    ) -> list[dict[str, Any]]:
        actions = definition.actions
        targets: list[tuple[ScreenerActionType, dict[str, Any]]] = []
        if actions.browserNotification:
            targets.append((ScreenerActionType.BROWSER_NOTIFICATION, {"channel": "browser"}))
        if actions.telegramNotification:
            targets.append((ScreenerActionType.TELEGRAM_NOTIFICATION, {"channel": "telegram"}))
        if actions.mode == "AUTO_PAPER":
            targets.append((ScreenerActionType.CREATE_DEPLOYMENT, self._deployment_target(actions)))
        created: list[dict[str, Any]] = []
        event_id = str(event["eventId"])
        for action_type, target in targets:
            action = await self._ensure_action(event_id, action_type, target)
            created.append(action)
            if action["status"] in {"PENDING", "RUNNING"}:
                self._schedule(self._execute(action))
        return created

    async def create_manual_deployment(
        self, event_id: str, *, actor: str
    ) -> dict[str, Any]:
        context = await self.repository.screener_event_context(event_id)
        definition = ScreenerDefinition.model_validate(context["definition"])
        target = self._deployment_target(definition.actions)
        target["actor"] = actor
        action = await self._ensure_action(
            event_id, ScreenerActionType.CREATE_DEPLOYMENT, target
        )
        if action["status"] in {"PENDING", "RUNNING"}:
            await self._execute(action)
            action = (await self.repository.screener_event_actions(event_id))[-1]
        return action

    async def retry_notifications(self, event_id: str) -> list[dict[str, Any]]:
        actions = await self.repository.screener_event_actions(event_id)
        retried: list[dict[str, Any]] = []
        for action in actions:
            if action["action_type"] not in {
                ScreenerActionType.BROWSER_NOTIFICATION.value,
                ScreenerActionType.TELEGRAM_NOTIFICATION.value,
            } or action["status"] not in {"FAILED", "UNAVAILABLE", "BLOCKED"}:
                continue
            await self.repository.update_screener_action(
                str(action["action_id"]), status="PENDING"
            )
            action["status"] = "PENDING"
            self._schedule(self._execute(action))
            retried.append(action)
        return retried

    async def _ensure_action(
        self,
        event_id: str,
        action_type: ScreenerActionType,
        target: dict[str, Any],
    ) -> dict[str, Any]:
        identity = f"{event_id}:{action_type.value}"
        digest = hashlib.sha256(identity.encode()).hexdigest()[:32]
        return await self.repository.ensure_screener_action(
            action_id=f"action-{digest}",
            event_id=event_id,
            action_type=action_type.value,
            idempotency_key=identity,
            target=target,
        )

    async def _execute(self, action: Mapping[str, Any]) -> None:
        action_id = str(action["action_id"])
        claimed = await self.repository.update_screener_action(
            action_id,
            status="RUNNING",
            expected_statuses=("PENDING",),
        )
        if not claimed:
            return
        try:
            if action["action_type"] == ScreenerActionType.CREATE_DEPLOYMENT.value:
                result = await self._create_deployment(action)
                await self.repository.update_screener_action(
                    action_id, status="COMPLETED", result=result
                )
            else:
                await self._request_notification(action)
        except ScreenerActionBlocked as exc:
            await self.repository.update_screener_action(
                action_id,
                status="BLOCKED",
                error={"code": exc.code, "detail": exc.detail},
            )
        except Exception as exc:  # noqa: BLE001 - durable error envelope
            LOGGER.warning(
                "Screener action failed",
                extra={"action_id": action_id, "action_type": action["action_type"]},
                exc_info=True,
            )
            await self.repository.update_screener_action(
                action_id,
                status="FAILED",
                error={"code": str(exc), "type": type(exc).__name__},
            )

    async def _request_notification(self, action: Mapping[str, Any]) -> None:
        if self.pubsub is None:
            raise RuntimeError("screeners_notification_dispatcher_unavailable")
        context = await self.repository.screener_event_context(str(action["event_id"]))
        payload = dict(context["payload"])
        channel = str(dict(action["target"])["channel"])
        await self.pubsub.publish(
            NOTIFICATION_REQUEST_CHANNEL,
            {
                "schemaVersion": "screeners.notification-request.v1",
                "actionId": action["action_id"],
                "idempotencyKey": action["idempotency_key"],
                "eventId": action["event_id"],
                "channel": channel,
                "title": "Screener: New High of Day",
                "message": f"{payload.get('symbol', context['symbol_key'])} reached a new high of day",
                "payload": payload,
            },
        )
        await asyncio.sleep(self.request_timeout_seconds)
        await self.repository.update_screener_action(
            str(action["action_id"]),
            status="FAILED",
            error={"code": "screeners_notification_result_timeout"},
            expected_statuses=("RUNNING",),
        )

    async def _create_deployment(self, action: Mapping[str, Any]) -> dict[str, Any]:
        context = await self.repository.screener_event_context(str(action["event_id"]))
        target = dict(action["target"])
        payload = dict(context["payload"])
        config = await self.strategy_spec_resolver.resolve(force=True)
        if not config.base_url:
            raise RuntimeError("screeners_strategy_spec_unavailable")
        body = {
            "packageId": target["packageId"],
            "versionId": target["versionId"],
            "deploymentTemplateId": target["deploymentTemplateId"],
            "runtimeProfileKey": target["runtimeProfileKey"],
            "symbol": payload.get("symbol") or context["symbol_key"],
            "eventId": action["event_id"],
            "screenerId": context["screener_id"],
            "definitionRevision": context["revision"],
            "actor": target.get("actor") or "screener-runtime",
            "mode": target["mode"],
            "paperOnly": True,
            "maxActiveDeployments": target["maxActiveDeployments"],
            "perSymbolCooldownSeconds": target["perSymbolCooldownSeconds"],
        }
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.request_timeout_seconds)
        response = await self._client.post(
            f"{config.base_url.rstrip('/')}/internal/spec/deployments/from-screener-event",
            json=body,
            headers={"Idempotency-Key": str(action["idempotency_key"])},
        )
        if response.status_code in {409, 422}:
            detail = response.json().get("detail") if response.content else None
            raise ScreenerActionBlocked(
                "screener_deployment_guard_blocked", detail=detail
            )
        response.raise_for_status()
        return dict(response.json())

    async def _listen_notification_results(self) -> None:
        assert self.pubsub is not None
        listener = await self.pubsub.listen(NOTIFICATION_RESULT_CHANNEL)
        try:
            async for message in listener:
                if not isinstance(message, Mapping) or not message.get("actionId"):
                    continue
                status = str(message.get("status") or "FAILED").upper()
                terminal = status if status in {"SENT", "BLOCKED", "UNAVAILABLE", "FAILED"} else "FAILED"
                await self.repository.update_screener_action(
                    str(message["actionId"]),
                    status=terminal,
                    result=dict(message.get("result") or {}) if terminal == "SENT" else None,
                    error=dict(message.get("error") or {}) if terminal != "SENT" else None,
                    expected_statuses=("RUNNING", "PENDING"),
                )
        finally:
            await listener.aclose()

    @staticmethod
    def _deployment_target(actions: Any) -> dict[str, Any]:
        if not actions.strategyPackageId or not actions.strategyVersionId or not actions.deploymentTemplateId:
            raise ValueError("screener_deployment_target_incomplete")
        return {
            "packageId": actions.strategyPackageId,
            "versionId": actions.strategyVersionId,
            "deploymentTemplateId": actions.deploymentTemplateId,
            "runtimeProfileKey": actions.runtimeProfileKey,
            "mode": actions.mode,
            "paperOnly": True,
            "maxActiveDeployments": actions.maxActiveDeployments,
            "perSymbolCooldownSeconds": actions.perSymbolCooldownSeconds,
        }

    def _schedule(self, coroutine: Any) -> None:
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)


__all__ = [
    "NOTIFICATION_REQUEST_CHANNEL",
    "NOTIFICATION_RESULT_CHANNEL",
    "ScreenerActionCoordinator",
    "ScreenerActionBlocked",
    "ScreenerActionType",
]
