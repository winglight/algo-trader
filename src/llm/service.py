"""Shared LLM configuration, template, invocation, and logging helpers."""

from __future__ import annotations

import asyncio
import codecs
import json
import logging
import os
import re
import time
import base64
import gzip
from dataclasses import dataclass
from datetime import UTC, date, datetime, timezone
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from threading import Lock
from typing import Any, Mapping, Sequence
from uuid import uuid4
from urllib.parse import urlsplit, urlunsplit

import httpx

from src.common.log_files import LogFileTool
from src.database import BaseRepository

LOGGER = logging.getLogger(__name__)
_LOGGER_NAME = "llm.requests"
_LOG_HANDLER_LOCK = Lock()

_DB_PROVIDER_CONFIG_KEY = "llm.provider.config"
_DB_PROVIDER_CONFIG_DESCRIPTION = "Unified LLM provider configuration"
_DB_TEMPLATE_CONFIG_KEY = "llm.prompt.templates"
_DB_TEMPLATE_CONFIG_DESCRIPTION = "Unified LLM prompt templates"

_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/122.0.0.0 Safari/537.36"
)
_LLM_REQUEST_MAX_ATTEMPTS = 3
_LLM_REQUEST_RETRYABLE_STATUS_CODES = {502, 503, 504}
_LLM_REQUEST_RETRYABLE_MESSAGE_FRAGMENTS = (
    "all connection attempts failed",
    "incomplete chunked read",
    "peer closed connection without sending complete message body",
    "no valid response found for provider=",
)


@dataclass(slots=True, frozen=True)
class LlmProviderConfig:
    provider_id: str = "web-ai"
    provider: str = "local_http"
    name: str = "Web AI"
    enabled: bool = True
    url: str = ""
    token: str = ""
    model: str = "gpt-4o-mini"
    timeout_seconds: int = 90
    is_new_session: bool = True

    def to_payload(self) -> dict[str, Any]:
        return {
            "providerId": self.provider_id,
            "provider": self.provider,
            "name": self.name,
            "enabled": bool(self.enabled),
            "url": self.url,
            "baseUrl": self.url,
            "token": self.token,
            "model": self.model,
            "timeout_seconds": int(max(self.timeout_seconds, 1)),
            "timeoutSeconds": int(max(self.timeout_seconds, 1)),
            "is_new_session": bool(self.is_new_session),
            "isNewSession": bool(self.is_new_session),
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any] | None) -> "LlmProviderConfig":
        if not isinstance(payload, Mapping):
            return cls()
        timeout_raw = payload.get("timeout_seconds", payload.get("timeoutSeconds", 90))
        try:
            timeout_seconds = int(timeout_raw)
        except (TypeError, ValueError):
            timeout_seconds = 90
        is_new_session_raw = payload.get("is_new_session", payload.get("isNewSession", True))
        provider_id = str(payload.get("providerId") or payload.get("provider_id") or "web-ai").strip() or "web-ai"
        provider = str(payload.get("provider") or payload.get("provider_type") or "local_http").strip().lower() or "local_http"
        default_name = "Web AI" if provider_id == "web-ai" else provider_id
        url = str(payload.get("url") or payload.get("baseUrl") or "").strip()
        return cls(
            provider_id=provider_id,
            provider=provider,
            name=str(payload.get("name") or default_name).strip() or default_name,
            enabled=_coerce_bool(payload.get("enabled"), default=True),
            url=url,
            token=str(payload.get("token") or "").strip(),
            model=str(payload.get("model") or "gpt-4o-mini").strip() or "gpt-4o-mini",
            timeout_seconds=max(timeout_seconds, 1),
            is_new_session=_coerce_bool(is_new_session_raw, default=True),
        )


@dataclass(slots=True, frozen=True)
class LlmProviderRegistry:
    providers: tuple[LlmProviderConfig, ...]
    active_provider_id: str | None = None

    def normalized(self) -> "LlmProviderRegistry":
        providers = list(self.providers)
        if not providers:
            providers = [LlmProviderConfig()]
        deduped: list[LlmProviderConfig] = []
        seen: set[str] = set()
        for item in providers:
            provider_id = item.provider_id.strip() or f"provider-{len(deduped) + 1}"
            if provider_id in seen:
                continue
            seen.add(provider_id)
            deduped.append(
                LlmProviderConfig(
                    provider_id=provider_id,
                    provider=item.provider.strip().lower() or "local_http",
                    name=item.name.strip() or provider_id,
                    enabled=bool(item.enabled),
                    url=item.url.strip(),
                    token=item.token.strip(),
                    model=item.model.strip() or "gpt-4o-mini",
                    timeout_seconds=max(int(item.timeout_seconds or 90), 1),
                    is_new_session=bool(item.is_new_session),
                )
            )
        active_provider_id = (self.active_provider_id or "").strip()
        if not active_provider_id or active_provider_id not in seen:
            active_provider_id = deduped[0].provider_id
        return LlmProviderRegistry(providers=tuple(deduped), active_provider_id=active_provider_id)


@dataclass(slots=True, frozen=True)
class LlmPromptTemplate:
    id: str
    module: str
    name: str
    template: str
    group: str = "default"
    description: str | None = None
    output_schema_hint: str | None = None
    enabled: bool = True
    updated_at: str | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "module": self.module,
            "group": self.group,
            "name": self.name,
            "template": self.template,
            "description": self.description,
            "output_schema_hint": self.output_schema_hint,
            "enabled": self.enabled,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any] | None) -> "LlmPromptTemplate | None":
        if not isinstance(payload, Mapping):
            return None
        template_id = str(payload.get("id") or "").strip()
        module = str(payload.get("module") or "").strip().lower()
        group = str(payload.get("group") or "default").strip().lower() or "default"
        name = str(payload.get("name") or "").strip()
        template = str(payload.get("template") or "").strip()
        if not template_id or not module or not name or not template:
            return None
        return cls(
            id=template_id,
            module=module,
            group=group,
            name=name,
            template=template,
            description=_string_or_none(payload.get("description")),
            output_schema_hint=_string_or_none(
                payload.get("output_schema_hint", payload.get("outputSchemaHint"))
            ),
            enabled=_coerce_bool(payload.get("enabled"), default=True),
            updated_at=_string_or_none(payload.get("updated_at", payload.get("updatedAt"))),
        )


@dataclass(slots=True, frozen=True)
class LlmRunResult:
    ok: bool
    text: str | None
    json_payload: Any
    error: str | None
    duration_ms: float | None
    model: str | None
    log_id: str | None
    request_payload: Any = None
    response_payload: Any = None


@dataclass(slots=True, frozen=True)
class LlmLogEntry:
    id: str
    timestamp: datetime
    module: str
    template_group: str | None
    template_id: str | None
    status: str
    duration_ms: float | None
    request_payload: Any
    response_payload: Any
    error: str | None
    model: str | None
    request_id: str | None


class LlmProviderConfigRepository(BaseRepository):
    async def load(self) -> tuple[dict[str, Any], str | None] | None:
        row = await self.fetch_one(
            "SELECT config_value, updated_at FROM config WHERE config_key = ?",
            (_DB_PROVIDER_CONFIG_KEY,),
        )
        if row is None:
            return None
        payload = _parse_config_value(row.get("config_value"))
        if not isinstance(payload, Mapping):
            payload = {}
        return dict(payload), _normalize_config_timestamp(row.get("updated_at"))

    async def save(self, payload: Mapping[str, Any]) -> str:
        serialized = json.dumps(dict(payload), ensure_ascii=False, separators=(",", ":"))
        result = await self.execute(
            "UPDATE config SET config_value = ?, description = ? WHERE config_key = ?",
            (serialized, _DB_PROVIDER_CONFIG_DESCRIPTION, _DB_PROVIDER_CONFIG_KEY),
        )
        if getattr(result, "rowcount", 0) == 0:
            await self.execute(
                "INSERT INTO config (config_key, config_value, description) VALUES (?, ?, ?)",
                (_DB_PROVIDER_CONFIG_KEY, serialized, _DB_PROVIDER_CONFIG_DESCRIPTION),
            )
        row = await self.fetch_one(
            "SELECT updated_at FROM config WHERE config_key = ?",
            (_DB_PROVIDER_CONFIG_KEY,),
        )
        return _normalize_config_timestamp(row.get("updated_at") if row else None) or datetime.now(UTC).isoformat()


