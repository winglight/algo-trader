from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, UTC

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect, status
from pydantic import BaseModel, Field

from src.llm import LlmPromptTemplate, LlmProviderConfig

from .schemas import (
    AgentActionTriggerResponse,
    AgentChatSession,
    AgentChatSessionCreateRequest,
    AgentChatSessionListResponse,
    AgentChatSessionMessageCreateRequest,
    AgentDefinition,
    AgentListResponse,
    AgentRunEventListResponse,
    AgentRunListResponse,
    HealthResponse,
)
from .service import AgentsService
from .cloud_credits import cloud_credit_context_from_headers
from .cloud_credits import report_llm_token_usage

router = APIRouter(tags=["agents"])


class LlmProviderConfigRequest(BaseModel):
    provider_id: str = Field(default="web-ai", alias="providerId")
    provider: str = Field(default="local_http")
    name: str = Field(default="Web AI")
    enabled: bool = Field(default=True)
    url: str = Field(default="")
    base_url: str | None = Field(default=None, alias="baseUrl")
    token: str = Field(default="")
    model: str = Field(default="gpt-4o-mini")
    timeout_seconds: int = Field(default=300, ge=1, le=600)
    is_new_session: bool = Field(default=True)


class LlmProviderConfigUpdateRequest(BaseModel):
    config: LlmProviderConfigRequest


class LlmProviderRegistryUpdateRequest(BaseModel):
    providers: list[LlmProviderConfigRequest] = Field(default_factory=list)
    active_provider_id: str | None = Field(default=None, alias="activeProviderId")


class LlmProviderHealthCheckRequest(BaseModel):
    config: LlmProviderConfigRequest


class LlmPromptTemplateRequest(BaseModel):
    id: str
    module: str
    group: str = Field(default="default")
    name: str
    template: str
    description: str | None = None
    output_schema_hint: str | None = None
    enabled: bool = True
    updated_at: str | None = None


class LlmPromptTemplateUpdateRequest(BaseModel):
    templates: list[LlmPromptTemplateRequest] = Field(default_factory=list)


class LlmRunRequest(BaseModel):
    module: str
    template_id: str | None = None
    variables: dict[str, object] = Field(default_factory=dict)
    request_id: str | None = None


class AgentsGuestMigrationRequest(BaseModel):
    target_user_id: str = Field(alias="targetUserId")
    target_tenant_id: str = Field(alias="targetTenantId")


def _service(request: Request) -> AgentsService:
    service = getattr(request.app.state, "agents_service", None)
    if not isinstance(service, AgentsService):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Agents service is not configured",
        )
    return service


def _language_from_headers(request: Request) -> str | None:
    language = str(request.headers.get("x-cloud-user-language") or "").strip().lower()
    return language if language in {"en", "zh"} else None


def _apply_language_context(context: dict[str, object], language: str | None) -> dict[str, object]:
    if not language:
        return context
    next_context = dict(context)
    next_context["user_language"] = language
    next_context["response_language"] = "Chinese" if language == "zh" else "English"
    return next_context


def _apply_cloud_session_context(context: dict[str, object], request: Request) -> dict[str, object]:
    next_context = dict(context)
    cloud_headers = {
        "__cloudUserId__": str(request.headers.get("x-cloud-user-id") or "").strip(),
        "__cloudTenantId__": str(request.headers.get("x-cloud-tenant-id") or "").strip(),
        "__cloudSessionId__": str(request.headers.get("x-cloud-session-id") or "").strip(),
        "__cloudRoles__": str(request.headers.get("x-cloud-roles") or "").strip(),
        "__cloudIsAdmin__": str(request.headers.get("x-cloud-is-admin") or "").strip(),
        "__cloudUserLanguage__": str(request.headers.get("x-cloud-user-language") or "").strip(),
    }
    for key, value in cloud_headers.items():
        if value:
            next_context[key] = value
    return next_context


def _llm_config_store(request: Request):
    store = getattr(request.app.state, "llm_config_store", None)
    if store is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="LLM config store unavailable")
    return store


def _llm_template_store(request: Request):
    store = getattr(request.app.state, "llm_template_store", None)
    if store is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="LLM template store unavailable")
    return store


def _llm_log_store(request: Request):
    store = getattr(request.app.state, "llm_log_store", None)
    if store is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="LLM log store unavailable")
    return store


def _llm_service(request: Request):
    service = getattr(request.app.state, "llm_service", None)
    if service is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="LLM service unavailable")
    return service


