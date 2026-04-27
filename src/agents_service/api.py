from __future__ import annotations

from datetime import datetime, UTC

from fastapi import APIRouter, HTTPException, Request, status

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


def _service(request: Request) -> AgentsService:
    service = getattr(request.app.state, "agents_service", None)
    if not isinstance(service, AgentsService):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Agents service is not configured",
        )
    return service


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