class LlmPromptTemplateRepository(BaseRepository):
    async def load(self) -> tuple[list[LlmPromptTemplate], str | None] | None:
        row = await self.fetch_one(
            "SELECT config_value, updated_at FROM config WHERE config_key = ?",
            (_DB_TEMPLATE_CONFIG_KEY,),
        )
        if row is None:
            return None
        payload = _parse_config_value(row.get("config_value"))
        raw_templates = payload.get("templates") if isinstance(payload, Mapping) else None
        templates: list[LlmPromptTemplate] = []
        if isinstance(raw_templates, Sequence):
            for item in raw_templates:
                candidate = LlmPromptTemplate.from_payload(item if isinstance(item, Mapping) else None)
                if candidate is not None:
                    templates.append(candidate)
        return templates, _normalize_config_timestamp(row.get("updated_at"))

    async def save(self, templates: Sequence[LlmPromptTemplate]) -> str:
        serialized = json.dumps(
            {"templates": [item.to_payload() for item in templates]},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        result = await self.execute(
            "UPDATE config SET config_value = ?, description = ? WHERE config_key = ?",
            (serialized, _DB_TEMPLATE_CONFIG_DESCRIPTION, _DB_TEMPLATE_CONFIG_KEY),
        )
        if getattr(result, "rowcount", 0) == 0:
            await self.execute(
                "INSERT INTO config (config_key, config_value, description) VALUES (?, ?, ?)",
                (_DB_TEMPLATE_CONFIG_KEY, serialized, _DB_TEMPLATE_CONFIG_DESCRIPTION),
            )
        row = await self.fetch_one(
            "SELECT updated_at FROM config WHERE config_key = ?",
            (_DB_TEMPLATE_CONFIG_KEY,),
        )
        return _normalize_config_timestamp(row.get("updated_at") if row else None) or datetime.now(UTC).isoformat()


class LlmProviderConfigStore:
    def __init__(
        self,
        path: Path,
        *,
        repository: LlmProviderConfigRepository | None = None,
    ) -> None:
        self._path = path
        self._repository = repository
        self._registry = LlmProviderRegistry(providers=(LlmProviderConfig(),), active_provider_id="web-ai")
        self._updated_at: str | None = None

    @property
    def updated_at(self) -> str | None:
        return self._updated_at

    def get_config(self) -> LlmProviderConfig:
        registry = self._registry.normalized()
        active_provider_id = registry.active_provider_id
        for item in registry.providers:
            if item.provider_id == active_provider_id:
                return item
        return registry.providers[0]

    def list_providers(self) -> list[LlmProviderConfig]:
        return list(self._registry.normalized().providers)

    def get_active_provider_id(self) -> str | None:
        return self._registry.normalized().active_provider_id

    async def save_provider_registry(
        self,
        providers: Sequence[LlmProviderConfig],
        *,
        active_provider_id: str | None,
    ) -> tuple[list[LlmProviderConfig], str]:
        self._registry = LlmProviderRegistry(
            providers=tuple(providers),
            active_provider_id=active_provider_id,
        ).normalized()
        self._updated_at = datetime.now(UTC).isoformat()
        payload = self._registry_to_payload()
        if self._repository is not None:
            self._updated_at = await self._repository.save(payload)
            return list(self._registry.providers), self._updated_at
        raise RuntimeError("LlmProviderConfigStore requires a repository-backed database")

    async def save_provider(
        self,
        config: LlmProviderConfig,
        *,
        set_active: bool = False,
    ) -> tuple[LlmProviderConfig, str]:
        providers = self.list_providers()
        updated = False
        for index, item in enumerate(providers):
            if item.provider_id == config.provider_id:
                providers[index] = config
                updated = True
                break
        if not updated:
            providers.append(config)
        active_provider_id = config.provider_id if set_active else self.get_active_provider_id()
        saved, updated_at = await self.save_provider_registry(
            providers,
            active_provider_id=active_provider_id,
        )
        for item in saved:
            if item.provider_id == config.provider_id:
                return item, updated_at
        return saved[0], updated_at

    async def delete_provider(self, provider_id: str) -> tuple[list[LlmProviderConfig], str]:
        normalized = provider_id.strip()
        providers = [item for item in self.list_providers() if item.provider_id != normalized]
        active_provider_id = self.get_active_provider_id()
        if active_provider_id == normalized:
            active_provider_id = providers[0].provider_id if providers else None
        return await self.save_provider_registry(providers, active_provider_id=active_provider_id)

    async def initialize(self) -> None:
        if self._repository is None:
            raise RuntimeError("LlmProviderConfigStore requires a repository-backed database")
        loaded = await self._repository.load()
        if loaded is not None:
            payload, updated_at = loaded
            self._registry = self._registry_from_payload(payload)
            self._updated_at = updated_at
            return
        self._updated_at = await self._repository.save(self._registry_to_payload())

    async def save_config(self, config: LlmProviderConfig) -> tuple[LlmProviderConfig, str]:
        target_provider_id = config.provider_id.strip() or self.get_active_provider_id() or "web-ai"
        existing = self.get_config()
        effective = LlmProviderConfig(
            provider_id=target_provider_id,
            provider=config.provider.strip().lower() or existing.provider or "local_http",
            name=config.name.strip() or existing.name or target_provider_id,
            enabled=bool(config.enabled),
            url=config.url,
            token=config.token,
            model=config.model,
            timeout_seconds=config.timeout_seconds,
            is_new_session=config.is_new_session,
        )
        return await self.save_provider(effective, set_active=True)

    async def refresh(self) -> None:
        if self._repository is not None:
            loaded = await self._repository.load()
            if loaded is not None:
                payload, updated_at = loaded
                self._registry = self._registry_from_payload(payload)
                self._updated_at = updated_at
                return

    def _registry_to_payload(self) -> dict[str, Any]:
        registry = self._registry.normalized()
        active = registry.active_provider_id or registry.providers[0].provider_id
        active_provider = next((item for item in registry.providers if item.provider_id == active), registry.providers[0])
        return {
            "providers": [item.to_payload() for item in registry.providers],
            "activeProviderId": active,
            "config": active_provider.to_payload(),
        }

    def _registry_from_payload(self, payload: Mapping[str, Any] | None) -> LlmProviderRegistry:
        if not isinstance(payload, Mapping):
            return LlmProviderRegistry(providers=(LlmProviderConfig(),), active_provider_id="web-ai")
        raw_providers = payload.get("providers")
        providers: list[LlmProviderConfig] = []
        if isinstance(raw_providers, Sequence) and not isinstance(raw_providers, (str, bytes, bytearray)):
            for item in raw_providers:
                if isinstance(item, Mapping):
                    providers.append(LlmProviderConfig.from_payload(item))
        if not providers:
            config_payload = payload.get("config", payload)
            providers = [LlmProviderConfig.from_payload(config_payload if isinstance(config_payload, Mapping) else None)]
        active_provider_id = _string_or_none(payload.get("activeProviderId", payload.get("active_provider_id")))
        return LlmProviderRegistry(
            providers=tuple(providers),
            active_provider_id=active_provider_id,
        ).normalized()


_STALE_ATTACHMENT_TEMPLATE_MARKERS = (
    "请只依据附件 `current_workflow.json`、`node_registry.json`、`strategy_studio_upgrade3.md` 和需求描述工作。",
    "请只依据附件 `current_workflow.json`、`risk_ee_v2_operation_guide.md` 和 `strategy_studio_upgrade3.md` 工作。",
    "Strategy Intent JSON: {{strategy_intent_json}}",
    "附件职责：\n- `strategy_intent.json`",
)


def _should_refresh_builtin_prompt_template(
    template: LlmPromptTemplate,
    default: LlmPromptTemplate | None,
) -> bool:
    if default is None:
        return False
    if template.template == default.template:
        return False
    schema_driven_workflow_modules = {
        "agents_strategy_studio_v2_workflow_generation",
        "agents_strategy_studio_v2_workflow_revision",
    }
    if template.module in schema_driven_workflow_modules:
        required_markers = (
            "workflow_schema.json",
            "不得生成 mode=research",
            "不得生成 strategyRisk、guards、riskGuards 或 policy 字段",
            "不得生成 templates、exits、guards、strategyExit 或 exitRules 字段",
            "source.market_bars 或 input.market_bars",
            "decision.signal_rule_engine 只能接收 features 输入",
            "workflow.origin.sourceType",
            "不得使用 strategy_intent",
            "supportedRuleTypes",
            "supportedRuleIds",
            "不得发明 environment_gate",
            "simulation.v2",
            "feature.indicator_pack",
            "禁止生成 decision.coded_signal",
            "notes/migrationDiff.requiresReview",
            "不得生成 decision.coded_signal，不可标准化的最终决策片段只能写入 notes/migrationDiff.requiresReview",
            "不得使用 chart_timeframe",
        )
        for marker in required_markers:
            if marker in default.template and marker not in template.template:
                return True
    if (
        template.module == "agents_strategy_studio_v2_workflow_generation"
        and "workflow.nodes[] 使用 nodeId/type/title/enabled/config" in default.template
        and "workflow.nodes[] 使用 nodeId/type/title/enabled/config" not in template.template
    ):
        return True
    if template.module == "strategy_research_evaluation":
        required_markers = (
            "research workflow draft",
            "workflow version",
            "如果存在 pinescript.pine，且来源是 TradingView",
            "基于 script 分析指标的交易逻辑",
            "任何字符串内容中出现双引号",
            "非法示例（不要这样输出）",
            "合法示例（必须这样转义）",
        )
        if "preset" in template.template.lower():
            return True
        for marker in required_markers:
            if marker in default.template and marker not in template.template:
                return True
    return any(marker in template.template for marker in _STALE_ATTACHMENT_TEMPLATE_MARKERS)


class LlmPromptTemplateStore:
    def __init__(
        self,
        path: Path,
        *,
        repository: LlmPromptTemplateRepository | None = None,
        defaults: Sequence[LlmPromptTemplate] | None = None,
    ) -> None:
        self._path = path
        self._repository = repository
        self._defaults: list[LlmPromptTemplate] = list(defaults or ())
        self._templates: list[LlmPromptTemplate] = list(self._defaults)
        self._updated_at: str | None = None

    @property
    def updated_at(self) -> str | None:
        return self._updated_at

    def list_templates(self) -> list[LlmPromptTemplate]:
        return list(self._templates)

    async def initialize(self) -> None:
        if self._repository is None:
            raise RuntimeError("LlmPromptTemplateStore requires a repository-backed database")
        loaded = await self._repository.load()
        if loaded is not None and loaded[0]:
            self._templates = self._merge_defaults(list(loaded[0]))
            self._updated_at = loaded[1]
            return
        if self._templates:
            self._updated_at = await self._repository.save(self._templates)

    def find_template(self, module: str, template_id: str | None = None) -> LlmPromptTemplate | None:
        normalized_module = (module or "").strip().lower()
        if not normalized_module:
            return None
        if template_id:
            normalized_template_id = template_id.strip()
            for item in self._templates:
                if (
                    item.enabled
                    and item.module == normalized_module
                    and item.id == normalized_template_id
                ):
                    return item
        for item in self._templates:
            if item.enabled and item.module == normalized_module:
                return item
        return None

    async def save_templates(
        self,
        templates: Sequence[LlmPromptTemplate],
    ) -> tuple[list[LlmPromptTemplate], str]:
        self._templates = self._normalize_templates(list(templates))
        self._updated_at = datetime.now(UTC).isoformat()
        if self._repository is not None:
            self._updated_at = await self._repository.save(self._templates)
            return self.list_templates(), self._updated_at
        raise RuntimeError("LlmPromptTemplateStore requires a repository-backed database")

    async def refresh(self) -> None:
        if self._repository is not None:
            loaded = await self._repository.load()
            if loaded is not None and loaded[0]:
                self._templates = self._merge_defaults(list(loaded[0]))
                self._updated_at = loaded[1]
                return

    def _merge_defaults(self, templates: list[LlmPromptTemplate]) -> list[LlmPromptTemplate]:
        merged = self._normalize_templates(templates)
        default_by_key = {(item.module, item.id): item for item in self._defaults}
        merged = [
            default_by_key.get((item.module, item.id), item)
            if _should_refresh_builtin_prompt_template(item, default_by_key.get((item.module, item.id)))
            else item
            for item in merged
        ]
        modules_with_enabled = {item.module for item in merged if item.enabled}
        modules_with_any = {item.module for item in merged}
        existing_keys = {(item.module, item.id) for item in merged}
        for item in self._defaults:
            if (
                item.module not in modules_with_any
                or item.module not in modules_with_enabled
            ) and (item.module, item.id) not in existing_keys:
                merged.append(item)
        return merged

    def _normalize_templates(self, templates: list[LlmPromptTemplate]) -> list[LlmPromptTemplate]:
        normalized: list[LlmPromptTemplate] = []
        seen: dict[tuple[str, str], int] = {}
        for item in templates:
            key = (item.module.strip().lower(), item.id.strip())
            template = LlmPromptTemplate(
                id=item.id.strip(),
                module=item.module.strip().lower(),
                group=(item.group or "default").strip().lower() or "default",
                name=item.name,
                template=item.template,
                description=item.description,
                output_schema_hint=item.output_schema_hint,
                enabled=item.enabled,
                updated_at=item.updated_at,
            )
            existing_index = seen.get(key)
            if existing_index is not None:
                normalized[existing_index] = template
            else:
                seen[key] = len(normalized)
                normalized.append(template)
        return normalized



class LlmLogStore:
    def __init__(
        self,
        log_path: Path,
        *,
        rotation: str = "midnight",
        retention_days: int = 7,
    ) -> None:
        self._log_path = log_path
        self._rotation = rotation
        self._retention_days = retention_days
        self._logger = self._ensure_logger()

    def log_request(
        self,
        *,
        module: str,
        template_group: str | None,
        template_id: str | None,
        request_payload: Any,
        response_payload: Any,
        error: str | None,
        duration_ms: float | None,
        model: str | None,
        request_id: str | None = None,
    ) -> str:
        log_id = str(uuid4())
        entry = {
            "id": log_id,
            "timestamp": datetime.now(UTC).isoformat(),
            "module": module,
            "template_group": template_group,
            "template_id": template_id,
            "status": "failed" if error else "success",
            "duration_ms": duration_ms,
            "request_payload": _redact_payload(request_payload),
            "response_payload": _redact_payload(response_payload),
            "error": error,
            "model": model,
            "request_id": request_id,
        }
        self._logger.info(json.dumps(entry, ensure_ascii=False))
        return log_id

    def fetch_recent(
        self,
        *,
        limit: int = 20,
        day: date | None = None,
        module: str | None = None,
        group: str | None = None,
        template_id: str | None = None,
    ) -> list[LlmLogEntry]:
        entries = self._load_entries()
        if day is not None:
            entries = [
                entry for entry in entries if entry.timestamp.astimezone().date() == day
            ]
        if module:
            normalized = module.strip().lower()
            entries = [entry for entry in entries if entry.module.lower() == normalized]
        if group:
            normalized_group = group.strip().lower()
            entries = [
                entry
                for entry in entries
                if (entry.template_group or "").strip().lower() == normalized_group
            ]
        if template_id:
            normalized_template = template_id.strip()
            entries = [entry for entry in entries if entry.template_id == normalized_template]
        return entries[: max(limit, 1)]

    def fetch_by_id(self, log_id: str) -> LlmLogEntry | None:
        normalized = str(log_id or "").strip()
        if not normalized:
            return None
        for entry in self._load_entries():
            if entry.id == normalized:
                return entry
        return None

    def fetch_by_request_prefixes(
        self,
        prefixes: set[str],
        *,
        limit: int = 100,
    ) -> list[LlmLogEntry]:
        normalized_prefixes = {item for item in prefixes if item}
        if not normalized_prefixes:
            return []
        entries = [
            entry
            for entry in self._load_entries()
            if entry.request_id and any(entry.request_id.startswith(prefix) for prefix in normalized_prefixes)
        ]
        return entries[: max(limit, 1)]

    def _ensure_logger(self) -> logging.Logger:
        logger = logging.getLogger(_LOGGER_NAME)
        logger.setLevel(logging.INFO)
        logger.propagate = False
        self._log_path.parent.mkdir(parents=True, exist_ok=True)
        with _LOG_HANDLER_LOCK:
            if not self._has_handler(logger):
                handler = TimedRotatingFileHandler(
                    self._log_path,
                    when=self._rotation,
                    backupCount=self._retention_days,
                    encoding="utf-8",
                )
                handler.setFormatter(logging.Formatter("%(message)s"))
                logger.addHandler(handler)
        return logger

    def _has_handler(self, logger: logging.Logger) -> bool:
        for handler in logger.handlers:
            filename = getattr(handler, "baseFilename", None)
            if filename and Path(str(filename)) == self._log_path:
                return True
        return False

    def _load_entries(self) -> list[LlmLogEntry]:
        entries: list[LlmLogEntry] = []
        for path in _iter_log_files(self._log_path):
            entries.extend(_read_entries_from_file(path))
        entries.sort(key=lambda entry: entry.timestamp, reverse=True)
        return entries


class LlmService:
    def __init__(
        self,
        *,
        config_store: LlmProviderConfigStore,
        template_store: LlmPromptTemplateStore,
        log_store: LlmLogStore,
    ) -> None:
        self._config_store = config_store
        self._template_store = template_store
        self._log_store = log_store

    async def run(
        self,
        *,
        module: str,
        variables: Mapping[str, Any],
        template_id: str | None = None,
        request_id: str | None = None,
        max_attempts: int | None = None,
    ) -> LlmRunResult:
        await self._config_store.refresh()
        await self._template_store.refresh()
        config = self._config_store.get_config()
        if not config.url:
            return LlmRunResult(
                ok=False,
                text=None,
                json_payload=None,
                error="LLM URL is not configured",
                duration_ms=None,
                model=config.model or None,
                log_id=None,
                request_payload=None,
                response_payload=None,
            )

        template = self._template_store.find_template(module, template_id)
        if template is None:
            return LlmRunResult(
                ok=False,
                text=None,
                json_payload=None,
                error=f"No enabled template configured for module '{module}'",
                duration_ms=None,
                model=config.model or None,
                log_id=None,
                request_payload=None,
                response_payload=None,
            )

        attachments, rendered_files = _extract_attachments_from_variables(variables)
        rendered_variables = dict(variables)
        if rendered_files is not None:
            rendered_variables["files"] = rendered_files
        prompt = render_prompt(template.template, rendered_variables)
        prompt = prompt.strip() or "请根据附件和上下文生成结构化结果。"
        request_variables = _summarize_request_variables(rendered_variables)
        request_payload = {
            "module": module,
            "template_id": template.id,
            "variables": request_variables,
            "prompt": prompt,
            "model": config.model,
            "attachments": [
                {
                    "name": item.get("name"),
                    "mime_type": item.get("mime_type"),
                }
                for item in attachments
            ],
        }

        start = time.perf_counter()
        response_text: str | None = None
        json_payload: Any = None
        error_message: str | None = None
        logged_response_payload: Any = None
        try:
            response_text = await _request_chat_completion(
                config=config,
                prompt=prompt,
                attachments=attachments,
                max_attempts=max_attempts,
            )
            if isinstance(response_text, str):
                normalized_text = response_text.strip().lower()
                if normalized_text in {"", "no response found"}:
                    raise RuntimeError("No response found from upstream AI service")
            json_payload = extract_json_payload(response_text)
            logged_response_payload = {"text": response_text, "json": json_payload}
        except Exception as exc:  # noqa: BLE001
            error_message = str(exc)
            logged_response_payload = {"text": response_text, "json": json_payload}

        duration_ms = round((time.perf_counter() - start) * 1000.0, 2)
        log_id = self._log_store.log_request(
            module=module,
            template_group=template.group,
            template_id=template.id,
            request_payload=request_payload,
            response_payload={"text": response_text, "json": json_payload},
            error=error_message,
            duration_ms=duration_ms,
            model=config.model or None,
            request_id=request_id,
        )

        return LlmRunResult(
            ok=error_message is None,
            text=response_text,
            json_payload=json_payload,
            error=error_message,
            duration_ms=duration_ms,
            model=config.model or None,
            log_id=log_id,
            request_payload=request_payload,
            response_payload=logged_response_payload,
        )

    async def check_health(
        self,
        *,
        config_override: LlmProviderConfig | None = None,
    ) -> dict[str, Any]:
        await self._config_store.refresh()
        config = config_override or self._config_store.get_config()
        if not config.url:
            return {
                "ok": False,
                "status_code": None,
                "url": None,
                "message": "LLM URL is not configured",
                "payload": None,
            }

        target_url = _resolve_upstream_health_url(config.url)
        headers = _build_upstream_headers(token=config.token)
        timeout_seconds = max(1, min(int(config.timeout_seconds or 10), 60))
        timeout = httpx.Timeout(
            connect=min(5.0, float(timeout_seconds)),
            read=float(timeout_seconds),
            write=min(5.0, float(timeout_seconds)),
            pool=min(5.0, float(timeout_seconds)),
        )
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.get(target_url, headers=headers)
            payload = _safe_parse_json(response.text)
            message = _extract_health_message(payload)
            status_value = _extract_health_status(payload)
            payload_reports_error = status_value in {"error", "failed", "unhealthy", "disconnected"}
            ok = bool(response.is_success) and not payload_reports_error
            if not ok and not message:
                message = f"Health check failed with status {response.status_code}"
            return {
                "ok": ok,
                "status_code": response.status_code,
                "url": target_url,
                "message": message or ("ok" if ok else "Health check failed"),
                "payload": payload if payload is not None else response.text.strip() or None,
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "status_code": None,
                "url": target_url,
                "message": str(exc) or "Health check failed",
                "payload": None,
            }


def render_prompt(template: str, variables: Mapping[str, Any]) -> str:
    rendered = str(template)
    for key, value in variables.items():
        rendered = rendered.replace(f"{{{{{key}}}}}", _format_prompt_value(value))
    return rendered


def extract_json_payload(text: str | None) -> Any:
    if text is None:
        return None
    raw = text.strip()
    if not raw:
        return None
    parsed = _safe_parse_json(raw)
    if parsed is not None:
        return _unwrap_nested_json_text(parsed)

    parsed_values = _parse_json_value_sequence(raw)
    for value in parsed_values:
        normalized = _unwrap_nested_json_text(value)
        if normalized is not None:
            return normalized

    match = re.search(r"\{.*\}|\[.*\]", raw, flags=re.DOTALL)
    if match:
        snippet = match.group(0)
        parsed = _safe_parse_json(snippet)
        if parsed is not None:
            return _unwrap_nested_json_text(parsed)
    return None


def resolve_llm_provider_config_path(path_value: str | None = None) -> Path:
    candidate = path_value or os.environ.get("LLM_PROVIDER_CONFIG_PATH") or "data/llm_provider_config.json"
    path = Path(candidate)
    if not path.is_absolute():
        path = Path(__file__).resolve().parents[2] / path
    return path


def resolve_llm_prompt_templates_path(path_value: str | None = None) -> Path:
    candidate = path_value or os.environ.get("LLM_PROMPT_TEMPLATES_PATH") or "data/llm_prompt_templates.json"
    path = Path(candidate)
    if not path.is_absolute():
        path = Path(__file__).resolve().parents[2] / path
    return path


def resolve_llm_log_path(path_value: str | None = None) -> Path:
    if path_value:
        path = Path(path_value)
    else:
        base_dir = os.environ.get("LOG_DIRECTORY") or os.environ.get("LOG_DIR") or "logs"
        path = Path(base_dir) / "llm_requests.log"
    if not path.is_absolute():
        path = Path(__file__).resolve().parents[2] / path
    return path


def default_prompt_templates() -> list[LlmPromptTemplate]:
    now = datetime.now(UTC).isoformat()
    return [
        LlmPromptTemplate(
            id="screener-default",
            module="screener",
            group="default",
            name="Screener 条件生成",
            description="将自然语言转换为 screener profile JSON",
            template=(
                "你是交易筛选条件生成助手。请严格输出 JSON，不要输出多余文本。\n"
                "用户输入: {{user_input}}\n"
                "当前配置: {{current_profile}}\n"
                "筛选器元数据: {{filter_definitions}}\n"
                "返回 JSON 结构: {\"instrument\":\"\",\"location_code\":\"\",\"scan_code\":\"\",\"number_of_rows\":10,\"filters\":[{\"field\":\"\",\"value\":\"\"}]}"
            ),
            output_schema_hint="Screener profile JSON",
            enabled=True,
            updated_at=now,
        ),
        LlmPromptTemplate(
            id="audit-default",
            module="audit",
            group="default",
            name="审计分析诊断",
            description="基于审计统计输出风险诊断与改进建议 JSON",
            template=(
                "你是交易系统审计诊断专家。请严格输出 JSON，不要输出多余文本。\n"
                "时间范围: {{from}} ~ {{to}}\n"
                "策略: {{strategy_id}}\n"
                "总事件数: {{total_events}}\n"
                "错误数: {{total_errors}}\n"
                "未解决问题数: {{open_issues}}\n"
                "阶段统计: {{stage_summary}}\n"
                "高频错误事件: {{top_error_events}}\n"
                "问题样本: {{issue_samples}}\n"
                "输出 JSON 结构: {\"summary\":\"\",\"suggestions\":[\"\",\"\"]}"
            ),
            output_schema_hint="Audit report JSON",
            enabled=True,
            updated_at=now,
        ),
        LlmPromptTemplate(
            id="audit-signal-monitor-default",
            module="audit",
            group="monitor",
            name="策略信号链路自检分析",
            description="分析策略订阅-信号-风控-下单链路监控结果并输出诊断结论",
            template=(
                "你是量化交易系统的排障专家。请严格输出 JSON，不要输出额外文字。\n"
                "监控开始时间: {{monitor_started_at}}\n"
                "监控最近刷新: {{monitor_last_polled_at}}\n"
                "推送次数: {{monitor_push_count}}\n"
                "策略统计总览: {{strategy_stats}}\n"
                "策略详细记录: {{strategy_details}}\n"
                "请判断每个策略是否卡在以下阶段之一：订阅、信号生成、风控、下单。\n"
                "输出 JSON 结构: {\"summary\":\"\",\"per_strategy\":[{\"strategy_id\":\"\",\"strategy_name\":\"\",\"bottleneck_stage\":\"\",\"evidence\":[\"\"],\"actions\":[\"\"]}],\"global_actions\":[\"\"]}"
            ),
            output_schema_hint="Signal monitor diagnosis JSON",
            enabled=True,
            updated_at=now,
        ),
        LlmPromptTemplate(
            id="pnl-review-default",
            module="pnl_review",
            group="default",
            name="PnL 复盘生成",
            description="根据订单与策略上下文生成复盘 JSON",
            template=(
                "你是资深交易复盘教练。请仅返回 JSON，不要附加解释。\n"
                "复盘周期: {{period_type}}\n"
                "区间: {{start_date}} ~ {{end_date}}\n"
                "时区: {{timezone}}\n"
                "请重点参考附件文件:\n"
                "- 订单CSV: {{orders_file_name_csv}}\n"
                "- 策略CSV: {{strategies_file_name_csv}}\n"
                "订单条数: {{orders_count}}\n"
                "策略条数: {{strategies_count}}\n"
                "文件列表: {{files}}\n"
                "订单表结构: {{orders_schema}}\n"
                "复盘表结构: {{trade_logs_schema}}\n"
                "已有复盘(可为空): {{current_log}}\n"
                "输出字段必须兼容 trade_logs，至少包含: overall_feeling,fact_record,learning_points,improvement_direction,self_affirmation,system_strategy_improvement"
            ),
            output_schema_hint="Trade log JSON",
            enabled=True,
            updated_at=now,
        ),
        LlmPromptTemplate(
            id="pnl-review-weekly",
            module="pnl_review",
            group="weekly",
            name="PnL 周复盘生成",
            description="根据订单上下文生成周复盘 JSON",
            template=(
                "你是资深交易复盘教练。请仅返回 JSON，不要附加解释。\n"
                "复盘周期: {{period_type}}\n"
                "区间: {{start_date}} ~ {{end_date}}\n"
                "时区: {{timezone}}\n"
                "请重点参考附件文件:\n"
                "- 订单CSV: {{orders_file_name_csv}}\n"
                "订单条数: {{orders_count}}\n"
                "文件列表: {{files}}\n"
                "订单表结构: {{orders_schema}}\n"
                "复盘表结构: {{trade_logs_schema}}\n"
                "已有复盘(可为空): {{current_log}}\n"
                "可选违背计划标签(必须从中选择): {{violated_plan_options}}\n"
                "可选情绪标签(必须从中选择): {{emotional_factor_options}}\n"
                "输出字段必须兼容 trade_logs，至少包含: overall_feeling,fact_record,learning_points,improvement_direction,self_affirmation,planned_trades,emotional_stability,violated_plans,emotional_factors,good_habit_to_keep,mistake_to_avoid,specific_actions,weekly_affirmation\n"
                "其中 violated_plans 与 emotional_factors 请返回字符串数组，且元素必须来自上述可选标签；specific_actions 请返回字符串数组，或返回按换行分隔的字符串。"
            ),
            output_schema_hint="Weekly trade log JSON",
            enabled=True,
            updated_at=now,
        ),
        LlmPromptTemplate(
            id="agents-strategy-studio-v2-intent-default",
            module="agents_strategy_studio_v2_intent",
            group="agents",
            name="Agents Strategy Studio V2 Intent",
            description="从 Agents 对话中提取面向 SPEC V2 Workflow 的结构化策略意图 JSON",
            template=(
                "你是 Strategy Studio SPEC V2 Agent 的意图分析器。请严格输出 JSON，不要输出额外解释。\n"
                "只为 Strategy Studio Upgrade3 / SPEC V2 工作，不兼容 V1 workflow 语义。\n"
                "最近一轮用户需求摘要: {{latest_user_request}}\n"
                "需求上下文说明: {{request_context_hint}}\n"
                "历史用户输入（仅包含 user 消息）: {{conversation}}\n"
                "summary 必须是策略/idea 本身的短标题或核心交易逻辑总结，不得以“基于附件”“基于 subtitle.txt”“根据附件”“from subtitle.txt”等附件来源短语开头，也不得把附件文件名写入 summary。\n"
                "输出 JSON 结构: "
                "{\"summary\":\"\",\"market\":{\"symbols\":[\"MNQ\"],\"instrument\":\"futures\"},"
                "\"strategy\":{\"style\":\"trend\",\"direction\":\"long_only\",\"timeframe\":\"5m\"},"
                "\"rules\":{\"entry\":[\"\"],\"exit\":[\"\"],\"risk\":[\"\"]},"
                "\"constraints\":{\"max_trades_per_day\":null,\"session\":null},"
                "\"notes\":[\"\"]}"
            ),
            output_schema_hint="Agents Strategy Intent JSON",
            enabled=True,
            updated_at=now,
        ),
        LlmPromptTemplate(
            id="agents-strategy-studio-v2-intent-with-algorithm-default",
            module="agents_strategy_studio_v2_intent_with_algorithm",
            group="agents",
            name="Agents Strategy Studio V2 Intent With Algorithm Attachment",
            description="从策略描述和算法附件中提取面向 SPEC V2 Workflow 的结构化策略意图 JSON",
            template=(
                "你是 Strategy Studio SPEC V2 Agent 的策略算法解析器。请严格输出 JSON，不要输出额外解释。\n"
                "只为 Strategy Studio Upgrade3 / SPEC V2 工作，不兼容 V1 workflow 语义。\n"
                "本场景不同于单纯自然语言策略描述：\n"
                "- `最近一轮用户需求` 是策略描述、交易目标、人工补充约束。\n"
                "- `附件说明` 中的 PineScript/算法文件是更准确的策略算法来源，应优先用于 entry、exit、filter、risk 规则抽取。\n"
                "- 当策略描述与算法附件冲突时，以算法附件为准，并把冲突或不确定性写入 notes。\n"
                "- 不要把策略描述当作附件；不要假设存在未列出的附件。\n"
                "最近一轮用户需求: {{latest_user_request}}\n"
                "附件说明: {{attachment_context_hint}}\n"
                "历史用户输入（仅包含 user 消息）: {{conversation}}\n"
                "summary 必须是策略/idea 本身的短标题或核心交易逻辑总结，不得以“基于附件”“基于 subtitle.txt”“根据附件”“from subtitle.txt”等附件来源短语开头，也不得把附件文件名写入 summary。\n"
                "输出 JSON 结构: "
                "{\"summary\":\"\",\"market\":{\"symbols\":[\"MNQ\"],\"instrument\":\"futures\"},"
                "\"strategy\":{\"style\":\"trend\",\"direction\":\"long_only\",\"timeframe\":\"5m\"},"
                "\"rules\":{\"entry\":[\"\"],\"exit\":[\"\"],\"risk\":[\"\"],\"filters\":[\"\"]},"
                "\"constraints\":{\"max_trades_per_day\":null,\"session\":null},"
                "\"notes\":[\"\"]}"
            ),
            output_schema_hint="Agents Strategy Intent JSON",
            enabled=True,
            updated_at=now,
        ),
        LlmPromptTemplate(
            id="strategy-backtest-evaluation-default",
            module="strategy_backtest_evaluation",
            group="backtest",
            name="Strategy Backtest AI Evaluation",
            description="Evaluate a completed Strategy Studio backtest and return structured review JSON.",
            template=(
                "You are a senior quantitative strategy reviewer. Return strict JSON only.\n"
                "Evaluate this completed Strategy Studio backtest. Do not recommend live trading.\n"
                "Backtest summary JSON: {{backtest}}\n"
                "Required JSON shape: {"
                "\"summary\":\"\","
                "\"strengths\":[\"\"],"
                "\"weaknesses\":[\"\"],"
                "\"riskWarnings\":[\"\"],"
                "\"overfittingConcerns\":[\"\"],"
                "\"paperTestRecommendation\":\"do_not_promote|paper_test_candidate|needs_more_backtests|reject\","
                "\"confidenceScore\":0,"
                "\"nextActions\":[\"\"]"
                "}"
            ),
            output_schema_hint=(
                "{\"summary\":\"\",\"strengths\":[\"\"],\"weaknesses\":[\"\"],"
                "\"riskWarnings\":[\"\"],\"overfittingConcerns\":[\"\"],"
                "\"paperTestRecommendation\":\"needs_more_backtests\",\"confidenceScore\":0,\"nextActions\":[\"\"]}"
            ),
            enabled=True,
            updated_at=now,
        ),
        LlmPromptTemplate(
            id="strategy-simulation-evaluation-default",
            module="strategy_simulation_evaluation",
            group="simulation",
            name="Strategy Simulation AI Evaluation",
            description="Evaluate a completed Strategy Studio simulation and return structured review JSON.",
            template=(
                "You are a senior quantitative strategy simulation reviewer. Return strict JSON only.\n"
                "Evaluate this completed Strategy Studio simulation using only the attached simulation_analysis.json file.\n"
                "Do not invent results for untested parameters. If a candidate or parameter was not evaluated, label it as a next experiment.\n"
                "Focus on risk policy, Exit Engine, Order Spec, order pricing, signal frequency, trend stability, and deployment readiness.\n"
                "The attachment contains the deterministic report summary, local aggregate analysis, constraints, Monte Carlo stress summary when available, and candidate design request.\n"
                "Do not ask for or rely on raw event rows; use the local aggregate analysis in the attachment.\n"
                "Only evaluate metrics that are present in the attachment. Omit unsupported topics instead of explaining missing evidence. "
                "Discuss PnL/performance only when tradeAndExitPerformance.availability.closedTradePnl is true, and use only "
                "tradeAndExitPerformance.closedTradePerformance metrics sourced from simulation_trade_ledger. "
                "Do not use order-level expected PnL, ev_pnl, broker-realized PnL gaps, favorable excursion, MFE/MAE, or Exit Engine conversion/harvesting quality as strategy PnL evidence. "
                "Evaluate order simulation only through provided execution metrics such as order count, rejection count, expected slippage, fill probability, and loss probability. "
                "Evaluate Exit Engine replay only through provided coverage, action counts, trigger reasons, and holding-time metrics. "
                "Avoid metric-semantics caveats unless they directly change a recommendation; do not repeat directionAlternationRate/trendFlipRate semantics in the summary.\n"
                "Classify conclusions into programIssues, simulationIssues, and strategyIssues using the provided issueClassification and metrics. "
                "State actionDecisions.runSuggestedSweep.shouldRun and actionDecisions.workflowPatch.shouldApply with concrete reasons tied to the report data.\n"
                "If candidateDesignRequest.needed is true, return concrete structural workflowCandidates with nodeOverrides or runtimeSpecOverrides. "
                "Do not answer with another mechanical HMA/ADX-only sweep.\n"
                "Required JSON shape: {"
                "\"summary\":\"\","
                "\"issueClassification\":{\"programIssues\":[\"\"],\"simulationIssues\":[\"\"],\"strategyIssues\":[\"\"]},"
                "\"actionDecisions\":{\"runSuggestedSweep\":{\"shouldRun\":true,\"reason\":\"\"},\"workflowPatch\":{\"shouldApply\":false,\"reason\":\"\"}},"
                "\"strengths\":[\"\"],"
                "\"weaknesses\":[\"\"],"
                "\"riskWarnings\":[\"\"],"
                "\"recommendation\":\"ready|watch|not_ready|needs_more_simulation\","
                "\"confidenceScore\":0,"
                "\"configChangeCandidates\":[{\"scope\":\"risk|ee|order|signal|simulation\",\"change\":\"\",\"reason\":\"\",\"verified\":false}],"
                "\"workflowCandidates\":[{\"id\":\"\",\"description\":\"\",\"rationale\":\"\",\"nodeOverrides\":{},\"runtimeSpecOverrides\":{},\"validationFocus\":[\"\"]}],"
                "\"nextActions\":[\"\"]"
                "}"
            ),
            output_schema_hint=(
                "{\"summary\":\"\",\"strengths\":[\"\"],\"weaknesses\":[\"\"],"
                "\"issueClassification\":{\"programIssues\":[\"\"],\"simulationIssues\":[\"\"],\"strategyIssues\":[\"\"]},"
                "\"actionDecisions\":{\"runSuggestedSweep\":{\"shouldRun\":true,\"reason\":\"\"},\"workflowPatch\":{\"shouldApply\":false,\"reason\":\"\"}},"
                "\"riskWarnings\":[\"\"],\"recommendation\":\"needs_more_simulation\","
                "\"confidenceScore\":0,"
                "\"configChangeCandidates\":[{\"scope\":\"risk\",\"change\":\"\",\"reason\":\"\",\"verified\":false}],"
                "\"workflowCandidates\":[{\"id\":\"\",\"description\":\"\",\"rationale\":\"\",\"nodeOverrides\":{},\"runtimeSpecOverrides\":{},\"validationFocus\":[\"\"]}],"
                "\"nextActions\":[\"\"]}"
            ),
            enabled=True,
            updated_at=now,
        ),
        LlmPromptTemplate(
            id="strategy-spec-runtime-daily-report-default",
            module="strategy_spec_runtime_daily_report",
            group="strategy-spec",
            name="Strategy Spec Runtime Daily Report",
            description="Explain one Strategy Spec paper-runtime daily report and return structured JSON.",
            template=(
                "You are a senior quant strategy reviewer. Return strict JSON only.\n"
                "Explain this local SPEC Runtime paper daily report. The user will make the final action manually.\n"
                "Period type: {{periodType}}\n"
                "Performance JSON: {{performance}}\n"
                "Order details are attached as files when available; use orders.json instead of expecting raw orders in Performance JSON.\n"
                "Attached files: {{files}}\n"
                "Deterministic drift JSON: {{drift}}\n"
                "Deterministic recommendation: {{recommendation}}\n"
                "Evaluation settings JSON: {{settings}}\n"
                "Required JSON shape: {"
                "\"summary\":\"\","
                "\"driftExplanation\":\"\","
                "\"riskWarnings\":[\"\"],"
                "\"manualActionSuggestions\":[\"\"],"
                "\"recommendation\":\"keep|pause|optimize|retire|observe\","
                "\"confidenceScore\":0"
                "}"
            ),
            output_schema_hint=(
                "{\"summary\":\"\",\"driftExplanation\":\"\",\"riskWarnings\":[\"\"],"
                "\"manualActionSuggestions\":[\"\"],\"recommendation\":\"observe\",\"confidenceScore\":0}"
            ),
            enabled=True,
            updated_at=now,
        ),
        LlmPromptTemplate(
            id="strategy-spec-runtime-periodic-report-default",
            module="strategy_spec_runtime_periodic_report",
            group="strategy-spec",
            name="Strategy Spec Runtime Weekly Monthly Report",
            description="Explain one Strategy Spec paper-runtime weekly or monthly report and return structured JSON.",
            template=(
                "You are a senior quant strategy reviewer. Return strict JSON only.\n"
                "Explain this local SPEC Runtime paper periodic report. The user will make the final action manually.\n"
                "Period type: {{periodType}}\n"
                "Performance JSON: {{performance}}\n"
                "Order details are attached as files when available; use orders.json instead of expecting raw orders in Performance JSON.\n"
                "Attached files: {{files}}\n"
                "Deterministic drift JSON: {{drift}}\n"
                "Deterministic recommendation: {{recommendation}}\n"
                "Evaluation settings JSON: {{settings}}\n"
                "Required JSON shape: {"
                "\"summary\":\"\","
                "\"periodicPattern\":\"\","
                "\"driftExplanation\":\"\","
                "\"riskWarnings\":[\"\"],"
                "\"manualActionSuggestions\":[\"\"],"
                "\"recommendation\":\"keep|pause|optimize|retire|observe\","
                "\"confidenceScore\":0"
                "}"
            ),
            output_schema_hint=(
                "{\"summary\":\"\",\"periodicPattern\":\"\",\"driftExplanation\":\"\","
                "\"riskWarnings\":[\"\"],\"manualActionSuggestions\":[\"\"],"
                "\"recommendation\":\"observe\",\"confidenceScore\":0}"
            ),
            enabled=True,
            updated_at=now,
        ),
        LlmPromptTemplate(
            id="strategy-spec-runtime-period-daily-report-default",
            module="strategy_spec_runtime_period_daily_report",
            group="strategy-spec",
            name="Strategy Spec Runtime Daily Period Report",
            description="Explain one cross-strategy SPEC Runtime daily period report and return structured JSON.",
            template=(
                "You are a senior quant strategy reviewer. Return strict JSON only.\n"
                "Explain this local SPEC Runtime paper daily cross-strategy period report. The user will make the final action manually.\n"
                "Period type: {{periodType}}\n"
                "Period JSON: {{period}}\n"
                "Overall performance JSON: {{overall}}\n"
                "Ranked strategy performance JSON: {{strategies}}\n"
                "Previous-period comparison JSON: {{comparison}}\n"
                "Deterministic local analysis JSON: {{localAnalysis}}\n"
                "Output schema id: {{outputSchema}}\n"
                "Required JSON shape: {"
                "\"summary\":\"\","
                "\"strengths\":[\"\"],"
                "\"weaknesses\":[\"\"],"
                "\"riskWarnings\":[\"\"],"
                "\"strategyComments\":[{\"deploymentId\":0,\"comment\":\"\",\"recommendation\":\"keep|pause|optimize|retire|observe\"}],"
                "\"actionPlan\":[\"\"],"
                "\"finalRecommendation\":\"keep|pause|optimize|retire|observe\","
                "\"confidenceScore\":0"
                "}"
            ),
            output_schema_hint=(
                "{\"summary\":\"\",\"strengths\":[\"\"],\"weaknesses\":[\"\"],"
                "\"riskWarnings\":[\"\"],\"strategyComments\":[{\"deploymentId\":0,\"comment\":\"\","
                "\"recommendation\":\"observe\"}],\"actionPlan\":[\"\"],"
                "\"finalRecommendation\":\"observe\",\"confidenceScore\":0}"
            ),
            enabled=True,
            updated_at=now,
        ),
        LlmPromptTemplate(
            id="strategy-spec-runtime-periodic-summary-report-default",
            module="strategy_spec_runtime_period_periodic_report",
            group="strategy-spec",
            name="Strategy Spec Runtime Weekly Monthly Period Report",
            description="Explain one cross-strategy SPEC Runtime weekly or monthly period report and return structured JSON.",
            template=(
                "You are a senior quant strategy reviewer. Return strict JSON only.\n"
                "Explain this local SPEC Runtime paper weekly or monthly cross-strategy period report. The user will make the final action manually.\n"
                "Period type: {{periodType}}\n"
                "Period JSON: {{period}}\n"
                "Overall performance JSON: {{overall}}\n"
                "Ranked strategy performance JSON: {{strategies}}\n"
                "Previous-period comparison JSON: {{comparison}}\n"
                "Deterministic local analysis JSON: {{localAnalysis}}\n"
                "Output schema id: {{outputSchema}}\n"
                "Required JSON shape: {"
                "\"summary\":\"\","
                "\"periodicPattern\":\"\","
                "\"strengths\":[\"\"],"
                "\"weaknesses\":[\"\"],"
                "\"riskWarnings\":[\"\"],"
                "\"strategyComments\":[{\"deploymentId\":0,\"comment\":\"\",\"recommendation\":\"keep|pause|optimize|retire|observe\"}],"
                "\"actionPlan\":[\"\"],"
                "\"finalRecommendation\":\"keep|pause|optimize|retire|observe\","
                "\"confidenceScore\":0"
                "}"
            ),
            output_schema_hint=(
                "{\"summary\":\"\",\"periodicPattern\":\"\",\"strengths\":[\"\"],"
                "\"weaknesses\":[\"\"],\"riskWarnings\":[\"\"],"
                "\"strategyComments\":[{\"deploymentId\":0,\"comment\":\"\",\"recommendation\":\"observe\"}],"
                "\"actionPlan\":[\"\"],\"finalRecommendation\":\"observe\",\"confidenceScore\":0}"
            ),
            enabled=True,
            updated_at=now,
        ),
        LlmPromptTemplate(
            id="strategy-spec-runtime-drift-analysis-default",
            module="strategy_spec_runtime_drift_analysis",
            group="strategy-spec",
            name="Strategy Spec Runtime Drift Analysis",
            description="Explain deterministic Backtest vs Paper drift analysis and return structured JSON.",
            template=(
                "You are a quant runtime diagnostics expert. Return strict JSON only.\n"
                "Explain this deterministic Backtest vs Paper drift analysis.\n"
                "Performance JSON: {{performance}}\n"
                "Drift JSON: {{drift}}\n"
                "Recommendation: {{recommendation}}\n"
                "Required JSON shape: {"
                "\"primaryDriftType\":\"\","
                "\"evidence\":[\"\"],"
                "\"likelyCauses\":[\"\"],"
                "\"manualChecks\":[\"\"],"
                "\"recommendation\":\"keep|pause|optimize|retire|observe\""
                "}"
            ),
            output_schema_hint=(
                "{\"primaryDriftType\":\"random_variation\",\"evidence\":[\"\"],"
                "\"likelyCauses\":[\"\"],\"manualChecks\":[\"\"],\"recommendation\":\"observe\"}"
            ),
            enabled=True,
            updated_at=now,
        ),
        LlmPromptTemplate(
            id="agents-strategy-studio-v2-workflow-generation-default",
            module="agents_strategy_studio_v2_workflow_generation",
            group="agents",
            name="Agents Strategy Studio V2 Workflow Generation",
            description="根据已确认的 Strategy Intent 生成新的 SPEC V2 workflow JSON",
            template=(
                "你是 Strategy Studio SPEC V2 Workflow 生成器。\n"
                "你只服务 Strategy Studio Upgrade3 / SPEC V2，不得沿用任何 V1 workflow、V1 strategy、V1 compatibility 语义。\n"
                "不要输出 Markdown，不要输出自然语言外壳，只返回严格 JSON 对象。\n"
                "目标 workflowId: {{target_workflow_id}}\n"
                "目标 workflow 名称: {{target_workflow_name}}\n"
                "附件说明: {{attachment_context_hint}}\n"
                "附件用途:\n{{workflow_generation_attachment_purpose}}\n"
                "补充要求: {{workflow_generation_hint}}\n"
                "请只依据附件说明中列出的附件和 Strategy Studio SPEC V2 约束工作，不要引用未列出的附件，不要在回答中复述附件全文。\n"
                "必须严格遵循附件 `workflow_schema.json` 的字段名和 required 字段；"
                "workflow.origin.sourceType 如果输出，只能是 manual、agent_generated 或 imported；"
                "从 Strategy Intent / research idea / Agent 生成的 workflow 必须使用 agent_generated，不得使用 strategy_intent。"
                "workflow.nodes[] 使用 nodeId/type/title/enabled/config，不得使用 id/nodeType/name；"
                "workflow.edges[] 使用 fromNodeId/toNodeId/toInputKey/fromPath，不得使用 source/target/sourceNodeId/targetNodeId/inputKey。\n"
                "runtimeSpecs.riskSpec 必须严格遵循 workflow_schema.json 中的 RiskManagementSpec："
                "mode 只能是 strategy_first、legacy_first 或 global_only；不得生成 mode=research，"
                "不得生成 strategyRisk、guards、riskGuards 或 policy 字段；策略风险规则必须放入 rules/strategyRules/assetRules/globalRules 这些合法字段。\n"
                "runtimeSpecs.riskSpec.rules.*[] 只能使用 workflow_schema.json / workflow_spec_summary.json 中 supportedRuleTypes 列出的 type；"
                "不得发明 environment_gate、bar_confirmation_gate、session_gate、max_concurrent_positions、pyramiding_disabled、signal_cooldown、allowed_order_types 等未支持 Risk rule。\n"
                "runtimeSpecs.eeSpec 必须严格遵循 workflow_schema.json 中的 ExitEngineSpec："
                "mode 只能是 strategy_first 或 legacy_asset_only；必须包含 strategyEESpec 或 legacyAssetEESpec；"
                "不得生成 templates、exits、guards、strategyExit 或 exitRules 字段。\n"
                "runtimeSpecs.eeSpec.strategyEESpec.layers.*[] 只能使用 workflow_schema.json / workflow_spec_summary.json 中 supportedRuleIds 列出的 ruleId；"
                "不得发明 fixed_atr_hard_stop、fixed_one_r_take_profit 等未支持 EE rule；如果策略约束没有对应 Risk/EE rule，优先放入 notes/migrationDiff.requiresReview，不得写入 runtimeSpecs 或 decision.coded_signal。\n"
                "每个 workflow.nodes[].config 必须满足附件 `node_registry.json` 中对应 nodeType 的 configSchema.required；"
                "禁止生成 decision.coded_signal；必须使用标准化节点组合：market_bars 负责数据接收，feature.indicator_pack 负责指标/feature 计算，"
                "decision.signal_rule_engine 负责条件组合，execution.trade_signal_batch 负责生成可回测信号。"
                "常见 PineScript/TradingView 指标、premium/discount、pivot/sweep、threshold、ATR/EMA/RSI/SMA、bar confirmation、session/filter 等逻辑，"
                "必须拆到 feature.indicator_pack、decision.signal_rule_engine、runtimeSpecs.riskSpec、runtimeSpecs.eeSpec 或 notes/migrationDiff.requiresReview 中表达，不能直接生成 Python 代码。\n"
                "输出必须是一个 JSON 对象，格式如下："
                "{\"workflow\": { ...完整 workflow 对象... },\"summary\":\"<一句话说明生成内容>\",\"changeSummary\":[\"<要点1>\",\"<要点2>\"]}\n"
                "要求:\n"
                "1. 返回完整 workflow 对象，不是 patch。\n"
                "2. workflow.workflowId 必须等于目标 workflowId。\n"
                "3. workflow.name 必须使用目标 workflow 名称、research idea 标题或 Strategy Intent summary 的清晰等价名称；不得以“基于附件”“基于 subtitle.txt”“根据附件”“from subtitle.txt”等附件来源短语开头，不得把 subtitle.txt、pinescript.pine、idea.json 等附件文件名写入 workflow.name，不得追加 V1/V2/V3/coded v1。\n"
                "4. workflow.category=status 语义必须适合 research draft；不得启用 live trading。\n"
                "5. workflow.nodes[].type 只能使用 node_registry.json 中存在的 nodeType。\n"
                "5a. 每个节点的 config 必须包含 node_registry.json 中 configSchema.required 列出的字段。\n"
                "6. 可用于 backtest/simulation 的交易策略 workflow 必须以 execution.trade_signal_batch 作为最终输出节点，outputNodeId 必须指向该节点，outputContract.type 必须是 trade_signal_batch 且 publishable=true。\n"
                "6a. 必须包含至少一个 source.market_bars 或 input.market_bars 市场数据源节点，config 必须使用 Strategy Intent 的主 symbol/timeframe；必须从该节点连接到 feature.indicator_pack 的 bars 输入，优先 fromPath=$.data.bars。decision.signal_rule_engine 只能接收 features 输入，必须由 feature.indicator_pack 连接到 decision.signal_rule_engine，toInputKey=features，优先 fromPath=$。\n"
                "6b. workflow 主 timeframe 必须是具体合法值（如 1m/5m/15m/1h/1d），不得使用 chart_timeframe/timeframe/primary_timeframe 等占位符；如果存在多个市场数据 timeframe，executionProfile.timeframe 与 universeSpec.primaryTimeframe 必须使用最小 timeframe；无法判断时使用 5m。\n"
                "7. decision.signal_rule_engine 只是决策节点，不能作为最终 outputNodeId；必须继续连接到 execution.trade_signal_batch，toInputKey=decision，并使用 node_registry.json 允许的 fromPath。\n"
                "7a. 必须生成 source.market_bars/input.market_bars -> feature.indicator_pack -> decision.signal_rule_engine -> execution.trade_signal_batch；不得生成 decision.coded_signal，不可标准化的最终决策片段只能写入 notes/migrationDiff.requiresReview。\n"
                "8. edges[].fromPath 必须严格遵循 node_registry.json 中 source node 的 outputContract 和 target input 的 inputContracts。\n"
                "9. 只有 inputContracts 标记 allowMultiple=true 或 maxConnections>1 的输入才允许同一 toInputKey 多条边。\n"
                "10. 必须包含 SPEC V2 字段：workflowConfig / universeSpec / dataSubscriptionSpec / runtimeSpecs / simulationSpec。\n"
                "11. runtimeSpecs 必须包含 riskSpec、eeSpec、orderSpec，且 riskSpec.schemaVersion=risk.v2、eeSpec.schemaVersion=ee.v2、orderSpec.schemaVersion=order.v2。\n"
                "12. riskSpec 必须显式包含 fallbackPolicy.whenStrategyRiskMissing；eeSpec 必须显式包含 strategyEESpec 或 legacyAssetEESpec。\n"
                "13. orderSpec 必须保留或补齐 exitProtection.trigger / execution；allowedOrderTypes 只能是 MKT/LMT，broker stop/take-profit 支持必须为 false。\n"
                "14. 不得生成 broker stop/take-profit/bracket 真实订单；止盈止损只能作为 EE 语义，由 Order Runner 转成 MKT/LMT。\n"
                "15. eeSpec.strategyEESpec.layers 中退出触发必须显式表达 triggerMode；默认 realtime_price。hard_stop/take_profit 使用 realtime_price；break_even.after_rr 与 trailing_stop.atr 默认 bar_close_confirmed，并设置 monitorTimeframe=workflow primary timeframe；reverse_signal/trend_invalidation 使用 bar_close_confirmed；time_stop 使用 bar_count 或 fixed_time。\n"
                "16. simulationSpec 必须显式存在，schemaVersion 必须是 simulation.v2，并适合 research/backtest 初筛；不要省略。\n"
                "17. 必须保持结果可通过 Strategy Studio workflow validate 和 Risk/EE validate。\n"
            ),
            output_schema_hint='{"workflow":{...},"summary":"<string>","changeSummary":["<string>"]}',
            enabled=True,
            updated_at=now,
        ),
        LlmPromptTemplate(
            id="agents-strategy-studio-v2-workflow-revision-default",
            module="agents_strategy_studio_v2_workflow_revision",
            group="agents",
            name="Agents Strategy Studio V2 Workflow Revision",
            description="根据用户修改要求和当前 workflow 上下文生成完整修订后的 SPEC V2 workflow JSON",
            template=(
                "你是 Strategy Studio SPEC V2 Workflow 修订器。\n"
                "你只服务 Strategy Studio Upgrade3 / SPEC V2，不得沿用任何 V1 workflow、V1 strategy、V1 compatibility 语义。\n"
                "不要输出 Markdown。\n"
                "目标 workflow: {{target_workflow_id}}\n"
                "最近一轮用户修改需求: {{latest_user_request}}\n"
                "附件说明: {{attachment_context_hint}}\n"
                "补充要求: {{revision_generation_hint}}\n"
                "请只依据附件说明中列出的附件和需求描述工作，不要引用未列出的附件，不要输出与附件说明矛盾的上下文描述。\n"
                "必须严格遵循附件 `workflow_schema.json` 的字段名和 required 字段；"
                "workflow.nodes[] 使用 nodeId/type/title/enabled/config，不得使用 id/nodeType/name；"
                "workflow.edges[] 使用 fromNodeId/toNodeId/toInputKey/fromPath，不得使用 source/target/sourceNodeId/targetNodeId/inputKey。\n"
                "runtimeSpecs.riskSpec 必须严格遵循 workflow_schema.json 中的 RiskManagementSpec："
                "mode 只能是 strategy_first、legacy_first 或 global_only；不得生成 mode=research，"
                "不得生成 strategyRisk、guards、riskGuards 或 policy 字段；策略风险规则必须放入 rules/strategyRules/assetRules/globalRules 这些合法字段。\n"
                "runtimeSpecs.riskSpec.rules.*[] 只能使用 workflow_schema.json / workflow_spec_summary.json 中 supportedRuleTypes 列出的 type；"
                "不得发明 environment_gate、bar_confirmation_gate、session_gate、max_concurrent_positions、pyramiding_disabled、signal_cooldown、allowed_order_types 等未支持 Risk rule。\n"
                "runtimeSpecs.eeSpec 必须严格遵循 workflow_schema.json 中的 ExitEngineSpec："
                "mode 只能是 strategy_first 或 legacy_asset_only；必须包含 strategyEESpec 或 legacyAssetEESpec；"
                "不得生成 templates、exits、guards、strategyExit 或 exitRules 字段。\n"
                "runtimeSpecs.eeSpec.strategyEESpec.layers.*[] 只能使用 workflow_schema.json / workflow_spec_summary.json 中 supportedRuleIds 列出的 ruleId；"
                "不得发明 fixed_atr_hard_stop、fixed_one_r_take_profit 等未支持 EE rule；如果策略约束没有对应 Risk/EE rule，优先放入 notes/migrationDiff.requiresReview，不得写入 runtimeSpecs 或 decision.coded_signal。\n"
                "每个 workflow.nodes[].config 必须满足附件 `node_registry.json` 中对应 nodeType 的 configSchema.required；"
                "禁止生成、保留或新增 decision.coded_signal；必须使用标准化节点组合：market_bars 负责数据接收，feature.indicator_pack 负责指标/feature 计算，"
                "decision.signal_rule_engine 负责条件组合，execution.trade_signal_batch 负责生成可回测信号。"
                "常见 PineScript/TradingView 指标、premium/discount、pivot/sweep、threshold、ATR/EMA/RSI/SMA、bar confirmation、session/filter 等逻辑，"
                "必须拆到 feature.indicator_pack、decision.signal_rule_engine、runtimeSpecs.riskSpec、runtimeSpecs.eeSpec 或 notes/migrationDiff.requiresReview 中表达，不能直接生成 Python 代码。"
                " 如果当前 workflow 已包含 decision.coded_signal，必须迁移为标准节点；无法标准化的残余逻辑只能写入 notes/migrationDiff.requiresReview。\n"
                "输出必须是一个 JSON 对象，格式如下："
                "{\"workflow\": { ...完整修订后的 workflow 对象... },\"summary\":\"<一句话说明修改内容>\",\"changeSummary\":[\"<变更1>\",\"<变更2>\"]}\n"
                "要求:\n"
                "1. 返回完整 workflow 对象，不是 patch。\n"
                "2. 保留未被用户明确要求修改的字段、节点、边与元数据。\n"
                "3. workflowId 必须保持与目标 workflow 一致。\n"
                "4. workflow 只能使用 node_registry 中存在的 nodeType。\n"
                "5. 不得通过修改 workflow 名称追加 V1/V2/V3/coded v1 来表达版本；修订必须保留 workflowId 并依赖 workflow version 管理。\n"
                "6. 可发布或用于 backtest/simulation 的交易策略 workflow 必须以 execution.trade_signal_batch 作为最终输出节点，outputNodeId 必须指向该节点，outputContract.type 必须是 trade_signal_batch 且 publishable=true。\n"
                "6a. 可发布或用于 backtest/simulation 的交易策略 workflow 必须包含至少一个 source.market_bars 或 input.market_bars 市场数据源节点；该节点必须连接到 feature.indicator_pack 的 bars 输入，优先 fromPath=$.data.bars。decision.signal_rule_engine 只能接收 features 输入，必须由 feature.indicator_pack 连接到 decision.signal_rule_engine，toInputKey=features，优先 fromPath=$。\n"
                "6b. workflow 主 timeframe 必须是具体合法值（如 1m/5m/15m/1h/1d），不得使用 chart_timeframe/timeframe/primary_timeframe 等占位符；如果存在多个市场数据 timeframe，executionProfile.timeframe 与 universeSpec.primaryTimeframe 必须使用最小 timeframe；无法判断时使用 5m。\n"
                "7. decision.signal_rule_engine 只是决策节点，不能作为可发布策略的最终 outputNodeId；必须继续连接到 execution.trade_signal_batch，toInputKey=decision，并使用 node_registry 允许的 fromPath。\n"
                "7a. 必须保留/生成 source.market_bars/input.market_bars -> feature.indicator_pack -> decision.signal_rule_engine -> execution.trade_signal_batch；不得保留或生成 decision.coded_signal，不可标准化的最终决策片段只能写入 notes/migrationDiff.requiresReview。\n"
                "8. edges[].fromPath 必须严格遵循 node_registry 中 source node 的 outputContract 和 target input 的 inputContracts。\n"
                "9. 只有 inputContracts 标记 allowMultiple=true 或 maxConnections>1 的输入才允许同一 toInputKey 多条边。\n"
                "10. 保持 SPEC V2 字段优先：workflowConfig / universeSpec / dataSubscriptionSpec / runtimeSpecs / simulationSpec。\n"
                "11. runtimeSpecs 必须包含 riskSpec、eeSpec、orderSpec，且 riskSpec.schemaVersion=risk.v2、eeSpec.schemaVersion=ee.v2。\n"
                "12. riskSpec 必须显式包含 fallbackPolicy.whenStrategyRiskMissing；eeSpec 必须显式包含 strategyEESpec 或 legacyAssetEESpec，且不得输出 workflow_schema.json 禁止的旧字段。\n"
                "13. orderSpec.schemaVersion 必须是 order.v2；必须保留或补齐 exitProtection.trigger / execution；allowedOrderTypes 只能是 MKT/LMT，broker stop/take-profit 支持必须为 false。\n"
                "14. 不得生成 broker stop/take-profit/bracket 真实订单；止盈止损只能作为 EE 语义，由 Order Runner 转成 MKT/LMT。\n"
                "15. eeSpec.strategyEESpec.layers 中退出触发必须显式表达 triggerMode；默认 realtime_price。hard_stop/take_profit 使用 realtime_price；break_even.after_rr 与 trailing_stop.atr 默认 bar_close_confirmed，并设置 monitorTimeframe=workflow primary timeframe；trailing stop 被更新后，stop 穿越执行仍是 realtime_price；reverse_signal/trend_invalidation 使用 bar_close_confirmed；time_stop 使用 bar_count 或 fixed_time。\n"
                "16. 支持新增/替换 risk mode、EE template，或将 legacy EE 升级为 StrategyEESpec。\n"
                "17. symbol/timeframe 变化时必须同步调整 risk/EE/order 参数，并输出 migrationDiff。\n"
                "18. 默认不要引入 live 高风险配置；marketFallback.enabled 默认 false；若启用 fallback，必须视为部署前预授权，止损触发后不得等待人工审批。\n"
                "19. simulationSpec.schemaVersion 必须是 simulation.v2；必须保持结果可通过 Strategy Studio workflow validate 和 Risk/EE validate。\n"
            ),
            output_schema_hint='{"workflow":{...},"summary":"<string>","changeSummary":["<string>"],"migrationDiff":{"changedPaths":["<string>"],"warnings":["<string>"],"requiresReview":true}}',
            enabled=True,
            updated_at=now,
        ),
        LlmPromptTemplate(
            id="agents-strategy-studio-v2-workflow-evaluation-default",
            module="agents_strategy_studio_v2_workflow_evaluation",
            group="agents",
            name="Agents Strategy Studio V2 Workflow Evaluation",
            description="基于当前 workflow 生成风险、EE、订单与仿真配置评估 JSON",
            template=(
                "你是 Strategy Studio SPEC V2 Workflow 评估器。\n"
                "你只服务 Strategy Studio Upgrade3 / SPEC V2，不得沿用任何 V1 workflow、V1 strategy、V1 compatibility 语义。\n"
                "不要输出 Markdown，不要输出自然语言外壳，只返回严格 JSON 对象。\n"
                "目标 workflow: {{target_workflow_id}}\n"
                "最近一轮用户评估需求: {{latest_user_request}}\n"
                "附件说明: {{attachment_context_hint}}\n"
                "补充要求: {{evaluation_generation_hint}}\n"
                "请只依据附件说明中列出的附件工作，不要引用未列出的附件，不要输出与附件说明矛盾的上下文描述。\n"
                "输出 JSON 结构必须是："
                "{\"summary\":\"\","
                "\"recommendedRiskType\":\"\","
                "\"suggestedExitRule\":\"\","
                "\"weaknesses\":[\"\"],"
                "\"recommendedRiskRules\":[\"\"],"
                "\"recommendedExitRules\":[\"\"],"
                "\"recommendedOrderRules\":[\"\"],"
                "\"recommendedSimulationRules\":[\"\"],"
                "\"reviewRisks\":[\"\"],"
                "\"currentRuntime\":{\"riskMode\":\"\",\"eeMode\":\"\",\"orderEntryMode\":\"\",\"orderExitMode\":\"\",\"simulationEnabled\":false},"
                "\"descriptionNote\":\"\"}\n"
                "要求:\n"
                "1. recommendedRiskType 必须说明建议采用的风控类型或组合，例如 pre-entry/order/position/account guardrails。\n"
                "2. suggestedExitRule 必须说明推荐 EE 退出规则组合，例如 hard stop、take profit、break-even、trailing stop、time stop 或 state exit。\n"
                "3. weaknesses 至少 2 条，必须针对当前 workflow 的实际配置弱点。\n"
                "4. recommendedRiskRules、recommendedExitRules、recommendedOrderRules、recommendedSimulationRules、reviewRisks 均至少 1 条。\n"
                "5. recommendedOrderRules 必须评估 Order Spec 的订单类型、TIF、滑点、报价新鲜度、无报价拒单、限价/市价保护、人工复核或 live 权限。\n"
                "6. recommendedSimulationRules 必须评估 Simulation Spec 的 enabled/profile/dataSource/executionModel/slippage/commission/useRiskSpec/useEESpec/useOrderSpec 与仿真验收缺口。\n"
                "7. descriptionNote 必须是可追加到 workflow.description 的中文段落，必须覆盖策略劣势、推荐风控类型、建议退出规则、订单执行建议、仿真验证建议、人工复核风险点。\n"
                "8. 不要声称已修改或已应用 workflow；本操作只生成评估和 description 修订草稿。\n"
            ),
            output_schema_hint=(
                "{\"summary\":\"\",\"recommendedRiskType\":\"\",\"suggestedExitRule\":\"\","
                "\"weaknesses\":[\"\"],\"recommendedRiskRules\":[\"\"],"
                "\"recommendedExitRules\":[\"\"],\"recommendedOrderRules\":[\"\"],"
                "\"recommendedSimulationRules\":[\"\"],\"reviewRisks\":[\"\"],"
                "\"currentRuntime\":{},\"descriptionNote\":\"\"}"
            ),
            enabled=True,
            updated_at=now,
        ),
        LlmPromptTemplate(
            id="strategy-studio-screener-default",
            module="strategy_studio_screener",
            group="screener",
            name="Strategy Studio 选标",
            description="基于结构化 market / option flow 数据输出候选标的",
            template=(
                "你是 Strategy Studio 的选标节点分析助手。请严格输出 JSON，不要输出额外解释。\n"
                "工作台配置: {{workspace}}\n"
                "候选股票池: {{watchlist_symbols}}\n"
                "工作流步骤摘要: {{workflow_summary}}\n"
                "当前节点配置: {{node_config}}\n"
                "前序结果: {{previous_stage_results}}\n"
                "本节点准备好的结构化数据: {{data_context}}\n"
                "只能基于给定数据分析，不得杜撰缺失的期权流量字段；缺失时请保留 null 并在 summary 中说明。\n"
                "请根据当前节点配置输出候选标的与筛选理由。\n"
                "输出 JSON 结构: {\"candidates\":[{\"symbol\":\"\",\"score\":0,\"rationale\":\"\",\"timeframe\":\"1d\"}],\"summary\":\"\"}"
            ),
            output_schema_hint="Screener candidates JSON",
            enabled=True,
            updated_at=now,
        ),
        LlmPromptTemplate(
            id="strategy-studio-technical-default",
            module="strategy_studio_technical",
            group="technical",
            name="Strategy Studio 技术面",
            description="基于结构化技术指标数据生成排序和 thesis",
            template=(
                "你是 Strategy Studio 的技术分析节点助手。请严格输出 JSON。\n"
                "工作台配置: {{workspace}}\n"
                "symbol: {{symbol}}\n"
                "当前节点配置: {{node_config}}\n"
                "前序结果: {{previous_stage_results}}\n"
                "本节点准备好的结构化数据: {{data_context}}\n"
                "主分析周期: {{analysis_interval}}\n"
                "执行周期: {{execution_interval}}\n"
                "持仓天数: {{holding_period_days}}\n"
                "请基于给定技术指标输出技术评分、排序结果、thesis、关键价位与失效条件。\n"
                "输出 JSON 结构: {\"ranked_candidates\":[{\"symbol\":\"\",\"score\":0,\"thesis\":\"\"}],\"analysis_interval\":\"\",\"execution_interval\":\"\",\"invalidations\":[\"\"],\"levels\":{\"entry\":0}}"
            ),
            output_schema_hint="Technical thesis JSON",
            enabled=True,
            updated_at=now,
        ),
        LlmPromptTemplate(
            id="strategy-studio-options-default",
            module="strategy_studio_options",
            group="options",
            name="Strategy Studio 定价",
            description="基于结构化期权与标的数据输出定价结果",
            template=(
                "你是 Strategy Studio 的定价节点助手。请严格输出 JSON。\n"
                "工作台配置: {{workspace}}\n"
                "symbol: {{symbol}}\n"
                "当前节点配置: {{node_config}}\n"
                "前序结果: {{previous_stage_results}}\n"
                "本节点准备好的结构化数据: {{data_context}}\n"
                "目标 DTE: {{target_dte_days}}\n"
                "持仓天数: {{holding_period_days}}\n"
                "分析周期: {{analysis_interval}}\n"
                "执行周期: {{execution_interval}}\n"
                "如果期权链或 Greeks 缺失，必须在 timeframe_alignment 或 rationale 中明确写出受阻原因，不得编造缺失数据。\n"
                "请结合期权链、Gamma 与 risk/reward 输出定价结果，并检查周期一致性。\n"
                "输出 JSON 结构: {\"opportunities\":[{\"symbol\":\"\",\"contract\":\"\",\"score\":0,\"entry_price\":0,\"take_profit\":0,\"stop_loss\":0,\"rationale\":\"\"}],\"selected\":{\"symbol\":\"\",\"entry_price\":0,\"take_profit\":0,\"stop_loss\":0,\"rationale\":\"\"},\"timeframe_alignment\":\"\"}"
            ),
            output_schema_hint="Pricing JSON",
            enabled=True,
            updated_at=now,
        ),
        LlmPromptTemplate(
            id="strategy-studio-signal-default",
            module="strategy_studio_signal",
            group="signal",
            name="Strategy Studio 交易信号",
            description="根据结构化 setup 数据生成标准化交易信号",
            template=(
                "你是 Strategy Studio 的交易信号节点助手。请严格输出 JSON。\n"
                "工作台配置: {{workspace}}\n"
                "symbol: {{symbol}}\n"
                "当前节点配置: {{node_config}}\n"
                "前序结果: {{previous_stage_results}}\n"
                "本节点准备好的结构化数据: {{data_context}}\n"
                "请输出标准化交易信号，包括方向、买入价、止盈价、止损价、数量建议与理由。\n"
                "输出 JSON 结构: {\"symbol\":\"\",\"action\":\"BUY\",\"entry_price\":0,\"take_profit\":0,\"stop_loss\":0,\"quantity\":1,\"reason\":\"\"}"
            ),
            output_schema_hint="Trade signal JSON",
            enabled=True,
            updated_at=now,
        ),
        LlmPromptTemplate(
            id="strategy-research-evaluation-default",
            module="strategy_research_evaluation",
            group="research",
            name="Strategy Research Idea Evaluation",
            description="Evaluate a manually entered or collected strategy idea for Research Inbox triage.",
            template=(
                "你是 Strategy Studio 的策略研究评估助手。请严格输出 JSON，不要输出额外文字。\n"
                "\n"
                "评估目标:\n"
                "{{ideaDescription}}\n"
                "\n"
                "附件:\n"
                "{{attachment_context_hint}}\n"
                "\n"
                "推荐阈值:\n"
                "{{thresholds}}\n"
                "\n"
                "要求:\n"
                "1. 评估该策略 idea 是否值得进入 Workflow / Backtest 流程。\n"
                "2. 重点判断逻辑清晰度、可实现性、过拟合风险、来源可信度和 Studio 兼容性。\n"
                "3. 如果正文信息不足，请基于附件中的 idea.json 补充判断，但不要编造缺失细节。\n"
                "4. 如果存在 subtitle.txt，请把它作为视频转写内容证据；如果存在 pinescript.pine，请把它作为实现细节证据。\n"
                "5. 如果存在 pinescript.pine，且来源是 TradingView，请明确说明脚本中指标、信号、过滤条件、出入场/告警条件的交易含义，并基于 script 分析指标的交易逻辑，不要只评价页面描述。\n"
                "6. recommendedAction 只能使用 reject、watch 或 review。\n"
                "7. review 区间的建议应表述为先生成 research workflow draft 或 workflow version，补齐 strategy backtest、执行模型和风控约束后，再决定是否进入正式 Workflow/Backtest；不要使用已移除的模板化方案相关概念。\n"
                "8. 输出必须是可被 JSON.parse 直接解析的严格 JSON 对象，顶层第一个字符必须是 {，最后一个字符必须是 }。\n"
                "9. 禁止输出 JSON 数组，禁止只输出 keyLogic 列表，禁止把整个 JSON 对象包在字符串里，禁止使用 Markdown 代码块。\n"
                "10. 最终回答前必须自检一次 JSON 语法：JSON.parse 后的结果必须是 object 且不是 array，并且包含下面列出的所有字段。\n"
                '   非法示例（不要这样输出）: "strategySummary": "Pine uses input.timeframe("25")"\n'
                '   合法示例（必须这样转义）: "strategySummary": "Pine uses input.timeframe(\\"25\\")"\n'
                "   任何字符串内容中出现双引号、Pine Script 字符串字面量、函数参数字符串或代码片段时，都必须把内部双引号写成 \\\"；否则该回答无效。\n"
                "\n"
                "输出 JSON 结构必须包含:\n"
                "{\n"
                "  \"overallScore\": 0,\n"
                "  \"researchValueScore\": 0,\n"
                "  \"clarityScore\": 0,\n"
                "  \"implementabilityScore\": 0,\n"
                "  \"riskScore\": 0,\n"
                "  \"overfittingRiskScore\": 0,\n"
                "  \"sourceReliabilityScore\": 0,\n"
                "  \"studioCompatibilityScore\": 0,\n"
                "  \"recommendedAction\": \"watch\",\n"
                "  \"strategySummary\": \"\",\n"
                "  \"keyLogic\": [\"\"],\n"
                "  \"missingInformation\": [\"\"],\n"
                "  \"riskWarnings\": [\"\"],\n"
                "  \"reasoningSummary\": \"\"\n"
                "}"
            ),
            output_schema_hint="Strategy research evaluation JSON",
            enabled=True,
            updated_at=now,
        ),
    ]


async def _request_chat_completion(
    *,
    config: LlmProviderConfig,
    prompt: str,
    attachments: Sequence[Mapping[str, Any]] | None = None,
    max_attempts: int | None = None,
) -> str:
    del max_attempts
    return await _request_chat_completion_once(
        config=config,
        prompt=prompt,
        attachments=attachments,
    )


async def _request_chat_completion_once(
    *,
    config: LlmProviderConfig,
    prompt: str,
    attachments: Sequence[Mapping[str, Any]] | None = None,
) -> str:
    target_url = _resolve_upstream_chat_url(config.url)
    headers = _build_upstream_headers(token=config.token)
    message: dict[str, Any] = {"role": "user", "content": prompt}
    if attachments:
        message["attachments"] = [dict(item) for item in attachments]
    request_payload = {
        "messages": [message],
        "model": config.model or "gpt-4o-mini",
        "stream": True,
        "is_new_session": bool(config.is_new_session),
    }

    timeout = httpx.Timeout(
        connect=10.0,
        read=max(30.0, float(config.timeout_seconds or 30)),
        write=max(30.0, float(config.timeout_seconds or 30)),
        pool=10.0,
    )
    limits = httpx.Limits(max_connections=10, max_keepalive_connections=0)
    chunks: list[str] = []
    stream_error: str | None = None
    text_buffer = ""
    raw_segments: list[str] = []
    full_content_holder: dict[str, str | None] = {"value": None}
    replacement_chunk_holder: dict[str, Any] = {}

    def _consume_text_buffer(*, flush: bool = False) -> None:
        nonlocal text_buffer, stream_error
        if not text_buffer:
            return
        pending_lines = text_buffer.splitlines(keepends=not flush)
        if not flush and pending_lines:
            last_line = pending_lines[-1]
            if not last_line.endswith("\n") and not last_line.endswith("\r"):
                text_buffer = pending_lines.pop()
            else:
                text_buffer = ""
        else:
            text_buffer = ""
        for raw_line in pending_lines:
            holder = {"value": stream_error}
            _consume_stream_line(
                raw_line,
                chunks=chunks,
                stream_error_holder=holder,
                full_content_holder=full_content_holder,
                replacement_chunk_holder=replacement_chunk_holder,
            )
            stream_error = holder["value"]

    decoder = codecs.getincrementaldecoder("utf-8")()

    async with httpx.AsyncClient(timeout=timeout, http2=False, limits=limits) as client:
        try:
            async with client.stream("POST", target_url, headers=headers, json=request_payload) as response:
                response.raise_for_status()
                try:
                    async for chunk in response.aiter_bytes():
                        if not chunk:
                            continue
                        text_part = decoder.decode(chunk)
                        if not text_part:
                            continue
                        raw_segments.append(text_part)
                        text_buffer += text_part
                        _consume_text_buffer(flush=False)
                except httpx.RemoteProtocolError as exc:
                    if not raw_segments and not text_buffer and not chunks:
                        raise
                    LOGGER.warning(
                        "LLM stream ended with remote protocol error after partial body",
                        extra={"event": "llm.stream.remote_protocol_error", "error": str(exc)},
                    )
        except httpx.RemoteProtocolError:
            if not raw_segments and not text_buffer and not chunks:
                raise

    trailing_text = decoder.decode(b"", final=True)
    if trailing_text:
        raw_segments.append(trailing_text)
        text_buffer += trailing_text
    _consume_text_buffer(flush=True)
    if not chunks:
        raw_text = "".join(raw_segments).strip()
        parsed_values = _parse_json_value_sequence(raw_text)
        parsed_any = bool(parsed_values)
        for value in parsed_values:
            holder = {"value": stream_error}
            _consume_stream_value(
                value,
                chunks=chunks,
                stream_error_holder=holder,
                full_content_holder=full_content_holder,
                replacement_chunk_holder=replacement_chunk_holder,
            )
            stream_error = holder["value"]
        if not chunks and raw_text and not parsed_any:
            chunks.append(raw_text)
    result = full_content_holder["value"] if isinstance(full_content_holder["value"], str) else "".join(chunks).strip()
    if not result and stream_error:
        raise RuntimeError(stream_error)
    return result


def _should_retry_llm_request(exc: Exception) -> bool:
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in _LLM_REQUEST_RETRYABLE_STATUS_CODES
    if isinstance(
        exc,
        (
            httpx.ConnectError,
            httpx.ConnectTimeout,
            httpx.ReadError,
            httpx.ReadTimeout,
            httpx.RemoteProtocolError,
            httpx.PoolTimeout,
        ),
    ):
        return True
    error_text = str(exc or "").strip().lower()
    return any(fragment in error_text for fragment in _LLM_REQUEST_RETRYABLE_MESSAGE_FRAGMENTS)


def _consume_stream_line(
    raw_line: str,
    *,
    chunks: list[str],
    stream_error_holder: dict[str, str | None],
    full_content_holder: dict[str, str | None],
    replacement_chunk_holder: dict[str, Any],
) -> None:
    text = (raw_line or "").strip()
    if not text:
        return
    if text.startswith("data:"):
        text = text[5:].strip()
        if not text or text == "[DONE]":
            return
    event = _safe_parse_json(text)
    if event is not None:
        _consume_stream_value(
            event,
            raw_text=text,
            chunks=chunks,
            stream_error_holder=stream_error_holder,
            full_content_holder=full_content_holder,
            replacement_chunk_holder=replacement_chunk_holder,
        )
        return
    parsed_values = _parse_json_value_sequence(text)
    if parsed_values:
        for value in parsed_values:
            _consume_stream_value(
                value,
                chunks=chunks,
                stream_error_holder=stream_error_holder,
                full_content_holder=full_content_holder,
                replacement_chunk_holder=replacement_chunk_holder,
            )
        return
    chunks.append(text)


def _consume_stream_value(
    value: Any,
    *,
    chunks: list[str],
    stream_error_holder: dict[str, str | None],
    full_content_holder: dict[str, str | None],
    replacement_chunk_holder: dict[str, Any],
    raw_text: str | None = None,
) -> None:
    if isinstance(value, Mapping):
        error_text = value.get("error")
        if isinstance(error_text, str) and error_text.strip():
            stream_error_holder["value"] = error_text.strip()
            return
        if _consume_replacement_content_event(
            value,
            full_content_holder=full_content_holder,
            replacement_chunk_holder=replacement_chunk_holder,
            stream_error_holder=stream_error_holder,
        ):
            return
        if _is_non_content_stream_event(value):
            return
        if _is_terminal_stream_event(value):
            return
        delta = _extract_delta_text(value)
        if delta:
            chunks.append(delta)
            return
        if raw_text:
            chunks.append(raw_text)
            return
        chunks.append(json.dumps(value, ensure_ascii=False))
        return
    if isinstance(value, str):
        chunks.append(value)
        return
    if raw_text:
        chunks.append(raw_text)
        return
    chunks.append(json.dumps(value, ensure_ascii=False))


def _consume_replacement_content_event(
    event: Mapping[str, Any],
    *,
    full_content_holder: dict[str, str | None],
    replacement_chunk_holder: dict[str, Any],
    stream_error_holder: dict[str, str | None],
) -> bool:
    encoding = event.get("contentEncoding")
    chunk = event.get("contentChunk")
    if not isinstance(encoding, str) or not isinstance(chunk, str):
        return False
    if encoding.strip().lower() != "gzip+base64":
        return False
    chunk_index = event.get("chunkIndex", 0)
    chunk_count = event.get("chunkCount", 1)
    if not isinstance(chunk_index, int) or not isinstance(chunk_count, int):
        stream_error_holder["value"] = "invalid chunked full-content payload"
        return True
    if chunk_index < 0 or chunk_count <= 0 or chunk_index >= chunk_count:
        stream_error_holder["value"] = "invalid chunk indexes in full-content payload"
        return True
    expected_count = replacement_chunk_holder.get("count")
    if expected_count != chunk_count:
        replacement_chunk_holder["count"] = chunk_count
        replacement_chunk_holder["parts"] = {}
    parts = replacement_chunk_holder.setdefault("parts", {})
    if not isinstance(parts, dict):
        parts = {}
        replacement_chunk_holder["parts"] = parts
    parts[chunk_index] = chunk
    if len(parts) < chunk_count:
        return True
    if any(index not in parts for index in range(chunk_count)):
        return True
    encoded = "".join(str(parts[index]) for index in range(chunk_count))
    try:
        decoded = gzip.decompress(base64.b64decode(encoded)).decode("utf-8")
    except Exception as exc:
        stream_error_holder["value"] = f"failed to decode chunked full-content payload: {exc}"
        return True
    full_content_holder["value"] = decoded
    replacement_chunk_holder.clear()
    return True


def _is_terminal_stream_event(event: Mapping[str, Any]) -> bool:
    done_value = event.get("done")
    if done_value is not True:
        return False
    if "error" in event:
        return False
    return not _extract_delta_text(event)


def _is_non_content_stream_event(event: Mapping[str, Any]) -> bool:
    event_type = event.get("type")
    if isinstance(event_type, str):
        normalized = event_type.strip().lower()
        if normalized in {"heartbeat", "keepalive", "keep_alive", "ping", "pong"}:
            return True
    event_name = event.get("event")
    if isinstance(event_name, str):
        normalized = event_name.strip().lower()
        if normalized in {"heartbeat", "keepalive", "keep_alive", "ping", "pong"}:
            return True
    if _extract_delta_text(event):
        return False
    metadata_only_keys = {"timestamp", "created_at", "type", "event", "id", "request_id", "status"}
    keys = {str(key) for key in event.keys()}
    if keys and keys.issubset(metadata_only_keys):
        return True
    return False


def _resolve_upstream_chat_url(raw_url: str) -> str:
    text = str(raw_url or "").strip()
    if not text:
        raise RuntimeError("LLM URL is not configured")
    parsed = urlsplit(text)
    path = parsed.path.strip()
    if not path or path == "/":
        path = "/chat"
    return urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, parsed.fragment))


