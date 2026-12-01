"""Single-provider local LLM configuration and basic invocation.

There is deliberately no provider rotation, request log, or conversation history.
Credentials stay encrypted in the local database and never appear in API responses.
"""

from __future__ import annotations

import base64
import asyncio
import hashlib
import json
import os
import time
from collections.abc import Mapping
from dataclasses import dataclass,replace
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit, urlunsplit

import httpx
from cryptography.fernet import Fernet, InvalidToken
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ati_shared_sdk.common.llm_types import LlmRunResult
from ati_shared_sdk.database import BaseRepository

INSTALLED_AGENT = "local-agent://installed"
_AGENT_MESSAGE_LIMIT = 256_000
_AGENT_RESPONSE_LIMIT = 1_000_000


def _agent_socket() -> str:
    return os.environ.get("ATI_LOCAL_AGENT_SOCKET", "")


class LocalLlmProviderWrite(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    provider_type: str = Field(default="local_agent", alias="providerType")
    name: str = "Local Agent"
    base_url: str = Field(default="", alias="baseUrl")
    model: str = "codex"
    api_key: str | None = Field(default=None, alias="apiKey")
    enabled: bool = True
    expected_revision: int | None = Field(default=None, ge=0, alias="expectedRevision")
    timeout_seconds: int = Field(default=120, ge=1, le=300, alias="timeoutSeconds")
    agent_session_device_id: str | None = Field(default=None, max_length=128, pattern=r'^[A-Za-z0-9_.:-]*$', alias='agentSessionDeviceId')

    @field_validator("provider_type")
    @classmethod
    def _provider_type(cls, value: str) -> str:
        normalized = value.strip().lower().replace("-", "_")
        if normalized not in {"local_agent", "openai", "openai_compatible"}:
            raise ValueError("providerType must be local_agent, openai, or openai_compatible")
        return normalized

    @field_validator("name", "base_url", "model")
    @classmethod
    def _strip(cls, value: str) -> str:
        return value.strip()

    @model_validator(mode="after")
    def _local_agent(self):
        if self.provider_type == 'local_agent' and self.model not in {'codex', 'claude'}:
            raise ValueError('Local Agent must be codex or claude')
        return self


class LocalLlmProviderStatus(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    provider_type: str = Field(alias="providerType")
    name: str
    base_url: str = Field(alias="baseUrl")
    model: str
    enabled: bool
    timeout_seconds: int = Field(alias="timeoutSeconds")
    api_key_configured: bool = Field(alias="apiKeyConfigured")
    revision: int = 0
    configured: bool
    config_state: str = Field(alias="configState")
    health_state: str = Field(alias="healthState")
    agent_session_device_id: str | None = Field(default=None, alias='agentSessionDeviceId')


class LocalLlmProviderTestResult(BaseModel):
    ok: bool
    model: str
    duration_ms: float = Field(alias="durationMs")
    error: str | None = None


class LocalLlmRunRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    product_binding: dict[str, str] | None = Field(default=None, alias="productBinding")
    module: str
    variables: dict[str, Any]
    template_id: str | None = None
    request_id: str | None = None


@dataclass(frozen=True, slots=True)
class LocalLlmProviderConfig:
    provider_type: str
    name: str
    base_url: str
    model: str
    api_key: str
    enabled: bool
    timeout_seconds: int
    revision: int = 0
    agent_session_device_id: str | None = None
    config_digest: str | None = None

    def public(self) -> dict[str, Any]:
        managed = self.provider_type == "local_agent" and self.base_url == INSTALLED_AGENT
        configured = (bool(self.agent_session_device_id or (_agent_socket() and Path(_agent_socket()).is_socket())) if managed else
                      self.provider_type != "local_agent" or bool(self.api_key))
        selected = bool(self.enabled and self.base_url and self.model and self.provider_type in {
            "local_agent", "openai", "openai_compatible"
        } and (managed or self.provider_type != "local_agent" or self.api_key))
        return {
            "revision": self.revision,
            "agentSessionDeviceId": self.agent_session_device_id,
            "configState": "configured" if selected else "setup_required",
            # A remote device uses the verified reverse channel, not a socket
            # on this backend's host. Neither transport selection nor a local
            # socket's existence is a completed health probe.
            "healthState": "unavailable" if managed and not configured else "unknown",
            "providerType": self.provider_type,
            "name": self.name,
            "baseUrl": self.base_url,
            "model": self.model,
            "enabled": self.enabled,
            "timeoutSeconds": self.timeout_seconds,
            "apiKeyConfigured": bool(self.api_key),
            "configured": bool(self.enabled and self.base_url and self.model and self.provider_type != "web_ai" and configured),
        }


class ProviderRevisionConflict(ValueError):
    pass


class LocalLlmProviderStore(BaseRepository):
    CONFIG_KEY = "ai.provider.v2"
    LEGACY_CONFIG_KEY = "strategy_spec.local_llm_provider.v1"
    DESCRIPTION = "Encrypted single-provider local LLM configuration"

    def __init__(self, session_factory: Callable[[], Any], *, encryption_secret: str) -> None:
        super().__init__(session_factory)
        key = base64.urlsafe_b64encode(
            hashlib.sha256(f"ati-strategy-spec-local-llm:{encryption_secret}".encode()).digest()
        )
        self._fernet = Fernet(key)

    async def _record(self):
        row = await self.fetch_one(
            "SELECT config_value FROM config WHERE config_key = ?", (self.CONFIG_KEY,)
        )
        current = row
        if row is None:
            row = await self.fetch_one(
                "SELECT config_value FROM config WHERE config_key = ?", (self.LEGACY_CONFIG_KEY,)
            )
        if row is None or not row.get("config_value"):
            return LocalLlmProviderConfig("local_agent", "Local Agent", "", "codex", "", True, 120), current
        raw = row["config_value"]
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8")
        try:
            payload = json.loads(self._fernet.decrypt(str(raw).encode("ascii")))
        except (InvalidToken, ValueError, TypeError) as exc:
            raise RuntimeError("local_llm_provider_config_unreadable") from exc
        if not isinstance(payload, Mapping):
            raise RuntimeError("local_llm_provider_config_invalid")
        return replace(self._config(payload),config_digest=hashlib.sha256(str(raw).encode()).hexdigest()), current

    async def get(self) -> LocalLlmProviderConfig:
        return (await self._record())[0]

    async def save(self, value: LocalLlmProviderWrite) -> LocalLlmProviderConfig:
        current, row = await self._record()
        if value.expected_revision is not None and value.expected_revision != current.revision:
            raise ProviderRevisionConflict("AI_PROVIDER_REVISION_CONFLICT")
        config = self._resolve(value, current)
        from dataclasses import replace
        config = replace(config, revision=current.revision + 1)
        plaintext = json.dumps(
            {
                "schemaVersion": 2,
                "revision": config.revision,
                "providerType": config.provider_type,
                "name": config.name,
                "baseUrl": config.base_url,
                "model": config.model,
                "apiKey": config.api_key,
                "enabled": config.enabled,
                "timeoutSeconds": config.timeout_seconds,
                "agentSessionDeviceId": config.agent_session_device_id,
            },
            separators=(",", ":"), ensure_ascii=False,
        ).encode()
        encrypted = self._fernet.encrypt(plaintext).decode("ascii")
        if row is None:
            result = await self.execute(
                "INSERT INTO config (config_key, config_value, description) "
                "SELECT ?, ?, ? WHERE NOT EXISTS (SELECT 1 FROM config WHERE config_key = ?)",
                (self.CONFIG_KEY, encrypted, self.DESCRIPTION, self.CONFIG_KEY),
            )
        else:
            result = await self.execute(
                "UPDATE config SET config_value = ?, description = ? WHERE config_key = ? AND config_value = ?",
                (encrypted, self.DESCRIPTION, self.CONFIG_KEY, row["config_value"]),
            )
        if getattr(result, "rowcount", 0) != 1:
            raise ProviderRevisionConflict("AI_PROVIDER_REVISION_CONFLICT")
        return replace(config,config_digest=hashlib.sha256(encrypted.encode()).hexdigest())

    async def resolve(self, value: LocalLlmProviderWrite) -> LocalLlmProviderConfig:
        current = await self.get()
        resolved = self._resolve(value, current)
        # Testing an unchanged settings form must retain the actual saved
        # revision/proof. Unsaved drafts must not borrow that authority.
        if replace(resolved, revision=current.revision, config_digest=current.config_digest) == current:
            return current
        return resolved

    @staticmethod
    def _resolve(value, current):
        same_provider = current.provider_type == value.provider_type and current.base_url == value.base_url.rstrip("/")
        api_key = (current.api_key if same_provider else "") if value.api_key is None else value.api_key.strip()
        if value.provider_type == "local_agent" and value.base_url.rstrip("/") == INSTALLED_AGENT:
            api_key = ""
        return LocalLlmProviderConfig(
            provider_type=value.provider_type,
            name=value.name or ("Local Agent" if value.provider_type == "local_agent" else "OpenAI Compatible"),
            base_url=value.base_url.rstrip("/"),
            model=value.model,
            api_key=api_key,
            enabled=value.enabled,
            timeout_seconds=value.timeout_seconds,
            agent_session_device_id=value.agent_session_device_id if 'agent_session_device_id' in value.model_fields_set else current.agent_session_device_id,
        )

    async def clear(self) -> None:
        raise ValueError("AI_PROVIDER_REQUIRED")

    @staticmethod
    def _config(payload: Mapping[str, Any]) -> LocalLlmProviderConfig:
        if int(payload.get("schemaVersion") or 0) not in {1, 2}:
            raise RuntimeError("local_llm_provider_config_version_unsupported")
        return LocalLlmProviderConfig(
            provider_type=str(payload.get("providerType") or "web_ai"),
            name=str(payload.get("name") or "Web-to-AI"),
            base_url=str(payload.get("baseUrl") or "").rstrip("/"),
            model=str(payload.get("model") or "gpt-4o-mini"),
            api_key=str(payload.get("apiKey") or ""),
            enabled=bool(payload.get("enabled", True)),
            timeout_seconds=max(1, min(int(payload.get("timeoutSeconds") or 120), 300)),
            revision=int(payload.get("revision", 0)),
            agent_session_device_id=payload.get('agentSessionDeviceId'),
        )


class LocalLlmService:
    """Basic one-shot local provider client compatible with existing LLM callers."""

    def __init__(self, store: LocalLlmProviderStore, *, native_completion=None) -> None:
        self._store = store
        self.native_completion = native_completion

    async def provider(self) -> dict[str, Any]:
        return (await self._store.get()).public()

    async def save_provider(self, value: LocalLlmProviderWrite) -> dict[str, Any]:
        return (await self._store.save(value)).public()

    async def clear_provider(self) -> dict[str, Any]:
        await self._store.clear()
        return (await self._store.get()).public()

    async def test_provider(
        self, value: LocalLlmProviderWrite | None = None
    ) -> dict[str, Any]:
        started = time.perf_counter()
        config = await self._store.resolve(value) if value is not None else await self._store.get()
        try:
            content, model, _ = await self._chat(
                config,
                messages=[
                    {"role": "system", "content": "Reply with one JSON object only."},
                    {"role": "user", "content": '{"request":"provider health check","response":{"status":"ok"}}'},
                ],
            )
            payload = _parse_json_object(content)
            return {
                "ok": isinstance(payload, Mapping),
                "model": model or config.model,
                "durationMs": round((time.perf_counter() - started) * 1000, 2),
                "error": None if isinstance(payload, Mapping) else "Provider did not return a JSON object",
            }
        except Exception as exc:  # noqa: BLE001 - secret-free health response
            return {
                "ok": False,
                "model": config.model,
                "durationMs": round((time.perf_counter() - started) * 1000, 2),
                "error": _provider_test_error(exc, config),
            }

    async def run_agent_decision(
        self, *, config: Mapping[str, Any], runtime: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        provider = await self._store.get()
        as_of = str(runtime.get("asOf") or "")
        messages = [
            {
                "role": "system",
                "content": (
                    "You are a standalone trading decision function. Use only the supplied point-in-time evidence. "
                    "Never create orders or override Risk or Exit Engine. Return exactly one JSON object with only: "
                    "action (OPEN_LONG|OPEN_SHORT|CLOSE|HOLD), confidence (0..1), reasonCodes (non-empty string array), "
                    "evidenceRefs (IDs from supplied bars only), asOf, validUntil. asOf must equal the supplied asOf."
                ),
            },
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "strategyPrompt": config.get("prompt"),
                        "contextFields": config.get("contextFields", []),
                        "toolPolicy": config.get("toolPolicy", []),
                        "asOf": as_of,
                        "runtime": runtime,
                    },
                    ensure_ascii=False, separators=(",", ":"), default=str,
                ),
            },
        ]
        content, _, _ = await self._chat(provider, messages=messages)
        parsed = _parse_json_object(content)
        if not isinstance(parsed, Mapping):
            raise RuntimeError("Local LLM response did not contain a JSON object")
        return parsed

    async def run(
        self,
        *,
        module: str,
        variables: Mapping[str, Any],
        template_id: str | None = None,
        request_id: str | None = None,
        max_attempts: int | None = None,
        timeout_seconds: int | None = None,
        _provider: LocalLlmProviderConfig | None = None,
        _binding: dict | None = None,
    ) -> LlmRunResult:
        del request_id, max_attempts
        started = time.perf_counter()
        provider = _provider or await self._store.get()
        if timeout_seconds is not None:
            provider = replace(provider,timeout_seconds=max(1,min(int(timeout_seconds),300)))
        system = (
            "Analyze the supplied local Strategy SPEC runtime data. Return one JSON object only, "
            "matching the output schema named in the input when present. Do not include Markdown."
        )
        rendered_prompt = variables.get("_renderedPrompt")
        user = (
            rendered_prompt.strip()
            if isinstance(rendered_prompt, str) and rendered_prompt.strip()
            else json.dumps(
                {"module": module, "templateId": template_id, "variables": variables},
                ensure_ascii=False, separators=(",", ":"), default=str,
            )
        )
        try:
            content, model, usage = await self._chat(
                provider,
                messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
                **({'expected_binding':_binding} if self.native_completion is not None and _binding is not None else {}),
            )
            parsed = _parse_json_object(content)
            return LlmRunResult(
                ok=True,
                text=content,
                json_payload=dict(parsed) if isinstance(parsed, Mapping) else None,
                error=None,
                duration_ms=(time.perf_counter() - started) * 1000,
                model=model or provider.model,
                log_id=None,
                request_payload=None,
                response_payload=None,
                token_usage=usage,
            )
        except Exception as exc:  # noqa: BLE001 - normalize provider errors without retaining payloads
            from src.copilot_service.failures import failure_code
            return LlmRunResult(
                ok=False, text=None, json_payload=None, error=failure_code(exc),
                duration_ms=(time.perf_counter() - started) * 1000, model=provider.model,
                log_id=None, request_payload=None, response_payload=None, token_usage=None,
            )

    async def _chat(
        self, config: LocalLlmProviderConfig, *, messages: list[dict[str, str]], expected_binding=None
    ) -> tuple[str, str | None, Mapping[str, Any] | None]:
        if config.provider_type == "web_ai":
            raise RuntimeError("Web-to-AI is no longer supported. Select Local Agent, OpenAI, or OpenAI compatible and save the configuration.")
        if not config.enabled:
            raise RuntimeError("Local LLM provider is disabled")
        if config.provider_type == "local_agent" and config.base_url == INSTALLED_AGENT:
            path=_agent_socket()
            if self.native_completion is not None and (config.agent_session_device_id or not path or not Path(path).is_socket()):
                return await self.native_completion(config,messages,expected_binding),config.model,None
            return await _chat_installed_agent(config, messages), config.model, None
        if not config.base_url:
            raise RuntimeError("Local LLM provider URL is not configured")
        url = _chat_url(config.base_url, config.provider_type)
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if config.api_key:
            headers["Authorization"] = f"Bearer {config.api_key}"
        payload = _chat_payload(config, messages)
        async with httpx.AsyncClient(timeout=float(config.timeout_seconds)) as client:
            response = await client.post(url, json=payload, headers=headers)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, Mapping):
            raise RuntimeError("Local LLM provider response is not a JSON object")
        content = _response_content(data)
        if not content:
            raise RuntimeError("Local LLM provider returned no content")
        usage = data.get("usage")
        return content, str(data.get("model") or "").strip() or None, usage if isinstance(usage, Mapping) else None


