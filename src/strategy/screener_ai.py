"""Screener AI configuration, streaming generation, and request logging."""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from threading import Lock
from typing import Any, AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import httpx
from src.database import BaseRepository

LOGGER = logging.getLogger(__name__)
_LOG_HANDLER_LOCK = Lock()
_CONFIG_DEFAULT_PATH = "data/screener_ai_config.json"
_LOGGER_NAME = "strategy.screener_ai_requests"
_DEFAULT_UPSTREAM_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/122.0.0.0 Safari/537.36"
)
_DB_CONFIG_KEY = "strategy.screener_ai.config"
_DB_CONFIG_DESCRIPTION = "Screener AI configuration"


def _env_positive_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return max(default, 1)
    try:
        parsed = int(str(raw).strip())
    except (TypeError, ValueError):
        return max(default, 1)
    return max(parsed, 1)


_PROMPT_FILTER_INLINE_LIMIT = _env_positive_int(
    "STRATEGY_SCREENER_AI_PROMPT_FILTER_INLINE_LIMIT", 200
)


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


@dataclass(slots=True, frozen=True)
class ScreenerAiConfig:
    """Connection settings used for Screener AI requests."""

    url: str = ""
    token: str = ""
    model: str = "gpt-4"
    timeout_seconds: int = 120
    is_new_session: bool = True
    attach_filter_list_file: bool = False

    def to_payload(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "token": self.token,
            "model": self.model,
            "timeout_seconds": int(max(self.timeout_seconds, 1)),
            "is_new_session": bool(self.is_new_session),
            "attach_filter_list_file": bool(self.attach_filter_list_file),
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any] | None) -> "ScreenerAiConfig":
        if not isinstance(payload, Mapping):
            return cls()
        url = str(payload.get("url") or "").strip()
        token = str(payload.get("token") or "").strip()
        model = str(payload.get("model") or "gpt-4").strip() or "gpt-4"
        timeout_value = payload.get("timeout_seconds", payload.get("timeoutSeconds", 120))
        try:
            timeout_seconds = int(timeout_value)
        except (TypeError, ValueError):
            timeout_seconds = 120
        timeout_seconds = max(timeout_seconds, 1)
        is_new_session_raw = payload.get("is_new_session", payload.get("isNewSession", True))
        attach_filter_list_file_raw = payload.get(
            "attach_filter_list_file",
            payload.get(
                "attachFilterListFile",
                payload.get("send_filter_list_as_file", False),
            ),
        )
        return cls(
            url=url,
            token=token,
            model=model,
            timeout_seconds=timeout_seconds,
            is_new_session=_coerce_bool(is_new_session_raw, default=True),
            attach_filter_list_file=_coerce_bool(
                attach_filter_list_file_raw, default=False
            ),
        )


class ScreenerAiConfigStore:
    """DB-backed storage for Screener AI configuration with file fallback."""

    def __init__(
        self,
        path: Path,
        *,
        repository: "ScreenerAiConfigRepository | None" = None,
    ) -> None:
        self._path = path
        self._repository = repository
        self._config = ScreenerAiConfig()
        self._updated_at: str | None = None
        self._loaded_from_file = False
        self._load_from_file()

    @property
    def updated_at(self) -> str | None:
        return self._updated_at

    def get_config(self) -> ScreenerAiConfig:
        return self._config

    async def initialize(self) -> None:
        if self._repository is None:
            return
        try:
            loaded = await self._repository.load()
        except Exception:
            LOGGER.exception("Failed to load Screener AI config from database")
            loaded = None
        if loaded is not None:
            config, updated_at = loaded
            self._config = config
            self._updated_at = updated_at
            self._loaded_from_file = False
            return
        # Auto-migrate legacy file config into DB on first boot.
        if self._loaded_from_file:
            try:
                self._updated_at = await self._repository.save(self._config)
            except Exception:
                LOGGER.exception("Failed to migrate Screener AI config from file to database")
            else:
                self._loaded_from_file = False

    async def save_config(self, config: ScreenerAiConfig) -> tuple[ScreenerAiConfig, str]:
        self._config = config
        self._updated_at = datetime.now(UTC).isoformat()
        if self._repository is not None:
            try:
                self._updated_at = await self._repository.save(config)
                self._loaded_from_file = False
                return self._config, self._updated_at
            except Exception:
                LOGGER.exception("Failed to save Screener AI config to database")

        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"config": config.to_payload(), "updatedAt": self._updated_at}
        self._path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        self._loaded_from_file = True
        return self._config, self._updated_at

    def _load_from_file(self) -> None:
        if not self._path.exists():
            return
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            LOGGER.warning("Failed to load screener AI config from %s", self._path)
            return
        if not isinstance(payload, Mapping):
            return
        config_payload = payload.get("config", payload)
        try:
            self._config = ScreenerAiConfig.from_payload(
                config_payload if isinstance(config_payload, Mapping) else None
            )
        except Exception:
            LOGGER.warning("Invalid screener AI config payload at %s", self._path)
            self._config = ScreenerAiConfig()
        updated_at = payload.get("updatedAt")
        if isinstance(updated_at, str) and updated_at.strip():
            self._updated_at = updated_at.strip()
        elif self._updated_at is None:
            try:
                self._updated_at = datetime.fromtimestamp(
                    self._path.stat().st_mtime, tz=UTC
                ).isoformat()
            except OSError:
                self._updated_at = None
        self._loaded_from_file = True