def _serialize_llm_provider_config(config: LlmProviderConfig) -> dict[str, object]:
    return {
        "providerId": config.provider_id,
        "provider": config.provider,
        "name": config.name,
        "enabled": bool(config.enabled),
        "url": config.url,
        "baseUrl": config.url,
        "token": config.token,
        "model": config.model,
        "timeout_seconds": int(config.timeout_seconds),
        "timeoutSeconds": int(config.timeout_seconds),
        "is_new_session": bool(config.is_new_session),
        "isNewSession": bool(config.is_new_session),
    }


def _to_llm_provider_config(payload: LlmProviderConfigRequest, existing: LlmProviderConfig | None = None) -> LlmProviderConfig:
    current = existing or LlmProviderConfig()
    raw_token = payload.token.strip()
    token = raw_token if raw_token else current.token
    url = (payload.base_url or payload.url).strip()
    provider_id = payload.provider_id.strip() or current.provider_id or "web-ai"
    provider = payload.provider.strip().lower() or current.provider or "local_http"
    name = payload.name.strip() or current.name or provider_id
    return LlmProviderConfig(
        provider_id=provider_id,
        provider=provider,
        name=name,
        enabled=bool(payload.enabled),
        url=url,
        token=token,
        model=payload.model.strip() or current.model or "gpt-4o-mini",
        timeout_seconds=max(int(payload.timeout_seconds), 1),
        is_new_session=bool(payload.is_new_session),
    )


def _serialize_llm_template(template: LlmPromptTemplate) -> dict[str, object]:
    return {
        "id": template.id,
        "module": template.module,
        "group": template.group,
        "name": template.name,
        "template": template.template,
        "description": template.description,
        "output_schema_hint": template.output_schema_hint,
        "enabled": template.enabled,
        "updated_at": template.updated_at,
    }


def _serialize_llm_log(entry: object) -> dict[str, object]:
    item = entry
    return {
        "id": getattr(item, "id", None),
        "timestamp": getattr(item, "timestamp", None).isoformat() if getattr(item, "timestamp", None) else None,
        "module": getattr(item, "module", None),
        "template_group": getattr(item, "template_group", None),
        "template_id": getattr(item, "template_id", None),
        "status": getattr(item, "status", None),
        "duration_ms": getattr(item, "duration_ms", None),
        "request_payload": getattr(item, "request_payload", None),
        "response_payload": getattr(item, "response_payload", None),
        "error": getattr(item, "error", None),
        "model": getattr(item, "model", None),
        "request_id": getattr(item, "request_id", None),
        "token_usage": getattr(item, "token_usage", None),
    }


@router.get("/healthz", response_model=HealthResponse, summary="Agents service liveness probe")
async def healthz() -> HealthResponse:
    return HealthResponse(status="ok", service="agents", timestamp=datetime.now(UTC))


@router.get("/readyz", summary="Agents service readiness probe")
async def readyz(request: Request) -> dict[str, object]:
    service = _service(request)
    return {
        "status": "ready",
        "service": "agents",
        "defaultAgent": service.settings.default_agent,
        "strategyStudioUrl": service.settings.strategy_studio_url,
        "guestAccessEnabled": service.settings.guest_access_enabled,
    }


@router.websocket("/ws/events")
@router.websocket("/agents/ws/events")
async def websocket_events(websocket: WebSocket) -> None:
    await websocket.accept()
    subscribed_topics: set[str] = set()
    listener_tasks: dict[str, asyncio.Task[None]] = {}
    send_lock = asyncio.Lock()

    async def _send(payload: dict[str, object]) -> None:
        async with send_lock:
            await websocket.send_json(payload)

    async def _stop_listener(topic: str) -> None:
        task = listener_tasks.pop(topic, None)
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def _start_listener(topic: str) -> None:
        if topic in listener_tasks:
            return
        publisher = getattr(websocket.app.state, "event_publisher", None)
        if publisher is None:
            return

        async def _relay() -> None:
            listener = await publisher.listen(topic)
            try:
                async for message in listener:
                    await _send({"type": "event", "event": topic, "payload": message})
            finally:
                await listener.aclose()

        listener_tasks[topic] = asyncio.create_task(_relay())

    try:
        while True:
            payload = await websocket.receive_json()
            if not isinstance(payload, dict):
                await _send({"type": "error", "message": "Payload must be an object"})
                continue
            action = str(payload.get("action") or "").strip().lower()
            topics = [
                str(topic).strip()
                for topic in payload.get("topics", [])
                if isinstance(topic, str) and topic.strip()
            ]
            if action == "subscribe":
                subscribed_topics.update(topics)
                for topic in topics:
                    await _start_listener(topic)
                await _send({"type": "ack", "action": "subscribe", "topics": sorted(subscribed_topics)})
                continue
            if action == "unsubscribe":
                for topic in topics:
                    subscribed_topics.discard(topic)
                    await _stop_listener(topic)
                await _send({"type": "ack", "action": "unsubscribe", "topics": sorted(subscribed_topics)})
                continue
            if action == "ping":
                await _send({"type": "pong"})
                continue
            await _send({"type": "error", "message": "Unsupported action"})
    except WebSocketDisconnect:
        return
    finally:
        for topic in list(listener_tasks):
            await _stop_listener(topic)


