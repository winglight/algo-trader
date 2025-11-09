"""Strategy session utilities used when running backtests."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping

from ...database.repository import BaseRepository
from ...strategy.base import BaseStrategy, StrategyManager
from ...strategy.runner import StrategyRunner
from ..state import RunStatus
from .orders import OrdersClientResolver, _OrdersClientState

LOGGER = logging.getLogger(__name__)

__all__ = [
    "StrategyParamPatcher",
    "StrategyRunRepository",
    "StrategySessionManager",
    "BacktestModeContext",
    "StrategyControlClient",
]


@dataclass(slots=True)
class StrategyParamPatcher:
    """Temporarily patch strategy parameters and restore them afterwards."""

    strategy: BaseStrategy
    _timing_originals: dict[str, Any] = field(default_factory=dict, init=False)
    _parameter_originals: dict[str, Any] = field(default_factory=dict, init=False)

    def patch_timing(self, overrides: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Override timing parameters to accelerate backtests."""

        overrides = overrides or {}
        patched: dict[str, Any] = {}
        for attr in ("cooldown_seconds", "signal_frequency_seconds"):
            if not hasattr(self.strategy, attr):
                continue
            if attr in overrides:
                continue
            if attr not in self._timing_originals:
                self._timing_originals[attr] = getattr(self.strategy, attr)
            setattr(self.strategy, attr, 0.0)
            patched[attr] = 0.0
        return patched

    def apply_overrides(self, overrides: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Apply user supplied parameter overrides."""

        if not overrides:
            return {}
        overrides = dict(overrides)
        for key in overrides:
            if hasattr(self.strategy, key) and key not in self._parameter_originals:
                self._parameter_originals[key] = getattr(self.strategy, key)
        try:
            applied = self.strategy.apply_parameter_updates(overrides)
        except Exception:
            self.restore()
            raise
        for key, value in applied.items():
            if key not in self._parameter_originals:
                self._parameter_originals[key] = getattr(self.strategy, key, value)
        return applied

    def restore(self) -> None:
        """Restore any patched strategy parameters."""

        for attr, value in self._parameter_originals.items():
            try:
                setattr(self.strategy, attr, value)
            except Exception:  # pragma: no cover - defensive rollback
                LOGGER.debug("Failed to restore strategy parameter %s", attr, exc_info=True)
        for attr, value in self._timing_originals.items():
            try:
                setattr(self.strategy, attr, value)
            except Exception:  # pragma: no cover - defensive rollback
                LOGGER.debug("Failed to restore strategy timing parameter %s", attr, exc_info=True)
        self._parameter_originals.clear()
        self._timing_originals.clear()


class StrategyRunRepository(BaseRepository):
    """Persist strategy run lifecycle metadata in MariaDB."""

    async def create_run(
        self,
        run_id: str,
        strategy_id: str,
        *,
        mode: str,
        parameters: Mapping[str, Any],
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        payload = json.dumps(dict(parameters), separators=(",", ":"), sort_keys=True)
        await self.execute(
            """
            INSERT INTO strategy_runs (
                run_id, strategy_id, mode, status,
                parameters, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                strategy_id,
                mode,
                RunStatus.RUNNING.value,
                payload,
                now,
                now,
            ),
        )

    async def update_status(
        self,
        run_id: str,
        status: RunStatus,
        *,
        error: str | None = None,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        completed_at = now if status in {RunStatus.COMPLETED, RunStatus.FAILED} else None
        await self.execute(
            """
            UPDATE strategy_runs
            SET status = ?, error = ?, updated_at = ?, completed_at = ?
            WHERE run_id = ?
            """,
            (
                status.value,
                error,
                now,
                completed_at,
                run_id,
            ),
        )


@dataclass(slots=True)
class _SessionState:
    patcher: StrategyParamPatcher
    strategy_id: str
    started: bool = False


class StrategySessionManager:
    """Coordinate strategy lifecycle actions for backtests."""

    def __init__(
        self,
        manager: StrategyManager,
        repository: StrategyRunRepository,
        *,
        runner: StrategyRunner | None = None,
    ) -> None:
        self._manager = manager
        self._repository = repository
        self._runner = runner
        self._sessions: dict[str, _SessionState] = {}

    async def notify_start(
        self,
        run_id: str,
        strategy_id: str,
        *,
        mode: str,
        parameters: Mapping[str, Any] | None = None,
        patcher: StrategyParamPatcher | None = None,
    ) -> StrategyParamPatcher:
        strategy = self._manager.get(strategy_id)
        patcher = patcher or StrategyParamPatcher(strategy)
        parameters = dict(parameters or {})
        state = _SessionState(patcher=patcher, strategy_id=strategy_id)
        try:
            patcher.patch_timing(parameters)
            patcher.apply_overrides(parameters)
            await self._repository.create_run(
                run_id,
                strategy_id,
                mode=mode,
                parameters=parameters,
            )
            if self._runner is not None:
                await self._runner.start_strategy(strategy_id, ignore_schedule=True)
                state.started = True
        except Exception as exc:
            patcher.restore()
            try:
                await self._repository.update_status(
                    run_id, RunStatus.FAILED, error=str(exc)
                )
            except Exception:  # pragma: no cover - defensive logging
                LOGGER.exception(
                    "Failed to record strategy start failure for run %s", run_id
                )
            raise
        self._sessions[run_id] = state
        return patcher

    async def notify_complete(self, run_id: str) -> None:
        state = self._sessions.pop(run_id, None)
        if state is None:
            await self._repository.update_status(run_id, RunStatus.COMPLETED)
            return
        error: str | None = None
        try:
            if self._runner is not None and state.started:
                await self._runner.stop_strategy(state.strategy_id)
        except Exception as exc:  # pragma: no cover - defensive logging
            LOGGER.exception("Failed to stop strategy %s", state.strategy_id)
            error = str(exc)
        finally:
            state.patcher.restore()
            await self._repository.update_status(
                run_id, RunStatus.COMPLETED, error=error
            )

    async def notify_failure(self, run_id: str, *, error: Exception | None = None) -> None:
        state = self._sessions.pop(run_id, None)
        message = str(error) if error else None
        try:
            if state is not None:
                if self._runner is not None and state.started:
                    try:
                        await self._runner.stop_strategy(state.strategy_id)
                    except Exception:  # pragma: no cover - defensive logging
                        LOGGER.exception(
                            "Failed to stop strategy %s after failure",
                            state.strategy_id,
                        )
                if state is not None:
                    state.patcher.restore()
        finally:
            await self._repository.update_status(
                run_id, RunStatus.FAILED, error=message
            )


class BacktestModeContext:
    """Async context managing strategy setup for a backtest run."""

    def __init__(
        self,
        *,
        run_id: str,
        strategy_id: str,
        mode: str,
        parameters: Mapping[str, Any],
        orders_url: str | None,
        session_manager: StrategySessionManager,
        orders_resolver: OrdersClientResolver,
        patcher: StrategyParamPatcher,
    ) -> None:
        self._run_id = run_id
        self._strategy_id = strategy_id
        self._mode = mode
        self._parameters = parameters
        self._orders_url = orders_url
        self._session_manager = session_manager
        self._orders_resolver = orders_resolver
        self._patcher = patcher
        self._orders_state: _OrdersClientState | None = None
        self._started = False

    async def __aenter__(self) -> "BacktestModeContext":
        self._orders_state = await self._orders_resolver.apply(
            self._mode,
            base_url=self._orders_url,
        )
        try:
            await self._session_manager.notify_start(
                self._run_id,
                self._strategy_id,
                mode=self._mode,
                parameters=self._parameters,
                patcher=self._patcher,
            )
        except Exception:
            await self._orders_resolver.restore(self._orders_state)
            raise
        self._started = True
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool | None:
        try:
            if not self._started:
                return False
            if exc_type is None:
                await self._session_manager.notify_complete(self._run_id)
            else:
                await self._session_manager.notify_failure(
                    self._run_id,
                    error=exc,
                )
        finally:
            await self._orders_resolver.restore(self._orders_state)
        return False


class StrategyControlClient:
    """Facade used by the backtest service to prepare strategy runs."""

    def __init__(
        self,
        manager: StrategyManager,
        session_manager: StrategySessionManager,
        orders_resolver: OrdersClientResolver,
        *,
        backtest_orders_url: str | None = None,
    ) -> None:
        self._manager = manager
        self._sessions = session_manager
        self._orders_resolver = orders_resolver
        self._backtest_orders_url = backtest_orders_url

    def prepare_strategy(
        self,
        run_id: str,
        strategy_id: str,
        *,
        mode: str = "backtest",
        parameters: Mapping[str, Any] | None = None,
        orders_url: str | None = None,
    ) -> BacktestModeContext:
        strategy = self._manager.get(strategy_id)
        patcher = StrategyParamPatcher(strategy)
        final_orders_url = self._resolve_orders_url(run_id, orders_url)
        if mode == "backtest" and not final_orders_url:
            raise ValueError("Backtest mode requires a backtest orders URL")
        return BacktestModeContext(
            run_id=run_id,
            strategy_id=strategy_id,
            mode=mode,
            parameters=parameters or {},
            orders_url=final_orders_url,
            session_manager=self._sessions,
            orders_resolver=self._orders_resolver,
            patcher=patcher,
        )

    def _resolve_orders_url(self, run_id: str, override: str | None) -> str | None:
        candidate = override or self._backtest_orders_url
        if candidate is None:
            return None
        try:
            resolved = candidate.format(run_id=run_id)
        except Exception:  # pragma: no cover - defensive formatting
            resolved = candidate
        return resolved.rstrip("/")
