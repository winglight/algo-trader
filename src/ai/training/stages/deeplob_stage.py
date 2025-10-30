"""DeepLOB stage handler."""

from __future__ import annotations

from typing import Mapping, MutableMapping

from .base import ModelStageBase, StageContext
from src.ai.finance_models.deeplob import train_deeplob_model
from src.ai.training.trainer import PredictionResult


class DeepLOBStage(ModelStageBase):
    """Stage orchestrating DeepLOB training lifecycle."""

    model_name = "deeplob"

    def prepare_datasets(
        self,
        payload: Mapping[str, object],
        config: Mapping[str, object],
    ) -> Mapping[str, object]:
        data_section = payload.get("data", {})
        if not isinstance(data_section, Mapping):
            raise TypeError("payload['data'] must be a mapping")
        dataset_key = config.get("dataset_key") or self.model_name
        dataset = data_section.get(dataset_key)
        if dataset is None:
            dataset = data_section.get(self.model_name)
        if dataset is None:
            raise KeyError(f"No dataset available for model '{self.model_name}'")
        if not isinstance(dataset, Mapping):
            raise TypeError("DeepLOB dataset must be a mapping")
        return dataset

    def train(
        self,
        job_id: str,
        context: StageContext,
        artifacts: MutableMapping[str, object],
    ) -> PredictionResult:
        dataset = context.dataset
        if not isinstance(dataset, Mapping):
            raise TypeError("DeepLOB dataset must be a mapping")
        lob_tensor = dataset.get("lob_tensor")
        labels = dataset.get("labels")
        context_features = dataset.get("context_features")
        if lob_tensor is None or labels is None:
            raise KeyError("lob_tensor and labels are required for DeepLOB training")
        result = train_deeplob_model(
            lob_tensor,
            labels,
            context_features=context_features,
            config_mapping=context.config,
            model_name=self.model_name,
        )
        artifacts[self.model_name] = result
        return result


__all__ = ["DeepLOBStage"]
