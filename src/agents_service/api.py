from __future__ import annotations

from datetime import datetime, UTC

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field

from src.llm import LlmPromptTemplate, LlmProviderConfig, default_prompt_templates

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

router = APIRouter(tags=["agents"])


class LlmProviderConfigRequest(BaseModel):
    url: str = Field(default="")
    token: str = Field(default="")
    model: str = Field(default="gpt-4o-mini")
    timeout_seconds: int = Field(default=90, ge=1, le=600)
    is_new_session: bool = Field(default=True)


class LlmProviderConfigUpdateRequest(BaseModel):
    config: LlmProviderConfigRequest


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


def _service(request: Request) -> AgentsService:
    service = getattr(request.app.state, "agents_service", None)
    if not isinstance(service, AgentsService):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Agents service is not configured",
        )
    return service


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
        "url": config.url,
        "token": config.token,
        "model": config.model,
        "timeout_seconds": int(config.timeout_seconds),
        "is_new_session": bool(config.is_new_session),
    }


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
    }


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


@router.post("/agents/chat/sessions", response_model=AgentChatSession, summary="Create a chat session")
async def create_session(
    payload: AgentChatSessionCreateRequest,
    request: Request,
) -> AgentChatSession:
    service = _service(request)
    try:
        return await service.create_session(payload)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found") from exc


@router.get("/agents/chat/sessions", response_model=AgentChatSessionListResponse, summary="List chat sessions")
async def list_sessions(request: Request) -> AgentChatSessionListResponse:
    return _service(request).list_sessions()


@router.get("/agents/chat/sessions/{session_id}", response_model=AgentChatSession, summary="Get a chat session")
async def get_session(session_id: str, request: Request) -> AgentChatSession:
    try:
        return _service(request).get_session(session_id)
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
        return await _service(request).trigger_action(session_id, action_id)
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
    existing = store.get_config()
    raw_token = payload.config.token.strip()
    token = raw_token if raw_token else existing.token
    config = LlmProviderConfig(
        url=payload.config.url.strip(),
        token=token,
        model=payload.config.model.strip() or "gpt-4o-mini",
        timeout_seconds=max(int(payload.config.timeout_seconds), 1),
        is_new_session=bool(payload.config.is_new_session),
    )
    saved, updated_at = await store.save_config(config)
    return {"config": _serialize_llm_provider_config(saved), "updated_at": updated_at}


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
    templates = store.list_templates() or default_prompt_templates()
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


@router.post("/agents/llm/run", summary="Run a unified LLM prompt")
async def run_llm_prompt(payload: LlmRunRequest, request: Request) -> dict[str, object]:
    service = _llm_service(request)
    module = payload.module.strip().lower()
    if not module:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="module is required")
    result = await service.run(
        module=module,
        template_id=payload.template_id,
        variables=payload.variables,
        request_id=payload.request_id,
    )
    return {
        "ok": result.ok,
        "text": result.text,
        "json": result.json_payload,
        "error": result.error,
        "duration_ms": result.duration_ms,
        "model": result.model,
        "log_id": result.log_id,
    }


@router.post("/agents/llm/chat", summary="Run a unified LLM prompt via chat alias")
async def run_llm_chat(payload: LlmRunRequest, request: Request) -> dict[str, object]:
    return await run_llm_prompt(payload, request)


@router.post("/agents/llm/templates/run", summary="Run a unified LLM template via templates alias")
async def run_llm_template_alias(payload: LlmRunRequest, request: Request) -> dict[str, object]:
    return await run_llm_prompt(payload, request)
