from __future__ import annotations

from types import UnionType
from typing import Union, get_args, get_origin

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from pydantic import BaseModel, ValidationError

from src.screeners.routes import router as screeners_router
from src.server.routes import include_routes
from src.strategy_spec_service.api import router as strategy_spec_router
from src.strategy_spec_service.local_llm_api import router as local_llm_router
from src.strategy_spec_service.runtime_evaluation_schemas import (
    StrategySpecRuntimeEvaluationSettings,
    StrategySpecRuntimeEvaluationSettingsUpdateRequest,
)
from src.strategy_spec_service.schemas import StrategySpecRiskEEEditableApplyRequest


server_app = FastAPI()
include_routes(server_app)


def _model_types(annotation: object) -> set[type[BaseModel]]:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return {annotation}
    origin = get_origin(annotation)
    if origin in {list, tuple, set, dict, Union, UnionType}:
        models: set[type[BaseModel]] = set()
        for argument in get_args(annotation):
            models.update(_model_types(argument))
        return models
    return set()


def _response_model_graph(annotation: object) -> set[type[BaseModel]]:
    pending = list(_model_types(annotation))
    discovered: set[type[BaseModel]] = set()
    while pending:
        model = pending.pop()
        if model in discovered:
            continue
        discovered.add(model)
        for field in model.model_fields.values():
            pending.extend(_model_types(field.annotation) - discovered)
    return discovered


@pytest.mark.parametrize(
    "api_router",
    [strategy_spec_router, local_llm_router, screeners_router, server_app.router],
)
def test_get_response_model_graphs_ignore_unknown_fields(api_router) -> None:
    strict_models: dict[str, list[str]] = {}
    for route in api_router.routes:
        if not isinstance(route, APIRoute) or "GET" not in route.methods:
            continue
        for model in _response_model_graph(route.response_model):
            if model.model_config.get("extra") == "forbid":
                strict_models.setdefault(route.path, []).append(model.__name__)

    assert strict_models == {}


def test_runtime_settings_read_model_is_tolerant_but_update_is_strict() -> None:
    settings = StrategySpecRuntimeEvaluationSettings.model_validate(
        {
            "enabled": True,
            "futureSetting": "accepted-on-read",
            "driftThresholds": {"futureThreshold": 1.0},
        }
    )
    assert settings.enabled is True

    with pytest.raises(ValidationError):
        StrategySpecRuntimeEvaluationSettingsUpdateRequest.model_validate(
            {
                "enabled": True,
                "driftThresholds": {"futureThreshold": 1.0},
            }
        )


def test_risk_ee_editable_mutation_rejects_nested_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        StrategySpecRiskEEEditableApplyRequest.model_validate(
            {
                "kind": "risk",
                "editable": {
                    "risk": {"futureRiskField": True},
                    "ee": {},
                },
            }
        )
