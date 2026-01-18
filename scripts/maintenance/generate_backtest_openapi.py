"""Generate OpenAPI documentation for the backtest service."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from src.backtest_service import create_app
from src.backtest_service.settings import BacktestAppSettings


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("docs/backtest/openapi.json"),
        help="Path to write the generated OpenAPI document",
    )
    args = parser.parse_args()

    settings = BacktestAppSettings.from_env()
    app = create_app(settings=settings)
    schema = app.openapi()

    output_path: Path = args.output
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(schema, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