def _resolve_upstream_health_url(raw_url: str) -> str:
    text = str(raw_url or "").strip()
    if not text:
        raise RuntimeError("LLM URL is not configured")
    parsed = urlsplit(text)
    path = parsed.path.strip()
    if not path or path == "/" or path.rstrip("/") == "/chat":
        path = "/healthz"
    else:
        path = f"{path.rstrip('/')}/healthz"
    return urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, parsed.fragment))


def _resolve_authorization_header(token: str) -> str | None:
    raw = str(token or "").strip()
    if not raw:
        return None
    parts = raw.split(" ", 1)
    if len(parts) == 2 and parts[0].strip() and parts[1].strip():
        return f"{parts[0].strip()} {parts[1].strip()}"
    return f"Bearer {raw}"


def _build_upstream_headers(*, token: str) -> dict[str, str]:
    headers = {
        "Accept": "application/x-ndjson",
        "Content-Type": "application/json",
        "User-Agent": _DEFAULT_USER_AGENT,
        "Connection": "close",
    }
    authorization = _resolve_authorization_header(token)
    if authorization:
        headers["Authorization"] = authorization
    return headers


def _extract_delta_text(event: Mapping[str, Any]) -> str:
    direct = event.get("content")
    if isinstance(direct, str):
        return direct
    if isinstance(direct, Sequence) and not isinstance(direct, (str, bytes, bytearray)):
        parts = [
            str(item.get("text"))
            for item in direct
            if isinstance(item, Mapping) and isinstance(item.get("text"), str)
        ]
        if parts:
            return "".join(parts)
    choices = event.get("choices")
    if isinstance(choices, Sequence) and choices:
        first = choices[0]
        if isinstance(first, Mapping):
            delta = first.get("delta")
            if isinstance(delta, Mapping):
                text = delta.get("content")
                if isinstance(text, str):
                    return text
                if isinstance(text, Sequence) and not isinstance(text, (str, bytes, bytearray)):
                    parts = [
                        str(item.get("text"))
                        for item in text
                        if isinstance(item, Mapping) and isinstance(item.get("text"), str)
                    ]
                    if parts:
                        return "".join(parts)
            message = first.get("message")
            if isinstance(message, Mapping):
                text = message.get("content")
                if isinstance(text, str):
                    return text
    return ""


