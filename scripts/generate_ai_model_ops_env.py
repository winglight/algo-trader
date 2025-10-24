"""Generate the AI Model Ops service environment file from defaults."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from _env_shared import (  # noqa: E402
    apply_overrides,
    apply_root_env_overrides,
    load_env_file,
    load_shared_env_values,
    render_env_template,
    set_value_from_template,
)
from src.ai_model_ops.dependencies import AiModelOpsSettings  # noqa: E402

TEMPLATE_PATH = ROOT_DIR / "config/ai_model_ops_service.env.example"


def _default_content() -> str:
    template_values = load_env_file(TEMPLATE_PATH, keep_quotes=True)
    config: dict[str, str] = dict(template_values)

    settings = AiModelOpsSettings()
    computed = {
        "AI_MODEL_OPS_PROGRESS_CHANNEL": settings.progress_channel,
        "AI_MODEL_OPS_RESULT_CHANNEL": settings.result_channel,
        "AI_MODEL_OPS_ARTIFACT_BASE_PATH": settings.artifact_base_path,
        "AI_MODEL_OPS_DEFAULT_RESOURCE_TEMPLATE": settings.default_resource_template,
        "AI_MODEL_OPS_DEFAULT_HYPERPARAM_ALGORITHM": settings.default_hyperparam_algorithm,
        "AI_MODEL_OPS_SERVICE_REGISTRY_ENABLED": settings.service_registry.enabled,
        "AI_MODEL_OPS_SERVICE_REGISTRY_NAME": settings.service_registry.name,
        "AI_MODEL_OPS_SERVICE_REGISTRY_SCHEME": settings.service_registry.scheme,
        "AI_MODEL_OPS_SERVICE_REGISTRY_HOST": settings.service_registry.host,
        "AI_MODEL_OPS_SERVICE_REGISTRY_PORT": settings.service_registry.port,
        "AI_MODEL_OPS_SERVICE_REGISTRY_URL": settings.service_registry.url or "",
        "AI_MODEL_OPS_SERVICE_REGISTRY_KEY": settings.service_registry.key,
        "AI_MODEL_OPS_SERVICE_REGISTRY_HEARTBEAT": settings.service_registry.heartbeat,
        "AI_MODEL_OPS_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS": settings.service_registry.registration_attempts,
        "AI_MODEL_OPS_SERVICE_REGISTRY_RESTART_MODE": settings.service_registry.restart_mode or "",
        "AI_MODEL_OPS_SERVICE_REGISTRY_DOCKER_CONTAINER": settings.service_registry.docker_container or "",
        "AI_MODEL_OPS_SERVICE_REGISTRY_DOCKER_HOST": settings.service_registry.docker_host or "",
    }

    for key, value in computed.items():
        set_value_from_template(config, template_values, key, value)

    shared_env = load_shared_env_values(
        ("LOG_DIR", "LOG_LEVEL", "LOG_STREAM", "REDIS_URL"),
        keep_quotes=True,
        prefer_env=False,
    )
    apply_overrides(config, shared_env)

    apply_root_env_overrides(config)

    return render_env_template(TEMPLATE_PATH, config)


def generate_ai_model_ops_env(path: Path, *, overwrite: bool = False) -> Path:
    if path.exists() and not overwrite:
        raise SystemExit(
            f"Refusing to overwrite existing file: {path}. Use --overwrite to replace it."
        )

    path.parent.mkdir(parents=True, exist_ok=True)
    content = _default_content()
    path.write_text(content, encoding="utf-8")
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("config/ai_model_ops_service.env"),
        help="Output path for the generated environment file",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite the output file if it already exists",
    )
    args = parser.parse_args()

    path = generate_ai_model_ops_env(args.output, overwrite=args.overwrite)
    print(f"Generated AI Model Ops environment file at: {path}")


if __name__ == "__main__":
    main()
