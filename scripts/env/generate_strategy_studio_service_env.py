"""Generate the Strategy Studio service environment file from defaults."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from scripts.env._env_shared import (  # noqa: E402
    apply_overrides,
    apply_root_env_overrides,
    load_env_file,
    load_shared_env_values,
    render_env_template,
    set_value_from_template,
)
from src.strategy_studio_service.config import StrategyStudioServiceSettings  # noqa: E402

TEMPLATE_PATH = ROOT_DIR / "config/strategy_studio_service.env.example"


def _default_content() -> str:
    template_values = load_env_file(TEMPLATE_PATH, keep_quotes=True)
    config: dict[str, str] = dict(template_values)
    defaults = StrategyStudioServiceSettings()
    computed = {
        "STRATEGY_STUDIO_APP_NAME": defaults.app_name,
        "STRATEGY_STUDIO_APP_VERSION": defaults.version,
        "STRATEGY_STUDIO_DOCS_URL": defaults.docs_url or "",
        "STRATEGY_STUDIO_REDOC_URL": defaults.redoc_url or "",
        "STRATEGY_STUDIO_OPENAPI_URL": defaults.openapi_url or "",
        "STRATEGY_STUDIO_API_PREFIX": defaults.api_prefix,
        "STRATEGY_STUDIO_WORKSPACE_PATH": defaults.workspace_path,
        "STRATEGY_STUDIO_MARKET_DATA_SERVICE_URL": defaults.market_data_service_url or "",
        "STRATEGY_STUDIO_MARKET_DATA_REQUEST_TIMEOUT": defaults.market_data_request_timeout,
        "STRATEGY_STUDIO_SIGNAL_CHANNEL": defaults.signal_channel,
    }
    for key, value in computed.items():
        set_value_from_template(config, template_values, key, value)
    shared_env = load_shared_env_values(("LOG_DIR", "LOG_LEVEL", "LOG_STREAM"), keep_quotes=True, prefer_env=False)
    apply_overrides(config, shared_env)
    apply_root_env_overrides(config)
    return render_env_template(TEMPLATE_PATH, config)


def generate_strategy_studio_service_env(path: Path, *, overwrite: bool = False) -> Path:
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
        default=Path("config/strategy_studio_service.env"),
        help="Output path for the generated environment file",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite the output file if it already exists",
    )
    args = parser.parse_args()
    path = generate_strategy_studio_service_env(args.output, overwrite=args.overwrite)
    print(f"Generated Strategy Studio service environment file at: {path}")


if __name__ == "__main__":
    main()