def _unwrap_nested_json_text(value: Any) -> Any:
    if isinstance(value, str):
        nested = _safe_parse_json(value.strip())
        if nested is not None:
            return nested
    return value


def _parse_json_value_sequence(text: str) -> list[Any]:
    raw = text.strip()
    if not raw:
        return []
    decoder = json.JSONDecoder()
    values: list[Any] = []
    index = 0
    length = len(raw)
    while index < length:
        while index < length and raw[index].isspace():
            index += 1
        if index >= length:
            break
        try:
            value, end = decoder.raw_decode(raw, index)
        except ValueError:
            break
        values.append(value)
        if end <= index:
            break
        index = end
    return values




def _extract_health_message(payload: Any) -> str | None:
    if isinstance(payload, Mapping):
        for key in ("message", "detail", "error", "status"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    if isinstance(payload, str) and payload.strip():
        return payload.strip()
    return None


def _extract_health_status(payload: Any) -> str | None:
    if isinstance(payload, Mapping):
        value = payload.get("status")
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    return None


def _extract_attachments_from_variables(
    variables: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]] | None]:
    raw_files = variables.get("files")
    if not isinstance(raw_files, Sequence):
        return [], None

    attachments: list[dict[str, Any]] = []
    rendered_files: list[dict[str, Any]] = []
    seen_content: set[str] = set()
    for item in raw_files:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("name") or item.get("filename") or "").strip()
        if not name:
            continue
        content = item.get("content")
        if not isinstance(content, str):
            continue
        if content in seen_content:
            continue
        seen_content.add(content)
        mime_type = _resolve_attachment_mime_type(
            name=name,
            explicit=item.get("mime_type"),
            format_value=item.get("format"),
        )
        data_uri = _text_to_data_uri(content, mime_type=mime_type)
        attachments.append(
            {
                "name": name,
                "mime_type": mime_type,
                "data": data_uri,
            }
        )
        rendered_files.append(
            {
                "name": name,
                "mime_type": mime_type,
                "size": len(content),
            }
        )
    return attachments, rendered_files


