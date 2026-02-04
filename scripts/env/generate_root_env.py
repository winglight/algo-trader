#!/usr/bin/env python3
"""Synchronise the project `.env` file with `.env.example` defaults."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from scripts.env._env_shared import load_env_file, render_env_template

TEMPLATE_PATH = ROOT_DIR / ".env.example"
OUTPUT_PATH = ROOT_DIR / ".env"


def generate_root_env(output_path: Path = OUTPUT_PATH) -> str:
    """Render the project `.env` file preserving local overrides."""

    template_values = load_env_file(TEMPLATE_PATH, keep_quotes=True)
    current_values = load_env_file(OUTPUT_PATH, keep_quotes=True)

    merged_values = dict(template_values)
    merged_values.update(current_values)

    rendered = render_env_template(TEMPLATE_PATH, merged_values)
    output_path.write_text(rendered, encoding="utf-8")
    return rendered


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Maintained for API parity with other generators; has no effect.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=OUTPUT_PATH,
        help="Output path for the generated environment file",
    )
    args = parser.parse_args(argv)

    generate_root_env(args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
