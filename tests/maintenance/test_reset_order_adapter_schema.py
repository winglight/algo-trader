from __future__ import annotations

import argparse

import pytest

from scripts.maintenance.reset_order_adapter_schema import (
    SCHEMA_STEPS,
    database_name_from_dsn,
    validate_confirmation,
)


def test_database_name_is_parsed_without_exposing_credentials() -> None:
    assert database_name_from_dsn("mariadb://user:secret@db:3306/algo_trader") == "algo_trader"


def test_confirmation_is_required_and_database_must_match() -> None:
    dsn = "mariadb://user:secret@db:3306/algo_trader"
    with pytest.raises(RuntimeError, match="confirm-delete"):
        validate_confirmation(confirmed=False, expected_database="algo_trader", dsn=dsn)
    with pytest.raises(RuntimeError, match="database mismatch"):
        validate_confirmation(confirmed=True, expected_database="other", dsn=dsn)
    with pytest.raises(RuntimeError, match="non-system"):
        validate_confirmation(confirmed=True, expected_database="mysql", dsn="mariadb://db/mysql")


def test_schema_steps_are_unique_and_do_not_backfill_legacy_ids() -> None:
    names = [step.name for step in SCHEMA_STEPS]
    sql = "\n".join(step.sql.lower() for step in SCHEMA_STEPS)
    assert len(names) == len(set(names))
    assert "insert" not in sql
    assert "update" not in sql
    assert "adapter_order_id" in sql
    assert "adapter_execution_id" in sql
