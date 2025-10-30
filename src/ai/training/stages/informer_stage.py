"""Informer stage handler."""

from __future__ import annotations

from .base import ModelStageBase


class InformerStage(ModelStageBase):
    """Stage orchestrating Informer training lifecycle."""

    model_name = "informer"


__all__ = ["InformerStage"]
