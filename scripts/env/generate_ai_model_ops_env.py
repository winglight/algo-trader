"""Generate the AI Model Ops service environment file from defaults."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Mapping, Sequence

try:
    import yaml
except ImportError:  # pragma: no cover - PyYAML is an optional dependency for runtime usage
    yaml = None

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from scripts.env._env_shared import (  # noqa: E402
    apply_overrides,
    apply_root_env_overrides,
    load_env_file,
    load_shared_env_values,
    resolve_service_registry_host,
    render_env_template,
    set_value_from_template,
)
from src.ai_model_ops.dependencies import AiModelOpsSettings  # noqa: E402

TEMPLATE_PATH = ROOT_DIR / "config/ai_model_ops_service.env.example"
DEFAULT_DEPENDENCIES_PATH = ROOT_DIR / "config/models/dependencies.yaml"
DEFAULT_REPORT_PATH = ROOT_DIR / "config/env_check_report.json"


def _strip_quotes(value: str | None) -> str:
    if value is None:
        return ""
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {'"', "'"}:
        return text[1:-1].strip()
    return text


def _lookup_env_value(
    env_config: Mapping[str, str],
    *names: str,
) -> str:
    for name in names:
        if not name:
            continue
        environ_value = os.environ.get(name)
        if environ_value:
            return environ_value.strip()
        candidate = env_config.get(name)
        if candidate:
            text = _strip_quotes(candidate)
            if text:
                return text
        shared = load_shared_env_values((name,), keep_quotes=False)
        shared_value = shared.get(name)
        if shared_value:
            return shared_value.strip()
    return ""


def build_env_config() -> tuple[dict[str, str], Mapping[str, str]]:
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
        "AI_MODEL_OPS_SERVICE_REGISTRY_HOST": resolve_service_registry_host(
            settings.service_registry.host,
            "ai-model-ops-api",
        ),
        "AI_MODEL_OPS_SERVICE_REGISTRY_REMOTE_IP": settings.service_registry.remote_ip or "",
        "AI_MODEL_OPS_SERVICE_REGISTRY_PORT": settings.service_registry.port,
        "AI_MODEL_OPS_SERVICE_REGISTRY_URL": settings.service_registry.url or "",
        "AI_MODEL_OPS_SERVICE_REGISTRY_KEY": settings.service_registry.key,
        "AI_MODEL_OPS_SERVICE_REGISTRY_HEARTBEAT": settings.service_registry.heartbeat,
        "AI_MODEL_OPS_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS": settings.service_registry.registration_attempts,
        "AI_MODEL_OPS_SERVICE_REGISTRY_RESTART_MODE": settings.service_registry.restart_mode or "",
        "AI_MODEL_OPS_SERVICE_REGISTRY_DOCKER_CONTAINER": settings.service_registry.docker_container or "",
        "AI_MODEL_OPS_SERVICE_REGISTRY_DOCKER_HOST": settings.service_registry.docker_host or "",
        "AI_MODEL_OPS_DATA_DEFAULT_INTERVAL": "1m",
        "AI_MODEL_OPS_DATA_SEQUENCE_LENGTH": 1440,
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

    return config, template_values


def _render_content(config: Mapping[str, str], template_values: Mapping[str, str]) -> str:
    merged: dict[str, str] = dict(template_values)
    merged.update(config)
    return render_env_template(TEMPLATE_PATH, merged)


def generate_ai_model_ops_env(
    path: Path,
    *,
    overwrite: bool = False,
) -> tuple[Path, dict[str, str]]:
    if path.exists() and not overwrite:
        raise SystemExit(
            f"Refusing to overwrite existing file: {path}. Use --overwrite to replace it."
        )

    path.parent.mkdir(parents=True, exist_ok=True)
    config, template_values = build_env_config()
    content = _render_content(config, template_values)
    path.write_text(content, encoding="utf-8")
    return path, config


def _bytes_to_gib(value: int | float | None) -> float | None:
    if value is None:
        return None
    return round(float(value) / (1024**3), 2)


def collect_system_info() -> dict[str, object]:
    info: dict[str, object] = {
        "python_version": platform.python_version(),
        "platform": platform.platform(),
        "processor": platform.processor() or platform.machine(),
        "cpu_count": os.cpu_count(),
    }

    try:  # pragma: no cover - optional dependency
        import psutil  # type: ignore
    except Exception:  # pragma: no cover - runtime fallback
        psutil = None

    if psutil is not None:
        virtual_memory = psutil.virtual_memory()
        swap_memory = psutil.swap_memory()
        info["memory_total_gib"] = _bytes_to_gib(virtual_memory.total)
        info["memory_available_gib"] = _bytes_to_gib(virtual_memory.available)
        info["swap_total_gib"] = _bytes_to_gib(getattr(swap_memory, "total", None))
    else:
        info["memory_total_gib"] = None
        info["memory_available_gib"] = None
        info["swap_total_gib"] = None

    try:
        disk_usage = shutil.disk_usage(ROOT_DIR)
        info["disk_total_gib"] = _bytes_to_gib(disk_usage.total)
        info["disk_free_gib"] = _bytes_to_gib(disk_usage.free)
    except OSError as exc:  # pragma: no cover - unlikely to fail on CI
        info["disk_error"] = str(exc)

    gpu_info: dict[str, object] = {"count": 0, "devices": [], "errors": []}
    nvidia_smi = shutil.which("nvidia-smi")
    if nvidia_smi:
        try:
            query_result = subprocess.run(
                [
                    nvidia_smi,
                    "--query-gpu=name,memory.total,driver_version",
                    "--format=csv,noheader",
                ],
                capture_output=True,
                check=True,
                text=True,
                timeout=5,
            )
            devices: list[dict[str, object]] = []
            for line in query_result.stdout.splitlines():
                parts = [segment.strip() for segment in line.split(",")]
                if not parts:
                    continue
                name = parts[0] if parts else "Unknown"
                memory = None
                driver = None
                if len(parts) >= 2:
                    memory = parts[1]
                if len(parts) >= 3:
                    driver = parts[2]
                devices.append(
                    {
                        "name": name,
                        "memory": memory,
                        "driver_version": driver,
                    }
                )
            gpu_info["devices"] = devices
            gpu_info["count"] = len(devices)
        except (subprocess.SubprocessError, OSError) as exc:
            gpu_info.setdefault("errors", []).append(str(exc))

        try:
            full_output = subprocess.run(
                [nvidia_smi],
                capture_output=True,
                text=True,
                timeout=5,
                check=True,
            )
            cuda_version = None
            for line in full_output.stdout.splitlines():
                if "CUDA Version" in line:
                    segment = line.split("CUDA Version", 1)[-1].strip()
                    cuda_version = segment.strip(": ").split()[0]
                    break
            gpu_info["cuda_version"] = cuda_version
        except (subprocess.SubprocessError, OSError):  # pragma: no cover
            pass
    else:
        gpu_info["note"] = "nvidia-smi not found"

    torch_available = False
    cuda_available = False
    try:  # pragma: no cover - optional dependency
        import torch

        torch_available = True
        cuda_available = bool(torch.cuda.is_available())
        if cuda_available:
            gpu_info["torch_cuda_device_count"] = torch.cuda.device_count()
    except Exception:  # pragma: no cover - optional dependency
        pass

    gpu_info["torch_available"] = torch_available
    gpu_info["torch_cuda_available"] = cuda_available
    info["gpus"] = gpu_info

    return info


def _check_socket_connectivity(host: str, port: int, *, timeout: float = 3.0) -> tuple[bool, str | None]:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True, None
    except OSError as exc:
        return False, str(exc)


def _parse_connection_from_url(url: str) -> tuple[str | None, int | None]:
    from urllib.parse import urlparse

    parsed = urlparse(url)
    if not parsed.hostname:
        return None, None
    port = parsed.port
    return parsed.hostname, port


def _load_dependencies_config(path: Path) -> dict[str, object]:
    if not path.exists():
        raise FileNotFoundError(f"Missing dependencies manifest: {path}")
    if yaml is None:
        raise RuntimeError(
            "PyYAML is required to parse config/models/dependencies.yaml but is not installed"
        )
    with path.open("r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise ValueError("dependencies.yaml must define a mapping at the top level")
    return data


def check_services(
    env_config: Mapping[str, str],
    *,
    dependencies_path: Path = DEFAULT_DEPENDENCIES_PATH,
) -> dict[str, object]:
    results: dict[str, object] = {"services": {}, "errors": []}
    try:
        config = _load_dependencies_config(dependencies_path)
    except Exception as exc:
        results["errors"].append(str(exc))
        return results

    services = config.get("services", {})
    if not isinstance(services, Mapping):
        results["errors"].append("`services` section must be a mapping")
        return results

    for service_name, definition in services.items():
        if not isinstance(definition, Mapping):
            results["services"][service_name] = {
                "status": "invalid",
                "error": "Service definition must be a mapping",
            }
            continue

        host = definition.get("host")
        port = definition.get("port")
        description = definition.get("description")
        required = bool(definition.get("required", False))

        if env_key := definition.get("env"):
            env_value = _lookup_env_value(env_config, str(env_key))
            if env_value:
                parsed_host, parsed_port = _parse_connection_from_url(env_value)
                if parsed_host:
                    host = parsed_host
                if parsed_port:
                    port = parsed_port

        host_key = definition.get("host_key")
        port_key = definition.get("port_key")
        if host_key and not host:
            candidate = _lookup_env_value(env_config, str(host_key))
            if candidate:
                host = candidate
        if port_key and not port:
            candidate = _lookup_env_value(env_config, str(port_key))
            if candidate:
                try:
                    port = int(candidate)
                except ValueError:
                    pass

        status: dict[str, object] = {
            "host": host,
            "port": port,
            "description": description,
            "required": required,
        }

        if host and port:
            reachable, error = _check_socket_connectivity(str(host), int(port))
            status["status"] = "ok" if reachable else "unreachable"
            status["error"] = error
        else:
            status["status"] = "missing-config"
            status["error"] = "Missing host or port configuration"
        results["services"][service_name] = status

    return results


def _build_module_records(
    manifest: Mapping[str, object],
    models: Sequence[str] | None,
) -> tuple[dict[str, dict[str, object]], set[str]]:
    modules: dict[str, dict[str, object]] = {}
    referenced_models: set[str] = set()

    common_section = manifest.get("common", {})
    if isinstance(common_section, Mapping):
        python_section = common_section.get("python_modules", {})
        if isinstance(python_section, Mapping):
            for module_name, package_name in python_section.items():
                modules.setdefault(str(module_name), {
                    "package": str(package_name) if package_name else str(module_name),
                    "models": set(),
                    "category": "common",
                })

    available_models = manifest.get("models", {})
    if not isinstance(available_models, Mapping):
        return modules, referenced_models

    if models:
        selected_models: Iterable[str] = models
    else:
        selected_models = available_models.keys()

    for model_name in selected_models:
        model_entry = available_models.get(model_name)
        if not isinstance(model_entry, Mapping):
            continue
        referenced_models.add(model_name)
        python_section = model_entry.get("python_modules", {})
        if not isinstance(python_section, Mapping):
            continue
        for module_name, package_name in python_section.items():
            record = modules.setdefault(
                str(module_name),
                {
                    "package": str(package_name) if package_name else str(module_name),
                    "models": set(),
                    "category": "model",
                },
            )
            record.setdefault("models", set()).add(model_name)

    return modules, referenced_models


def check_dependencies(
    models: Sequence[str] | None = None,
    *,
    dependencies_path: Path = DEFAULT_DEPENDENCIES_PATH,
) -> dict[str, object]:
    report: dict[str, object] = {
        "checked_modules": [],
        "missing_modules": [],
        "models": {},
        "errors": [],
        "recommendations": [],
    }

    try:
        manifest = _load_dependencies_config(dependencies_path)
    except Exception as exc:
        report["errors"].append(str(exc))
        return report

    modules, referenced_models = _build_module_records(manifest, tuple(models) if models else None)

    available_models = manifest.get("models", {})
    if isinstance(available_models, Mapping):
        report["models"] = {name: dict(value) for name, value in available_models.items() if isinstance(value, Mapping)}

    if models:
        missing_models = sorted(set(models) - referenced_models)
        if missing_models:
            report["errors"].append(
                f"Unknown models requested: {', '.join(missing_models)}"
            )

    recommendations: list[str] = []
    missing_modules: list[dict[str, object]] = []

    for module_name, metadata in sorted(modules.items()):
        package_name = metadata.get("package", module_name)
        associated_models = sorted(metadata.get("models", set()))
        report["checked_modules"].append(module_name)
        spec = importlib.util.find_spec(module_name)
        if spec is None:
            missing_entry = {
                "module": module_name,
                "package": package_name,
                "models": associated_models,
            }
            suggestion = f"python -m pip install {package_name}"
            missing_entry["suggestion"] = suggestion
            missing_modules.append(missing_entry)
            recommendations.append(suggestion)

    report["missing_modules"] = missing_modules
    report["recommendations"] = sorted(set(recommendations))
    return report


def _parse_models_argument(raw_values: Sequence[str] | None) -> list[str]:
    if not raw_values:
        return []
    models: list[str] = []
    for value in raw_values:
        for segment in str(value).split(","):
            candidate = segment.strip()
            if candidate:
                models.append(candidate)
    return models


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
    parser.add_argument(
        "--check",
        action="store_true",
        help="Collect system information, validate services and dependencies",
    )
    parser.add_argument(
        "--output-report",
        type=Path,
        default=DEFAULT_REPORT_PATH,
        help="Path for the generated JSON check report (requires --check)",
    )
    parser.add_argument(
        "--models",
        nargs="*",
        help="Limit dependency checks to the selected models (comma or space separated)",
    )
    parser.add_argument(
        "--dependencies-config",
        type=Path,
        default=DEFAULT_DEPENDENCIES_PATH,
        help="Path to config/models/dependencies.yaml",
    )
    args = parser.parse_args()

    path, env_config = generate_ai_model_ops_env(args.output, overwrite=args.overwrite)
    print(f"Generated AI Model Ops environment file at: {path}")

    if not args.check:
        return

    models = _parse_models_argument(args.models)
    system_info = collect_system_info()
    services_report = check_services(env_config, dependencies_path=args.dependencies_config)
    dependencies_report = check_dependencies(models, dependencies_path=args.dependencies_config)

    timestamp = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    report = {
        "generated_at": timestamp,
        "environment_file": str(path),
        "system": system_info,
        "services": services_report,
        "dependencies": dependencies_report,
    }
    if dependencies_report.get("recommendations"):
        report["recommendations"] = dependencies_report["recommendations"]

    report_path = args.output_report
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"Environment check report written to: {report_path}")


if __name__ == "__main__":
    main()
