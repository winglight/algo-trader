"""Execution backend abstractions used by the optimizer backtest service.

This module provides a minimal protocol that future backtest execution
backends should implement.  The goal is to give a consistent interaction
surface to the optimizer engine while keeping room for configuration and
shared state that concrete implementations may require (for example,
thread pools or distributed clusters).
"""

from __future__ import annotations

import importlib
import pickle
from dataclasses import dataclass
from typing import Any, Callable, Dict, Generic, Iterable, Iterator, Mapping, Protocol, TypeVar, cast, runtime_checkable

import concurrent.futures as _cf

R = TypeVar("R")


@dataclass(slots=True)
class ExecutionBackendSettings:
    """Configuration payload available to execution backends.

    The structure intentionally mirrors a simple mapping so that the caller can
    store arbitrary key/value pairs without the backend needing to understand
    them upfront.  Concrete implementations can decide which options they
    support and provide validation if necessary.
    """

    name: str = "synchronous"
    """Identifier for the backend implementation the service should load."""

    options: Mapping[str, Any] | None = None
    """Backend specific keyword style configuration."""

    shared_data_key: str | None = None
    """Optional key that concrete backends may use to locate shared market data."""


@dataclass(slots=True)
class SharedMarketData:
    """Container for references to market data shared across tasks.

    Keeping this as a thin wrapper instead of a bare mapping allows us to extend
    the contract later (for example adding metadata, versioning, or lazy
    loading helpers) without breaking call sites.
    """

    payload: Mapping[str, Any] | None = None
    description: str | None = None


@dataclass(slots=True)
class ExecutionResult(Generic[R]):
    """Represents the outcome of an execution task."""

    value: R | None = None
    error: BaseException | None = None
    metadata: Mapping[str, Any] | None = None

    def succeeded(self) -> bool:
        """Return ``True`` when the task completed successfully."""

        return self.error is None


class ExecutionBackendError(RuntimeError):
    """Base class for backend related exceptions."""


class MissingDependencyError(ExecutionBackendError):
    """Raised when an optional backend dependency is not available."""


@runtime_checkable
class BacktestExecutionFuture(Protocol, Generic[R]):
    """Protocol describing the minimal surface for execution futures."""

    def done(self) -> bool:
        """Return ``True`` when the task has finished executing."""

    def result(self) -> R:
        """Return the computed value, propagating the original error."""

    def exception(self) -> BaseException | None:
        """Return the captured exception if the task failed."""

    def execution_result(self) -> ExecutionResult[R]:
        """Return the wrapped :class:`ExecutionResult` for the task."""


class _ImmediateBacktestExecutionFuture(Generic[R]):
    """Future implementation used by the synchronous backend."""

    __slots__ = ("_result",)

    def __init__(self, result: ExecutionResult[R]) -> None:
        self._result = result

    def done(self) -> bool:
        return True

    def result(self) -> R:
        if self._result.error is not None:
            raise self._result.error
        return cast(R, self._result.value)

    def exception(self) -> BaseException | None:
        return self._result.error

    def execution_result(self) -> ExecutionResult[R]:
        return self._result


def _execute_callable(func: Callable[..., R], args: tuple[Any, ...], kwargs: Dict[str, Any]) -> ExecutionResult[R]:
    """Execute ``func`` with ``args``/``kwargs`` and capture the result."""

    try:
        value = func(*args, **kwargs)
    except BaseException as exc:  # pragma: no cover - defensive catch
        return ExecutionResult(error=exc)
    return ExecutionResult(value=value)


def _inject_shared_data(
    *,
    shared_data: SharedMarketData,
    settings: ExecutionBackendSettings,
    original_kwargs: Dict[str, Any],
    payload: Any,
) -> Dict[str, Any]:
    """Return ``original_kwargs`` optionally extended with shared data."""

    if settings.shared_data_key and settings.shared_data_key not in original_kwargs:
        updated = dict(original_kwargs)
        updated[settings.shared_data_key] = payload
        return updated
    return original_kwargs


def _ensure_picklable(*objects: Any) -> None:
    """Validate that ``objects`` can be pickled.

    ``ProcessPoolExecutor`` requires that all callables and their arguments can
    be serialised.  Performing the check eagerly results in clearer error
    messages than the executor's background workers failing later on.
    """

    try:
        pickle.dumps(objects)
    except Exception as exc:  # pragma: no cover - environment specific
        raise TypeError("Execution task arguments must be pickle serialisable.") from exc


