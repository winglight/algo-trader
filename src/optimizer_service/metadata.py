"""DOM storage metadata utilities for the optimizer service."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable

__all__ = ["describe_dom_storage", "list_dom_symbols"]

_DEFAULT_STORAGE_ROOT = Path("data/market-data")
_TIMESTAMP_PATTERN = re.compile(r"(20\d{2}[01]\d[0-3]\d(?:[T_\-:]?[0-2]\d[0-5]\d[0-5]\d)?)")
_EPOCH_PATTERN = re.compile(r"(?<!\d)(1\d{9}|1\d{12}|1\d{15}|1\d{18})(?!\d)")


@dataclass(slots=True)
class _DomFileSummary:
    """Summarised metadata for a single DOM snapshot file."""

    path: Path
    modified_at: datetime
    size: int
    start: datetime | None = None
    end: datetime | None = None
    rows: int | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "file": self.path.name,
            "path": str(self.path),
            "size": self.size,
            "rows": self.rows or 0,
            "modified_iso": self.modified_at.isoformat(),
            "start_iso": self.start.isoformat() if self.start else None,
            "end_iso": self.end.isoformat() if self.end else None,
        }


def _resolve_dom_root() -> Path:
    """Resolve the root directory that stores DOM parquet snapshots."""

    base = (
        os.getenv("OPTIMIZER_MARKET_DATA_ROOT")
        or os.getenv("OPTIMIZER_DOM_STORAGE_PATH")
        or os.getenv("MARKET_DATA_PATH")
    )
    if base:
        root = Path(base)
    else:
        root = _DEFAULT_STORAGE_ROOT
    if not root.is_absolute():
        root = Path.cwd() / root
    dom_subdir = (
        os.getenv("OPTIMIZER_MARKET_DATA_DOM_SUBDIR")
        or os.getenv("OPTIMIZER_DOM_SUBDIR")
        or "dom"
    )
    return root / dom_subdir


def _normalise_symbol_tokens(symbol: str) -> tuple[str, str]:
    text = symbol.strip().upper()
    if not text:
        raise ValueError("symbol must not be empty")
    sanitised = text.replace("/", "_")
    return text, sanitised


def _normalise_symbol(symbol: str) -> str:
    return _normalise_symbol_tokens(symbol)[0]


def _extract_symbol_from_directory(path: Path) -> str | None:
    name = path.name.strip()
    if not name:
        return None
    lower = name.lower()
    if "=" in lower:
        prefix, value = name.split("=", 1)
        if prefix.strip().lower() != "symbol":
            return None
        candidate = value.strip()
    else:
        candidate = name
    candidate = candidate.strip()
    if not candidate:
        return None
    return candidate.upper()


def _iter_snapshot_files(directory: Path) -> Iterable[Path]:
    for entry in sorted(directory.rglob("*")):
        if entry.is_file():
            yield entry


def _parse_timestamp(token: str) -> datetime | None:
    digits = re.sub(r"[^0-9]", "", token)
    if len(digits) >= 14:
        try:
            return datetime.strptime(digits[:14], "%Y%m%d%H%M%S").replace(tzinfo=UTC)
        except ValueError:
            pass
    if len(digits) >= 8:
        try:
            return datetime.strptime(digits[:8], "%Y%m%d").replace(tzinfo=UTC)
        except ValueError:
            pass
    if len(digits) >= 10:
        try:
            seconds = int(digits[:10])
            return datetime.fromtimestamp(seconds, tz=UTC)
        except ValueError:
            pass
    return None


def _is_year_token(text: str) -> bool:
    return len(text) == 4 and text.isdigit() and text.startswith("20")


def _is_month_token(text: str) -> bool:
    if len(text) != 2 or not text.isdigit():
        return False
    value = int(text)
    return 1 <= value <= 12


def _is_day_token(text: str) -> bool:
    if len(text) != 2 or not text.isdigit():
        return False
    value = int(text)
    return 1 <= value <= 31


def _extract_directory_time_tokens(parts: Iterable[str]) -> list[str]:
    tokens: list[str] = []
    seen: set[str] = set()

    def _add(token: str) -> None:
        if token and token not in seen:
            tokens.append(token)
            seen.add(token)

    normalised = []
    for part in parts:
        candidate = part.split("=", 1)[-1] if "=" in part else part
        normalised.append(candidate)
        digits = re.sub(r"[^0-9]", "", candidate)
        if len(digits) >= 8:
            _add(digits)

    for idx in range(len(normalised) - 2):
        year = re.sub(r"[^0-9]", "", normalised[idx])
        month = re.sub(r"[^0-9]", "", normalised[idx + 1])
        day = re.sub(r"[^0-9]", "", normalised[idx + 2])
        if _is_year_token(year) and _is_month_token(month) and _is_day_token(day):
            _add(year + month + day)

    return tokens


def _extract_time_bounds(
    file_path: Path, *, base_dir: Path | None = None
) -> tuple[datetime | None, datetime | None]:
    candidates: list[str] = []

    directory_parts: list[str] = []
    if base_dir is not None:
        try:
            relative = file_path.relative_to(base_dir)
            directory_parts = list(relative.parts[:-1])
        except ValueError:
            directory_parts = list(file_path.parts[:-1])
    else:
        directory_parts = list(file_path.parts[:-1])

    candidates.extend(_extract_directory_time_tokens(directory_parts))

    candidates.extend(_TIMESTAMP_PATTERN.findall(file_path.name))
    candidates.extend(_EPOCH_PATTERN.findall(file_path.name))

    moments = []
    for token in candidates:
        parsed = _parse_timestamp(token)
        if parsed is not None:
            moments.append(parsed)

    if not moments:
        return None, None

    start = min(moments)
    end = max(moments)
    if len(moments) == 1:
        end = start
    return start, end


def _count_rows(path: Path) -> int | None:
    suffix = path.suffix.lower()
    if suffix in {".json", ".jsonl", ".ndjson"}:
        try:
            with path.open("r", encoding="utf-8") as handle:
                return sum(1 for _ in handle)
        except OSError:
            return None
    if suffix == ".parquet":
        try:
            import pyarrow.parquet as pq  # type: ignore[import-not-found]

            return pq.ParquetFile(path).metadata.num_rows
        except Exception:
            return None
    return None


def _summarise_file(path: Path, *, base_dir: Path | None = None) -> _DomFileSummary:
    stats = path.stat()
    start, end = _extract_time_bounds(path, base_dir=base_dir)
    rows = _count_rows(path)
    return _DomFileSummary(
        path=path,
        modified_at=datetime.fromtimestamp(stats.st_mtime, tz=UTC),
        size=stats.st_size,
        start=start,
        end=end,
        rows=rows,
    )


def list_dom_symbols() -> list[str]:
    """Return the list of symbols that have DOM snapshots on disk."""

    dom_root = _resolve_dom_root()
    if not dom_root.exists():
        return []
    symbols: set[str] = set()
    for entry in dom_root.iterdir():
        if entry.is_dir():
            symbol = _extract_symbol_from_directory(entry)
            if symbol:
                symbols.add(symbol)
    return sorted(symbols)


def describe_dom_storage(symbol: str, *, limit: int | None = None) -> dict[str, Any]:
    """Return aggregated metadata for DOM snapshots belonging to ``symbol``."""

    normalised_symbol, sanitised_symbol = _normalise_symbol_tokens(symbol)
    dom_root = _resolve_dom_root()
    if not dom_root.exists():
        raise RuntimeError(
            f"DOM storage root not found: {dom_root}",
        )
    target_dir = None
    for entry in dom_root.iterdir():
        if not entry.is_dir():
            continue
        candidate = _extract_symbol_from_directory(entry)
        if candidate in {normalised_symbol, sanitised_symbol}:
            target_dir = entry
            break

    if target_dir is None:
        candidate = dom_root / sanitised_symbol
        if candidate.exists() and candidate.is_dir():
            target_dir = candidate
        else:
            legacy_candidate = dom_root / normalised_symbol
            if legacy_candidate.exists() and legacy_candidate.is_dir():
                target_dir = legacy_candidate
            else:
                legacy_prefixed = dom_root / f"symbol={sanitised_symbol}"
                if legacy_prefixed.exists() and legacy_prefixed.is_dir():
                    target_dir = legacy_prefixed
                else:
                    raise RuntimeError(
                        f"DOM storage for {normalised_symbol} not found under {dom_root}",
                    )

    files = [
        _summarise_file(path, base_dir=target_dir)
        for path in _iter_snapshot_files(target_dir)
    ]
    if not files:
        return {
            "symbol": normalised_symbol,
            "storage_root": str(target_dir),
            "file_count": 0,
            "displayed_files": 0,
            "total_rows": 0,
            "earliest_iso": None,
            "latest_iso": None,
            "files": [],
        }

    files.sort(key=lambda item: item.modified_at, reverse=True)
    if limit is not None and limit > 0:
        selected = files[:limit]
    else:
        selected = files

    earliest_candidates = [item.start for item in files if item.start is not None]
    latest_candidates = [item.end for item in files if item.end is not None]

    earliest = min(earliest_candidates) if earliest_candidates else None
    latest = max(latest_candidates) if latest_candidates else None

    total_rows = sum(item.rows or 0 for item in files)

    return {
        "symbol": normalised_symbol,
        "storage_root": str(target_dir),
        "file_count": len(files),
        "displayed_files": len(selected),
        "total_rows": total_rows,
        "earliest_iso": earliest.isoformat() if earliest else None,
        "latest_iso": latest.isoformat() if latest else None,
        "files": [item.to_payload() for item in selected],
    }
