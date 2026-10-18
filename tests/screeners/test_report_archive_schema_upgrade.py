"""Offline contracts plus opt-in, isolated Unix-socket MariaDB upgrade acceptance."""
from __future__ import annotations

import logging
import os
from pathlib import Path
import runpy
import shutil
import subprocess
from time import perf_counter
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.exc import ProgrammingError

from ati_shared_sdk.common.request_id_middleware import RequestIdMiddleware
from ati_shared_sdk.database.engine import create_async_engine
from ati_shared_sdk.database.settings import DatabaseSettings, RetryPolicy
from src.screeners.report_archive_schema import (
    REPORT_ARCHIVE_SCHEMA_CHECK_SQL, ReportArchiveSchemaUnavailable,
)
from src.screeners.repository import ScreenersRepository
from src.screeners.routes.report_scans import router
from src.screeners.routes.system import router as system_router
from src.screeners.service import ScreenersService
from .test_report_scan_archive import DAY, frozen_plan, scan
from .test_runtime_coordinator import _settings

ROOT = Path(__file__).resolve().parents[2]
PUBLIC = ROOT / "public"


def client_for(repository):
    service = ScreenersService(settings=_settings(), repository=repository, redis_client=None,
                              broker_runner_resolver=None, strategy_spec_resolver=None)
    app = FastAPI()
    app.state.screeners_service = service
    app.include_router(router)
    app.include_router(system_router)
    app.add_middleware(RequestIdMiddleware)
    return service, httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://offline")


@pytest.mark.asyncio
@pytest.mark.parametrize("db_code,expected", [
    (1146, "screeners_report_schema_unavailable"),
    (1054, "screeners_report_schema_unavailable"),
    (2006, "screeners_report_archive_unavailable"),
    (1045, "screeners_report_archive_unavailable"),
])
async def test_driver_failure_is_safe_503_not_missing_archive_or_empty(db_code, expected, caplog):
    class DriverError(Exception):
        pass

    class Repository:
        async def report_scan_archive(self, *args, **kwargs):
            raise ProgrammingError("SECRET SQL", {"token": "SECRET PARAM"}, DriverError(db_code, "SECRET DB MESSAGE"))

    _, client = client_for(Repository())
    plan = frozen_plan()
    with caplog.at_level(logging.ERROR):
        async with client:
            response = await client.get(f"/screeners/definitions/{plan.screener_id}/report-scans",
                params={"sessionDate": DAY.isoformat(), "definitionHash": plan.definition_hash},
                headers={"X-Request-ID": "safe-request-one"})
    assert response.status_code == 503
    detail = response.json()["detail"]
    assert detail["code"] == expected
    assert detail["requestId"] == "safe-request-one"
    assert len(detail["diagnosticId"]) == 32
    assert "SECRET" not in response.text + caplog.text
    record = next(x for x in caplog.records if x.getMessage() == "Report scan archive storage unavailable")
    assert record.diagnostic_id == detail["diagnosticId"]
    assert record.database_error_code == db_code


def test_release_rejects_stale_curated_schema_and_check_assets(tmp_path):
    contract = runpy.run_path(str(ROOT / "scripts/deploy/check_report_archive_schema.py"))
    validate = contract["validate"]
    validate(ROOT, PUBLIC)
    (tmp_path / "scripts").mkdir()
    schema = (PUBLIC / "algo_trader.sql").read_text()
    (tmp_path / "algo_trader.sql").write_text(schema.split("-- Append-only report evidence")[0])
    (tmp_path / "scripts/report_archive_schema_check.sql").write_text(REPORT_ARCHIVE_SCHEMA_CHECK_SQL)
    with pytest.raises(ValueError, match="screeners_report_scan_days"):
        validate(ROOT, tmp_path)
    (tmp_path / "algo_trader.sql").write_text(schema)
    (tmp_path / "scripts/report_archive_schema_check.sql").write_text("SELECT 1;")
    with pytest.raises(ValueError, match="verification contract mismatch"):
        validate(ROOT, tmp_path)


@pytest.mark.asyncio
async def test_readiness_reports_schema_contract_without_running_ddl():
    class Repository:
        async def ping(self):
            raise ReportArchiveSchemaUnavailable("screeners_report_schema_unavailable")
    service, client = client_for(Repository())
    await client.aclose()
    result = await service._database_status()
    assert result.ready is False
    assert result.code == "screeners_report_schema_unavailable"


