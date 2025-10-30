"""PatchTST stage handler."""

from __future__ import annotations

from .base import ModelStageBase


class PatchTSTStage(ModelStageBase):
    """Stage orchestrating PatchTST training lifecycle."""

    model_name = "patchtst"


__all__ = ["PatchTSTStage"]
