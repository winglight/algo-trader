"""Routes for managing simulation reports."""

from __future__ import annotations

import json
import logging
from pathlib import Path

from fastapi import APIRouter, HTTPException, Response, status

__all__ = ["router"]


LOGGER = logging.getLogger(__name__)

router = APIRouter(prefix="/api/reports", tags=["reports"])


def _get_reports_dir() -> Path:
    # Assuming the server runs from the project root
    return Path("reports").resolve()


def _extract_manifest_items(content: str) -> list[dict[str, object]] | None:
    prefix = "window.reportManifest"
    if prefix not in content:
        return None
    array_start = content.find("[")
    array_end = content.rfind("]")
    if array_start == -1 or array_end == -1 or array_end <= array_start:
        return None
    json_part = content[array_start : array_end + 1]
    try:
        data = json.loads(json_part)
    except json.JSONDecodeError:
        return None
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    return None


def _serialize_manifest_items(items: list[dict[str, object]]) -> str:
    return f"window.reportManifest = {json.dumps(items, ensure_ascii=False, indent=2)};"


def _build_manifest_removal_ids(report_id: str) -> set[str]:
    normalized = report_id.strip()
    candidates = {normalized}
    stem = Path(normalized).stem
    candidates.add(stem)
    if not normalized.endswith(".json"):
        candidates.add(f"{normalized}.json")
    return {candidate for candidate in candidates if candidate}


@router.delete("/{report_id}")
async def delete_report(report_id: str) -> Response:
    """Delete a simulation report by its ID (filename)."""
    reports_dir = _get_reports_dir()
    if not reports_dir.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Reports directory not found",
        )

    # 1. Update manifest
    manifest_path = reports_dir / "data_manifest.js"
    if manifest_path.exists():
        try:
            content = manifest_path.read_text(encoding="utf-8")
            manifest = _extract_manifest_items(content)
            if manifest is None:
                LOGGER.warning("Failed to parse data_manifest.js")
            else:
                removal_ids = _build_manifest_removal_ids(report_id)
                new_manifest = [
                    item
                    for item in manifest
                    if str(item.get("id", "")).strip() not in removal_ids
                ]
                if len(new_manifest) == len(manifest):
                    new_manifest = [
                        item
                        for item in manifest
                        if all(
                            candidate not in str(item.get("id", ""))
                            for candidate in removal_ids
                        )
                    ]
                if len(new_manifest) < len(manifest):
                    manifest_path.write_text(
                        _serialize_manifest_items(new_manifest),
                        encoding="utf-8",
                    )
                    LOGGER.info("Updated manifest removing %s", report_id)
        except Exception as exc:
            LOGGER.error("Error updating manifest: %s", exc)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to update report manifest",
            ) from exc

    # 2. Delete files
    # The report_id might be the filename (e.g. "strategy_... .json") or just the stem.
    # We need to handle both cases to find the associated files.
    
    # Determine file paths
    if report_id.endswith(".json"):
        json_path = reports_dir / report_id
        # Corresponding JS file usually has data_ prefix and .js suffix
        js_path = reports_dir / f"data_{report_id}.js"
        # Also check for simple .js suffix without data_ prefix just in case
        if not js_path.exists():
            js_path_alt = reports_dir / f"{report_id}.js"
            if js_path_alt.exists():
                js_path = js_path_alt
    else:
        # Assume report_id is the stem
        json_path = reports_dir / f"{report_id}.json"
        js_path = reports_dir / f"{report_id}.js"

    if js_path.exists():
        try:
            js_path.unlink()
        except OSError as exc:
            LOGGER.error(f"Failed to delete {js_path}: {exc}")
            
    if json_path.exists():
        try:
            json_path.unlink()
        except OSError as exc:
            LOGGER.error(f"Failed to delete {json_path}: {exc}")
            
    return Response(status_code=status.HTTP_204_NO_CONTENT)
