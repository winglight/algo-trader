#!/usr/bin/env python3
"""Fail a release before publishing an image its installer cannot provision."""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import runpy

TABLES = ("screeners_report_scan_days", "screeners_report_scan_revisions")


def table_ddl(text: str, name: str) -> str:
    # Only immutable CREATE TABLE bodies are compared, never unrelated schema.
    clean = re.sub(r"--[^\n]*", "", text)
    matches = re.findall(rf"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+{name}\s*\(.*?;", clean, re.I | re.S)
    if len(matches) != 1:
        raise ValueError(f"Expected one additive CREATE TABLE for {name}")
    return " ".join(matches[0].split())


def validate(runtime: Path, public: Path) -> None:
    migration = (runtime / "data/migrations/20261017_screeners_report_scan_archive.sql").read_text()
    for source in (runtime / "data/algo_trader.sql", public / "algo_trader.sql"):
        for table in TABLES:
            if table_ddl(source.read_text(), table) != table_ddl(migration, table):
                raise ValueError(f"Installer/runtime archive schema mismatch: {source.name}:{table}")
    contract = runpy.run_path(str(runtime / "src/screeners/report_archive_schema.py"))["REPORT_ARCHIVE_SCHEMA_CHECK_SQL"]
    if (public / "scripts/report_archive_schema_check.sql").read_text() != contract:
        raise ValueError("Installer/runtime report archive verification contract mismatch")


def main() -> None:
    runtime = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--public-dir", type=Path, default=runtime / "public")
    args = parser.parse_args()
    try:
        validate(runtime, args.public_dir)
    except (ValueError, OSError) as exc:
        parser.exit(1, f"Report archive schema preflight failed: {exc}\n")
    print("Report archive installer schema preflight passed.")


if __name__ == "__main__":
    main()