@pytest.mark.asyncio
async def test_real_mariadb_old_schema_upgrade_replay_preserves_evidence_and_rejects_bad_shape():
    socket = os.environ.get("ATI_REPORT_SCHEMA_TEST_SOCKET")
    if not socket:
        pytest.skip("Explicit isolated ATI_REPORT_SCHEMA_TEST_SOCKET is required; no default DB config")
    assert Path(socket).is_absolute() and Path(socket).exists()
    database = "ati_report_schema_test_" + uuid4().hex
    executable = os.environ.get("ATI_REPORT_SCHEMA_TEST_CLIENT") or shutil.which("mariadb")
    assert executable, "MariaDB CLI is required for the opt-in isolated test"
    command = [executable, "--no-defaults", "--socket=" + socket,
               "-uroot", "--batch", "--skip-column-names"]

    def sql(text, *, select_database=True, check=True):
        return subprocess.run(command + ([database] if select_database else []), input=text,
                              text=True, capture_output=True, check=check).stdout.strip()

    engine = create_async_engine(DatabaseSettings(
        dsn=f"mysql://root@localhost/{database}?unix_socket={socket}",
        pool_size=1, max_overflow=0, retry_policy=RetryPolicy(attempts=0)))
    repository = ScreenersRepository(engine.session_factory(), retry_policy=RetryPolicy(attempts=0))

    def installer_schema_phase():
        # Execute the actual normal-update schema phase, including its abort gate.
        source = (PUBLIC / "setup_and_run.sh").read_text()
        phase = source[source.index("if ! verify_report_archive_schema; then"):source.index('echo "Seeding installed Adapter Catalog')]
        script = r'''set -euo pipefail
source "$ROOT_DIR/scripts/installer_lib.sh"
docker() {
  IFS= read -r ignored_test_password
  "$TEST_MARIADB_CLIENT" --no-defaults --socket="$TEST_SOCKET" -uroot --batch --skip-column-names "$TEST_DATABASE"
}
''' + phase + '\necho APPLICATION_START_ALLOWED\n'
        return subprocess.run(["bash", "-c", script], env={**os.environ,
            "ROOT_DIR": str(PUBLIC), "MIDDLE_DIR": str(PUBLIC / "middle"),
            "MARIADB_PASSWORD": "isolated-not-a-production-password",
            "TEST_MARIADB_CLIENT": executable, "TEST_SOCKET": socket, "TEST_DATABASE": database,
        }, text=True, capture_output=True)
    try:
        sql(f"CREATE DATABASE {database};", select_database=False)
        old_schema = subprocess.run(["git", "show", "b2faffd9e67ca4b4e9875a0c153232d5ea241954:algo_trader.sql"],
                                    cwd=PUBLIC, text=True, capture_output=True, check=True).stdout
        sql(old_schema)
        sql("INSERT INTO screeners_definitions (screener_id,name,adapter_binding_json,created_by) VALUES ('upgrade-survivor','keep-me','{}','offline-test');")
        before = sql("SELECT screener_id,name,adapter_binding_json,created_by FROM screeners_definitions;")
        assert "screeners_report_scan_days:engine" in sql(REPORT_ARCHIVE_SCHEMA_CHECK_SQL)
        service, client = client_for(repository)
        plan = frozen_plan()
        url = f"/screeners/definitions/{plan.screener_id}/report-scans"
        params = {"sessionDate": DAY.isoformat(), "definitionHash": plan.definition_hash}
        async with client:
            failed = await client.get(url, params=params)
            assert failed.status_code == 503
            assert failed.json()["detail"]["code"] == "screeners_report_schema_unavailable"
            ready = await client.get("/readyz")
            assert ready.status_code == 503
            assert ready.json()["dependencies"]["database"]["code"] == "screeners_report_schema_unavailable"
            first_upgrade = installer_schema_phase()
            assert first_upgrade.returncode == 0, first_upgrade.stderr
            assert "APPLICATION_START_ALLOWED" in first_upgrade.stdout
            assert sql(REPORT_ARCHIVE_SCHEMA_CHECK_SQL) == ""
            assert sql("SELECT COUNT(*) FROM screeners_report_scan_days;") == "0"
            assert sql("SELECT COUNT(*) FROM screeners_report_scan_revisions;") == "0"
            missing = await client.get(url, params=params)
            assert missing.status_code == 404
            assert missing.json()["detail"]["code"] == "screener_report_scan_plan_missing"
            await repository.save_report_scan_plan(plan)
            await repository.append_report_scan_revision(plan, scan(plan))
            archived = (await client.get(url, params=params)).json()
            assert archived["scans"][0]["status"] == "COMPLETE_EMPTY"
            # Full normal installer schema import twice: preserve rows and hashes.
            second_upgrade = installer_schema_phase()
            assert second_upgrade.returncode == 0, second_upgrade.stderr
            assert sql(REPORT_ARCHIVE_SCHEMA_CHECK_SQL) == ""
            assert (await client.get(url, params=params)).json() == archived
            assert sql("SELECT screener_id,name,adapter_binding_json,created_by FROM screeners_definitions;") == before
            assert await repository.ping() is True
            started = perf_counter()
            for _ in range(10):
                assert await repository.ping() is True
            print(f"readiness_10_calls_ms={(perf_counter()-started)*1000:.2f}")
            sql("ALTER TABLE screeners_report_scan_revisions DROP INDEX uq_report_scan_event;")
            assert "unique:day_key,logical_scan_id,event_hash" in sql(REPORT_ARCHIVE_SCHEMA_CHECK_SQL)
            # IF NOT EXISTS never silently repairs wrong-shape existing tables.
            rejected_upgrade = installer_schema_phase()
            assert rejected_upgrade.returncode != 0
            assert "APPLICATION_START_ALLOWED" not in rejected_upgrade.stdout
            assert "application update aborted" in rejected_upgrade.stderr
            assert (await service._database_status()).code == "screeners_report_schema_unavailable"
    finally:
        await engine.dispose()
        sql(f"DROP DATABASE {database};", select_database=False)
