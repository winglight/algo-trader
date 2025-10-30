"""N-HiTS stage handler."""

from __future__ import annotations

from typing import MutableMapping

from .base import ModelStageBase, StageContext
from src.ai.timeseries.nhits import train_nhits_model
from src.ai.training.trainer import PredictionResult


class NHitsStage(ModelStageBase):
    """Stage orchestrating N-HiTS training lifecycle."""

    model_name = "nhits"

    def train(
        self,
        job_id: str,
        context: StageContext,
        artifacts: MutableMapping[str, object],
    ) -> PredictionResult:
        result = train_nhits_model(context.dataset, context.config, model_name=self.model_name)
        artifacts[self.model_name] = result
        return result


__all__ = ["NHitsStage"]
