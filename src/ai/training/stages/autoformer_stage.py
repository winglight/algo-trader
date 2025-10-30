"""Autoformer stage handler."""

from __future__ import annotations

from typing import Mapping, MutableMapping

from .base import ModelStageBase, StageContext
from src.ai.finance_models.autoformer import train_autoformer_model
from src.ai.training.trainer import PredictionResult


class AutoformerStage(ModelStageBase):
    """Stage orchestrating Autoformer training lifecycle."""

    model_name = "autoformer"

    def prepare_datasets(
        self,
        payload: Mapping[str, object],
        config: Mapping[str, object],
    ) -> Mapping[str, object]:
        data_section = payload.get("data", {})
        if not isinstance(data_section, Mapping):
            raise TypeError("payload['data'] must be a mapping")
        dataset = data_section.get(self.model_name)
        if dataset is None:
            dataset = data_section.get(config.get("dataset_key", self.model_name))
        if dataset is None:
            raise KeyError(f"No dataset available for model '{self.model_name}'")
        if not isinstance(dataset, Mapping):
            raise TypeError("Autoformer dataset must be a mapping")
        return dataset

    def train(
        self,
        job_id: str,
        context: StageContext,
        artifacts: MutableMapping[str, object],
    ) -> PredictionResult:
        dataset = context.dataset
        if not isinstance(dataset, Mapping):
            raise TypeError("Autoformer dataset must be a mapping")
        series = dataset.get("series")
        targets = dataset.get("targets")
        if series is None or targets is None:
            raise KeyError("Autoformer dataset requires 'series' and 'targets'")
        result = train_autoformer_model(
            series,
            targets,
            config_mapping=context.config,
            model_name=self.model_name,
        )
        artifacts[self.model_name] = result
        return result


__all__ = ["AutoformerStage"]
