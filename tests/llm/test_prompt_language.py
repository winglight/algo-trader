from __future__ import annotations

from src.common import user_preferences
from src.llm.service import apply_prompt_language_instruction


def test_prompt_language_uses_persisted_default_for_background_runs(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("USER_PREFERENCES_PATH", str(tmp_path / "user_preferences.json"))
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.delenv("USER_LANGUAGE", raising=False)
    monkeypatch.delenv("APP_LANGUAGE", raising=False)
    monkeypatch.setattr(user_preferences, "_REPOSITORY", None)

    user_preferences.get_user_preferences_repository().update("admin", language="zh")

    prompt = apply_prompt_language_instruction("Summarize the signal.", {})

    assert prompt.startswith("Respond in Chinese.")
