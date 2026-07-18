#!/usr/bin/env python3
"""Utility script to prune heavy optimizer job result payloads."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from typing import Any

from ati_shared_sdk.database import DatabaseSettings, create_async_engine

from src.optimizer_service.report_utils import (
    TOP_COMBINATION_LIMIT,
    ensure_uri,
    normalise_fail_reasons,
    normalise_mapping,
    normalise_summary,
    normalise_top_combinations,
)


def _row_value(row: Any, index: int, key: str) -> Any:
    if hasattr(row, "keys"):
        try:
            return row[key]
        except (KeyError, TypeError):
            pass
    if isinstance(row, Mapping):
        return row.get(key)
    try:
        return row[index]
    except (IndexError, TypeError):
        return None


def _compact_result_payload(payload: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
    original = dict(payload)

    summary = normalise_summary(original.get("summary"))
    best_parameters = normalise_mapping(original.get("best_parameters"))
    horizons = normalise_mapping(original.get("horizons"))

    top_candidates: Any = original.get("top_combinations")
    if top_candidates is None:
        top_candidates = summary.get("top_combinations")
    if top_candidates is None:
        top_candidates = original.get("results")
    if top_candidates is None:
        top_candidates = original.get("combinations")
    top_combinations = normalise_top_combinations(
        top_candidates, limit=TOP_COMBINATION_LIMIT
    )

    summary.pop("top_combinations", None)

    compacted: dict[str, Any] = {
        "summary": summary,
        "best_parameters": best_parameters,
        "top_combinations": top_combinations,
        "results": list(top_combinations),
    }

    combinations_uri = ensure_uri(original.get("combinations_uri"))
    if combinations_uri:
        compacted["combinations_uri"] = combinations_uri

    if horizons:
        compacted["horizons"] = horizons

    if "samples" in original:
        compacted["samples"] = original.get("samples")
    if "completed_at" in original:
        compacted["completed_at"] = original.get("completed_at")

    fail_reasons = normalise_fail_reasons(original.get("fail_reasons"))
    if not fail_reasons:
        fail_reasons = normalise_fail_reasons(summary.pop("fail_reasons", None))
    if fail_reasons:
        compacted["fail_reasons"] = fail_reasons

    changed = compacted != original
    return compacted, changed


async def _load_payloads(engine) -> list[tuple[Any, str]]:
    async with engine.begin() as session:
        result = await session.execute(
            "SELECT id, result_payload FROM optimizer_jobs WHERE result_payload IS NOT NULL"
        )
        rows = result.fetchall()
    payloads: list[tuple[Any, str]] = []
    for row in rows:
        identifier = _row_value(row, 0, "id")
        raw_payload = _row_value(row, 1, "result_payload")
        if identifier is None or raw_payload in (None, ""):
            continue
        try:
            parsed = json.loads(raw_payload)
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(parsed, Mapping):
            continue
        payloads.append((identifier, parsed))
    return payloads


async def _apply_updates(engine, updates: list[tuple[str, Any]]) -> None:
    if not updates:
        return
    async with engine.begin() as session:
        for payload_json, identifier in updates:
            await session.execute(
                "UPDATE optimizer_jobs SET result_payload = ? WHERE id = ?",
                (payload_json, identifier),
            )


async def main() -> None:
    settings = DatabaseSettings.from_env()
    engine = create_async_engine(settings)
    try:
        rows = await _load_payloads(engine)
        updates: list[tuple[str, Any]] = []
        for identifier, payload in rows:
            compacted, changed = _compact_result_payload(payload)
            if not changed:
                continue
            payload_json = json.dumps(compacted, ensure_ascii=False)
            updates.append((payload_json, identifier))
        if not updates:
            print("No optimizer job payloads required updates.")
            return
        await _apply_updates(engine, updates)
        print(f"Updated {len(updates)} optimizer job payload(s).")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
