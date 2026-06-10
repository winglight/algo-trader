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
        self._poll_interval_seconds = poll_interval_seconds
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
        while True:
            try:
                settings, _ = await self._service.get_settings()
                now = datetime.now(_REPORT_TZ)
                due_time = self._service._parse_report_time(settings.daily_report_time)
                scheduled_at = datetime.combine(now.date(), due_time, tzinfo=_REPORT_TZ)
                if now >= scheduled_at:
                    reports = await self._service.run_scheduled_reports_with_log(now=now)
                    if reports:
                        LOGGER.info("Generated %s scheduled SPEC Runtime evaluation reports", len(reports))
                    sleep_seconds = self._seconds_until_next_run(now=now, due_time=due_time)
                else:
                    sleep_seconds = max((scheduled_at - now).total_seconds(), 0.0)
                await asyncio.sleep(sleep_seconds)
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("Failed to generate scheduled SPEC Runtime evaluation reports")
                await asyncio.sleep(60.0)

    @staticmethod
    def _seconds_until_next_run(*, now: datetime, due_time: datetime.time) -> float:
        next_run_date = now.date() + timedelta(days=1)
        next_run_at = datetime.combine(next_run_date, due_time, tzinfo=_REPORT_TZ)
        return max((next_run_at - now).total_seconds(), 0.0)
