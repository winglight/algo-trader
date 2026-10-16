"""Scheduler for Strategy Spec runtime evaluation reports."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .runtime_evaluation_service import REPORT_TIMEZONE, StrategySpecRuntimeEvaluationService

LOGGER = logging.getLogger(__name__)
_REPORT_TZ = ZoneInfo(REPORT_TIMEZONE)


class StrategySpecRuntimeEvaluationScheduler:
    def __init__(
        self,
        service: StrategySpecRuntimeEvaluationService,
        *,
        poll_interval_seconds: float | None = None,
    ) -> None:
        self._service = service
        del poll_interval_seconds  # Accepted for existing deployment configuration only.
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(
            self._run(),
            name="strategy-spec-runtime-evaluation-scheduler",
        )

    async def stop(self) -> None:
        task = self._task
        self._task = None
        if task is None:
            return
        if not task.done():
            task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def _run(self) -> None:
        from .deployment_events import transport_failure
        failures = 0
        while True:
            try:
                cursor = await self._service.settings_changes.open()
                failures = 0
                while True:
                    delay = None
                    try:
                        settings, _ = await self._service.get_settings()
                        now = datetime.now(_REPORT_TZ)
                        due_time = self._service._parse_report_time(settings.daily_report_time)
                        scheduled_at = datetime.combine(now.date(), due_time, tzinfo=_REPORT_TZ)
                        if now >= scheduled_at:
                            delay = self._seconds_until_next_run(now=now, due_time=due_time)
                            reports = await self._service.run_scheduled_reports_with_log(now=now)
                            if reports:
                                LOGGER.info("Generated %s scheduled SPEC Runtime evaluation reports", len(reports))
                        else:
                            delay = max((scheduled_at - now).total_seconds(), 0.0)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        LOGGER.exception("SPEC Runtime report awaits settings change or its next daily deadline")
                    # Failure never creates a 60-second business query/retry.
                    try:
                        async with asyncio.timeout(delay):
                            while True:
                                hints = await cursor.wait()
                                if any(topic in {"runtime.resync", "strategy_spec.evaluation.settings"}
                                       for topic, _ in hints):
                                    break
                    except TimeoutError:
                        pass
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not transport_failure(exc):
                    LOGGER.exception("SPEC Runtime schedule source rejected; awaiting explicit restart")
                    return
                await asyncio.sleep(min(30, 0.5 * 2 ** min(failures, 6)))
                failures += 1

    @staticmethod
    def _seconds_until_next_run(*, now: datetime, due_time: datetime.time) -> float:
        next_run_date = now.date() + timedelta(days=1)
        next_run_at = datetime.combine(next_run_date, due_time, tzinfo=_REPORT_TZ)
        return max((next_run_at - now).total_seconds(), 0.0)