@runtime_checkable
class BacktestExecutionBackend(Protocol):
    """Common protocol shared by optimizer backtest execution backends."""

    settings: ExecutionBackendSettings
    shared_data: SharedMarketData

    def __init__(
        self,
        settings: ExecutionBackendSettings | None = None,
        shared_data: SharedMarketData | None = None,
    ) -> None:
        """Initialise the backend with optional configuration payloads."""

    def submit(self, func: Callable[..., R], *args: Any, **kwargs: Any) -> BacktestExecutionFuture[R]:
        """Schedule a callable for execution and return a future like object."""

    def as_completed(
        self,
        futures: Iterable[BacktestExecutionFuture[R]],
    ) -> Iterator[BacktestExecutionFuture[R]]:
        """Yield futures as they complete."""

    def close(self) -> None:
        """Release any resources allocated by the backend."""


class SynchronousExecutionBackend:
    """Minimal synchronous backend useful for tests and as a default fallback."""

    def __init__(
        self,
        settings: ExecutionBackendSettings | None = None,
        shared_data: SharedMarketData | None = None,
    ) -> None:
        self.settings = settings or ExecutionBackendSettings()
        self.shared_data = shared_data or SharedMarketData()

    def submit(self, func: Callable[..., R], *args: Any, **kwargs: Any) -> BacktestExecutionFuture[R]:
        bound_kwargs = _inject_shared_data(
            shared_data=self.shared_data,
            settings=self.settings,
            original_kwargs=dict(kwargs),
            payload=self.shared_data.payload,
        )
        result = _execute_callable(func, tuple(args), bound_kwargs)
        return _ImmediateBacktestExecutionFuture(result)

    def as_completed(
        self,
        futures: Iterable[BacktestExecutionFuture[R]],
    ) -> Iterator[BacktestExecutionFuture[R]]:
        # Futures are already resolved because ``submit`` executes eagerly.
        for future in futures:
            yield future

    def close(self) -> None:
        """Synchronous backend does not need explicit resource cleanup."""

        return None


class _ExecutorBacktestExecutionFuture(Generic[R]):
    """Wraps :mod:`concurrent.futures` futures to match our protocol."""

    __slots__ = ("_future",)

    def __init__(self, future: _cf.Future[ExecutionResult[R]]) -> None:
        self._future = future

    def done(self) -> bool:
        return self._future.done()

    def result(self) -> R:
        execution_result = self.execution_result()
        if execution_result.error is not None:
            raise execution_result.error
        return cast(R, execution_result.value)

    def exception(self) -> BaseException | None:
        if not self._future.done():
            return None
        return self.execution_result().error

    def execution_result(self) -> ExecutionResult[R]:
        return self._future.result()


class ThreadPoolExecutionBackend:
    """Execution backend backed by :class:`concurrent.futures` executors."""

    _DEFAULT_POOL = "thread"

    def __init__(
        self,
        settings: ExecutionBackendSettings | None = None,
        shared_data: SharedMarketData | None = None,
    ) -> None:
        self.settings = settings or ExecutionBackendSettings(name="thread")
        self.shared_data = shared_data or SharedMarketData()
        options = dict(self.settings.options or {})

        max_workers = options.pop("execution_max_workers", None)
        pool_kind = (options.pop("execution_pool", self._DEFAULT_POOL) or self._DEFAULT_POOL).lower()

        if pool_kind not in {"thread", "process"}:
            raise ValueError(f"Unsupported execution_pool '{pool_kind}'.")

        if pool_kind == "process":
            allowed_kwargs = {"mp_context", "initializer", "initargs"}
            executor_cls: type[_cf.Executor] = _cf.ProcessPoolExecutor
            self._uses_process_pool = True
        else:
            allowed_kwargs = {"thread_name_prefix", "initializer", "initargs"}
            executor_cls = _cf.ThreadPoolExecutor
            self._uses_process_pool = False

        executor_kwargs = {key: options.pop(key) for key in list(options) if key in allowed_kwargs}
        self._executor: _cf.Executor = executor_cls(max_workers=max_workers, **executor_kwargs)

        # Preserve any unconsumed options for potential debugging purposes.
        self._extra_options = options

    def submit(self, func: Callable[..., R], *args: Any, **kwargs: Any) -> BacktestExecutionFuture[R]:
        bound_kwargs = _inject_shared_data(
            shared_data=self.shared_data,
            settings=self.settings,
            original_kwargs=dict(kwargs),
            payload=self.shared_data.payload,
        )
        if self._uses_process_pool:
            _ensure_picklable(func, args, bound_kwargs)
        future = self._executor.submit(_execute_callable, func, tuple(args), bound_kwargs)
        return _ExecutorBacktestExecutionFuture(future)

    def as_completed(
        self,
        futures: Iterable[BacktestExecutionFuture[R]],
    ) -> Iterator[BacktestExecutionFuture[R]]:
        wrapped: Dict[_cf.Future[Any], _ExecutorBacktestExecutionFuture[R]] = {}
        passthrough: list[BacktestExecutionFuture[R]] = []

        for future in futures:
            if isinstance(future, _ExecutorBacktestExecutionFuture):
                wrapped[future._future] = future
            else:
                passthrough.append(future)

        if wrapped:
            for completed in _cf.as_completed(list(wrapped.keys())):
                yield wrapped[completed]

        for future in passthrough:
            yield future

    def close(self) -> None:
        self._executor.shutdown(wait=True)


