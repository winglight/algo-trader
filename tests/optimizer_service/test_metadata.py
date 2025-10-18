from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from src.optimizer_service import metadata


@pytest.fixture(autouse=True)
def _clear_dom_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPTIMIZER_DOM_STORAGE_PATH", raising=False)
    monkeypatch.delenv("MARKET_DATA_PATH", raising=False)


def _write_file(path: Path, contents: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents, encoding="utf-8")
    os.utime(path, (datetime.now(UTC).timestamp(), datetime.now(UTC).timestamp()))


def test_list_dom_symbols(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dom_root = tmp_path / "market" / "dom"
    _write_file(dom_root / "ES" / "snapshot.jsonl", "{}\n{}\n")
    _write_file(dom_root / "NQ" / "snapshot.jsonl", "{}\n")
    monkeypatch.setenv("OPTIMIZER_DOM_STORAGE_PATH", str(tmp_path / "market"))

    symbols = metadata.list_dom_symbols()

    assert symbols == ["ES", "NQ"]


def test_describe_dom_storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dom_root = tmp_path / "market" / "dom"
    first = dom_root / "ES" / "ES_20240519T120000_20240519T121000.jsonl"
    second = dom_root / "ES" / "ES_20240520T090000_20240520T093000.jsonl"
    _write_file(first, "{\n}\n")
    _write_file(second, "{\n}\n{\n}\n")
    monkeypatch.setenv("OPTIMIZER_DOM_STORAGE_PATH", str(tmp_path / "market"))

    summary = metadata.describe_dom_storage("ES", limit=1)

    assert summary["symbol"] == "ES"
    assert summary["file_count"] == 2
    assert summary["displayed_files"] == 1
    assert summary["total_rows"] >= 2
    assert summary["files"][0]["file"].endswith(".jsonl")


def test_describe_dom_storage_missing_symbol(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPTIMIZER_DOM_STORAGE_PATH", str(tmp_path))
    with pytest.raises(RuntimeError):
        metadata.describe_dom_storage("ES")


def test_describe_dom_storage_directory_dates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dom_root = tmp_path / "market" / "dom"
    nested = dom_root / "MNQ" / "2025" / "10" / "17" / "data.parquet"
    _write_file(nested, "{}")
    monkeypatch.setenv("OPTIMIZER_DOM_STORAGE_PATH", str(tmp_path / "market"))

    summary = metadata.describe_dom_storage("MNQ")

    assert summary["earliest_iso"] == "2025-10-17T00:00:00+00:00"
    assert summary["latest_iso"] == "2025-10-17T00:00:00+00:00"


@pytest.mark.parametrize(
    "parts, expected",
    [
        (("2025", "10", "17"), ["20251017"]),
        (("bucket", "date=20251017", "foo"), ["20251017"]),
        (("2025", "13", "01"), []),
        (("level", "no-date"), []),
    ],
)
def test_extract_directory_time_tokens(parts: tuple[str, ...], expected: list[str]) -> None:
    assert metadata._extract_directory_time_tokens(parts) == expected
