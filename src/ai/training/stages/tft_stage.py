"""Temporal Fusion Transformer stage handler."""

from __future__ import annotations

from typing import MutableMapping

from .base import ModelStageBase, StageContext
from src.ai.timeseries.tft import train_tft_model
from src.ai.training.trainer import PredictionResult


class TFTStage(ModelStageBase):
    """Stage orchestrating TFT training lifecycle."""

    model_name = "tft"

    def train(
        self,
        job_id: str,
        context: StageContext,
        artifacts: MutableMapping[str, object],
    ) -> PredictionResult:
        result = train_tft_model(context.dataset, context.config, model_name=self.model_name)
        artifacts[self.model_name] = result
        return result


__all__ = ["TFTStage"]
