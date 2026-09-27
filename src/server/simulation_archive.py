"""Read archived local Simulation evidence without a running simulation service.

Only SELECT queries are issued. Existing records are never rewritten and a new
installation without archive tables is an empty archive, not a schema migration.
"""

from __future__ import annotations

import json
from typing import Any, Literal, Mapping

from ati_shared_sdk.database import BaseRepository

ArchiveSource = Literal["service", "strategy"]
_SOURCES = {"service": ("sim_runs", "sim_run_id"), "strategy": ("strategy_runtime_simulation_runs", "trace_id")}


class SimulationArchiveRepository(BaseRepository):
    async def _tables(self) -> set[str]:
        rows = await self.fetch_all(
            "SELECT TABLE_NAME AS name FROM information_schema.tables "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME IN "
            "('sim_runs', 'sim_results', 'exec_plans', 'strategy_runtime_simulation_runs')"
        )
        return {str(row["name"]) for row in rows}

    @staticmethod
    def _record(row: Mapping[str, Any]) -> dict[str, Any]:
        result = dict(row)
        for key, value in row.items():
            if key.endswith("_json") and isinstance(value, (str, bytes)):
                try:
                    result[key] = json.loads(value)
                except (ValueError, UnicodeDecodeError):
                    # Preserve malformed historical evidence instead of hiding it.
                    result[key] = value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value
        return result

    async def list_runs(self, *, limit: int = 25, offset: int = 0, source: ArchiveSource = "service") -> dict[str, Any]:
        table, key = _SOURCES[source]
        if table not in await self._tables():
            return {"items": [], "nextOffset": None}
        limit = max(1, min(int(limit), 100))
        offset = max(0, int(offset))
        rows = await self.fetch_all(
            f"SELECT * FROM {table} ORDER BY created_at DESC, {key} DESC LIMIT ? OFFSET ?",
            (limit + 1, offset),
        )
        return {
            "items": [{**self._record(row), "archiveId": row[key]} for row in rows[:limit]],
            "nextOffset": offset + limit if len(rows) > limit else None,
        }

    async def get_run(self, run_id: str, *, source: ArchiveSource = "service") -> dict[str, Any] | None:
        table, key = _SOURCES[source]
        tables = await self._tables()
        if table not in tables:
            return None
        row = await self.fetch_one(f"SELECT * FROM {table} WHERE {key} = ?", (run_id,))
        if row is None:
            return None
        if source == "strategy":
            record = self._record(row)
            return {"run": record, "result": {key: value for key, value in record.items() if key.endswith("_json")}, "executionPlans": []}
        result = None
        if "sim_results" in tables:
            result = await self.fetch_one("SELECT * FROM sim_results WHERE sim_run_id = ?", (run_id,))
        plans = []
        if "exec_plans" in tables:
            plans = await self.fetch_all("SELECT * FROM exec_plans WHERE sim_run_id = ?", (run_id,))
        return {
            "run": self._record(row),
            "result": self._record(result) if result is not None else None,
            "executionPlans": [self._record(plan) for plan in plans],
        }
