#!/usr/bin/env python3
"""Generate the Service Watchdog environment file from shared defaults."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from scripts.env._env_shared import (  # noqa: E402
    apply_overrides,
    load_env_file,
    load_shared_env_values,
    render_env_template,
)

TEMPLATE_PATH = ROOT_DIR / "config/service_watchdog.env.example"


def _default_content() -> str:
    template_values = load_env_file(TEMPLATE_PATH, keep_quotes=True)
    config = dict(template_values)
    shared_env = load_shared_env_values(
        ("REDIS_URL",), keep_quotes=True, prefer_env=False
    )
    apply_overrides(config, shared_env)
    return render_env_template(TEMPLATE_PATH, config)


def generate_service_watchdog_env(path: Path, *, overwrite: bool = False) -> Path:
    if path.exists() and not overwrite:
        raise SystemExit(
            f"Refusing to overwrite existing file: {path}. Use --overwrite to replace it."
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_default_content(), encoding="utf-8")
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("config/service_watchdog.env"),
        help="Output path for the generated environment file",
    )
    parser.add_argument("--overwrite", action="store_true", help="Overwrite the output file")
    args = parser.parse_args()
    path = generate_service_watchdog_env(args.output, overwrite=args.overwrite)
    print(f"Generated service watchdog environment file at: {path}")


if __name__ == "__main__":
    main()
