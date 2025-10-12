from __future__ import annotations

import json
from typing import Iterable

import pytest

from src.optimizer_service import cli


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

    assert result == [
        {"symbol": "ES", "limit": None, "available": True},
        {"symbol": "NQ", "limit": None, "available": True},
    ]
    assert calls == [("ES", None), ("NQ", None)]


def test_collect_dom_coverage_for_symbols(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_list() -> list[str]:
        return ["ES", "NQ"]

    def fake_describe(symbol: str, *, limit: int | None = None) -> dict[str, object]:
        return {"symbol": symbol, "limit": limit}

    monkeypatch.setattr(cli, "list_dom_symbols", fake_list)
    monkeypatch.setattr(cli, "describe_dom_storage", fake_describe)

    result = cli.collect_dom_coverage(["es", "ES", "rtY"], limit=5)

    assert result == [
        {"symbol": "ES", "limit": 5},
        {"symbol": "RTY", "limit": 5},
    ]


def test_collect_dom_coverage_handles_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_list() -> list[str]:
        return ["ES"]

    def fake_describe(symbol: str, *, limit: int | None = None) -> dict[str, object]:
        raise RuntimeError("missing data")

    monkeypatch.setattr(cli, "list_dom_symbols", fake_list)
    monkeypatch.setattr(cli, "describe_dom_storage", fake_describe)

    result = cli.collect_dom_coverage(["ES"], limit=None)

    assert result == [{"symbol": "ES", "error": "missing data"}]


def test_print_dom_coverage_success(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(cli, "collect_dom_coverage", lambda *args, **kwargs: [{"symbol": "ES"}])

    exit_code = cli.print_dom_coverage(["ES"], limit=3)

    captured = capsys.readouterr()
    assert exit_code == 0
    assert json.loads(captured.out) == [{"symbol": "ES"}]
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
    monkeypatch.setattr(cli, "print_dom_coverage", lambda symbols, limit: 0)

    exit_code = cli.main(["--dom-coverage", "ES", "NQ", "--dom-limit", "2"])

    captured = capsys.readouterr()
    assert exit_code == 0
    assert captured.out == ""
    assert captured.err == ""
