from __future__ import annotations

from ati_shared_sdk.common import user_preferences
from ati_shared_sdk.llm.service import apply_module_output_guard, apply_prompt_language_instruction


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
