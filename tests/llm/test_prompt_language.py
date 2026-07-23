from __future__ import annotations

from pathlib import Path

import pytest

from ati_shared_sdk.common import user_preferences
from ati_shared_sdk.llm.service import LlmPromptTemplateStore, apply_module_output_guard, apply_prompt_language_instruction


def test_prompt_language_uses_persisted_default_for_background_runs(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("USER_PREFERENCES_PATH", str(tmp_path / "user_preferences.json"))
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.delenv("USER_LANGUAGE", raising=False)
    monkeypatch.delenv("APP_LANGUAGE", raising=False)
    monkeypatch.setattr(user_preferences, "_REPOSITORY", None)

    user_preferences.get_user_preferences_repository().update("admin", language="zh")

    prompt = apply_prompt_language_instruction("Summarize the signal.", {})

    assert prompt.startswith("Respond in Chinese.")


def test_strategy_intent_output_guard_forbids_unescaped_quotes_in_json_text() -> None:
    prompt = apply_module_output_guard(
        "Generate the required strategy intent.",
        "agents_strategy_studio_v2_intent",
    )

    assert "JSON.parse" in prompt
    assert "不得包含双引号字符" in prompt
    assert "未转义的双引号" in prompt


def test_output_guard_does_not_change_unrelated_modules() -> None:
    prompt = "Generate the required payload."

    assert apply_module_output_guard(prompt, "strategy_research_workflow") == prompt


def test_workflow_prompt_guard_always_applies_trailing_atr_contract() -> None:
    prompt = apply_module_output_guard(
        "Modify the workflow.",
        "agents_strategy_studio_v2_workflow_revision",
    )

    assert "激活前" in prompt
    assert "takeProfit.params.rr" in prompt
    assert "追踪 TP 以最新价格为基准" in prompt
    assert "每条规则的 params 都是局部作用域" in prompt
    assert "只有规范明确声明的 RR 规则可以读取运行时 initialR" in prompt
    assert "禁止把 hardStop.value、takeProfit.rr" in prompt


@pytest.mark.asyncio
async def test_prompt_store_persists_builtin_templates_when_config_row_is_missing() -> None:
    class Repository:
        saved = []

        async def load(self):
            return None

        async def save(self, templates):
            self.saved = list(templates)
            return "2026-07-22T00:00:00+00:00"

    repository = Repository()
    store = LlmPromptTemplateStore(Path("unused.json"), repository=repository)  # type: ignore[arg-type]

    await store.initialize()

    modules = {template.module for template in repository.saved}
    assert "agents_strategy_studio_v2_workflow_generation" in modules
    assert "agents_strategy_studio_v2_workflow_revision" in modules
