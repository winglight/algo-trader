from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def test_provider_entry_is_on_spec_strategies_panel_only() -> None:
    panel = read("frontend/src/features/dashboard/components/SpecStrategiesPanel.tsx")
    provider_modal = read("frontend/src/components/modals/LocalLlmProviderModal.tsx")
    news_config = read("frontend/src/pages/NewsLlmTrade/ConfigPage.tsx")

    assert "LocalLlmProviderModal" in panel
    assert "spec_panel.actions.ai_provider" in panel
    assert "open={open}" in provider_modal
    assert "saveLocalLlmProvider" in provider_modal
    assert "testLocalLlmProvider" in provider_modal
    assert "LLM Service Configuration" not in news_config
    assert "saveLlmConfig" not in news_config


def test_agent_install_and_deploy_stay_in_spec_runtime() -> None:
    runtime = read("frontend/src/pages/SpecRuntimePage.tsx")
    panel = read("frontend/src/features/dashboard/components/SpecStrategiesPanel.tsx")

    assert "createSpecDeployment" in runtime
    assert "importSpecCloudWorkflow" in runtime
    assert "agentProviderRequired" in runtime
    assert "Agent Strategy deployment requires an administrator" in runtime
    assert "createSpecDeployment" not in panel


def test_agent_detail_extends_existing_spec_strategy_modal() -> None:
    detail = read("frontend/src/components/modals/SpecStrategyDetailModal.tsx")

    assert "Agent Decision Health" in detail
    assert "deploymentValidation?.agentStrategy" in detail
    assert "fetchSpecDeploymentPerformance" in detail
    assert "No runtime status logs" in detail
    assert "No risk logs" in detail
    assert "orders" in detail


def test_local_business_llm_path_has_no_cloud_gateway_or_content_log() -> None:
    proxy = read("src/server/routes/llm.py")
    gateway = read("src/strategy_spec_llm_gateway.py")

    assert "cloud_gateway" not in proxy
    assert "client.run_llm" in proxy
    assert "/spec/llm/provider/run" in gateway
    assert "log_id=None" in gateway
    assert "request_payload=None" in gateway
    assert "response_payload=None" in gateway
