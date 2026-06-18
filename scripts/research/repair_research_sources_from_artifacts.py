#!/usr/bin/env python3
"""Repair Strategy Studio research sources from generated artifact specs.

The manual-source API is designed for human-entered text/URLs. Passing an
entire JSON spec through that API makes the UI render the JSON object as the
idea description. This script writes the same ideas directly to the research
source table using the table's native fields and stores structured payloads in
source_json instead of source_json.description.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.database import DatabaseSettings, create_async_engine, create_session_factory  # noqa: E402

SOURCE_TABLE = "studio_strategy_sources"
EVALUATION_TABLE = "studio_strategy_ai_evaluations"
ACTION_TABLE = "studio_strategy_idea_actions"
DEFAULT_ARTIFACT_DIR = ROOT / "artifacts" / "public_source_coded_strategy_candidates_20260618"
GENERATED_SOURCE_AUTHOR = "Codex coded public-source research run 2026-06-18"


def utc_now_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None, microsecond=0)


def json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, default=str)


def json_loads(value: Any, fallback: Any) -> Any:
    if value in (None, "", b""):
        return fallback
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except Exception:
        return fallback


def stable_source_id(candidate_id: str) -> str:
    normalized = re.sub(r"[^a-zA-Z0-9]+", "_", candidate_id).strip("_").lower()
    return f"src_research_{normalized}"


def source_hash(candidate_id: str, title: str, description: str) -> str:
    return hashlib.sha256(f"artifact-research\n{candidate_id}\n{title}\n{description}".encode("utf-8")).hexdigest()


def load_specs(artifact_dir: Path, candidate_ids: set[str] | None) -> list[dict[str, Any]]:
    specs: list[dict[str, Any]] = []
    for path in sorted((artifact_dir / "specs").glob("*.json")):
        spec = json.loads(path.read_text(encoding="utf-8"))
        candidate_id = str(spec.get("candidateId") or path.stem)
        if candidate_ids is not None and candidate_id not in candidate_ids:
            continue
        specs.append(spec)
    return specs


def description_for_spec(spec: dict[str, Any]) -> str:
    lines = [
        str(spec.get("theory") or "").strip(),
        "",
        f"Source: {str((spec.get('source') or {}).get('title') or '').strip()}".strip(),
        str(spec.get("sourceSummary") or "").strip(),
        "",
        f"Workflow: {str(((spec.get('workflow') or {}).get('workflowId')) or '').strip()}".strip(),
        f"Timeframe: {str(((spec.get('implementableFields') or {}).get('timeframe')) or '').strip()}".strip(),
        f"Symbols: {', '.join(str(item) for item in ((spec.get('implementableFields') or {}).get('symbols') or []))}",
    ]
    return "\n".join(line for line in lines if line.strip()).strip()


def source_json_for_spec(spec: dict[str, Any], description: str, artifact_dir: Path) -> dict[str, Any]:
    source = spec.get("source") if isinstance(spec.get("source"), dict) else {}
    workflow = spec.get("workflow") if isinstance(spec.get("workflow"), dict) else {}
    fields = spec.get("implementableFields") if isinstance(spec.get("implementableFields"), dict) else {}
    return {
        "description": description,
        "contentFormat": "markdown",
        "markdown": True,
        "tags": ["intraday", "candidate-workflow", "public-source", "coded-signal", "pending-backtest"],
        "note": "Structured Strategy Studio research idea repaired from artifact fields; spec JSON is stored separately from the display description.",
        "manual": False,
        "artifactManaged": True,
        "artifactDir": str(artifact_dir.resolve().relative_to(ROOT)),
        "candidateId": spec.get("candidateId"),
        "candidateName": spec.get("name"),
        "theory": spec.get("theory"),
        "sourceSummary": spec.get("sourceSummary"),
        "sourceTitle": source.get("title"),
        "contentUrl": source.get("url"),
        "workflowId": workflow.get("workflowId"),
        "parameterVariants": spec.get("parameterVariants") or [],
        "implementableFields": fields,
        "researchSpec": spec,
    }


async def fetch_existing_sources(session_factory, candidate_id: str) -> list[dict[str, Any]]:
    like = f"%{candidate_id}%"
    async with session_factory() as session:
        result = await session.execute(
            f"""
                SELECT *
                FROM {SOURCE_TABLE}
                WHERE title LIKE :like OR source_json LIKE :like
                ORDER BY collected_at DESC, id DESC
            """,
            {"like": like},
        )
        return [dict(row) for row in result.mappings().all()]


def choose_canonical_existing(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not rows:
        return None
    for row in rows:
        payload = json_loads(row.get("source_json"), {})
        if isinstance(payload, dict) and payload.get("artifactManaged"):
            return row
    for row in rows:
        title = str(row.get("title") or "")
        if " coded" in title:
            return row
    return rows[0]


async def delete_duplicate_sources(session_factory, source_ids: list[str], *, dry_run: bool) -> int:
    if not source_ids:
        return 0
    if dry_run:
        return len(source_ids)
    async with session_factory() as session:
        for source_id in source_ids:
            await session.execute(f"DELETE FROM {ACTION_TABLE} WHERE source_id = :source_id", {"source_id": source_id})
            await session.execute(f"DELETE FROM {EVALUATION_TABLE} WHERE source_id = :source_id", {"source_id": source_id})
            await session.execute(f"DELETE FROM {SOURCE_TABLE} WHERE source_id = :source_id", {"source_id": source_id})
        await session.commit()
    return len(source_ids)


async def upsert_spec(session_factory, spec: dict[str, Any], *, dry_run: bool, prune_duplicates: bool) -> dict[str, Any]:
    candidate_id = str(spec.get("candidateId") or "").strip()
    if not candidate_id:
        raise ValueError("spec is missing candidateId")
    title = f"{candidate_id} {str(spec.get('name') or '').strip()}".strip()
    description = description_for_spec(spec)
    source = spec.get("source") if isinstance(spec.get("source"), dict) else {}
    fields = spec.get("implementableFields") if isinstance(spec.get("implementableFields"), dict) else {}
    symbols = fields.get("symbols") if isinstance(fields.get("symbols"), list) else []
    timeframe = fields.get("timeframe")
    timeframes = [timeframe] if timeframe else []
    artifact_dir = spec.get("_artifactDir")
    resolved_artifact_dir = Path(str(artifact_dir)) if artifact_dir else DEFAULT_ARTIFACT_DIR
    payload = source_json_for_spec(spec, description, resolved_artifact_dir)
    raw_hash = source_hash(candidate_id, title, description)
    existing_rows = await fetch_existing_sources(session_factory, candidate_id)
    existing = choose_canonical_existing(existing_rows)
    source_id = str(existing.get("source_id") if existing else stable_source_id(candidate_id))
    duplicate_ids = [
        str(row.get("source_id"))
        for row in existing_rows
        if str(row.get("source_id") or "") and str(row.get("source_id")) != source_id
    ]
    now = utc_now_naive()
    params = {
        "source_id": source_id,
        "tenant_id": str(existing.get("tenant_id") if existing else "public-cloud"),
        "workspace_id": str(existing.get("workspace_id") if existing else "guest-default-workspace"),
        "source_type": "manual",
        "title": title,
        "url": source.get("url"),
        "author": GENERATED_SOURCE_AUTHOR,
        "published_at": None,
        "collected_at": existing.get("collected_at") if existing else now,
        "raw_content_hash": raw_hash,
        "symbols_json": json_dumps(symbols),
        "timeframes_json": json_dumps(timeframes),
        "rights_status": "public_summary",
        "processing_status": "collected",
        "source_json": json_dumps(payload),
    }
    if dry_run:
        return {
            "candidateId": candidate_id,
            "sourceId": source_id,
            "action": "update" if existing else "insert",
            "duplicateSourceIds": duplicate_ids if prune_duplicates else [],
            "duplicateDeleteCount": len(duplicate_ids) if prune_duplicates else 0,
            "title": title,
            "descriptionPreview": description[:180],
        }
    async with session_factory() as session:
        if existing:
            await session.execute(
                f"""
                    UPDATE {SOURCE_TABLE}
                    SET source_type = :source_type,
                        title = :title,
                        url = :url,
                        author = :author,
                        raw_content_hash = :raw_content_hash,
                        symbols_json = :symbols_json,
                        timeframes_json = :timeframes_json,
                        has_code = 0,
                        public_code = 0,
                        rights_status = :rights_status,
                        processing_status = :processing_status,
                        duplicate_of_source_id = NULL,
                        source_json = :source_json
                    WHERE source_id = :source_id
                """,
                params,
            )
            action = "updated"
        else:
            await session.execute(
                f"""
                    INSERT INTO {SOURCE_TABLE}
                    (source_id, tenant_id, workspace_id, source_type, title, url, author, published_at,
                     collected_at, raw_content_ref, raw_content_hash, symbols_json, timeframes_json,
                     has_code, public_code, rights_status, processing_status, duplicate_of_source_id, source_json)
                    VALUES
                    (:source_id, :tenant_id, :workspace_id, :source_type, :title, :url, :author, :published_at,
                     :collected_at, NULL, :raw_content_hash, :symbols_json, :timeframes_json,
                     0, 0, :rights_status, :processing_status, NULL, :source_json)
                """,
                params,
            )
            action = "inserted"
        await session.commit()
    duplicate_delete_count = await delete_duplicate_sources(
        session_factory,
        duplicate_ids if prune_duplicates else [],
        dry_run=False,
    )
    return {
        "candidateId": candidate_id,
        "sourceId": source_id,
        "action": action,
        "duplicateSourceIds": duplicate_ids if prune_duplicates else [],
        "duplicateDeleteCount": duplicate_delete_count,
        "title": title,
        "descriptionPreview": description[:180],
    }


async def main_async() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--artifact-dir", type=Path, default=DEFAULT_ARTIFACT_DIR)
    parser.add_argument("--candidate-ids", default="")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--prune-duplicates", action="store_true")
    args = parser.parse_args()

    candidate_ids = {item.strip() for item in args.candidate_ids.split(",") if item.strip()} or None
    specs = load_specs(args.artifact_dir, candidate_ids)
    for spec in specs:
        spec["_artifactDir"] = str(args.artifact_dir)
    if not specs:
        raise RuntimeError(f"No specs found in {args.artifact_dir}")

    dsn = os.environ.get("MARIADB_URL")
    if not dsn:
        raise RuntimeError("MARIADB_URL is required")
    engine = create_async_engine(DatabaseSettings(dsn=dsn))
    session_factory = create_session_factory(engine)
    results = []
    try:
        for spec in specs:
            results.append(
                await upsert_spec(
                    session_factory,
                    spec,
                    dry_run=args.dry_run,
                    prune_duplicates=args.prune_duplicates,
                )
            )
    finally:
        await engine.dispose()
    print(json.dumps({"dryRun": args.dry_run, "total": len(results), "items": results}, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    return asyncio.run(main_async())


if __name__ == "__main__":
    raise SystemExit(main())
