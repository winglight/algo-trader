"""CLI for exporting model registry manifests."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from src.ai.registry.registry_utils import capture_dependency_versions, generate_registry_manifest


def parse_models(models_path: Path | None) -> list[dict[str, Any]]:
    if not models_path:
        return []
    with models_path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if isinstance(data, dict):
        return [data]
    if isinstance(data, list):
        return [dict(item) for item in data]
    raise ValueError("models file must contain a mapping or list of mappings")


def main() -> None:
    parser = argparse.ArgumentParser(description="Export registry manifest files")
    parser.add_argument("--version", required=True, help="Version identifier for the manifest")
    parser.add_argument(
        "--models",
        type=Path,
        default=None,
        help="Path to a JSON file describing the models to include",
    )
    parser.add_argument(
        "--packages",
        nargs="*",
        default=(),
        help="Additional package names whose versions should be captured",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("."),
        help="Directory where manifest files will be written",
    )

    args = parser.parse_args()

    models = parse_models(args.models)
    dependency_versions = capture_dependency_versions(args.packages or [])
    manifest, paths = generate_registry_manifest(
        args.version,
        models,
        dependency_versions,
        args.output_dir,
    )

    print(json.dumps({"manifest": manifest, "paths": {k: str(v) for k, v in paths.items()}}, indent=2))


if __name__ == "__main__":  # pragma: no cover
    main()
