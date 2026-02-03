"""Model registry helpers for the trend probability workflow."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from src.ai_model_ops.dependencies import AiModelOpsSettings


@dataclass
class RegisteredModel:
    """Represents a single registered model version."""

    model_name: str
    version: str
    metrics: Mapping[str, float]
    job_id: str
    metadata: Optional[Mapping[str, object]]


@dataclass(frozen=True)
class ActivationRecord:
    """Container describing the last activation of a model."""

    model_name: str
    version: str
    activated_at: datetime
    reason: Optional[str]
    metadata: Mapping[str, Any]


class TrendModelRegistry:
    """MLflow-backed registry used by the trend probability workflow."""

    def __init__(
        self,
        *,
        tracking_uri: str,
        registry_uri: str,
        artifact_base_path: Path,
        default_model_name: str,
    ) -> None:
        self._tracking_uri = tracking_uri
        self._registry_uri = registry_uri
        self._artifact_base_path = artifact_base_path
        self._artifact_base_path.mkdir(parents=True, exist_ok=True)
        self._default_model_name = default_model_name
        self._client = None
        self._experiment_cache: dict[str, str] = {}

    @classmethod
    def from_settings(
        cls,
        settings: AiModelOpsSettings,
        *,
        artifact_base_path: Optional[Path] = None,
    ) -> "TrendModelRegistry":
        if artifact_base_path is not None:
            artifact_base = Path(artifact_base_path)
        else:
            artifact_base = Path(settings.artifact_base_path)
        return cls(
            tracking_uri=settings.registry.tracking_uri,
            registry_uri=settings.registry.registry_uri,
            artifact_base_path=artifact_base,
            default_model_name=settings.registry.model_name,
        )

    def register_model(
        self,
        *,
        model_name: str,
        job_id: str,
        metrics: Mapping[str, float],
        metadata: Optional[Mapping[str, object]] = None,
    ) -> str:
        client = self._mlflow_client
        self._ensure_registered_model(model_name)
        experiment_id = self._ensure_experiment(model_name)
        run = client.create_run(experiment_id)
        run_id = run.info.run_id

        for name, value in metrics.items():
            try:
                client.log_metric(run_id, name, float(value))
            except (TypeError, ValueError):
                continue

        tag_payload = self._normalise_tags(metadata or {})
        tag_payload["job_id"] = job_id
        tag_payload["model_name"] = model_name
        tag_payload["registered_at"] = datetime.now(UTC).isoformat()

        for key, value in tag_payload.items():
            client.set_tag(run_id, key, value)

        source = self._resolve_source(model_name, job_id, metadata)
        model_version = client.create_model_version(
            name=model_name,
            source=source,
            run_id=run_id,
        )
        version_id = str(model_version.version)

        version_tags = dict(tag_payload)
        version_tags.setdefault("artifact_path", source)
        for key, value in version_tags.items():
            client.set_model_version_tag(model_name, version_id, key, value)
        return version_id

    def list_versions(self, model_name: str) -> tuple[RegisteredModel, ...]:
        client = self._mlflow_client
        versions = client.search_model_versions(f"name='{model_name}'")
        resolved: list[RegisteredModel] = []
        for version in versions:
            resolved.append(self._build_registered_model(model_name, version))
        resolved.sort(key=lambda entry: self._coerce_version(entry.version))
        return tuple(resolved)

    def list_models(self) -> Iterable[Mapping[str, Any]]:
        client = self._mlflow_client
        models = client.search_registered_models()
        summaries: list[Mapping[str, Any]] = []
        for model in models:
            model_name = model.name
            latest_version = None
            if model.latest_versions:
                latest_version = max(
                    model.latest_versions,
                    key=lambda item: self._coerce_version(item.version),
                )
            latest_metadata: Mapping[str, Any] | None = None
            if latest_version is not None:
                latest_metadata = dict(
                    self._build_version_metadata(model_name, latest_version)
                )
                latest_metadata.setdefault("version", str(latest_version.version))
            display_name = None
            if latest_metadata and isinstance(latest_metadata, Mapping):
                display_name = latest_metadata.get("display_name") or latest_metadata.get("name")
            if not display_name:
                display_name = model_name.replace("_", " ").title()
            summaries.append(
                {
                    "name": model_name,
                    "display_name": display_name,
                    "latest_version": str(latest_version.version) if latest_version else None,
                    "latest_version_metadata": latest_metadata,
                }
            )
        summaries.sort(key=lambda entry: entry["name"].lower())
        return tuple(summaries)

    def get_version(self, model_name: str, version: str) -> Optional[RegisteredModel]:
        client = self._mlflow_client
        try:
            record = client.get_model_version(name=model_name, version=version)
        except Exception:
            return None
        return self._build_registered_model(model_name, record)

    def activate_model(
        self,
        model_name: str,
        model_version: str,
        *,
        metadata: Optional[Mapping[str, Any]] = None,
    ) -> ActivationRecord:
        client = self._mlflow_client
        try:
            client.get_model_version(name=model_name, version=model_version)
        except Exception as exc:
            raise ValueError(
                f"Model version {model_name}:{model_version} not found in registry"
            ) from exc

        activation_metadata = dict(metadata or {})
        reason = activation_metadata.get("reason")
        activated_at = datetime.now(UTC)

        for version in client.search_model_versions(f"name='{model_name}'"):
            version_id = str(version.version)
            status = version.tags.get("activation_status")
            if status == "active" and version_id != model_version:
                client.set_model_version_tag(model_name, version_id, "activation_status", "inactive")
                client.set_model_version_tag(
                    model_name,
                    version_id,
                    "deactivated_at",
                    activated_at.isoformat(),
                )

        client.set_model_version_tag(model_name, model_version, "activation_status", "active")
        client.set_model_version_tag(
            model_name,
            model_version,
            "activated_at",
            activated_at.isoformat(),
        )
        if reason:
            client.set_model_version_tag(
                model_name,
                model_version,
                "activation_reason",
                str(reason),
            )
        if activation_metadata:
            client.set_model_version_tag(
                model_name,
                model_version,
                "activation_metadata",
                json.dumps(activation_metadata, ensure_ascii=False),
            )

        return ActivationRecord(
            model_name=model_name,
            version=model_version,
            activated_at=activated_at,
            reason=str(reason) if reason is not None else None,
            metadata=activation_metadata,
        )

    def latest_activation(self, model_name: str) -> Optional[ActivationRecord]:
        client = self._mlflow_client
        versions = client.search_model_versions(f"name='{model_name}'")
        active_versions = [
            version for version in versions if version.tags.get("activation_status") == "active"
        ]
        if not active_versions:
            return None
        active_versions.sort(
            key=lambda item: self._parse_datetime(item.tags.get("activated_at"))
            or datetime.min.replace(tzinfo=UTC)
        )
        active = active_versions[-1]
        activated_at = self._parse_datetime(active.tags.get("activated_at")) or datetime.now(UTC)
        metadata = self._build_version_metadata(model_name, active)
        reason = None
        if metadata:
            reason = metadata.get("activation_reason") or metadata.get("reason")
        return ActivationRecord(
            model_name=model_name,
            version=str(active.version),
            activated_at=activated_at,
            reason=str(reason) if reason is not None else None,
            metadata=metadata or {},
        )

    @property
    def tracking_uri(self) -> str:
        return self._tracking_uri

    @property
    def registry_uri(self) -> str:
        return self._registry_uri

    @property
    def artifact_base_path(self) -> Path:
        return self._artifact_base_path

    @property
    def default_model_name(self) -> str:
        return self._default_model_name

    @property
    def _mlflow_client(self):
        if self._client is None:
            try:
                from mlflow.tracking import MlflowClient
            except ImportError as exc:  # pragma: no cover - depends on optional dependency
                raise RuntimeError(
                    "MLflow is required for the trend model registry. "
                    "Install the mlflow package to enable registry operations."
                ) from exc
            self._client = MlflowClient(
                tracking_uri=self._tracking_uri,
                registry_uri=self._registry_uri,
            )
        return self._client

    def _ensure_registered_model(self, model_name: str) -> None:
        client = self._mlflow_client
        try:
            client.get_registered_model(model_name)
            return
        except Exception:
            client.create_registered_model(model_name)

    def _ensure_experiment(self, model_name: str) -> str:
        if model_name in self._experiment_cache:
            return self._experiment_cache[model_name]
        client = self._mlflow_client
        experiment_name = f"{model_name}-registry"
        experiment = client.get_experiment_by_name(experiment_name)
        if experiment is None:
            experiment_id = client.create_experiment(experiment_name)
        else:
            experiment_id = experiment.experiment_id
        self._experiment_cache[model_name] = experiment_id
        return experiment_id

    def _resolve_source(
        self,
        model_name: str,
        job_id: str,
        metadata: Optional[Mapping[str, Any]],
    ) -> str:
        if metadata:
            for key in ("artifact_path", "artifact_uri", "artifact", "source"):
                value = metadata.get(key)
                if isinstance(value, str) and value.strip():
                    return value
        default_path = self._artifact_base_path / model_name / job_id
        return str(default_path)

    def _build_registered_model(self, model_name: str, version) -> RegisteredModel:
        metadata = self._build_version_metadata(model_name, version)
        metrics: Mapping[str, float] = {}
        job_id = ""
        if metadata:
            job_id = str(metadata.get("job_id") or "")
            metadata = dict(metadata)
            metadata.pop("job_id", None)
        if version.run_id:
            try:
                run = self._mlflow_client.get_run(version.run_id)
            except Exception:
                run = None
            if run is not None:
                metrics = dict(run.data.metrics)
                run_tags = self._decode_tags(run.data.tags)
                if run_tags:
                    merged = dict(metadata or {})
                    merged.update(run_tags)
                    metadata = merged
                    metadata.pop("job_id", None)
        return RegisteredModel(
            model_name=model_name,
            version=str(version.version),
            metrics=metrics,
            job_id=job_id,
            metadata=metadata,
        )

    def _build_version_metadata(self, model_name: str, version) -> Mapping[str, Any]:
        metadata = self._decode_tags(version.tags)
        metadata.setdefault("model_name", model_name)
        if version.run_id:
            metadata.setdefault("run_id", version.run_id)
        if getattr(version, "source", None):
            metadata.setdefault("artifact_path", version.source)
        return metadata

    def _normalise_tags(self, metadata: Mapping[str, Any]) -> dict[str, str]:
        tags: dict[str, str] = {}
        for key, value in metadata.items():
            if value is None:
                continue
            tags[str(key)] = self._encode_tag_value(value)
        return tags

    @staticmethod
    def _encode_tag_value(value: Any) -> str:
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, (dict, list, tuple)):
            return json.dumps(value, ensure_ascii=False)
        return str(value)

    @staticmethod
    def _decode_tags(tags: Mapping[str, str]) -> dict[str, Any]:
        decoded: dict[str, Any] = {}
        for key, value in tags.items():
            decoded[key] = TrendModelRegistry._decode_tag_value(value)
        return decoded

    @staticmethod
    def _decode_tag_value(value: str) -> Any:
        if value is None:
            return None
        text = value.strip()
        if not text:
            return ""
        if text.startswith("{") or text.startswith("["):
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return text
        return text

    @staticmethod
    def _coerce_version(version: str) -> int:
        try:
            return int(str(version))
        except ValueError:
            return 0

    @staticmethod
    def _parse_datetime(value: object) -> Optional[datetime]:
        if isinstance(value, datetime):
            return value
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            try:
                return datetime.fromisoformat(text)
            except ValueError:
                return None
        return None
