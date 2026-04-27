from __future__ import annotations

from .base import AgentDescriptor


DEFAULT_AGENTS: tuple[AgentDescriptor, ...] = (
    AgentDescriptor(
        agent_id="strategy_studio_agent",
        name="Strategy Studio Agent",
        description="Generate and operate Strategy Studio presets and workflows.",
    ),
)