class ScreenerAiConfigRepository(BaseRepository):
    """Persistence for Screener AI configuration in the config table."""

    CONFIG_KEY = _DB_CONFIG_KEY
    DESCRIPTION = _DB_CONFIG_DESCRIPTION

    async def load(self) -> tuple[ScreenerAiConfig, str | None] | None:
        row = await self.fetch_one(
            "SELECT config_value, updated_at FROM config WHERE config_key = ?",
            (self.CONFIG_KEY,),
        )
        if row is None:
            return None
        raw_value = row.get("config_value")
        config_payload: Mapping[str, Any] | None = None
        if isinstance(raw_value, (bytes, bytearray)):
            raw_value = raw_value.decode("utf-8")
        if raw_value not in (None, ""):
            parsed = _safe_parse_json(str(raw_value))
            if isinstance(parsed, Mapping):
                candidate = parsed.get("config", parsed)
                if isinstance(candidate, Mapping):
                    config_payload = candidate
        config = ScreenerAiConfig.from_payload(config_payload)
        updated_at = _normalize_config_timestamp(row.get("updated_at"))
        return config, updated_at

    async def save(self, config: ScreenerAiConfig) -> str:
        serialized = json.dumps(
            {"config": config.to_payload()}, ensure_ascii=False, separators=(",", ":")
        )
        result = await self.execute(
            "UPDATE config SET config_value = ?, description = ? WHERE config_key = ?",
            (serialized, self.DESCRIPTION, self.CONFIG_KEY),
        )
        if getattr(result, "rowcount", 0) == 0:
            await self.execute(
                "INSERT INTO config (config_key, config_value, description) VALUES (?, ?, ?)",
                (self.CONFIG_KEY, serialized, self.DESCRIPTION),
            )
        row = await self.fetch_one(
            "SELECT updated_at FROM config WHERE config_key = ?",
            (self.CONFIG_KEY,),
        )
        updated_at = _normalize_config_timestamp(row.get("updated_at") if row else None)
        return updated_at or datetime.now(UTC).isoformat()


@dataclass(slots=True, frozen=True)
class ScreenerAiLogEntry:
    id: str
    timestamp: datetime
    status: str
    duration_ms: float | None
    request_payload: Any
    response_payload: Any
    error: str | None
    model: str | None