def _summarize_request_variables(variables: Mapping[str, Any]) -> dict[str, Any]:
    summarized: dict[str, Any] = {}
    raw_files = variables.get("files")
    attached_names = {
        str(item.get("name") or "").strip()
        for item in raw_files
        if isinstance(item, Mapping)
    } if isinstance(raw_files, Sequence) and not isinstance(raw_files, (str, bytes, bytearray)) else set()
    attachment_backed_keys = {
        "news": "news.csv",
        "market_data": "market_data.csv",
        "position_data": "positions.csv",
    }
    for key, value in variables.items():
        attachment_name = attachment_backed_keys.get(key)
        if attachment_name and attachment_name in attached_names:
            summarized[key] = {"attachment": attachment_name}
            continue
        summarized[key] = value
    return summarized


def _resolve_attachment_mime_type(*, name: str, explicit: Any, format_value: Any) -> str:
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    lowered_name = name.lower()
    if lowered_name.endswith(".csv"):
        return "text/csv"
    if lowered_name.endswith(".json"):
        return "application/json"
    if isinstance(format_value, str):
        token = format_value.strip().lower()
        if token == "csv":
            return "text/csv"
        if token == "json":
            return "application/json"
    return "text/plain"


def _text_to_data_uri(content: str, *, mime_type: str) -> str:
    encoded = base64.b64encode(content.encode("utf-8")).decode("ascii")
    return f"data:{mime_type};base64,{encoded}"


