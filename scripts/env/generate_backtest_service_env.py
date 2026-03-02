"""Generate the Backtest service environment file from defaults."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

TEMPLATE_PATH = ROOT_DIR / "config/backtest_service.env.example"
from scripts.env._env_shared import (  # noqa: E402
    apply_root_env_overrides,
    load_env_file,
    render_env_template,
)


def generate_backtest_service_env(path: Path, *, overwrite: bool = False) -> Path:
    if path.exists() and not overwrite:
        raise SystemExit(
            f"Refusing to overwrite existing file: {path}. Use --overwrite to replace it."
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    template_values = load_env_file(TEMPLATE_PATH, keep_quotes=True)
    config = dict(template_values)
    apply_root_env_overrides(config)
    rendered = render_env_template(TEMPLATE_PATH, config)
    path.write_text(rendered, encoding="utf-8")
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("config/backtest_service.env"),
        help="Output path for the generated environment file",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite the output file if it already exists",
    )
    args = parser.parse_args()

    path = generate_backtest_service_env(args.output, overwrite=args.overwrite)
    print(f"Generated backtest service environment file at: {path}")


if __name__ == "__main__":
    main()
