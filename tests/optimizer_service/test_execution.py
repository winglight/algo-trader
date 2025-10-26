from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Iterable, Iterator, Sequence

import pytest

from src.optimizer_service.execution import (
    DaskExecutionBackend,
    ExecutionBackendSettings,
    ExecutionResult,
    SharedMarketData,
    SynchronousExecutionBackend,
    ThreadPoolExecutionBackend,
)


def _task_with_shared_payload(value: int, *, shared: dict[str, int] | None = None) -> int:
    payload = shared or {}
    return value + int(payload.get("bonus", 0))


class _ImmediateFuture:
    """Minimal future implementation that wraps an :class:`ExecutionResult`."""

    __slots__ = ("_result",)

    def __init__(self, result: ExecutionResult[Sequence[int]]) -> None:
        self._result = result

    def done(self) -> bool:  # pragma: no cover - kept for protocol completeness
        return True

    def result(self) -> Sequence[int]:
        if self._result.error is not None:  # pragma: no cover - defensive
            raise self._result.error
        return self._result.value or []

    def exception(self) -> BaseException | None:
        return self._result.error

    def execution_result(self) -> ExecutionResult[Sequence[int]]:
        return self._result


def test_synchronous_backend_injects_shared_payload() -> None:
    shared = SharedMarketData(payload={"bonus": 7})
    backend = SynchronousExecutionBackend(
        settings=ExecutionBackendSettings(shared_data_key="shared"),
        shared_data=shared,
    )

    future = backend.submit(_task_with_shared_payload, 5)

    assert future.done()
    assert future.result() == 12
    assert future.execution_result().succeeded()

    completed = list(backend.as_completed([future]))
    assert completed == [future]


def test_thread_pool_backend_executes_tasks_and_preserves_results() -> None:
    shared = SharedMarketData(payload={"bonus": 3})
    backend = ThreadPoolExecutionBackend(
        settings=ExecutionBackendSettings(
            name="thread",
            options={"execution_pool": "thread", "thread_name_prefix": "exec"},
            shared_data_key="shared",
        ),
        shared_data=shared,
    )

    try:
        futures = [backend.submit(_task_with_shared_payload, value) for value in range(4)]

        results = []
        for future in backend.as_completed(futures):
            execution_result = future.execution_result()
            assert execution_result.succeeded()
            results.append(execution_result.value)

        assert sorted(results) == [3, 4, 5, 6]
    finally:
        backend.close()


def test_dask_backend_uses_scattered_shared_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("dask.distributed")

    submissions: list[dict[str, Any]] = []

    class _FakeDaskFuture:
        __slots__ = ("_result",)

        def __init__(self, result: ExecutionResult[int]) -> None:
            self._result = result

        def done(self) -> bool:
            return True

        def result(self) -> ExecutionResult[int]:
            return self._result

    @dataclass
    class _FakeClient:
        options: dict[str, Any] | None = None
        scattered: Any = None
        closed: bool = False

        def __init__(self, **kwargs: Any) -> None:
            self.options = kwargs
            self.submitted: list[tuple[Callable[..., ExecutionResult[int]], tuple[Any, ...]]] = []
            self.closed = False

        def scatter(self, payload: Any, broadcast: bool = False) -> Any:
            self.scattered = payload
            return payload

        def submit(self, func: Callable[..., ExecutionResult[int]], *args: Any) -> _FakeDaskFuture:
            submissions.append({"args": args})
            result = func(*args)
            return _FakeDaskFuture(result)

        def close(self) -> None:
            self.closed = True

    def _fake_as_completed(futures: Iterable[Any]) -> Iterator[Any]:
        yield from list(futures)

    monkeypatch.setattr(
        "src.optimizer_service.execution._load_dask_components",
        lambda: (_FakeClient, _fake_as_completed),
    )

    shared = SharedMarketData(payload={"bonus": 5})
    backend = DaskExecutionBackend(
        settings=ExecutionBackendSettings(name="dask", shared_data_key="shared"),
        shared_data=shared,
    )
    client = backend._client  # type: ignore[attr-defined]

    futures = [backend.submit(_task_with_shared_payload, value) for value in (1, 2)]

    observed = []
    for future in backend.as_completed(futures):
        execution_result = future.execution_result()
        assert execution_result.succeeded()
        observed.append(execution_result.value)

    assert observed == [6, 7]
    assert len(submissions) == 2

    backend.close()
    assert getattr(backend, "_client", None) is None
    assert getattr(backend, "_scattered_payload", None) is None
    assert client is not None and client.closed


def test_dask_backend_translates_execution_max_workers_for_local_cluster(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("dask.distributed")

    created_clients: list[_FakeClient] = []

    @dataclass
    class _FakeClient:
        options: dict[str, Any] | None = None

        def __init__(self, **kwargs: Any) -> None:
            self.options = kwargs
            created_clients.append(self)

        def scatter(self, payload: Any, broadcast: bool = False) -> Any:  # pragma: no cover - defensive
            return payload

        def close(self) -> None:  # pragma: no cover - defensive
            pass

    def _fake_as_completed(futures: Iterable[Any]) -> Iterator[Any]:  # pragma: no cover - defensive
        yield from list(futures)

    monkeypatch.setattr(
        "src.optimizer_service.execution._load_dask_components",
        lambda: (_FakeClient, _fake_as_completed),
    )

    backend = DaskExecutionBackend(
        settings=ExecutionBackendSettings(
            name="dask", options={"execution_max_workers": 4}
        )
    )

    try:
        assert created_clients, "Fake client was not instantiated"
        client = created_clients[-1]
        assert client.options == {"n_workers": 4}
    finally:
        backend.close()


def test_dask_backend_ignores_max_workers_for_remote_cluster(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("dask.distributed")

    created_clients: list[_FakeClient] = []

    @dataclass
    class _FakeClient:
        options: dict[str, Any] | None = None
        address: str | None = None

        def __init__(self, *, address: str, **kwargs: Any) -> None:
            self.address = address
            self.options = kwargs
            created_clients.append(self)

        def scatter(self, payload: Any, broadcast: bool = False) -> Any:  # pragma: no cover - defensive
            return payload

        def close(self) -> None:  # pragma: no cover - defensive
            pass

    def _fake_as_completed(futures: Iterable[Any]) -> Iterator[Any]:  # pragma: no cover - defensive
        yield from list(futures)

    monkeypatch.setattr(
        "src.optimizer_service.execution._load_dask_components",
        lambda: (_FakeClient, _fake_as_completed),
    )

    backend = DaskExecutionBackend(
        settings=ExecutionBackendSettings(
            name="dask",
            options={"execution_max_workers": 8, "address": "tcp://cluster:8786"},
        )
    )

    try:
        assert created_clients, "Fake client was not instantiated"
        client = created_clients[-1]
        assert client.address == "tcp://cluster:8786"
        assert client.options == {}
    finally:
        backend.close()
