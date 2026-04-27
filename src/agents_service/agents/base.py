from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True, frozen=True)
class AgentDescriptor:
    agent_id: str
    name: str
    description: str
