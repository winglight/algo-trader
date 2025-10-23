"""Execution backend abstractions used by the optimizer backtest service.

This module provides a minimal protocol that future backtest execution
backends should implement.  The goal is to give a consistent interaction
surface to the optimizer engine while keeping room for configuration and
shared state that concrete implementations may require (for example,
thread pools or distributed clusters).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, Generic, Iterable, Iterator, Mapping, Protocol, TypeVar, cast, runtime_checkable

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


class BacktestExecutionFuture(Generic[R]):
    """Simple Future-like object used by synchronous backends.

    The object is intentionally lightweight: it tracks a callable and the
    arguments required to execute it, and stores the eventual result.  Concrete
    backends are free to subclass or replace this with their own future type as
    long as it exposes the same minimal API (``done()``, ``result()``,
    ``exception()``).
    """

    __slots__ = ("_callable", "_args", "_kwargs", "_result", "_done")

    def __init__(
        self,
        func: Callable[..., R],
        *args: Any,
        **kwargs: Any,
    ) -> None:
        self._callable: Callable[..., R] = func
        self._args: tuple[Any, ...] = args
        self._kwargs: Dict[str, Any] = dict(kwargs)
        self._result: ExecutionResult[R] | None = None
        self._done: bool = False

    # ------------------------------------------------------------------
    # Lifecycle helpers
    # ------------------------------------------------------------------
    def run(self) -> None:
        """Execute the callable if the future has not been resolved yet."""

        if self._done:
            return

        try:
            value = self._callable(*self._args, **self._kwargs)
        except BaseException as exc:  # pragma: no cover - simple pass-through
            self._result = ExecutionResult(error=exc)
        else:
            self._result = ExecutionResult(value=value)
        finally:
            self._done = True

    # ------------------------------------------------------------------
    # Future-style accessors
    # ------------------------------------------------------------------
    def done(self) -> bool:
        """Return ``True`` when the task has finished executing."""

        return self._done

    def result(self) -> R:
        """Return the computed value, raising the original error if any."""

        if not self._done:
            raise RuntimeError("Future has not finished executing.")
        if self._result is None:
            raise RuntimeError("Future did not store a result.")
        if self._result.error is not None:
            raise self._result.error
        return cast(R, self._result.value)

    def exception(self) -> BaseException | None:
        """Return the captured exception if the task failed."""

        if not self._done or self._result is None:
            return None
        return self._result.error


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
        future: BacktestExecutionFuture[R] = BacktestExecutionFuture(func, *args, **kwargs)
        future.run()
        return future

    def as_completed(
        self,
        futures: Iterable[BacktestExecutionFuture[R]],
    ) -> Iterator[BacktestExecutionFuture[R]]:
        for future in futures:
            if not future.done():
                future.run()
            yield future

    def close(self) -> None:
        """Synchronous backend does not need explicit resource cleanup."""

        return None
