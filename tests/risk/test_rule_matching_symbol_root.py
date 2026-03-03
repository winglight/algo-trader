import pytest

from src.risk.engine import RiskEngine
from src.risk.config import RiskEngineSettings
from src.risk.models import RiskRule


def test_rule_matches_root_symbol_mnq_contract():
    settings = RiskEngineSettings(match_by_root_symbol=True, support_wildcard=True)
    engine = RiskEngine(settings=settings)
    rule = RiskRule(id="MNQ", symbol="MNQ")
    engine.upsert_rule(rule)

    matched = list(engine.iter_rules_for_symbol("MNQZ25"))
    assert any(r.id == rule.id for r in matched)


def test_rule_matches_wildcard_prefix():
    settings = RiskEngineSettings(match_by_root_symbol=True, support_wildcard=True)
    engine = RiskEngine(settings=settings)
    rule = RiskRule(id="MNQ*", symbol="MNQ*")
    engine.upsert_rule(rule)

    matched = list(engine.iter_rules_for_symbol("MNQH26"))
    assert any(r.id == rule.id for r in matched)


def test_rule_does_not_match_different_root():
    settings = RiskEngineSettings(match_by_root_symbol=True, support_wildcard=True)
    engine = RiskEngine(settings=settings)
    rule = RiskRule(id="MNQ", symbol="MNQ")
    engine.upsert_rule(rule)

    matched = list(engine.iter_rules_for_symbol("M2KZ25"))
    assert not any(r.id == rule.id for r in matched)


def test_exit_template_rule_is_not_evaluated_as_live_symbol_rule():
    settings = RiskEngineSettings(match_by_root_symbol=True, support_wildcard=True)
    engine = RiskEngine(settings=settings)
    template_rule = RiskRule(
        id="template:atr-1-2-3",
        symbol=None,
        rule_type="exit_template",
    )
    live_rule = RiskRule(id="MNQ", symbol="MNQ")
    engine.upsert_rule(template_rule)
    engine.upsert_rule(live_rule)

    matched = list(engine.iter_rules_for_symbol("MNQH26"))

    assert any(r.id == live_rule.id for r in matched)
    assert not any(r.id == template_rule.id for r in matched)
