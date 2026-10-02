"""Utilities for discovering strategy files on the local filesystem."""

from __future__ import annotations

from dataclasses import dataclass
from importlib import import_module
import inspect
import json
import logging
from pathlib import Path
import re
from types import ModuleType
from typing import Any, Iterator

from ati_shared_sdk.common.strategy.base import BaseStrategy
from ati_shared_sdk.common.strategy.code_validation import source_matches_validation, validate_strategy_file

from .strategy import StrategyFileEntry, StrategyFileList

__all__ = [
    "STRATEGY_SOURCE_ROOT",
    "discover_strategy_files",
]


_BASE_DIR = Path(__file__).resolve().parents[2]
STRATEGY_SOURCE_ROOT = (_BASE_DIR / "src" / "strategies").resolve()
"""Root directory that stores first-party strategy source files."""

_MODULE_PREFIX = "src.strategies"
_CANDLE_BASE_PATH = "src.strategies.candle.CandleSubscriptionStrategy"

LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class _StrategyFile:
    """Internal representation prior to Pydantic validation."""

    path: str
    name: str
    module: str
    metadata: dict[str, Any] | None = None


def _safe_import(name: str) -> ModuleType | None:
    try:
        return import_module(name)
    except Exception:  # pragma: no cover - defensive logging
        LOGGER.exception("Failed to import strategy module '%s'", name)
        return None


def _instantiate_strategy(cls: type[BaseStrategy]) -> BaseStrategy | None:
    try:
        return cls()  # type: ignore[call-arg]
    except TypeError:
        try:
            return cls(name=getattr(cls, "name", cls.__name__))  # type: ignore[call-arg]
        except Exception:
            LOGGER.exception("Failed to instantiate strategy %s", cls.__qualname__)
            return None
    except Exception:
        LOGGER.exception("Failed to instantiate strategy %s", cls.__qualname__)
        return None


def _resolve_base_metadata(cls: type[BaseStrategy]) -> tuple[str, str] | None:
    if not issubclass(cls, BaseStrategy):
        return None
    module_name = cls.__module__
    feed_mode = getattr(cls, "data_feed_mode", None)
    if (
        module_name.startswith("src.strategies.candle")
        or getattr(cls, "is_kline_strategy", False)
        or feed_mode == "kline"
    ):
        return "CandleSubscriptionStrategy", _CANDLE_BASE_PATH
    return None


def _normalise_schedule(schedule: Any) -> dict[str, Any] | None:
    if schedule is None:
        return None
    skip_weekends = getattr(schedule, "skip_weekends", None)
    windows: list[dict[str, Any]] = []
    describe = getattr(schedule, "describe", None)
    if callable(describe):
        try:
            windows = list(describe())
        except Exception:  # pragma: no cover - defensive logging
            LOGGER.exception("Failed to describe strategy schedule")
            windows = []
    return {
        "skip_weekends": bool(skip_weekends) if skip_weekends is not None else None,
        "windows": windows,
    }