def _load_dask_components() -> tuple[type[Any], Callable[..., Any]]:
    """Import ``dask.distributed`` and return ``Client`` and ``as_completed``."""

    try:
        module = importlib.import_module("dask.distributed")
    except ModuleNotFoundError as exc:  # pragma: no cover - optional dependency
        raise MissingDependencyError("dask.distributed is required for DaskExecutionBackend.") from exc

    try:
        client_cls = getattr(module, "Client")
        as_completed = getattr(module, "as_completed")
    except AttributeError as exc:  # pragma: no cover - defensive
        raise MissingDependencyError("Incomplete dask.distributed installation detected.") from exc

    return client_cls, as_completed


class _DistributedBacktestExecutionFuture(Generic[R]):
    """Wraps :mod:`dask.distributed` futures for the backtest protocol."""

    __slots__ = ("_future",)

    def __init__(self, future: Any) -> None:
        self._future = future

    def done(self) -> bool:
        return bool(self._future.done())

    def result(self) -> R:
        execution_result = self.execution_result()
        if execution_result.error is not None:
            raise execution_result.error
        return cast(R, execution_result.value)

    def exception(self) -> BaseException | None:
        if not self.done():
            return None
        return self.execution_result().error

    def execution_result(self) -> ExecutionResult[R]:
        return self._future.result()


class DaskExecutionBackend:
    """Execution backend that delegates work to a Dask cluster."""

    def __init__(
        self,
        settings: ExecutionBackendSettings | None = None,
        shared_data: SharedMarketData | None = None,
    ) -> None:
        self.settings = settings or ExecutionBackendSettings(name="dask")
        self.shared_data = shared_data or SharedMarketData()

        client_cls, as_completed = _load_dask_components()
        self._dask_as_completed = as_completed

        options = dict(self.settings.options or {})
        address = options.pop("address", None)
        raw_max_workers = options.pop("execution_max_workers", None)

        max_workers: int | None = None
        if raw_max_workers is not None:
            try:
                max_workers = int(raw_max_workers)
            except (TypeError, ValueError):
                max_workers = None
            else:
                if max_workers <= 0:
                    max_workers = None

        if address is None and max_workers is not None:
            options.setdefault("n_workers", max_workers)

        if address is not None:
            self._client = client_cls(address=address, **options)
        else:
            self._client = client_cls(**options)

        if self.shared_data.payload is not None:
            self._scattered_payload = self._client.scatter(self.shared_data.payload, broadcast=True)
        else:
            self._scattered_payload = None

    def submit(self, func: Callable[..., R], *args: Any, **kwargs: Any) -> BacktestExecutionFuture[R]:
        if self._client is None:  # pragma: no cover - defensive
            raise RuntimeError("DaskExecutionBackend has been closed.")

        payload = self._scattered_payload if self._scattered_payload is not None else self.shared_data.payload
        bound_kwargs = _inject_shared_data(
            shared_data=self.shared_data,
            settings=self.settings,
            original_kwargs=dict(kwargs),
            payload=payload,
        )
        future = self._client.submit(_execute_callable, func, tuple(args), bound_kwargs)
        return _DistributedBacktestExecutionFuture(future)

    def as_completed(
        self,
        futures: Iterable[BacktestExecutionFuture[R]],
    ) -> Iterator[BacktestExecutionFuture[R]]:
        distributed: Dict[Any, _DistributedBacktestExecutionFuture[R]] = {}
        passthrough: list[BacktestExecutionFuture[R]] = []

        for future in futures:
            if isinstance(future, _DistributedBacktestExecutionFuture):
                distributed[future._future] = future
            else:
                passthrough.append(future)

        if distributed:
            for completed in self._dask_as_completed(distributed.keys()):
                yield distributed[completed]

        for future in passthrough:
            yield future

    def close(self) -> None:
        if getattr(self, "_client", None) is not None:
            self._client.close()
            self._client = None
        self._scattered_payload = None
