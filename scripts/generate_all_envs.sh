#!/usr/bin/env python3
"""Run all environment generation scripts."""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys
from typing import Iterable

ROOT_DIR = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from _env_shared import load_env_file, render_env_template  # noqa: E402

DEFAULT_GENERATORS: tuple[str, ...] = (
    "generate_root_env.py",
    "generate_ai_model_ops_env.py",
    "generate_news_service_env.py",
    "generate_account_env.py",
    "generate_market_data_env.py",
    "generate_optimizer_env.py",
    "generate_orders_env.py",
    "generate_risk_env.py",
    "generate_strategy_env.py",
)


def _run_generators(generator_scripts: Iterable[str]) -> None:
    script_dir = pathlib.Path(__file__).resolve().parent
    python_executable = sys.executable
    # Client IDs increase by 10 per service to avoid accidental reuse:
    # Account=10, Market Data=20, Optimizer=30, Orders=40, Risk=50, Strategy=60.
    client_id_mapping = {
        "generate_account_env.py": 10,
        "generate_market_data_env.py": 20,
        "generate_optimizer_env.py": 30,
        "generate_orders_env.py": 40,
        "generate_risk_env.py": 50,
        "generate_strategy_env.py": 60,
    }

    for script_name in generator_scripts:
        script_path = script_dir / script_name
        if not script_path.exists():
            raise FileNotFoundError(f"Cannot find generator script: {script_path}")
        print(f"Running {script_name}...")
        env = os.environ.copy()
        if script_name in client_id_mapping:
            env["IB_CLIENT_ID"] = str(client_id_mapping[script_name])
        subprocess.run(
            [python_executable, str(script_path), "--overwrite"],
            check=True,
            env=env,
        )

    print(f"Environment files generated in {script_dir.parent / 'config'}")

    _synchronise_root_env_service_urls()


def _load_service_registry_url(
    env_path: pathlib.Path,
    *,
    registry_prefix: str,
) -> str | None:
    if not env_path.exists():
        return None

    values = load_env_file(env_path)
    explicit_url = values.get(f"{registry_prefix}_SERVICE_REGISTRY_URL")
    if explicit_url:
        return explicit_url

    scheme = values.get(f"{registry_prefix}_SERVICE_REGISTRY_SCHEME")
    host = values.get(f"{registry_prefix}_SERVICE_REGISTRY_HOST")
    port = values.get(f"{registry_prefix}_SERVICE_REGISTRY_PORT")

    if not (scheme and host and port):
        return None

    scheme = str(scheme).strip()
    host = str(host).strip()
    port = str(port).strip()
    if not scheme or not host or not port:
        return None

    return f"{scheme}://{host}:{port}"


def _update_root_env(values: dict[str, str]) -> None:
    if not values:
        return

    template_path = ROOT_DIR / ".env.example"
    output_path = ROOT_DIR / ".env"
    if not output_path.exists() or not template_path.exists():
        return

    template_values = load_env_file(template_path, keep_quotes=True)
    current_values = load_env_file(output_path, keep_quotes=True)

    changed = False
    for key, value in values.items():
        if not value:
            continue
        text = str(value)
        if current_values.get(key) == text:
            continue
        current_values[key] = text
        changed = True

    if not changed:
        return

    merged: dict[str, str] = dict(template_values)
    merged.update(current_values)

    rendered = render_env_template(template_path, merged)
    output_path.write_text(rendered, encoding="utf-8")


def _synchronise_root_env_service_urls() -> None:
    updates: dict[str, str] = {}

    ai_url = _load_service_registry_url(
        ROOT_DIR / "config/ai_model_ops_service.env",
        registry_prefix="AI_MODEL_OPS",
    )
    if ai_url:
        updates["AI_MODEL_OPS_SERVICE_URL"] = ai_url

    news_url = _load_service_registry_url(
        ROOT_DIR / "config/news_service.env",
        registry_prefix="NEWS_SERVICE",
    )
    if news_url:
        updates["NEWS_SERVICE_URL"] = news_url

    _update_root_env(updates)


def main(args: list[str]) -> None:
    if args:
        generators = tuple(args)
    else:
        generators = DEFAULT_GENERATORS

    _run_generators(generators)


if __name__ == "__main__":
    main(sys.argv[1:])