async def _chat_installed_agent(config: LocalLlmProviderConfig, messages: list[dict[str, str]]) -> str:
    path = _agent_socket()
    if not path:
        raise RuntimeError("LOCAL_AGENT_SOCKET_UNAVAILABLE")
    request = json.dumps({"model": config.model, "messages": messages, "timeout": config.timeout_seconds},
                         ensure_ascii=False, separators=(",", ":")).encode()
    if len(request) >= _AGENT_MESSAGE_LIMIT:
        raise RuntimeError("LOCAL_AGENT_INPUT_TOO_LARGE")
    try:
        async with asyncio.timeout(config.timeout_seconds):
            reader, writer = await asyncio.open_unix_connection(path, limit=_AGENT_RESPONSE_LIMIT)
            try:
                writer.write(request + b"\n")
                await writer.drain()
                response = json.loads(await reader.readline())
            finally:
                writer.close()
                await writer.wait_closed()
    except TimeoutError as exc:
        raise RuntimeError("LOCAL_AGENT_TIMEOUT") from exc
    except OSError as exc:
        raise RuntimeError("LOCAL_AGENT_SOCKET_UNAVAILABLE") from exc
    except ValueError as exc:
        raise RuntimeError("LOCAL_AGENT_INVALID_RESPONSE") from exc
    if not isinstance(response, Mapping):
        raise RuntimeError("LOCAL_AGENT_INVALID_RESPONSE")
    error = response.get("error")
    if isinstance(error, str) and error in {"LOCAL_AGENT_BUSY", "LOCAL_AGENT_MODEL_MISMATCH", "LOCAL_AGENT_TIMEOUT",
                                 "LOCAL_AGENT_REQUEST_FAILED", "LOCAL_AGENT_INVALID_RESPONSE",
                                 "LOCAL_AGENT_EXIT_FAILED", "LOCAL_AGENT_NOT_INSTALLED", "LOCAL_AGENT_EMPTY_RESPONSE",
                                 "LOCAL_AGENT_NETWORK_FAILED", "LOCAL_AGENT_AUTH_FAILED", "LOCAL_AGENT_RATE_LIMITED",
                                 "LOCAL_AGENT_INPUT_TOO_LARGE", "LOCAL_AGENT_OUTPUT_TOO_LARGE"}:
        raise RuntimeError(error)
    content = response.get("text")
    if not isinstance(content, str) or not content.strip():
        raise RuntimeError("LOCAL_AGENT_EMPTY_RESPONSE")
    return content.strip()


