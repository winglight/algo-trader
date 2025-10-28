import json
import logging
import math
from pathlib import Path

from src.app_logging.setup import JSONFormatter
from src.server.logs import LogQuery, LogReader
from src.strategy.orders_client import StrategyOrderExecutor


class _StrategyStub:
    def __init__(self, name: str, logger: logging.Logger) -> None:
        self.name = name
        self.logger = logger
        self.identifier = "101"
        self.runtime_telemetry = None


def _configure_logger(log_path: Path, name: str) -> tuple[logging.Logger, logging.Handler]:
    logger = logging.getLogger(name)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for existing in list(logger.handlers):
        logger.removeHandler(existing)
        try:
            existing.close()
        except Exception:  # pragma: no cover - defensive cleanup
            pass
    handler = logging.FileHandler(log_path, encoding="utf-8")
    handler.setFormatter(JSONFormatter())
    logger.addHandler(handler)
    return logger, handler


def test_json_formatter_sanitizes_non_finite(tmp_path: Path) -> None:
    log_path = tmp_path / "formatter.log"
    logger, handler = _configure_logger(log_path, "test.json.formatter")
    try:
        logger.info(
            "Logging payload with non-finite values",
            extra={
                "payload": {
                    "position": math.nan,
                    "exposure": math.inf,
                    "drawdown": -math.inf,
                    "series": [1.0, math.nan],
                }
            },
        )
        handler.flush()
    finally:
        logger.removeHandler(handler)
        handler.close()

    raw_line = log_path.read_text(encoding="utf-8").strip()
    assert raw_line, "expected JSON log line to be written"

    parsed = json.loads(raw_line)
    payload = parsed["payload"]
    assert payload["position"] == "nan"
    assert payload["exposure"] == "inf"
    assert payload["drawdown"] == "-inf"
    assert payload["series"] == [1.0, "nan"]

    reader = LogReader(log_path)
    entry = reader._parse_line(raw_line, 0)
    assert entry is not None
    assert entry.context["payload"] == payload


def test_risk_logging_handles_non_finite_inputs(tmp_path: Path) -> None:
    log_path = tmp_path / "risk.log"
    logger, handler = _configure_logger(log_path, "strategy.test-risk")
    strategy = _StrategyStub("test-risk", logger)
    executor = StrategyOrderExecutor(object())

    try:
        executor._log_risk_evaluation(
            strategy=strategy,
            permitted=False,
            reason="non_finite",
            order={"symbol": "AAPL", "quantity": 5},
            current_position=math.nan,
            risk_checks={
                "limit": 100.0,
                "exposure": math.inf,
                "latency": -math.inf,
            },
            position_source="portfolio",
        )
        handler.flush()
    finally:
        logger.removeHandler(handler)
        handler.close()

    raw_line = log_path.read_text(encoding="utf-8").strip()
    assert raw_line, "expected risk evaluation log entry"

    payload = json.loads(raw_line)
    risk_payload = payload["payload"]
    assert risk_payload["position"] == "nan"
    assert risk_payload["risk_checks"]["exposure"] == "inf"
    assert risk_payload["risk_checks"]["latency"] == "-inf"

    reader = LogReader(log_path)
    page = reader.fetch(LogQuery())
    assert page.entries, "risk log reader should return entries"
    entry = page.entries[0]
    assert entry.context["payload"] == risk_payload
    assert entry.context["payload"]["risk_status"] == "blocked"
