"""Utilities for validating exported backtest artefacts against the database."""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from src.database.repository import BaseRepository

__all__ = ["ArtifactMismatch", "compare_orders_csv_to_db"]


@dataclass(slots=True)
class ArtifactMismatch:
    """Describe an inconsistency discovered during artefact validation."""

    kind: str
    message: str
    field: str | None = None
    index: int | None = None


class _FillReadRepository(BaseRepository):
    async def fetch_fills(self, run_id: str) -> list[dict[str, Any]]:
        sql = (
            "SELECT run_id, order_id, symbol, side, quantity, price, fee, slippage, timestamp "
            "FROM fills WHERE run_id = ? ORDER BY timestamp ASC, order_id ASC"
        )
        return await self.fetch_all(sql, (run_id,))


def _normalise_float(value: Any) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    if value in (None, "", b""):
        return 0.0
    try:
        return float(str(value))
    except (TypeError, ValueError):  # pragma: no cover - defensive fallback
        return 0.0


def _normalise_string(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    return text


def _normalise_timestamp(value: Any) -> str:
    if value in (None, "", b""):
        return ""
    if isinstance(value, datetime):
        timestamp = value
    else:
        text = str(value)
        try:
            timestamp = datetime.fromisoformat(text)
        except ValueError:
            return text
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return timestamp.astimezone(timezone.utc).isoformat()


def _load_orders_csv(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        raise FileNotFoundError(f"orders CSV not found: {path}")
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        rows = [dict(row) for row in reader]
    return rows


def _iter_row_pairs(
    expected: Iterable[dict[str, Any]],
    observed: Iterable[dict[str, str]],
) -> Iterable[tuple[int, dict[str, Any], dict[str, str]]]:
    for index, (db_row, csv_row) in enumerate(zip(expected, observed), start=1):
        yield index, db_row, csv_row


async def compare_orders_csv_to_db(
    session_factory,
    run_id: str,
    orders_csv: Path | str,
    *,
    float_tolerance: float = 1e-9,
) -> list[ArtifactMismatch]:
    """Compare exported order fills with the ``fills`` table.

    Parameters
    ----------
    session_factory:
        Callable returning a new asynchronous database session.
    run_id:
        Identifier of the backtest run to validate.
    orders_csv:
        Path to the exported orders CSV file.
    float_tolerance:
        Absolute tolerance used when comparing floating point values.
    """

    repository = _FillReadRepository(session_factory)
    db_rows = await repository.fetch_fills(run_id)
    csv_rows = _load_orders_csv(Path(orders_csv))

    mismatches: list[ArtifactMismatch] = []

    if len(db_rows) != len(csv_rows):
        mismatches.append(
            ArtifactMismatch(
                kind="row-count",
                message=(
                    "orders CSV row count does not match database"
                    f" (csv={len(csv_rows)}, db={len(db_rows)})"
                ),
            )
        )

    if not csv_rows:
        return mismatches

    csv_run_ids = {row.get("run_id") for row in csv_rows}
    if csv_run_ids not in ({run_id}, {run_id, None}):
        mismatches.append(
            ArtifactMismatch(
                kind="run-id",
                field="run_id",
                message=f"orders CSV run identifiers {csv_run_ids!r} do not match {run_id!r}",
            )
        )

    comparable = min(len(db_rows), len(csv_rows))
    float_fields = {"quantity", "price", "fee", "slippage"}
    text_fields = {"order_id", "symbol", "side"}

    for index, db_row, csv_row in _iter_row_pairs(db_rows[:comparable], csv_rows[:comparable]):
        for field in text_fields:
            db_text = _normalise_string(db_row.get(field))
            csv_text = _normalise_string(csv_row.get(field))
            if db_text.upper() != csv_text.upper():
                mismatches.append(
                    ArtifactMismatch(
                        kind="text",
                        field=field,
                        index=index,
                        message=(
                            f"field {field!r} mismatch at row {index}:"
                            f" csv={csv_text!r}, db={db_text!r}"
                        ),
                    )
                )

        for field in float_fields:
            db_float = _normalise_float(db_row.get(field))
            csv_float = _normalise_float(csv_row.get(field))
            if abs(db_float - csv_float) > float_tolerance:
                mismatches.append(
                    ArtifactMismatch(
                        kind="float",
                        field=field,
                        index=index,
                        message=(
                            f"field {field!r} mismatch at row {index}:"
                            f" csv={csv_float}, db={db_float}"
                        ),
                    )
                )

        db_timestamp = _normalise_timestamp(db_row.get("timestamp"))
        csv_timestamp = _normalise_timestamp(csv_row.get("timestamp"))
        if db_timestamp != csv_timestamp:
            mismatches.append(
                ArtifactMismatch(
                    kind="timestamp",
                    field="timestamp",
                    index=index,
                    message=(
                        f"timestamp mismatch at row {index}:"
                        f" csv={csv_timestamp!r}, db={db_timestamp!r}"
                    ),
                )
            )

    return mismatches
