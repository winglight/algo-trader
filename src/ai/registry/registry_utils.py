"""Helper utilities for exporting registry manifests and dependency metadata."""

from __future__ import annotations

import csv
import json
from datetime import datetime, timezone
from importlib import metadata
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence


def _normalise_package_name(name: str) -> str:
    return name.replace("_", "-")


def capture_dependency_versions(models: Iterable[str]) -> Mapping[str, str]:
    """Capture package versions for the provided model dependencies."""

    versions: dict[str, str] = {}
    for raw_name in models:
        package_name = _normalise_package_name(raw_name)
        try:
            versions[raw_name] = metadata.version(package_name)
        except metadata.PackageNotFoundError:
            versions[raw_name] = "unknown"
    return versions


def generate_registry_manifest(
    version_id: str,
    models: Sequence[Mapping[str, Any]],
    dependency_versions: Mapping[str, str],
    output_dir: Path | str,
) -> tuple[Mapping[str, Any], Mapping[str, Path]]:
    """Generate registry manifest files in JSON and CSV format."""

    base_path = Path(output_dir)
    base_path.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc).isoformat()

    manifest = {
        "version_id": version_id,
        "generated_at": timestamp,
        "models": list(models),
        "dependency_versions": dict(dependency_versions),
    }

    json_path = base_path / f"{version_id}_manifest.json"
    with json_path.open("w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2, sort_keys=True)

    csv_path = base_path / f"{version_id}_manifest.csv"
    rows = []
    for model in models:
        row = dict(model)
        row.setdefault("version_id", version_id)
        row["generated_at"] = timestamp
        row["dependency_versions"] = json.dumps(dependency_versions, sort_keys=True)
        rows.append(row)

    if rows:
        fieldnames: list[str] = []
        for row in rows:
            for key in row.keys():
                if key not in fieldnames:
                    fieldnames.append(key)
        with csv_path.open("w", newline="", encoding="utf-8") as csv_file:
            writer = csv.DictWriter(csv_file, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)

    return manifest, {"json": json_path, "csv": csv_path}
