"""DeepLOB stage handler."""

from __future__ import annotations

from .base import ModelStageBase


class DeepLOBStage(ModelStageBase):
    """Stage orchestrating DeepLOB training lifecycle."""

    model_name = "deeplob"


__all__ = ["DeepLOBStage"]
