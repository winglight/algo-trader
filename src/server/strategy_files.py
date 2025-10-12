"""Utilities for discovering strategy files on the local filesystem."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Iterator

from .strategy import StrategyFileEntry, StrategyFileList

__all__ = [
    "STRATEGY_SOURCE_ROOT",
    "discover_strategy_files",
]


STRATEGY_SOURCE_ROOT = Path(__file__).resolve().parents[2] / "strategies"
"""Root directory that stores first-party strategy source files."""

_MODULE_PREFIX = "src.strategies"


@dataclass(slots=True)
class _StrategyFile:
    """Internal representation prior to Pydantic validation."""

    path: str
    name: str
    module: str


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
        yield _StrategyFile(
            path=relative.as_posix(),
            name=_to_display_name(relative),
            module=module,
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

    root = directory or STRATEGY_SOURCE_ROOT
    entries = list(_iter_strategy_files(root))
    return StrategyFileList(
        files=[StrategyFileEntry(**entry.__dict__) for entry in entries]
    )