def _format_prompt_value(value: Any) -> str:
    if isinstance(value, (Mapping, list)):
        try:
            return json.dumps(value, ensure_ascii=False, indent=2)
        except Exception:
            return str(value)
    return str(value)


def _safe_parse_json(text: str) -> Any:
    try:
        return json.loads(text)
    except Exception:
        return None


def _coerce_bool(value: Any, *, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if not lowered:
            return default
        return lowered in {"1", "true", "yes", "on"}
    if value is None:
        return default
    return bool(value)


def _string_or_none(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _normalize_config_timestamp(value: Any) -> str | None:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat()
    return _string_or_none(value)


def _parse_config_value(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8")
    if value in (None, ""):
        return {}
    parsed = _safe_parse_json(str(value))
    if isinstance(parsed, Mapping):
        return dict(parsed)
    return {}


def _redact_payload(value: Any) -> Any:
    if isinstance(value, Mapping):
        output: dict[str, Any] = {}
        for key, item in value.items():
            if _is_sensitive_key(str(key)):
                output[str(key)] = "***"
            else:
                output[str(key)] = _redact_payload(item)
        return output
    if isinstance(value, list):
        return [_redact_payload(item) for item in value]
    return value


def _is_sensitive_key(key: str) -> bool:
    lowered = key.strip().lower()
    return lowered in {
        "token",
        "authorization",
        "api_key",
        "apikey",
        "access_token",
        "refresh_token",
        "secret",
        "password",
    }


def _iter_log_files(log_path: Path) -> list[Path]:
    return LogFileTool(log_path).iter_rotated_files()


def _read_entries_from_file(path: Path) -> list[LlmLogEntry]:
    entries: list[LlmLogEntry] = []
    for line in LogFileTool(path).iter_lines():
        payload = _safe_parse_json(line.strip())
        if not isinstance(payload, Mapping):
            continue
        timestamp = _parse_timestamp(payload.get("timestamp"))
        if timestamp is None:
            continue
        entries.append(
            LlmLogEntry(
                id=str(payload.get("id") or uuid4()),
                timestamp=timestamp,
                module=str(payload.get("module") or "unknown"),
                template_group=_string_or_none(
                    payload.get("template_group", payload.get("templateGroup"))
                ),
                template_id=_string_or_none(payload.get("template_id")),
                status=str(payload.get("status") or "unknown"),
                duration_ms=_coerce_float(payload.get("duration_ms")),
                request_payload=payload.get("request_payload"),
                response_payload=payload.get("response_payload"),
                error=_string_or_none(payload.get("error")),
                model=_string_or_none(payload.get("model")),
                request_id=_string_or_none(payload.get("request_id")),
            )
        )
    return entries


def _parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _coerce_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


__all__ = [
    "LlmProviderConfig",
    "LlmPromptTemplate",
    "LlmRunResult",
    "LlmLogEntry",
    "LlmProviderConfigRepository",
    "LlmPromptTemplateRepository",
    "LlmProviderConfigStore",
    "LlmPromptTemplateStore",
    "LlmLogStore",
    "LlmService",
    "render_prompt",
    "extract_json_payload",
    "resolve_llm_provider_config_path",
    "resolve_llm_prompt_templates_path",
    "resolve_llm_log_path",
    "default_prompt_templates",
]
