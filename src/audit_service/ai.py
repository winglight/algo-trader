"""AI analysis facade for audit service."""

from __future__ import annotations

from .repository import AuditRepository
from .schemas import AuditAiReport


class AuditAiService:
    def __init__(self, repository: AuditRepository, *, max_events: int = 5000) -> None:
        self._repository = repository
        self._max_events = max(100, int(max_events))

    async def analyze(
        self,
        *,
        from_time,
        to_time,
        strategy_id: str | None,
    ) -> AuditAiReport:
        return await self._repository.create_ai_report(
            from_time=from_time,
            to_time=to_time,
            strategy_id=strategy_id,
            max_events=self._max_events,
        )
