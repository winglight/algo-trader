"""Generate the strategy backtest override environment file from defaults."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
TEMPLATE_PATH = ROOT_DIR / "config/strategy_service_backtest.env.example"
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
from scripts.env._env_shared import (  # noqa: E402
    apply_root_env_overrides,
    load_env_file,
    render_env_template,
)


def generate_strategy_backtest_env(path: Path, *, overwrite: bool = False) -> Path:
    if path.exists() and not overwrite:
        raise SystemExit(
            f"Refusing to overwrite existing file: {path}. Use --overwrite to replace it."
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    template_values = load_env_file(TEMPLATE_PATH, keep_quotes=True)
    config = dict(template_values)
    apply_root_env_overrides(config)
    project_env = load_env_file(ROOT_DIR / ".env", keep_quotes=True)
    backtest_redis = os.environ.get("BACKTEST_REDIS_URL") or project_env.get(
        "BACKTEST_REDIS_URL"
    )
    if backtest_redis:
        config["REDIS_URL"] = backtest_redis
        config["STRATEGY_REDIS_URL"] = backtest_redis
    backtest_mariadb = os.environ.get("BACKTEST_MARIADB_URL") or project_env.get(
        "BACKTEST_MARIADB_URL"
    )
    if backtest_mariadb:
        config["MARIADB_URL"] = backtest_mariadb
    rendered = render_env_template(TEMPLATE_PATH, config)
    path.write_text(rendered, encoding="utf-8")
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("config/strategy_service_backtest.env"),
        help="Output path for the generated environment file",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite the output file if it already exists",
    )
    args = parser.parse_args()

    path = generate_strategy_backtest_env(args.output, overwrite=args.overwrite)
    print(f"Generated strategy backtest environment file at: {path}")


if __name__ == "__main__":
    main()
