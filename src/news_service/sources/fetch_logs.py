"""Structured fetch logs for News source executions."""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from threading import Lock
from typing import Any, Mapping

_LOGGER_NAME = "news_service.news_fetch_requests"
_HANDLER_LOCK = Lock()


class NewsFetchLogStore:
    """Append-only JSONL logger for source fetch operations."""

    def __init__(
        self,
        log_path: Path,
        *,
        rotation: str = "midnight",
        retention_days: int = 7,
    ) -> None:
        self._path = log_path
        self._rotation = rotation
        self._retention_days = retention_days
        self._logger = self._ensure_logger()

    @property
    def path(self) -> Path:
        return self._path

    def log(self, payload: Mapping[str, Any]) -> None:
        entry = {
            "timestamp": datetime.now(UTC).isoformat(),
            **dict(payload),
        }
        self._logger.info(json.dumps(entry, ensure_ascii=False))

    def _ensure_logger(self) -> logging.Logger:
        logger = logging.getLogger(_LOGGER_NAME)
        logger.setLevel(logging.INFO)
        logger.propagate = False
        self._path.parent.mkdir(parents=True, exist_ok=True)

        with _HANDLER_LOCK:
            if not self._has_handler(logger):
                handler = TimedRotatingFileHandler(
                    self._path,
                    when=self._rotation,
                    backupCount=self._retention_days,
                    encoding="utf-8",
                )
                handler.setFormatter(logging.Formatter("%(message)s"))
                logger.addHandler(handler)
        return logger

    def _has_handler(self, logger: logging.Logger) -> bool:
        for handler in logger.handlers:
            filename = getattr(handler, "baseFilename", None)
            if filename and Path(str(filename)) == self._path:
                return True
        return False


def resolve_news_fetch_log_path() -> Path:
    base_dir = os.environ.get("LOG_DIRECTORY") or os.environ.get("LOG_DIR") or "logs"
    path = Path(base_dir) / "news_fetch_requests.log"
    if path.is_absolute():
        return path
    root = Path(__file__).resolve().parents[3]
    return root / path


__all__ = ["NewsFetchLogStore", "resolve_news_fetch_log_path"]
