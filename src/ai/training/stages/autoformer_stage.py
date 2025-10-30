"""Autoformer stage handler."""

from __future__ import annotations

from .base import ModelStageBase


class AutoformerStage(ModelStageBase):
    """Stage orchestrating Autoformer training lifecycle."""

    model_name = "autoformer"


__all__ = ["AutoformerStage"]