def _strategy_metadata_for_module(module: ModuleType, relative_path: str) -> dict[str, Any] | None:
    expected_suffix = relative_path.replace("\\", "/")
    expected_full = f"{_MODULE_PREFIX.replace('.', '/')}/{expected_suffix}"
    candidates: list[tuple[int, dict[str, Any]]] = []

    for cls in vars(module).values():
        if not inspect.isclass(cls):
            continue
        if cls is BaseStrategy or not issubclass(cls, BaseStrategy):
            continue
        if cls.__module__ != module.__name__:
            continue
        base_info = _resolve_base_metadata(cls)
        if base_info is None:
            continue

        instance = _instantiate_strategy(cls)
        metadata: dict[str, Any] = {
            "class_name": cls.__name__,
            "qualified_name": f"{cls.__module__}.{cls.__name__}",
            "base_class": base_info[0],
            "base_class_path": base_info[1],
            "strategy_type": getattr(cls, "strategy_type", None),
            "strategy_name": getattr(cls, "name", None),
            "file_path": None,
            "description": None,
            "parameters": [],
            "schedule": None,
            "summary_points": None,
        }

        score = 0
        if instance is not None:
            metadata["strategy_name"] = getattr(instance, "name", metadata["strategy_name"])
            metadata["description"] = getattr(instance, "description", None)
            strategy_type = getattr(instance, "strategy_type", None)
            if strategy_type:
                metadata["strategy_type"] = strategy_type
            file_path = getattr(instance, "file_path", None)
            if isinstance(file_path, str):
                normalised = file_path.replace("\\", "/")
                metadata["file_path"] = normalised
                if normalised == expected_full:
                    score += 6
                elif normalised.endswith(expected_suffix):
                    score += 4
            try:
                parameters = instance.describe_parameters()
            except Exception:  # pragma: no cover - defensive logging
                LOGGER.exception("Failed to describe parameters for %s", cls.__qualname__)
                parameters = []
            metadata["parameters"] = parameters or []
            schedule = getattr(getattr(instance, "runtime_config", None), "schedule", None)
            normalised_schedule = _normalise_schedule(schedule)
            if normalised_schedule:
                metadata["schedule"] = normalised_schedule
            summary_points = getattr(instance, "summary_points", None)
            if summary_points:
                try:
                    metadata["summary_points"] = list(summary_points)
                except TypeError:
                    metadata["summary_points"] = None
        class_hint = cls.__name__.lower()
        if expected_suffix[:-3].endswith(class_hint):  # strip .py
            score += 1
        if metadata["parameters"]:
            score += 1

        candidates.append((score, metadata))

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return _coerce_jsonable(candidates[0][1])


def _coerce_jsonable(payload: dict[str, Any] | None) -> dict[str, Any] | None:
    if payload is None:
        return None
    try:
        return json.loads(json.dumps(payload, default=str))
    except (TypeError, ValueError):
        LOGGER.debug("Failed to coerce strategy metadata to JSON-safe payload")
        return None


def _iter_strategy_files(root: Path) -> Iterator[_StrategyFile]:
    for path in sorted(root.rglob("*.py")):
        if not path.is_file():
            continue
        if any(part.startswith(".") for part in path.parts):
            continue
        if any(part.startswith("__pycache__") for part in path.parts):
            continue
        relative = path.relative_to(root)
        if relative.name.startswith("__") and relative.name != "__init__.py":
            continue
        module_parts = [*_MODULE_PREFIX.split("."), *relative.with_suffix("").parts]
        module = ".".join(module_parts)
        validation = validate_strategy_file(path, module)
        if not validation.valid or not source_matches_validation(validation):
            continue
        module_obj = _safe_import(module)
        metadata = None
        if module_obj is not None:
            metadata = _strategy_metadata_for_module(module_obj, relative.as_posix())
        yield _StrategyFile(
            path=relative.as_posix(),
            name=_to_display_name(relative),
            module=module,
            metadata=metadata,
        )


def _to_display_name(relative_path: Path) -> str:
    tokens = re.split(r"[\\/._-]+", relative_path.with_suffix("").name)
    filtered = [token for token in tokens if token]
    if not filtered:
        return relative_path.stem
    return " ".join(token.capitalize() for token in filtered)


def discover_strategy_files(directory: Path | None = None) -> StrategyFileList:
    """Return available strategy files under ``directory``.

    Parameters
    ----------
    directory:
        Root directory to scan. Defaults to :data:`STRATEGY_SOURCE_ROOT`.
    """

    root = (directory or STRATEGY_SOURCE_ROOT).resolve()
    if not root.exists() or not root.is_dir():
        LOGGER.warning(
            "Strategy source directory does not exist or is not a directory: %s", root
        )
        return StrategyFileList(files=[])
    entries = list(_iter_strategy_files(root))
    files: list[StrategyFileEntry] = []
    for entry in entries:
        try:
            files.append(StrategyFileEntry(**entry.__dict__))
        except Exception:
            LOGGER.exception("Failed to serialise strategy file metadata for %s", entry.path)
            try:
                files.append(
                    StrategyFileEntry(
                        path=entry.path,
                        name=entry.name,
                        module=entry.module,
                        metadata=None,
                    )
                )
            except Exception:
                LOGGER.exception("Failed to recover strategy file entry for %s", entry.path)
                continue
    return StrategyFileList(files=files)
