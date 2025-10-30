"""LightGBM stage handler."""

from __future__ import annotations

from typing import Mapping, MutableMapping, Sequence

from .base import ModelStageBase, StageContext
from src.ai.finance_models.lightgbm_model import train_lightgbm_model
from src.ai.training.trainer import PredictionResult


class LightGBMStage(ModelStageBase):
    """Stage orchestrating LightGBM training lifecycle."""

    model_name = "lightgbm"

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
            raise TypeError("LightGBM dataset must be a mapping")
        return dataset

    def train(
        self,
        job_id: str,
        context: StageContext,
        artifacts: MutableMapping[str, object],
    ) -> PredictionResult:
        dataset = context.dataset
        if not isinstance(dataset, Mapping):
            raise TypeError("LightGBM dataset must be a mapping")
        features = dataset.get("features")
        labels = dataset.get("labels")
        feature_names = dataset.get("feature_names")
        if features is None or labels is None:
            raise KeyError("LightGBM dataset requires 'features' and 'labels'")
        if feature_names is not None and not isinstance(feature_names, Sequence):
            raise TypeError("feature_names must be a sequence")
        result = train_lightgbm_model(
            features,
            labels,
            feature_names=feature_names,
            config_mapping=context.config,
            model_name=self.model_name,
        )
        artifacts[self.model_name] = result
        return result


__all__ = ["LightGBMStage"]
