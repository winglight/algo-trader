"""PatchTST stage handler."""

from __future__ import annotations

from typing import MutableMapping

from .base import ModelStageBase, StageContext
from src.ai.timeseries.patchtst import train_patchtst_model
from src.ai.training.trainer import PredictionResult


class PatchTSTStage(ModelStageBase):
    """Stage orchestrating PatchTST training lifecycle."""

    model_name = "patchtst"

    def train(
        self,
        job_id: str,
        context: StageContext,
        artifacts: MutableMapping[str, object],
    ) -> PredictionResult:
        result = train_patchtst_model(context.dataset, context.config, model_name=self.model_name)
        artifacts[self.model_name] = result
        return result


__all__ = ["PatchTSTStage"]
