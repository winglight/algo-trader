from __future__ import annotations

from src.agents_service.schemas import AgentChatSession, AgentMessage
from src.agents_service.service import AgentsService


def _session_with_pinescript_attachment() -> AgentChatSession:
    return AgentChatSession(
        sessionId="agent-session-test",
        agentId="strategy_studio_agent",
        title="Test",
        messages=[
            AgentMessage(
                messageId="msg-1",
                role="user",
                content="Strategy description\nUse Tension Flow with BOS filter on NQ/MNQ.",
                attachments=[
                    {
                        "name": "pinescript.pine",
                        "content": "//@version=5\nindicator('Tension Flow')",
                        "mimeType": "text/x-pinescript",
                    },
                    {
                        "name": "pinescript(2).pine",
                        "content": "//@version=5\nindicator('Tension Flow')",
                        "mimeType": "text/x-pinescript",
                    }
                ],
                createdAt="2026-06-22T00:00:00Z",
            )
        ],
        state="awaiting_user_input",
        artifacts=[],
        context={},
        createdAt="2026-06-22T00:00:00Z",
        updatedAt="2026-06-22T00:00:00Z",
    )


def test_algorithm_attachment_is_not_duplicated_as_strategy_request_file() -> None:
    service = AgentsService.__new__(AgentsService)

    variables = service._build_llm_variables(_session_with_pinescript_attachment())  # noqa: SLF001

    assert variables["latest_user_request"].startswith("Strategy description")
    assert [item["name"] for item in variables["files"]] == ["pinescript.pine"]
    assert "strategy_request.md" not in variables["attachment_context_hint"]
    assert AgentsService._has_algorithm_attachment(variables) is True  # noqa: SLF001
