"""LightGBM stage handler."""

from __future__ import annotations

from .base import ModelStageBase


class LightGBMStage(ModelStageBase):
    """Stage orchestrating LightGBM training lifecycle."""

    model_name = "lightgbm"


__all__ = ["LightGBMStage"]
