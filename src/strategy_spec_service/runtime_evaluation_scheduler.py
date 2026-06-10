"""Scheduler for Strategy Spec runtime evaluation reports."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from .runtime_evaluation_service import REPORT_TIMEZONE, StrategySpecRuntimeEvaluationService

LOGGER = logging.getLogger(__name__)
_REPORT_TZ = ZoneInfo(REPORT_TIMEZONE)


class StrategySpecRuntimeEvaluationScheduler:
    def __init__(
        self,
        service: StrategySpecRuntimeEvaluationService,
        *,
        poll_interval_seconds: float = 60.0,
    ) -> None:
        self._service = service
        self._poll_interval_seconds = max(10.0, float(poll_interval_seconds))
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
                reports = await self._service.run_scheduled_reports_with_log(now=datetime.now(_REPORT_TZ))
                if reports:
                    LOGGER.info("Generated %s scheduled SPEC Runtime evaluation reports", len(reports))
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("Failed to generate scheduled SPEC Runtime evaluation reports")
            await asyncio.sleep(self._poll_interval_seconds)
