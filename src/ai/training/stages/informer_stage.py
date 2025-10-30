"""Informer stage handler."""

from __future__ import annotations

from typing import Mapping, MutableMapping

from .base import ModelStageBase, StageContext
from src.ai.finance_models.informer import train_informer_model
from src.ai.training.trainer import PredictionResult


class InformerStage(ModelStageBase):
    """Stage orchestrating Informer training lifecycle."""

    model_name = "informer"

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
            raise TypeError("Informer dataset must be a mapping")
        return dataset

    def train(
        self,
        job_id: str,
        context: StageContext,
        artifacts: MutableMapping[str, object],
    ) -> PredictionResult:
        dataset = context.dataset
        if not isinstance(dataset, Mapping):
            raise TypeError("Informer dataset must be a mapping")
        series = dataset.get("series")
        targets = dataset.get("targets")
        covariates = dataset.get("known_covariates")
        if series is None or targets is None:
            raise KeyError("Informer dataset requires 'series' and 'targets'")
        result = train_informer_model(
            series,
            targets,
            known_covariates=covariates,
            config_mapping=context.config,
            model_name=self.model_name,
        )
        artifacts[self.model_name] = result
        return result


__all__ = ["InformerStage"]
