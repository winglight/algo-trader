from __future__ import annotations

from typing import Any

import pytest

from src.strategy_spec_service.repository import StrategySpecRepository


class _Result:
    def __init__(self, rowcount: int) -> None:
        self.rowcount = rowcount


class _Session:
    def __init__(self, *, update_count: int = 1, fail_event: bool = False) -> None:
        self.update_count = update_count
        self.fail_event = fail_event
        self.statements: list[str] = []
        self.committed = False
        self.rolled_back = False
        self.callbacks = []

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, exc_type, _exc, _tb) -> None:  # type: ignore[no-untyped-def]
        if exc_type is not None and not self.committed and not self.rolled_back:
            await self.rollback()

    async def execute(self, statement: str, _parameters: tuple[Any, ...]) -> _Result:
        self.statements.append(statement)
        if "UPDATE strategy_deployments" in statement:
            return _Result(self.update_count)
        if "INSERT INTO spec_runtime_events" in statement and self.fail_event:
            raise RuntimeError("event_insert_failed")
        return _Result(1)

    def after_commit(self, callback):
        self.callbacks.append(callback)

    async def commit(self) -> None:
        self.committed = True
        for callback in self.callbacks:
            callback()
        self.callbacks.clear()

    async def rollback(self) -> None:
        self.rolled_back = True
        self.callbacks.clear()


class _Repository(StrategySpecRepository):
    def __init__(self, session: _Session) -> None:
        super().__init__(lambda: session)  # type: ignore[arg-type]
    async def get_deployment(self, deployment_id: int) -> dict[str, Any] | None:
        return {"deployment_id": deployment_id, "deployment_version": 2}


def _arguments() -> dict[str, Any]:
    return {
        "package_id": 7,
        "version_id": 12,
        "run_id": "run-1",
        "runtime_profile_key": "strategy-spec-service-default",
        "symbol_override": None,
        "runtime_override": {},
        "runtime_state": {},
        "subscription_bindings": [],
        "compatibility_snapshot": {"compatible": True},
        "deployment_validation": {"mlActivation": {"activeVersionId": 12}},
        "expected_deployment_version": 1,
        "event_name": "ml.deployment.version.switched",
        "event_type": "ml_activation",
        "event_severity": "info",
        "event_payload": {"deploymentVersion": 2},
    }


@pytest.mark.asyncio
async def test_ml_pointer_cas_and_activation_receipt_commit_in_one_session() -> None:
    session = _Session()
    repository = _Repository(session)

    cursor = await repository.changes.open()
    updated = await repository.update_ml_deployment_with_event(41, **_arguments())
    assert await cursor.wait() == {("strategy_spec.deployment", "41")}

    assert updated == {"deployment_id": 41, "deployment_version": 2}
    assert len(session.statements) == 2
    assert "AND deployment_version = ?" in session.statements[0]
    assert "INSERT INTO spec_runtime_events" in session.statements[1]
    assert session.committed is True
    assert session.rolled_back is False


@pytest.mark.asyncio
async def test_ml_pointer_update_rolls_back_when_activation_receipt_insert_fails() -> None:
    session = _Session(fail_event=True)
    repository = _Repository(session)

    with pytest.raises(RuntimeError, match="event_insert_failed"):
        await repository.update_ml_deployment_with_event(41, **_arguments())

    assert len(session.statements) == 2
    assert session.committed is False
    assert session.rolled_back is True


@pytest.mark.asyncio
async def test_ml_pointer_cas_conflict_does_not_write_activation_receipt() -> None:
    session = _Session(update_count=0)
    repository = _Repository(session)

    cursor = await repository.changes.open()
    updated = await repository.update_ml_deployment_with_event(41, **_arguments())
    assert not cursor.pending

    assert updated is None
    assert len(session.statements) == 1
    assert session.committed is False
    assert session.rolled_back is True