@router.get("/agents", response_model=AgentListResponse, summary="List registered agents")
async def list_agents(request: Request) -> AgentListResponse:
    return _service(request).list_agents()


@router.get("/agents/runs", response_model=AgentRunListResponse, summary="List agent action runs")
async def list_runs(request: Request) -> AgentRunListResponse:
    return _service(request).list_runs()


@router.get("/agents/runs/{run_id}", summary="Get agent action run")
async def get_run(run_id: str, request: Request) -> dict[str, object]:
    try:
        return _service(request).get_run(run_id).model_dump(by_alias=True)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc


@router.get("/agents/runs/{run_id}/events", response_model=AgentRunEventListResponse, summary="List agent run events")
async def get_run_events(run_id: str, request: Request) -> AgentRunEventListResponse:
    try:
        return _service(request).get_run_events(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc


@router.post("/agents/runs/{run_id}/cancel", summary="Cancel agent action run")
async def cancel_run(run_id: str, request: Request) -> dict[str, object]:
    try:
        return (await _service(request).cancel_run(run_id)).model_dump(by_alias=True)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc


@router.post("/agents/runs/{run_id}/retry", summary="Retry failed agent action run")
async def retry_run(run_id: str, request: Request) -> dict[str, object]:
    try:
        return (await _service(request).retry_run(run_id)).model_dump(by_alias=True)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc


@router.post("/agents/chat/sessions", response_model=AgentChatSession, summary="Create a chat session")
async def create_session(
    payload: AgentChatSessionCreateRequest,
    request: Request,
) -> AgentChatSession:
    service = _service(request)
    try:
        payload.context = _apply_language_context(
            _apply_cloud_session_context(payload.context, request),
            _language_from_headers(request),
        )
        return await service.create_session(payload)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found") from exc


@router.get("/agents/chat/sessions", response_model=AgentChatSessionListResponse, summary="List chat sessions")
async def list_sessions(request: Request) -> AgentChatSessionListResponse:
    return _service(request).list_sessions()


@router.post("/internal/admin/agents/guest-migration", summary="Migrate guest agent resources to an admin")
async def internal_admin_agents_guest_migration(
    payload: AgentsGuestMigrationRequest,
    request: Request,
) -> dict[str, object]:
    try:
        return await _service(request).migrate_guest_resources_to_admin(
            target_user_id=payload.target_user_id,
            target_tenant_id=payload.target_tenant_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/agents/chat/sessions/{session_id}", response_model=AgentChatSession, summary="Get a chat session")
async def get_session(session_id: str, request: Request) -> AgentChatSession:
    try:
        return _service(request).get_session(session_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found") from exc


@router.delete("/agents/chat/sessions/{session_id}", summary="Delete a chat session")
async def delete_session(session_id: str, request: Request) -> dict[str, object]:
    try:
        return await _service(request).delete_session(session_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found") from exc


@router.post(
    "/agents/chat/sessions/{session_id}/messages",
    response_model=AgentChatSession,
    summary="Append a message to a chat session",
)
async def append_message(
    session_id: str,
    payload: AgentChatSessionMessageCreateRequest,
    request: Request,
) -> AgentChatSession:
    try:
        return await _service(request).append_message(session_id, payload)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found") from exc


@router.post(
    "/agents/chat/sessions/{session_id}/actions/{action_id}",
    response_model=AgentActionTriggerResponse,
    summary="Queue an action run for a chat session",
)
async def trigger_action(
    session_id: str,
    action_id: str,
    request: Request,
) -> AgentActionTriggerResponse:
    try:
        return await _service(request).trigger_action(
            session_id,
            action_id,
            credit_context=cloud_credit_context_from_headers(request.headers),
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found") from exc


@router.get("/agents/{agent_id}", response_model=AgentDefinition, summary="Get agent definition")
async def get_agent(agent_id: str, request: Request) -> AgentDefinition:
    try:
        return _service(request).get_agent(agent_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found") from exc


@router.get("/agents/{agent_id}/examples", summary="Get example prompts for an agent")
async def get_agent_examples(agent_id: str, request: Request) -> dict[str, object]:
    try:
        agent = _service(request).get_agent(agent_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found") from exc
    return {"agentId": agent.agent_id, "examples": agent.examples}


@router.get("/agents/llm/config", summary="Fetch unified LLM provider configuration")
async def get_llm_config(request: Request) -> dict[str, object]:
    store = _llm_config_store(request)
    config = store.get_config()
    return {"config": _serialize_llm_provider_config(config), "updated_at": store.updated_at}


@router.put("/agents/llm/config", summary="Update unified LLM provider configuration")
async def update_llm_config(payload: LlmProviderConfigUpdateRequest, request: Request) -> dict[str, object]:
    store = _llm_config_store(request)
    existing = next(
        (item for item in store.list_providers() if item.provider_id == (payload.config.provider_id.strip() or store.get_active_provider_id())),
        store.get_config(),
    )
    config = _to_llm_provider_config(payload.config, existing)
    saved, updated_at = await store.save_config(config)
    return {"config": _serialize_llm_provider_config(saved), "updated_at": updated_at}


@router.get("/agents/llm/providers", summary="List configured LLM providers")
async def list_llm_providers(request: Request) -> dict[str, object]:
    store = _llm_config_store(request)
    providers = store.list_providers()
    return {
        "providers": [_serialize_llm_provider_config(item) for item in providers],
        "activeProviderId": store.get_active_provider_id(),
        "updated_at": store.updated_at,
    }


@router.post("/agents/llm/providers", summary="Create a LLM provider")
async def create_llm_provider(payload: LlmProviderConfigRequest, request: Request) -> dict[str, object]:
    store = _llm_config_store(request)
    existing = next((item for item in store.list_providers() if item.provider_id == payload.provider_id.strip()), None)
    if existing is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Provider already exists")
    config = _to_llm_provider_config(payload)
    saved, updated_at = await store.save_provider(config, set_active=False)
    return {"provider": _serialize_llm_provider_config(saved), "updated_at": updated_at}


@router.put("/agents/llm/providers/{provider_id}", summary="Update a LLM provider")
async def update_llm_provider(provider_id: str, payload: LlmProviderConfigRequest, request: Request) -> dict[str, object]:
    store = _llm_config_store(request)
    existing = next((item for item in store.list_providers() if item.provider_id == provider_id), None)
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Provider not found")
    config = _to_llm_provider_config(
        payload.model_copy(update={"provider_id": provider_id}),
        existing,
    )
    saved, updated_at = await store.save_provider(config, set_active=provider_id == store.get_active_provider_id())
    return {"provider": _serialize_llm_provider_config(saved), "updated_at": updated_at}


@router.delete("/agents/llm/providers/{provider_id}", summary="Delete a LLM provider")
async def delete_llm_provider(provider_id: str, request: Request) -> dict[str, object]:
    store = _llm_config_store(request)
    if not any(item.provider_id == provider_id for item in store.list_providers()):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Provider not found")
    providers, updated_at = await store.delete_provider(provider_id)
    return {
        "providers": [_serialize_llm_provider_config(item) for item in providers],
        "activeProviderId": store.get_active_provider_id(),
        "updated_at": updated_at,
    }


@router.put("/agents/llm/providers", summary="Replace LLM provider registry")
async def replace_llm_provider_registry(payload: LlmProviderRegistryUpdateRequest, request: Request) -> dict[str, object]:
    store = _llm_config_store(request)
    existing_by_id = {item.provider_id: item for item in store.list_providers()}
    providers = [
        _to_llm_provider_config(item, existing_by_id.get(item.provider_id.strip()))
        for item in payload.providers
    ]
    saved, updated_at = await store.save_provider_registry(
        providers,
        active_provider_id=payload.active_provider_id,
    )
    return {
        "providers": [_serialize_llm_provider_config(item) for item in saved],
        "activeProviderId": store.get_active_provider_id(),
        "updated_at": updated_at,
    }


@router.post("/agents/llm/healthz", summary="Probe upstream LLM provider health")
async def test_llm_health(payload: LlmProviderHealthCheckRequest, request: Request) -> dict[str, object]:
    service = _llm_service(request)
    config = LlmProviderConfig(
        url=payload.config.url.strip(),
        token=payload.config.token.strip(),
        model="healthz",
        timeout_seconds=max(int(payload.config.timeout_seconds), 1),
        is_new_session=True,
    )
    return await service.check_health(config_override=config)


@router.get("/agents/llm/templates", summary="List unified LLM prompt templates")
async def list_llm_templates(request: Request) -> dict[str, object]:
    store = _llm_template_store(request)
    templates = store.list_templates()
    return {"templates": [_serialize_llm_template(item) for item in templates], "updated_at": store.updated_at}


@router.put("/agents/llm/templates", summary="Update unified LLM prompt templates")
async def update_llm_templates(payload: LlmPromptTemplateUpdateRequest, request: Request) -> dict[str, object]:
    store = _llm_template_store(request)
    now = datetime.now(UTC).isoformat()
    templates = [
        LlmPromptTemplate(
            id=item.id.strip(),
            module=item.module.strip().lower(),
            group=(item.group or "default").strip().lower() or "default",
            name=item.name.strip(),
            template=item.template,
            description=item.description,
            output_schema_hint=item.output_schema_hint,
            enabled=bool(item.enabled),
            updated_at=item.updated_at or now,
        )
        for item in payload.templates
    ]
    saved, updated_at = await store.save_templates(templates)
    return {"templates": [_serialize_llm_template(item) for item in saved], "updated_at": updated_at}


@router.get("/agents/llm/logs", summary="List unified LLM request logs")
async def list_llm_logs(
    request: Request,
    limit: int = 20,
    day: str | None = None,
    module: str | None = None,
    template_id: str | None = None,
    group: str | None = None,
) -> dict[str, object]:
    store = _llm_log_store(request)
    if isinstance(day, str) and day.strip():
        try:
            selected_day = datetime.fromisoformat(day).date()
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="day must be YYYY-MM-DD") from exc
    else:
        selected_day = datetime.now().astimezone().date()
    entries = store.fetch_recent(limit=limit, day=selected_day, module=module, group=group, template_id=template_id)
    return {"items": [_serialize_llm_log(item) for item in entries], "total": len(entries), "day": selected_day.isoformat()}


@router.get("/agents/llm/logs/{log_id}", summary="Fetch a unified LLM request log")
async def get_llm_log(log_id: str, request: Request) -> dict[str, object]:
    entry = _llm_log_store(request).fetch_by_id(log_id)
    if entry is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="LLM log not found")
    return _serialize_llm_log(entry)


@router.post("/agents/llm/run", summary="Run a unified LLM prompt")
async def run_llm_prompt(payload: LlmRunRequest, request: Request) -> dict[str, object]:
    service = _llm_service(request)
    module = payload.module.strip().lower()
    if not module:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="module is required")
    variables = _apply_language_context(payload.variables, _language_from_headers(request))
    result = await service.run(
        module=module,
        template_id=payload.template_id,
        variables=variables,
        request_id=payload.request_id,
    )
    settings = getattr(request.app.state, "settings", None)
    if result.ok:
        await report_llm_token_usage(
            platform_url=getattr(settings, "cloud_platform_url", None),
            service_secret=getattr(settings, "cloud_service_shared_secret", None),
            headers=request.headers,
            module=module,
            model=result.model,
            request_id=payload.request_id,
            log_id=result.log_id,
            token_usage=result.token_usage,
        )
    return {
        "ok": result.ok,
        "text": result.text,
        "json": result.json_payload,
        "error": result.error,
        "duration_ms": result.duration_ms,
        "model": result.model,
        "log_id": result.log_id,
        "token_usage": result.token_usage,
    }


@router.post("/agents/llm/chat", summary="Run a unified LLM prompt via chat alias")
async def run_llm_chat(payload: LlmRunRequest, request: Request) -> dict[str, object]:
    return await run_llm_prompt(payload, request)


@router.post("/agents/llm/templates/run", summary="Run a unified LLM template via templates alias")
async def run_llm_template_alias(payload: LlmRunRequest, request: Request) -> dict[str, object]:
    return await run_llm_prompt(payload, request)
