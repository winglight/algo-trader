"""N-HiTS stage handler."""

from __future__ import annotations

from .base import ModelStageBase


class NHitsStage(ModelStageBase):
    """Stage orchestrating N-HiTS training lifecycle."""

    model_name = "nhits"


__all__ = ["NHitsStage"]
