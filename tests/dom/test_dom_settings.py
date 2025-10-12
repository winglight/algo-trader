import pytest

from src.dom.settings import (
    DEFAULT_OUTCOME_DELAY_SECONDS,
    DEFAULT_OUTCOME_THRESHOLD,
    DOMAutomationDefaults,
    DOMLoggingSettings,
    DOMOutcomeSettings,
    get_automation_defaults,
    get_logging_settings,
    get_outcome_settings,
    is_parameter_tuner_enabled,
)


def test_get_outcome_settings_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DOM_SIGNAL_OUTCOME_DELAY_SECONDS", raising=False)
    monkeypatch.delenv("DOM_SIGNAL_OUTCOME_THRESHOLD", raising=False)

    settings = get_outcome_settings()

    assert isinstance(settings, DOMOutcomeSettings)
    assert settings.evaluation_delay_seconds == DEFAULT_OUTCOME_DELAY_SECONDS
    assert settings.price_move_threshold == DEFAULT_OUTCOME_THRESHOLD


def test_get_outcome_settings_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOM_SIGNAL_OUTCOME_DELAY_SECONDS", "1200")
    monkeypatch.setenv("DOM_SIGNAL_OUTCOME_THRESHOLD", "0.01")

    settings = get_outcome_settings()

    assert settings.evaluation_delay_seconds == 1200.0
    assert settings.price_move_threshold == pytest.approx(0.01)


def test_get_logging_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOM_VERBOSE_LOGGING", "true")
    monkeypatch.setenv("DOM_LOG_LEVEL", "debug")

    settings = get_logging_settings()

    assert isinstance(settings, DOMLoggingSettings)
    assert settings.verbose_penalty_logs is True
    assert settings.log_level == "DEBUG"


def test_is_parameter_tuner_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DOM_DISABLE_PARAMETER_TUNER", raising=False)
    assert is_parameter_tuner_enabled() is True

    monkeypatch.setenv("DOM_DISABLE_PARAMETER_TUNER", "YES")
    assert is_parameter_tuner_enabled() is False


def test_get_automation_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOM_AUTOMATION_DEFAULT_INTERVAL_MINUTES", "45")
    monkeypatch.setenv("DOM_AUTOMATION_DEFAULT_LOOKBACK_MINUTES", "90")
    monkeypatch.setenv("DOM_AUTOMATION_DEFAULT_MIN_SIGNALS", "10")
    monkeypatch.setenv("DOM_AUTOMATION_DEFAULT_APPLY_UPDATES", "off")
    monkeypatch.setenv("DOM_AUTOMATION_DEFAULT_SYMBOL", "nq")
    monkeypatch.setenv("DOM_AUTOMATION_DEFAULT_LIMIT", "750")

    defaults = get_automation_defaults()

    assert isinstance(defaults, DOMAutomationDefaults)
    assert defaults.interval_minutes == 45
    assert defaults.lookback_minutes == 90
    assert defaults.min_signals == 10
    assert defaults.apply_updates is False
    assert defaults.symbol == "NQ"
    assert defaults.limit == 750

