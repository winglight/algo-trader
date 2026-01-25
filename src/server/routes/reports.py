"""Routes for managing simulation reports."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Response, status

__all__ = ["router"]


LOGGER = logging.getLogger(__name__)

router = APIRouter(prefix="/api/reports", tags=["reports"])


def _get_reports_dir() -> Path:
    # Assuming the server runs from the project root
    return Path("reports").resolve()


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
            # Format: window.reportManifest = [...];
            prefix = "window.reportManifest = "
            suffix = ";"
            if content.startswith(prefix) and content.strip().endswith(suffix):
                json_part = content[len(prefix) : -1]
                try:
                    manifest = json.loads(json_part)
                    # Filter out the deleted report
                    # The ID in manifest is usually the filename (e.g. "Strategy_Symbol_Timestamp")
                    new_manifest = [
                        item for item in manifest if item.get("id") != report_id
                    ]
                    
                    if len(new_manifest) < len(manifest):
                        # Write back
                        new_content = f"{prefix}{json.dumps(new_manifest, ensure_ascii=False, indent=2)}{suffix}"
                        manifest_path.write_text(new_content, encoding="utf-8")
                    else:
                        # Try to match by filename if ID didn't match
                        # report_id might be "strategy_symbol..." but manifest id might be full path or different
                        # Let's try to match by partial ID or filename
                        filtered = [
                            item for item in manifest 
                            if item.get("id") != report_id and report_id not in item.get("id", "")
                        ]
                        if len(filtered) < len(manifest):
                             new_content = f"{prefix}{json.dumps(filtered, ensure_ascii=False, indent=2)}{suffix}"
                             manifest_path.write_text(new_content, encoding="utf-8")
                             LOGGER.info(f"Updated manifest removing {report_id}")
                except json.JSONDecodeError:
                    LOGGER.warning("Failed to parse data_manifest.js")
        except Exception as exc:
            LOGGER.error(f"Error updating manifest: {exc}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to update report manifest",
            ) from exc

    # 2. Delete files
    # The report_id might be the filename (e.g. "strategy_... .json") or just the stem.
    # We need to handle both cases to find the associated files.
    
    deleted_any = False
    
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
            deleted_any = True
        except OSError as exc:
            LOGGER.error(f"Failed to delete {js_path}: {exc}")
            
    if json_path.exists():
        try:
            json_path.unlink()
            deleted_any = True
        except OSError as exc:
            LOGGER.error(f"Failed to delete {json_path}: {exc}")
            
    return Response(status_code=status.HTTP_204_NO_CONTENT)
