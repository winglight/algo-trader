"""Real SQL pagination through the ASGI route, using an offline SQLite adapter."""
from datetime import date, timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from src.strategy_spec_service.reports_api import router
from src.strategy_spec_service.combination_reports import CombinationReports
from tests.strategy_spec_service.test_combination_jobs import Database


def database(count=23):
    db = Database()
    db.conn.execute("ALTER TABLE report_combinations ADD COLUMN snapshot_json TEXT DEFAULT '{}'")
    db.conn.execute("ALTER TABLE report_combinations ADD COLUMN screener_id TEXT DEFAULT 's'")
    for index in range(count):
        day = (date(2026, 10, 1) + timedelta(days=index)).isoformat()
        db.conn.execute("""INSERT INTO report_combination_days
            (combo_id,session_date,state,reason,net_pnl,trade_count)
            VALUES ('c',?,'WAITING_DATA','REPORT_HISTORY_UNAVAILABLE',NULL,NULL)""", (day,))
    app = FastAPI()
    app.state.strategy_spec_repository = db.repo
    app.state.strategy_spec_service = object()
    app.state.screeners_client = object()
    app.include_router(router)
    return db, app


@pytest.mark.asyncio
async def test_pages_have_ten_descending_rows_no_overlap_and_full_count():
    db, app = database()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://offline") as client:
        pages = []
        for number in (1, 2, 3, 4):
            response = await client.get(f"/spec/reports/v2/combinations/c/days?page={number}&page_size=10")
            assert response.status_code == 200
            result = response.json()
            assert (result["page"], result["pageSize"], result["total"]) == (number, 10, 23)
            pages.append(result["items"])
    assert list(map(len, pages)) == [10, 10, 3, 0]
    dates = [row["date"] for page in pages for row in page]
    assert dates == sorted(set(dates), reverse=True)
    assert dates[0] == "2026-10-23" and dates[-1] == "2026-10-01"
    assert all(row["netRealizedPnl"] is None for page in pages for row in page)
    reads = [sql for sql in db.queries if "SELECT d.*" in sql]
    assert len(reads) == 4 and all("DESC LIMIT ? OFFSET ?" in sql for sql in reads)
    # Count and bounded rows are read behind the same combo snapshot lock.
    assert sum("COUNT(*) AS total" in sql for sql in db.queries) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["page=0", "page=-1", "page=x", "page=2147483648",
                                    "page_size=0", "page_size=1", "page_size=11", "page_size=1000"])
async def test_invalid_page_contract_is_rejected_before_database_read(query):
    db, app = database()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://offline") as client:
        result = await client.get(f"/spec/reports/v2/combinations/c/days?{query}")
    assert result.status_code == 422
    assert not db.queries


@pytest.mark.asyncio
async def test_empty_default_page_and_nonlocal_identity():
    db, app = database(0)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://offline") as client:
        result = await client.get("/spec/reports/v2/combinations/c/days")
        assert result.json() == {"items": [], "page": 1, "pageSize": 10, "total": 0}
        assert (await client.get("/spec/reports/v2/combinations/missing/days")).status_code == 404
        db.conn.execute("UPDATE report_combinations SET local_scope='elsewhere'")
        assert (await client.get("/spec/reports/v2/combinations/c/days")).status_code == 404


@pytest.mark.asyncio
async def test_newest_insert_and_page_shrink_return_current_total_and_bounds():
    db, _ = database()
    reports = CombinationReports(db.repo)
    assert len((await reports.list_days("c", page=3))["items"]) == 3
    db.conn.execute("DELETE FROM report_combination_days WHERE session_date<'2026-10-14'")
    assert await reports.list_days("c", page=3) == {"items": [], "page": 3, "pageSize": 10, "total": 10}
    db.conn.execute("INSERT INTO report_combination_days(combo_id,session_date,state) VALUES('c','2026-10-24','QUEUED')")
    page = await reports.list_days("c")
    assert page["total"] == 11 and len(page["items"]) == 10
    assert page["items"][0]["date"] == "2026-10-24"
