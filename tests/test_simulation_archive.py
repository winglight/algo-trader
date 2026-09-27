import sqlite3

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from src.server.routes.simulation_archive import router
from src.server.security import get_current_user
from src.server.simulation_archive import SimulationArchiveRepository


def test_gateway_routes_expose_history_without_retired_simulation_operations():
    from src.server.routes import include_routes

    app = FastAPI()
    include_routes(app)
    paths = {route.path for route in app.routes}
    assert "/api/reports/simulation-history" in paths
    assert not any(path.startswith(("/sim/", "/api/sim/")) for path in paths)


class ArchiveDatabase(SimulationArchiveRepository):
    """Execute archive data queries on an isolated SQL database."""

    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.queries = []

    async def fetch_all(self, query, params=()):
        self.queries.append(query)
        assert query.lstrip().startswith("SELECT"), "archive must never mutate evidence"
        if "information_schema.tables" in query:
            query = "SELECT name FROM sqlite_master WHERE type = 'table'"
        return [dict(row) for row in self.db.execute(query, params or ())]

    async def fetch_one(self, query, params=()):
        rows = await self.fetch_all(query, params)
        return rows[0] if rows else None


@pytest.fixture
def archive():
    repo = ArchiveDatabase()
    repo.db.executescript("""
        CREATE TABLE sim_runs (sim_run_id TEXT PRIMARY KEY, status TEXT, created_at TEXT, trade_candidate_json TEXT);
        CREATE TABLE sim_results (sim_run_id TEXT PRIMARY KEY, summary_json TEXT, diagnostics_json TEXT);
        CREATE TABLE exec_plans (sim_run_id TEXT, exec_plan_id TEXT, plan_json TEXT);
        CREATE TABLE strategy_runtime_simulation_runs (trace_id TEXT PRIMARY KEY, sim_run_id TEXT, created_at TEXT, symbol TEXT, status TEXT, trace_json TEXT);
        INSERT INTO sim_runs VALUES ('a', 'completed', '2026-09-01', '{"symbol":"SPY"}');
        INSERT INTO sim_runs VALUES ('b', 'running', '2026-09-02', '{"symbol":"MNQ"}');
        INSERT INTO sim_results VALUES ('a', '{"fill_probability":0.8}', 'historical malformed json');
        INSERT INTO exec_plans VALUES ('a', 'p1', '{"order_type":"LMT"}');
        INSERT INTO strategy_runtime_simulation_runs VALUES ('a', 'different-run-id', '2026-09-03', 'QQQ', 'blocked', '{"reason":"historical threshold breach"}');
    """)
    yield repo
    repo.db.close()


@pytest.mark.asyncio
async def test_archive_paginates_and_preserves_original_evidence_without_writes(archive):
    before = archive.db.total_changes
    first = await archive.list_runs(limit=1)
    assert first["items"][0]["sim_run_id"] == "b"
    assert first["nextOffset"] == 1
    second = await archive.list_runs(limit=1, offset=first["nextOffset"])
    assert second["items"][0]["trade_candidate_json"] == {"symbol": "SPY"}
    assert second["nextOffset"] is None
    detail = await archive.get_run("a")
    assert detail["result"]["summary_json"] == {"fill_probability": 0.8}
    assert detail["result"]["diagnostics_json"] == "historical malformed json"
    assert detail["executionPlans"][0]["plan_json"] == {"order_type": "LMT"}
    pending = await archive.get_run("b")
    assert pending["run"]["status"] == "running"  # Never relabel missing historical outcomes.
    assert pending["result"] is None
    assert await archive.get_run("' OR 1=1 --") is None
    assert archive.db.total_changes == before


@pytest.mark.asyncio
async def test_strategy_history_uses_trace_identity_and_retains_embedded_evidence(archive):
    page = await archive.list_runs(source="strategy")
    assert page["items"][0]["archiveId"] == "a"
    assert page["items"][0]["sim_run_id"] == "different-run-id"
    detail = await archive.get_run("a", source="strategy")
    assert detail["run"]["status"] == "blocked"
    assert detail["result"]["trace_json"]["reason"] == "historical threshold breach"
    assert detail["executionPlans"] == []  # Never attach a different source's matching ID.


@pytest.mark.asyncio
async def test_new_installation_does_not_create_archive_tables():
    archive = ArchiveDatabase()
    try:
        assert await archive.list_runs() == {"items": [], "nextOffset": None}
        assert await archive.get_run("missing") is None
        assert archive.db.execute("SELECT name FROM sqlite_master").fetchall() == []
    finally:
        archive.db.close()


@pytest.mark.asyncio
async def test_archive_api_is_authenticated_read_only_and_independent_of_simulation(archive):
    app = FastAPI()
    app.include_router(router)
    app.state.simulation_archive_repository = archive
    # No Simulation client, license state or independent service is supplied.
    app.dependency_overrides[get_current_user] = lambda: object()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/api/reports/simulation-history")).status_code == 200
        detail = await client.get("/api/reports/simulation-history/a")
        assert detail.json()["executionPlans"][0]["exec_plan_id"] == "p1"
        assert (await client.get("/api/reports/simulation-history/missing")).status_code == 404
        assert (await client.get("/api/reports/simulation-history?offset=-1")).status_code == 422
        assert (await client.get("/api/reports/simulation-history?source=untrusted_table")).status_code == 422
        assert (await client.get("/api/reports/simulation-history/a?source=strategy")).json()["run"]["symbol"] == "QQQ"
        for method in ["POST", "PUT", "DELETE"]:
            assert (await client.request(method, "/api/reports/simulation-history/a")).status_code == 405
        app.state.simulation_archive_repository = None
        assert (await client.get("/api/reports/simulation-history")).status_code == 503

        def unauthorized():
            raise HTTPException(401)

        app.dependency_overrides[get_current_user] = unauthorized
        assert (await client.get("/api/reports/simulation-history")).status_code == 401
