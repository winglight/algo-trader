"""Temporal Fusion Transformer stage handler."""

from __future__ import annotations

from .base import ModelStageBase


class TFTStage(ModelStageBase):
    """Stage orchestrating TFT training lifecycle."""

    model_name = "tft"


__all__ = ["TFTStage"]
