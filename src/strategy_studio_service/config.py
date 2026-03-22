"""Configuration helpers for the Strategy Studio service."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping


@dataclass(frozen=True)
class StrategyStudioServiceSettings:
    app_name: str = "Strategy Studio Service"
    version: str = "0.1.0"
    docs_url: str | None = "/docs"
    redoc_url: str | None = "/docs"
    openapi_url: str | None = "/openapi.json"
    api_prefix: str = ""
    workspace_path: str = "data/strategy_studio/workspace.json"
    template_path: str = "data/strategy_studio/templates.json"
    market_data_service_url: str | None = "http://127.0.0.1:8102"
    market_data_request_timeout: float = 10.0
    signal_channel: str = "strategy_studio.trade_signals"
    stage_job_channel: str = "strategy_studio.job"
    workflow_run_channel: str = "strategy_studio.run"


def _coerce_float(value: str | None, default: float) -> float:
    if value is None:
        return default
    text = value.strip()
    if not text:
        return default
    try:
        parsed = float(text)
    except ValueError:
        return default
    return parsed if parsed > 0 else default


def load_strategy_studio_service_settings(
    env: Mapping[str, str] | None = None,
) -> StrategyStudioServiceSettings:
    env_map = dict(env or {})
    env_map.update(os.environ)
    defaults = StrategyStudioServiceSettings()
    market_data_service_url = (
        env_map.get("STRATEGY_STUDIO_MARKET_DATA_SERVICE_URL")
        or env_map.get("MARKET_DATA_SERVICE_URL")
        or defaults.market_data_service_url
        or ""
    ).strip()
    return StrategyStudioServiceSettings(
        app_name=env_map.get("STRATEGY_STUDIO_APP_NAME", defaults.app_name),
        version=env_map.get("STRATEGY_STUDIO_APP_VERSION", defaults.version),
        docs_url=env_map.get("STRATEGY_STUDIO_DOCS_URL", defaults.docs_url),
        redoc_url=env_map.get("STRATEGY_STUDIO_REDOC_URL", defaults.redoc_url),
        openapi_url=env_map.get("STRATEGY_STUDIO_OPENAPI_URL", defaults.openapi_url),
        api_prefix=env_map.get("STRATEGY_STUDIO_API_PREFIX", defaults.api_prefix),
        workspace_path=(
            env_map.get("STRATEGY_STUDIO_WORKSPACE_PATH", defaults.workspace_path)
            or defaults.workspace_path
        ),
        template_path=(
            env_map.get("STRATEGY_STUDIO_TEMPLATE_PATH", defaults.template_path)
            or defaults.template_path
        ),
        market_data_service_url=market_data_service_url or None,
        market_data_request_timeout=_coerce_float(
            env_map.get("STRATEGY_STUDIO_MARKET_DATA_REQUEST_TIMEOUT"),
            defaults.market_data_request_timeout,
        ),
        signal_channel=(
            env_map.get("STRATEGY_STUDIO_SIGNAL_CHANNEL", defaults.signal_channel)
            or defaults.signal_channel
        ),
        stage_job_channel=(
            env_map.get("STRATEGY_STUDIO_STAGE_JOB_CHANNEL", defaults.stage_job_channel)
            or defaults.stage_job_channel
        ),
        workflow_run_channel=(
            env_map.get("STRATEGY_STUDIO_WORKFLOW_RUN_CHANNEL", defaults.workflow_run_channel)
            or defaults.workflow_run_channel
        ),
    )
