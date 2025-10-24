from __future__ import annotations

import json
from typing import Iterable

import pytest

from src.optimizer_service import cli
from src.optimizer_service.schemas import PLAN_REPORT_SCHEMA_VERSION


def test_collect_dom_coverage_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, int | None]] = []

    def fake_list() -> list[str]:
        return ["ES", "NQ"]

    def fake_describe(symbol: str, *, limit: int | None = None) -> dict[str, object]:
        calls.append((symbol, limit))
        return {"symbol": symbol, "limit": limit, "available": True}

    monkeypatch.setattr(cli, "list_dom_symbols", fake_list)
    monkeypatch.setattr(cli, "describe_dom_storage", fake_describe)

    result = cli.collect_dom_coverage(limit=0)

    assert calls == [("ES", None), ("NQ", None)]
    assert [entry["symbol"] for entry in result] == ["ES", "NQ"]
    for entry in result:
        assert entry["limit"] is None
        assert entry["available"] is True
        assert entry["top_combinations"] == []
        assert entry["combinations_uri"] is None
        assert entry["schema_version"] == PLAN_REPORT_SCHEMA_VERSION
        assert entry["compatibility"]["schema"] == PLAN_REPORT_SCHEMA_VERSION


def test_collect_dom_coverage_for_symbols(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_list() -> list[str]:
        return ["ES", "NQ"]

    def fake_describe(symbol: str, *, limit: int | None = None) -> dict[str, object]:
        return {"symbol": symbol, "limit": limit}

    monkeypatch.setattr(cli, "list_dom_symbols", fake_list)
    monkeypatch.setattr(cli, "describe_dom_storage", fake_describe)

    result = cli.collect_dom_coverage(["es", "ES", "rtY"], limit=5)

    assert [entry["symbol"] for entry in result] == ["ES", "RTY"]
    for entry in result:
        assert entry["limit"] == 5
        assert entry["top_combinations"] == []
        assert entry["combinations_uri"] is None
        assert entry["schema_version"] == PLAN_REPORT_SCHEMA_VERSION


def test_collect_dom_coverage_handles_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_list() -> list[str]:
        return ["ES"]

    def fake_describe(symbol: str, *, limit: int | None = None) -> dict[str, object]:
        raise RuntimeError("missing data")

    monkeypatch.setattr(cli, "list_dom_symbols", fake_list)
    monkeypatch.setattr(cli, "describe_dom_storage", fake_describe)

    result = cli.collect_dom_coverage(["ES"], limit=None)

    assert result[0]["symbol"] == "ES"
    assert result[0]["error"] == "missing data"
    assert result[0]["top_combinations"] == []
    assert result[0]["combinations_uri"] is None
    assert result[0]["schema_version"] == PLAN_REPORT_SCHEMA_VERSION


def test_print_dom_coverage_success(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(
        cli,
        "collect_dom_coverage",
        lambda *args, **kwargs: [
            {
                "symbol": "ES",
                "top_combinations": [],
                "combinations_uri": None,
                "schema_version": PLAN_REPORT_SCHEMA_VERSION,
                "compatibility": {"schema": PLAN_REPORT_SCHEMA_VERSION},
            }
        ],
    )

    exit_code = cli.print_dom_coverage(["ES"], limit=3)

    captured = capsys.readouterr()
    assert exit_code == 0
    payload = json.loads(captured.out)
    assert payload[0]["symbol"] == "ES"
    assert payload[0]["top_combinations"] == []
    assert payload[0]["combinations_uri"] is None
    assert payload[0]["schema_version"] == PLAN_REPORT_SCHEMA_VERSION
    assert captured.err == ""


def test_print_dom_coverage_error(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def fake_collect(symbols: Iterable[str] | None, limit: int | None) -> list[dict[str, object]]:
        raise RuntimeError("boom")

    monkeypatch.setattr(cli, "collect_dom_coverage", fake_collect)

    exit_code = cli.print_dom_coverage(["ES"], limit=3)

    captured = capsys.readouterr()
    assert exit_code == 1
    assert json.loads(captured.err) == {"error": "boom"}
    assert captured.out == ""


def test_main_with_dom_coverage(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(cli, "_emit_runtime_banner", lambda *args, **kwargs: None)
    monkeypatch.setattr(cli, "print_dom_coverage", lambda symbols, limit: 0)

    exit_code = cli.main(["--dom-coverage", "ES", "NQ", "--dom-limit", "2"])

    captured = capsys.readouterr()
    assert exit_code == 0
    assert captured.out == ""
    assert captured.err == ""
