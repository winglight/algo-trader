from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from src.screeners.actions import (
    NOTIFICATION_REQUEST_CHANNEL,
    ScreenerActionCoordinator,
)
from src.screeners.compiler import ScreenerDefinition

from .test_compiler import _definition


class ActionRepository:
    def __init__(self, definition: ScreenerDefinition) -> None:
        self.definition = definition
        self.actions: dict[str, dict[str, Any]] = {}

    async def recoverable_screener_actions(self):
        return []

    async def ensure_screener_action(self, **kwargs):
        key = kwargs["idempotency_key"]
        self.actions.setdefault(
            key,
            {
                **kwargs,
                "status": "PENDING",
                "target": kwargs["target"],
                "result": None,
                "error": None,
            },
        )
        return dict(self.actions[key])

    async def update_screener_action(
        self, action_id, *, status, result=None, error=None, expected_statuses=None
    ):
        action = next(
            item for item in self.actions.values() if item["action_id"] == action_id
        )
        if expected_statuses and action["status"] not in expected_statuses:
            return False
        action.update(status=status, result=result, error=error)
        return True

    async def screener_event_context(self, event_id):
        return {
            "event_id": event_id,
            "symbol_key": "conid:101",
            "screener_id": self.definition.id,
            "revision": self.definition.revision,
            "payload": {"eventId": event_id, "symbol": "TEST", "price": 10.5},
            "definition": self.definition.model_dump(mode="json"),
        }

    async def screener_event_actions(self, event_id):
        return [
            dict(item) for item in self.actions.values() if item["event_id"] == event_id
        ]


class RequestPubSub:
    def __init__(self) -> None:
        self.published: list[tuple[str, dict[str, Any]]] = []

    async def publish(self, channel, message):
        self.published.append((channel, dict(message)))
        return 1


class Resolver:
    async def resolve(self, *, force=False):
        assert force is True
        return SimpleNamespace(base_url="http://strategy-spec")


def action_definition(*, mode: str = "AUTO_PAPER") -> ScreenerDefinition:
    payload = _definition()
    payload["actions"] = {
        "mode": mode,
        "browserNotification": True,
        "telegramNotification": True,
        "strategyPackageId": 7,
        "strategyVersionId": 9,
        "deploymentTemplateId": "paper-default",
        "runtimeProfileKey": "strategy-spec-service-default",
        "maxActiveDeployments": 3,
        "perSymbolCooldownSeconds": 1800,
    }
    return ScreenerDefinition.model_validate(payload)


@pytest.mark.asyncio
async def test_event_actions_are_durable_and_idempotent() -> None:
    definition = action_definition()
    repository = ActionRepository(definition)
    pubsub = RequestPubSub()

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Idempotency-Key"].endswith(":CREATE_DEPLOYMENT")
        return httpx.Response(
            200,
            json={
                "deployment": {"deploymentId": 42},
                "deduplicated": False,
                "started": False,
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    coordinator = ScreenerActionCoordinator(
        repository=repository,  # type: ignore[arg-type]
        pubsub=pubsub,  # type: ignore[arg-type]
        strategy_spec_resolver=Resolver(),  # type: ignore[arg-type]
        http_client=client,
    )
    event = {"eventId": "event-1", "symbol": "TEST"}
    first = await coordinator.handle_event(definition, event)
    second = await coordinator.handle_event(definition, event)
    await asyncio.sleep(0.05)

    assert len(first) == len(second) == 3
    assert len(repository.actions) == 3
    assert [channel for channel, _ in pubsub.published] == [
        NOTIFICATION_REQUEST_CHANNEL,
        NOTIFICATION_REQUEST_CHANNEL,
    ]
    deployment = repository.actions["event-1:CREATE_DEPLOYMENT"]
    assert deployment["status"] == "COMPLETED"
    assert deployment["result"]["started"] is False
    await coordinator.close()
    await client.aclose()


@pytest.mark.asyncio
async def test_manual_deployment_requires_exact_target() -> None:
    definition = action_definition(mode="MANUAL")
    definition.actions.deploymentTemplateId = None
    repository = ActionRepository(definition)
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(500))
    )
    coordinator = ScreenerActionCoordinator(
        repository=repository,  # type: ignore[arg-type]
        pubsub=None,
        strategy_spec_resolver=Resolver(),  # type: ignore[arg-type]
        http_client=client,
    )

    with pytest.raises(ValueError, match="screener_deployment_target_incomplete"):
        await coordinator.create_manual_deployment("event-1", actor="admin")
    await coordinator.close()
    await client.aclose()


@pytest.mark.asyncio
async def test_missing_notification_result_becomes_retryable_failure() -> None:
    definition = action_definition(mode="MANUAL")
    definition.actions.telegramNotification = False
    repository = ActionRepository(definition)
    pubsub = RequestPubSub()
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(500))
    )
    coordinator = ScreenerActionCoordinator(
        repository=repository,  # type: ignore[arg-type]
        pubsub=pubsub,  # type: ignore[arg-type]
        strategy_spec_resolver=Resolver(),  # type: ignore[arg-type]
        request_timeout_seconds=0.01,
        http_client=client,
    )

    await coordinator.handle_event(
        definition, {"eventId": "event-timeout", "symbol": "TEST"}
    )
    await asyncio.sleep(0.03)

    action = repository.actions["event-timeout:BROWSER_NOTIFICATION"]
    assert action["status"] == "FAILED"
    assert action["error"]["code"] == "screeners_notification_result_timeout"
    await coordinator.close()
    await client.aclose()


@pytest.mark.asyncio
async def test_strategy_spec_guard_rejection_is_action_blocked() -> None:
    definition = action_definition()
    definition.actions.browserNotification = False
    definition.actions.telegramNotification = False
    repository = ActionRepository(definition)
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(
                409, json={"detail": "screener_deployment_max_active_reached"}
            )
        )
    )
    coordinator = ScreenerActionCoordinator(
        repository=repository,  # type: ignore[arg-type]
        pubsub=None,
        strategy_spec_resolver=Resolver(),  # type: ignore[arg-type]
        http_client=client,
    )

    await coordinator.handle_event(
        definition, {"eventId": "event-blocked", "symbol": "TEST"}
    )
    await asyncio.sleep(0.03)

    action = repository.actions["event-blocked:CREATE_DEPLOYMENT"]
    assert action["status"] == "BLOCKED"
    assert action["error"] == {
        "code": "screener_deployment_guard_blocked",
        "detail": "screener_deployment_max_active_reached",
    }
    await coordinator.close()
    await client.aclose()
