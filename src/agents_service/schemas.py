from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class AgentDefinition(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    agent_id: str = Field(alias="agentId")
    name: str
    description: str
    status: Literal["enabled", "disabled"] = "enabled"
    capabilities: list[str] = Field(default_factory=list)
    examples: list[str] = Field(default_factory=list)
    created_at: str | None = Field(default=None, alias="createdAt")
    updated_at: str | None = Field(default=None, alias="updatedAt")


class AgentListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    items: list[AgentDefinition] = Field(default_factory=list)
    updated_at: str | None = Field(default=None, alias="updatedAt")


class AgentMessage(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    message_id: str = Field(alias="messageId")
    role: Literal["system", "user", "assistant", "tool"] = "user"
    content: str
    attachments: list[dict[str, Any]] = Field(default_factory=list)
    created_at: str = Field(alias="createdAt")
    actions: list["AgentUiAction"] = Field(default_factory=list)


class AgentUiAction(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    action_id: str = Field(alias="actionId")
    label: str
    command: str
    requires_confirmation: bool = Field(default=False, alias="requiresConfirmation")
    variant: Literal["primary", "secondary"] = "secondary"


class AgentArtifact(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    artifact_id: str = Field(alias="artifactId")
    type: str
    title: str
    content: Any = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(alias="createdAt")


class AgentLlmLog(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str | None = None
    timestamp: str | None = None
    module: str | None = None
    template_group: str | None = Field(default=None, alias="templateGroup")
    template_id: str | None = Field(default=None, alias="templateId")
    status: str | None = None
    duration_ms: float | None = Field(default=None, alias="durationMs")
    request_payload: Any = Field(default=None, alias="requestPayload")
    response_payload: Any = Field(default=None, alias="responsePayload")
    error: str | None = None
    model: str | None = None
    request_id: str | None = Field(default=None, alias="requestId")


class AgentChatSession(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    session_id: str = Field(alias="sessionId")
    agent_id: str = Field(alias="agentId")
    title: str
    messages: list[AgentMessage] = Field(default_factory=list)
    state: str = "draft"
    artifacts: list[AgentArtifact] = Field(default_factory=list)
    context: dict[str, Any] = Field(default_factory=dict)
    llm_logs: list[AgentLlmLog] = Field(default_factory=list, alias="llmLogs")
    created_at: str = Field(alias="createdAt")
    updated_at: str = Field(alias="updatedAt")


class AgentChatSessionListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    items: list[AgentChatSession] = Field(default_factory=list)
    updated_at: str | None = Field(default=None, alias="updatedAt")


class AgentChatSessionCreateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    agent_id: str = Field(alias="agentId")
    title: str | None = None
    initial_message: str | None = Field(default=None, alias="initialMessage")
    context: dict[str, Any] = Field(default_factory=dict)


class AgentChatSessionMessageCreateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    role: Literal["system", "user", "assistant", "tool"] = "user"
    content: str
    attachments: list[dict[str, Any]] = Field(default_factory=list)


class AgentRunStep(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    step_id: str = Field(alias="stepId")
    title: str
    status: Literal["pending", "running", "completed", "failed"] = "pending"


class AgentActionRun(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    run_id: str = Field(alias="runId")
    session_id: str = Field(alias="sessionId")
    agent_id: str = Field(alias="agentId")
    action_id: str = Field(alias="actionId")
    status: Literal["queued", "running", "completed", "failed", "cancelled"] = "queued"
    progress: int = 0
    steps: list[AgentRunStep] = Field(default_factory=list)
    created_at: str = Field(alias="createdAt")
    updated_at: str = Field(alias="updatedAt")
    started_at: str | None = Field(default=None, alias="startedAt")
    finished_at: str | None = Field(default=None, alias="finishedAt")
    estimated_duration_ms: int | None = Field(default=None, alias="estimatedDurationMs")
    error: str | None = None


class AgentRunEvent(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    event_id: str = Field(alias="eventId")
    run_id: str = Field(alias="runId")
    kind: str
    message: str
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(alias="createdAt")


class AgentRunListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    items: list[AgentActionRun] = Field(default_factory=list)
    updated_at: str | None = Field(default=None, alias="updatedAt")


class AgentRunEventListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    items: list[AgentRunEvent] = Field(default_factory=list)


class AgentActionTriggerResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    run: AgentActionRun


class HealthResponse(BaseModel):
    status: str
    service: str
    timestamp: datetime