def _chat_url(base_url: str, provider_type: str) -> str:
    parsed = urlsplit(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise RuntimeError("Local LLM provider URL must use http or https")
    path = parsed.path.rstrip("/")
    if provider_type in {"local_agent", "openai", "openai_compatible"}:
        if path.endswith("/chat/completions"):
            resolved = path
        elif not path:
            resolved = "/v1/chat/completions"
        else:
            resolved = f"{path}/chat/completions"
    else:
        resolved = path if path and path != "/" else "/chat"
    return urlunsplit((parsed.scheme, parsed.netloc, resolved, parsed.query, parsed.fragment))


def _provider_test_error(exc: Exception, config: LocalLlmProviderConfig) -> str:
    if isinstance(exc, httpx.TimeoutException):
        return (
            f"The AI provider did not respond within {config.timeout_seconds} seconds. "
            "Check the provider service and network connection, then try again."
        )
    if isinstance(exc, httpx.ConnectError):
        return (
            "Could not connect to the AI provider. Check that the provider service is "
            "running and reachable from the trading system, then try again."
        )
    if isinstance(exc, httpx.HTTPStatusError):
        if config.provider_type == 'local_agent':
            try:
                detail = exc.response.json().get('detail', '')
            except (ValueError, AttributeError):
                detail = ''
            known = ('LOCAL_AGENT_NOT_INSTALLED', 'LOCAL_AGENT_REQUEST_FAILED', 'LOCAL_AGENT_EXIT_FAILED', 'LOCAL_AGENT_EMPTY_RESPONSE', 'LOCAL_AGENT_TIMEOUT', 'LOCAL_AGENT_BRIDGE_UNAUTHORIZED', 'LOCAL_AGENT_INVALID_RESPONSE', 'LOCAL_AGENT_INPUT_TOO_LARGE', 'LOCAL_AGENT_OUTPUT_TOO_LARGE')
            if isinstance(detail, str) and detail.split(':', 1)[0] in known:
                return detail.split(':', 1)[0] + ': ' + config.model
        return (
            f"The AI provider returned HTTP {exc.response.status_code}. "
            "Check the provider URL, credentials, and service logs, then try again."
        )
    if isinstance(exc, (json.JSONDecodeError, httpx.DecodingError)):
        return "The AI provider returned an invalid response. Check that the URL points to a compatible API."
    return str(exc) or "The AI provider test failed. Check the provider settings and try again."


def _chat_payload(
    config: LocalLlmProviderConfig, messages: list[dict[str, str]]
) -> dict[str, Any]:
    payload: dict[str, Any] = {"model": config.model, "messages": messages, "stream": False}
    if config.provider_type == "web_ai":
        # Web-to-AI keeps browser chat state unless callers explicitly start a
        # new session. Local inference is deliberately stateless, so every
        # decision starts from a clean web conversation.
        payload["is_new_session"] = True
    return payload


def _response_content(data: Mapping[str, Any]) -> str | None:
    choices = data.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], Mapping):
        message = choices[0].get("message")
        if isinstance(message, Mapping) and isinstance(message.get("content"), str):
            return message["content"].strip()
        if isinstance(choices[0].get("text"), str):
            return str(choices[0]["text"]).strip()
    for key in ("content", "text", "response", "output"):
        if isinstance(data.get(key), str):
            return str(data[key]).strip()
    return None


def _parse_json_object(text: str) -> Mapping[str, Any] | None:
    candidate = text.strip()
    if candidate.startswith("```"):
        candidate = candidate.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    try:
        value = json.loads(candidate)
    except ValueError:
        start, end = candidate.find("{"), candidate.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            value = json.loads(candidate[start : end + 1])
        except ValueError:
            return None
    return value if isinstance(value, Mapping) else None


__all__ = [
    "LocalLlmProviderStatus",
    "LocalLlmProviderStore",
    "LocalLlmProviderTestResult",
    "LocalLlmProviderWrite",
    "LocalLlmRunRequest",
    "LocalLlmService",
]