class ScreenerAiLogStore:
    """Writes and reads Screener AI request logs."""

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

    @property
    def path(self) -> Path:
        return self._log_path

    def log_request(
        self,
        *,
        request_payload: Any,
        response_payload: Any,
        error: str | None,
        duration_ms: float | None,
        model: str | None,
    ) -> None:
        entry = {
            "id": str(uuid4()),
            "timestamp": datetime.now(UTC).isoformat(),
            "status": "failed" if error else "success",
            "duration_ms": duration_ms,
            "request_payload": redact_payload(request_payload),
            "response_payload": redact_payload(response_payload),
            "error": error,
            "model": model,
        }
        self._logger.info(json.dumps(entry, ensure_ascii=False))

    def fetch_recent(self, *, limit: int = 10, day: date | None = None) -> list[ScreenerAiLogEntry]:
        entries = self._load_entries()
        local_day = day
        if local_day is not None:
            entries = [
                entry
                for entry in entries
                if entry.timestamp.astimezone().date() == local_day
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

    def _load_entries(self) -> list[ScreenerAiLogEntry]:
        entries: list[ScreenerAiLogEntry] = []
        for path in _iter_log_files(self._log_path):
            entries.extend(_read_entries_from_file(path))
        entries.sort(key=lambda entry: entry.timestamp, reverse=True)
        return entries


class ScreenerAiGenerationService:
    """Streams Screener conditions generated from natural language and images."""

    def __init__(
        self,
        *,
        config_store: ScreenerAiConfigStore,
        log_store: ScreenerAiLogStore,
        metadata_provider: Callable[[], Awaitable[Mapping[str, Any]]],
    ) -> None:
        self._config_store = config_store
        self._log_store = log_store
        self._metadata_provider = metadata_provider

    async def stream_generate(
        self,
        *,
        user_input: str,
        images: Sequence[str],
        current_profile: Mapping[str, Any] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        config = self._config_store.get_config()
        if not config.url:
            raise ValueError("Screener AI URL is not configured")

        metadata_payload = await self._metadata_provider()
        metadata_source = _string_or_none(metadata_payload.get("source"))
        filter_definitions = _extract_filter_definitions(metadata_payload)
        prompt = _build_prompt(
            user_input=user_input,
            current_profile=current_profile,
            filter_definitions=filter_definitions,
            metadata_source=metadata_source,
            attach_filter_list_file=config.attach_filter_list_file,
            image_count=len(images),
        )
        filter_list_attachment = (
            _build_filter_definitions_attachment(
                filter_definitions=filter_definitions,
                metadata_source=metadata_source,
            )
            if config.attach_filter_list_file
            else None
        )
        request_payload = _build_chat_request_payload(
            prompt=prompt,
            images=images,
            model=config.model,
            is_new_session=config.is_new_session,
            filter_list_attachment=filter_list_attachment,
        )

        response_text_chunks: list[str] = []
        error_message: str | None = None
        response_payload: dict[str, Any] | None = None
        start_time = time.perf_counter()

        try:
            async for delta in _stream_chat_completion(
                url=config.url,
                token=config.token,
                timeout_seconds=config.timeout_seconds,
                request_payload=request_payload,
            ):
                if delta:
                    response_text_chunks.append(delta)
                    yield {"type": "delta", "content": delta}

            raw_text = "".join(response_text_chunks).strip()
            parsed_json = _extract_json_payload(raw_text)
            conditions = _normalize_conditions(parsed_json, filter_definitions)
            response_payload = {
                "raw_text": raw_text,
                "conditions": conditions,
            }
            yield {"type": "result", "raw_text": raw_text, "conditions": conditions}
        except Exception as exc:
            error_message = str(exc)
            yield {"type": "error", "message": error_message}
        finally:
            duration_ms = round((time.perf_counter() - start_time) * 1000.0, 2)
            self._log_store.log_request(
                request_payload=request_payload,
                response_payload=response_payload,
                error=error_message,
                duration_ms=duration_ms,
                model=config.model or None,
            )


def _build_chat_request_payload(
    *,
    prompt: str,
    images: Sequence[str],
    model: str,
    is_new_session: bool,
    filter_list_attachment: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    messages: list[dict[str, Any]] = []
    for image_data in images:
        encoded = str(image_data).strip()
        if not encoded:
            continue
        messages.append(
            {
                "role": "user",
                "content": "用户上传了辅助图片，请结合图片和文字生成筛选条件。",
                "image_data": encoded,
            }
        )
    if not messages and images:
        fallback = str(images[0]).strip()
        if fallback:
            messages.append(
                {
                    "role": "user",
                    "content": "用户上传了辅助图片，请结合图片和文字生成筛选条件。",
                    "image_data": fallback,
                }
            )
    if isinstance(filter_list_attachment, Mapping):
        attachment_content = _string_or_none(filter_list_attachment.get("content"))
        if attachment_content:
            attachment_payload = {
                "name": _string_or_none(filter_list_attachment.get("name"))
                or "ib_filter_definitions.json",
                "mime_type": _string_or_none(filter_list_attachment.get("mime_type"))
                or "application/json",
                "content": attachment_content,
            }
            messages.append(
                {
                    "role": "user",
                    "content": "IB 字段清单已通过附件提供，请据此选择 filters 字段。",
                    "file_data": attachment_payload,
                }
            )
    messages.append({"role": "user", "content": prompt})
    return {
        "messages": messages,
        "model": model or "gpt-4",
        "stream": True,
        "is_new_session": bool(is_new_session),
    }


def _resolve_upstream_chat_url(raw_url: str) -> str:
    text = str(raw_url or "").strip()
    if not text:
        return ""
    parsed = urlsplit(text)
    path = parsed.path.strip()
    if not path or path == "/":
        path = "/chat"
    return urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, parsed.fragment))


def _resolve_authorization_header(token: str) -> str | None:
    raw = str(token or "").strip()
    if not raw:
        return None
    # Allow users to paste full auth values like "Bearer xxx" or "Token xxx".
    parts = raw.split(" ", 1)
    if len(parts) == 2 and parts[0].strip() and parts[1].strip():
        return f"{parts[0].strip()} {parts[1].strip()}"
    return f"Bearer {raw}"


def _build_upstream_headers(*, token: str) -> dict[str, str]:
    headers = {
        "Accept": "application/x-ndjson",
        "Content-Type": "application/json",
        # Some upstreams sit behind anti-bot filters and reject default HTTP client UA.
        "User-Agent": _DEFAULT_UPSTREAM_USER_AGENT,
    }
    authorization = _resolve_authorization_header(token)
    if authorization:
        headers["Authorization"] = authorization
    return headers


def _build_status_error_message(error: httpx.HTTPStatusError) -> str:
    response = error.response
    detail = ""
    try:
        payload = response.json()
        if isinstance(payload, Mapping):
            detail = str(payload.get("detail") or payload.get("error") or "").strip()
    except Exception:
        detail = ""
    if not detail:
        try:
            detail = response.text.strip()
        except Exception:
            detail = ""
    if detail.startswith("<!DOCTYPE html") or detail.startswith("<html"):
        detail = ""
    status = response.status_code
    target = str(response.request.url)
    if response.headers.get("cf-mitigated", "").strip().lower() == "challenge":
        detail = (
            "Upstream blocked the request with Cloudflare challenge; "
            "use a server-to-server API endpoint or allow this route to bypass bot checks."
        )
    if detail:
        return f"AI upstream request failed ({status}) at {target}: {detail}"
    return f"AI upstream request failed ({status}) at {target}"


async def _stream_chat_completion(
    *,
    url: str,
    token: str,
    timeout_seconds: int,
    request_payload: Mapping[str, Any],
) -> AsyncIterator[str]:
    target_url = _resolve_upstream_chat_url(url)
    if not target_url:
        raise RuntimeError("Screener AI URL is not configured")
    headers = _build_upstream_headers(token=token)
    timeout = httpx.Timeout(
        connect=10.0,
        read=max(float(timeout_seconds), 1.0),
        write=10.0,
        pool=10.0,
    )
    async with httpx.AsyncClient(timeout=timeout) as client:
        try:
            async with client.stream(
                "POST",
                target_url,
                headers=headers,
                json=dict(request_payload),
            ) as response:
                response.raise_for_status()
                async for line in response.aiter_lines():
                    text = (line or "").strip()
                    if not text:
                        continue
                    if text.startswith("data:"):
                        text = text[5:].strip()
                        if not text:
                            continue
                        if text == "[DONE]":
                            break
                    event = _safe_parse_json(text)
                    if not isinstance(event, Mapping):
                        continue
                    error_text = event.get("error")
                    if isinstance(error_text, str) and error_text.strip():
                        raise RuntimeError(error_text.strip())
                    delta = _extract_delta_text(event)
                    if delta:
                        yield delta
        except httpx.HTTPStatusError as exc:
            raise RuntimeError(_build_status_error_message(exc)) from exc


def _extract_delta_text(event: Mapping[str, Any]) -> str:
    direct = event.get("content")
    if isinstance(direct, str):
        return direct
    choices = event.get("choices")
    if isinstance(choices, Sequence) and choices:
        first = choices[0]
        if isinstance(first, Mapping):
            delta = first.get("delta")
            if isinstance(delta, Mapping):
                text = delta.get("content")
                if isinstance(text, str):
                    return text
            message = first.get("message")
            if isinstance(message, Mapping):
                text = message.get("content")
                if isinstance(text, str):
                    return text
    return ""


def _extract_filter_definitions(metadata: Mapping[str, Any]) -> list[dict[str, Any]]:
    candidates = metadata.get("filterDefinitions", metadata.get("filters"))
    if not isinstance(candidates, Sequence):
        raw = metadata.get("metadata")
        if isinstance(raw, Mapping):
            candidates = raw.get("filterDefinitions", raw.get("filters"))
    if not isinstance(candidates, Sequence):
        return []
    seen: set[str] = set()
    results: list[dict[str, Any]] = []
    for entry in candidates:
        normalized = _normalize_filter_definition(entry)
        if not normalized:
            continue
        lookup = normalized["name"].strip().lower()
        if lookup in seen:
            continue
        seen.add(lookup)
        results.append(normalized)
    return results


def _normalize_filter_definition(entry: Any) -> dict[str, Any] | None:
    if not isinstance(entry, Mapping):
        return None
    name = _string_or_none(
        entry.get("name")
        or entry.get("key")
        or entry.get("code")
        or entry.get("id")
    )
    if not name:
        return None
    label = _string_or_none(entry.get("label") or entry.get("displayName")) or name
    type_name = _string_or_none(entry.get("type") or entry.get("dataType")) or "number"
    description = _string_or_none(entry.get("description"))
    group = _string_or_none(entry.get("group"))

    options: list[dict[str, Any]] | None = None
    raw_options = entry.get("options")
    if isinstance(raw_options, Sequence) and not isinstance(raw_options, (str, bytes)):
        parsed_options: list[dict[str, Any]] = []
        for item in raw_options:
            if isinstance(item, Mapping):
                value = _string_or_none(
                    item.get("value")
                    or item.get("code")
                    or item.get("name")
                    or item.get("id")
                )
                if not value:
                    continue
                parsed_options.append(
                    {
                        "value": value,
                        "label": _string_or_none(
                            item.get("label") or item.get("displayName")
                        )
                        or value,
                    }
                )
                continue
            value = _string_or_none(item)
            if not value:
                continue
            parsed_options.append({"value": value, "label": value})
        if parsed_options:
            options = parsed_options

    if options is None:
        raw_value_list = _string_or_none(entry.get("valueList"))
        if raw_value_list:
            parsed_options = [
                {"value": value.strip(), "label": value.strip()}
                for value in re.split(r"[;,]+", raw_value_list)
                if value.strip()
            ]
            if parsed_options:
                options = parsed_options

    return {
        "name": name,
        "label": label,
        "type": type_name,
        "description": description,
        "group": group,
        "min": _coerce_float_or_none(entry.get("min", entry.get("minValue"))),
        "max": _coerce_float_or_none(entry.get("max", entry.get("maxValue"))),
        "step": _coerce_float_or_none(entry.get("step", entry.get("increment"))),
        "options": options,
    }


def _normalize_alias_key(value: str | None) -> str:
    if not value:
        return ""
    lowered = value.strip().lower()
    if not lowered:
        return ""
    return re.sub(r"[\s_\-]+", "", lowered)


def _is_reserved_payload_key(key: str) -> bool:
    lowered = key.strip().lower()
    return lowered in {
        "instrument",
        "location_code",
        "locationcode",
        "scan_code",
        "scancode",
        "number_of_rows",
        "numberofrows",
        "filters",
        "tag_filters",
        "tagfilters",
    }


def _is_scalar_filter_value(value: Any) -> bool:
    return isinstance(value, (str, int, float, bool))


def _looks_like_filter_field(name: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z][A-Za-z0-9_\-]*", name.strip()))


def _build_ib_filter_guide(filter_definitions: Sequence[Mapping[str, Any]]) -> str:
    if not filter_definitions:
        return "未获取到筛选字段元数据。"
    lines: list[str] = []
    for definition in filter_definitions:
        name = str(definition.get("name") or "").strip()
        if not name:
            continue
        label = str(definition.get("label") or name).strip()
        description = str(definition.get("description") or "").strip()
        type_name = str(definition.get("type") or "number").strip()
        group = str(definition.get("group") or "").strip()
        min_value = definition.get("min")
        max_value = definition.get("max")
        step = definition.get("step")
        details: list[str] = [f"label={label}", f"type={type_name}"]
        if description:
            details.append(f"description={description}")
        if group:
            details.append(f"group={group}")
        if min_value is not None:
            details.append(f"min={min_value}")
        if max_value is not None:
            details.append(f"max={max_value}")
        if step is not None:
            details.append(f"step={step}")
        lines.append(f"- {name}: {'; '.join(details)}")
    return "\n".join(lines) if lines else "未获取到筛选字段元数据。"


def _build_prompt_filter_section(
    *,
    filter_definitions: Sequence[Mapping[str, Any]],
    metadata_source: str | None,
    attach_filter_list_file: bool,
) -> tuple[str, str]:
    source = (metadata_source or "").strip().lower()
    if source in {"fallback", "error"} or not filter_definitions:
        return (
            "当前未提供可靠的 IB 字段清单（fallback 或获取失败）；请使用常见 IB scanner 字段名，不要编造字段。",
            "",
        )
    if attach_filter_list_file:
        return (
            "完整 IB 字段清单已作为附件提供；filters 中每个 field 必须来自该附件。",
            "",
        )
    selected = list(filter_definitions[:_PROMPT_FILTER_INLINE_LIMIT])
    guide_text = _build_ib_filter_guide(selected)
    total_count = len(filter_definitions)
    shown_count = len(selected)
    if total_count > shown_count:
        title = f"IB 字段清单（共 {total_count} 项，以下展示前 {shown_count} 项）"
    else:
        title = f"IB 字段清单（共 {shown_count} 项）"
    return (
        "filters 中每个 field 优先使用下方字段清单；若清单未覆盖，可使用 IB 标准字段名。",
        f"{title}：\n{guide_text}\n\n",
    )


def _build_prompt(
    *,
    user_input: str,
    current_profile: Mapping[str, Any] | None,
    filter_definitions: Sequence[Mapping[str, Any]],
    metadata_source: str | None,
    attach_filter_list_file: bool,
    image_count: int,
) -> str:
    profile_payload = json.dumps(current_profile or {}, ensure_ascii=False, indent=2)
    filter_rule, filter_section = _build_prompt_filter_section(
        filter_definitions=filter_definitions,
        metadata_source=metadata_source,
        attach_filter_list_file=attach_filter_list_file,
    )
    return (
        "你是 IB Screener 条件转换助手。\n"
        "任务：把用户自然语言（可结合图片信息）转换成可直接用于策略配置的筛选条件 JSON。\n"
        "严格要求：\n"
        "1. field 必须是有效的 IB scanner 筛选字段名称。\n"
        "2. 返回内容必须是 JSON 对象，不要返回 Markdown，不要解释说明。\n"
        "3. JSON 必须匹配以下结构：\n"
        "{\n"
        '  "instrument": "STK",\n'
        '  "location_code": "STK.US.MAJOR",\n'
        '  "scan_code": "TOP_PERC_GAIN",\n'
        '  "number_of_rows": 25,\n'
        '  "filters": [\n'
        '    {"field": "priceAbove", "value": 10}\n'
        "  ]\n"
        "}\n"
        "4. 如果用户没有给出某项，可基于语义给出合理默认值。\n"
        f"5. {filter_rule}\n"
        "6. 若用户提出“先按 X 取前 N，再按 Y+Z 排序取前 M”这类两层排序：\n"
        "   - scan_code 与 number_of_rows 仅表达第一层排序（通常 number_of_rows=N）。\n"
        "   - 第二层算术排序无法由 IB scanner 直接表达时，不要虚构排序字段或语法。\n"
        "   - 尽可能把 Y/Z 对应为可用 filters 阈值做预筛选；若字段不存在则忽略该字段。\n"
        "7. 可识别过滤条件必须放在 filters 数组中，不要放到根对象的其他键。\n\n"
        f"{filter_section}"
        f"当前已配置（可参考）：\n{profile_payload}\n\n"
        f"用户输入文本：\n{user_input.strip()}\n\n"
        f"用户图片数量：{image_count}\n"
    )


def _build_filter_definitions_attachment(
    *,
    filter_definitions: Sequence[Mapping[str, Any]],
    metadata_source: str | None,
) -> dict[str, Any] | None:
    source = (metadata_source or "").strip().lower()
    if source in {"fallback", "error"} or not filter_definitions:
        return None

    normalized_definitions: list[dict[str, Any]] = []
    for definition in filter_definitions:
        name = _string_or_none(definition.get("name"))
        if not name:
            continue
        item: dict[str, Any] = {"name": name}
        for key in ("label", "type", "description", "group"):
            text = _string_or_none(definition.get(key))
            if text:
                item[key] = text
        for key in ("min", "max", "step"):
            number = definition.get(key)
            if number is not None:
                item[key] = number
        raw_options = definition.get("options")
        if isinstance(raw_options, Sequence) and not isinstance(raw_options, (str, bytes)):
            options: list[dict[str, str]] = []
            for option in raw_options:
                if isinstance(option, Mapping):
                    value = _string_or_none(option.get("value"))
                    if not value:
                        continue
                    payload = {"value": value}
                    label = _string_or_none(option.get("label"))
                    if label and label != value:
                        payload["label"] = label
                    options.append(payload)
                    continue
                value = _string_or_none(option)
                if not value:
                    continue
                options.append({"value": value})
            if options:
                item["options"] = options
        normalized_definitions.append(item)

    if not normalized_definitions:
        return None

    payload = {
        "source": source,
        "generated_at": datetime.now(UTC).isoformat(),
        "filterDefinitions": normalized_definitions,
    }
    return {
        "name": "ib_filter_definitions.json",
        "mime_type": "application/json",
        "content": json.dumps(payload, ensure_ascii=False),
    }


def _extract_json_payload(raw_text: str) -> Mapping[str, Any]:
    if not raw_text.strip():
        return {}
    candidates: list[str] = [raw_text.strip()]
    fenced = re.findall(r"```json\s*(\{.*?\})\s*```", raw_text, flags=re.DOTALL | re.IGNORECASE)
    candidates.extend(fenced)
    object_match = re.search(r"\{[\s\S]*\}", raw_text)
    if object_match:
        candidates.append(object_match.group(0))
    for candidate in candidates:
        parsed = _safe_parse_json(candidate)
        if isinstance(parsed, Mapping):
            return dict(parsed)
    return {}


def _normalize_conditions(
    payload: Mapping[str, Any],
    filter_definitions: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    canonical_name_map: dict[str, str] = {}

    def _register_alias(alias: str | None, canonical_name: str) -> None:
        if not alias or not canonical_name:
            return
        key = alias.strip().lower()
        if not key:
            return
        canonical_name_map[key] = canonical_name
        collapsed = _normalize_alias_key(key)
        if collapsed:
            canonical_name_map[collapsed] = canonical_name

    for definition in filter_definitions:
        raw_name = _string_or_none(definition.get("name"))
        if not raw_name:
            continue
        canonical_name = raw_name.strip()
        _register_alias(raw_name, canonical_name)
        _register_alias(_string_or_none(definition.get("label")), canonical_name)

    conditions: dict[str, Any] = {
        "instrument": _string_or_none(payload.get("instrument")),
        "location_code": _string_or_none(
            payload.get("location_code", payload.get("locationCode"))
        ),
        "scan_code": _string_or_none(payload.get("scan_code", payload.get("scanCode"))),
        "number_of_rows": _coerce_int_or_none(
            payload.get("number_of_rows", payload.get("numberOfRows"))
        ),
        "filters": [],
    }

    raw_filters = payload.get("filters")
    candidate_filters: list[tuple[str, Any]] = []
    if isinstance(raw_filters, Mapping):
        for key, value in raw_filters.items():
            candidate_filters.append((str(key), value))
    elif isinstance(raw_filters, Sequence):
        for entry in raw_filters:
            if isinstance(entry, Mapping):
                field_name = entry.get("field", entry.get("name"))
                if field_name is None:
                    continue
                candidate_filters.append((str(field_name), entry.get("value")))

    if not candidate_filters:
        for key, value in payload.items():
            if _is_reserved_payload_key(str(key)):
                continue
            if value is None or not _is_scalar_filter_value(value):
                continue
            field_name = str(key).strip()
            if not field_name or not _looks_like_filter_field(field_name):
                continue
            candidate_filters.append((field_name, value))

    normalized_filters: list[dict[str, Any]] = []
    seen_fields: set[str] = set()
    for field_name, value in candidate_filters:
        lookup = field_name.strip().lower()
        collapsed_lookup = _normalize_alias_key(lookup)
        canonical = canonical_name_map.get(lookup) or canonical_name_map.get(
            collapsed_lookup
        )
        if not canonical:
            canonical = _string_or_none(field_name)
        if not canonical:
            continue
        canonical_lookup = canonical.strip().lower()
        if canonical_lookup in seen_fields:
            continue
        seen_fields.add(canonical_lookup)
        normalized_filters.append({"field": canonical, "value": value})
    conditions["filters"] = normalized_filters
    return conditions


def resolve_screener_ai_config_path(path_value: str | None = None) -> Path:
    raw_path = path_value or os.environ.get("STRATEGY_SCREENER_AI_CONFIG_PATH") or _CONFIG_DEFAULT_PATH
    path = Path(raw_path)
    if not path.is_absolute():
        root = Path(__file__).resolve().parents[2]
        path = root / path
    return path


def resolve_screener_ai_log_path(path_value: str | None = None) -> Path:
    raw_path = path_value or os.environ.get("STRATEGY_SCREENER_AI_LOG_PATH")
    if raw_path:
        path = Path(raw_path)
    else:
        base_dir = os.environ.get("LOG_DIRECTORY") or os.environ.get("LOG_DIR") or "logs"
        path = Path(base_dir) / "screener_ai_requests.log"
    if not path.is_absolute():
        root = Path(__file__).resolve().parents[2]
        path = root / path
    return path


def redact_payload(value: Any) -> Any:
    if isinstance(value, Mapping):
        return _redact_mapping(value)
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    return value


def _redact_mapping(value: Mapping[str, Any]) -> dict[str, Any]:
    redacted: dict[str, Any] = {}
    for key, item in value.items():
        lowered = key.strip().lower()
        if lowered in {
            "token",
            "authorization",
            "api_key",
            "apikey",
            "access_token",
            "refresh_token",
            "secret",
            "password",
        }:
            redacted[key] = "***"
            continue
        if lowered in {"image_data", "images"}:
            redacted[key] = _summarise_image_payload(item)
            continue
        if lowered in {"file_data", "attachments", "files"}:
            redacted[key] = _summarise_file_payload(item)
            continue
        redacted[key] = _redact_value(item)
    return redacted


def _redact_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return _redact_mapping(value)
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    return value


def _summarise_image_payload(value: Any) -> Any:
    if isinstance(value, str):
        return {"type": "image_data", "size": len(value)}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return {"type": "image_list", "count": len(value)}
    return value


def _summarise_file_payload(value: Any) -> Any:
    if isinstance(value, Mapping):
        content = value.get("content")
        return {
            "type": "file_data",
            "name": _string_or_none(value.get("name")),
            "mime_type": _string_or_none(value.get("mime_type")),
            "size": len(content) if isinstance(content, str) else None,
        }
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return {"type": "file_list", "count": len(value)}
    return value


def _iter_log_files(log_path: Path) -> list[Path]:
    if not log_path.parent.exists():
        return []
    candidates = [path for path in log_path.parent.glob(f"{log_path.name}*") if path.is_file()]
    return sorted(candidates, key=lambda path: path.stat().st_mtime, reverse=True)


def _read_entries_from_file(path: Path) -> list[ScreenerAiLogEntry]:
    entries: list[ScreenerAiLogEntry] = []
    try:
        content = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return entries
    for line in content.splitlines():
        line = line.strip()
        if not line:
            continue
        entry = _parse_log_line(line)
        if entry is not None:
            entries.append(entry)
    return entries


def _parse_log_line(line: str) -> ScreenerAiLogEntry | None:
    parsed = _safe_parse_json(line)
    if not isinstance(parsed, Mapping):
        return None
    timestamp = _parse_timestamp(parsed.get("timestamp"))
    if timestamp is None:
        return None
    return ScreenerAiLogEntry(
        id=str(parsed.get("id") or uuid4()),
        timestamp=timestamp,
        status=str(parsed.get("status") or "unknown"),
        duration_ms=_coerce_float_or_none(parsed.get("duration_ms")),
        request_payload=parsed.get("request_payload"),
        response_payload=parsed.get("response_payload"),
        error=_string_or_none(parsed.get("error")),
        model=_string_or_none(parsed.get("model")),
    )


def _parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _normalize_config_timestamp(value: Any) -> str | None:
    parsed = _parse_timestamp(value)
    if parsed is None:
        return _string_or_none(value)
    return parsed.isoformat()


def _safe_parse_json(text: str) -> Any:
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


def _string_or_none(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _coerce_int_or_none(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _coerce_float_or_none(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


__all__ = [
    "ScreenerAiConfigRepository",
    "ScreenerAiConfig",
    "ScreenerAiConfigStore",
    "ScreenerAiGenerationService",
    "ScreenerAiLogEntry",
    "ScreenerAiLogStore",
    "resolve_screener_ai_config_path",
    "resolve_screener_ai_log_path",
]
