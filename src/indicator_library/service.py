from __future__ import annotations

from typing import Any, Callable

from .models import IndicatorDefinition, IndicatorSummary, IndicatorWrite
from .repository import IndicatorLibraryRepository


class IndicatorLibraryService:
    def __init__(
        self,
        session_factory: Callable[[], Any] | None = None,
        *,
        encryption_secret: str = "",
        repository: IndicatorLibraryRepository | None = None,
    ) -> None:
        if repository is None and session_factory is None:
            raise ValueError("indicator_database_unavailable")
        self._repository = repository or IndicatorLibraryRepository(
            session_factory, encryption_secret=encryption_secret  # type: ignore[arg-type]
        )

    async def list(self, owner: str, **kwargs) -> tuple[list[IndicatorSummary], bool]:
        return await self._repository.list(owner, **kwargs)

    async def get(self, owner: str, indicator_id: str, *, mark_loaded: bool = False) -> IndicatorDefinition:
        return await self._repository.get(owner, indicator_id, mark_loaded=mark_loaded)

    async def create(self, owner: str, value: IndicatorWrite) -> IndicatorDefinition:
        return await self._repository.create(owner, value)

    async def update(self, owner: str, indicator_id: str, value: IndicatorWrite, expected_revision: int) -> IndicatorDefinition:
        return await self._repository.update(owner, indicator_id, value, expected_revision)

    async def delete(self, owner: str, indicator_id: str) -> None:
        await self._repository.delete(owner, indicator_id)
