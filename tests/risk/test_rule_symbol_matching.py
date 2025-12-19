from src.risk.models import RiskRule


def test_rule_matches_exact_symbol_case_insensitive():
    rule = RiskRule(id="r1", symbol="MNQ")
    assert rule.matches("mnq")


def test_rule_matches_contract_root_suffix():
    rule = RiskRule(id="r2", symbol="MNQ")
    assert rule.matches("MNQZ25")


def test_rule_matches_wildcard_prefix():
    rule = RiskRule(id="r3", symbol="MNQ*")
    assert rule.matches("MNQH26")


def test_rule_does_not_match_other_root():
    rule = RiskRule(id="r4", symbol="MNQ")
    assert not rule.matches("M2KH26")


def test_rule_matches_any_when_symbol_not_set():
    rule = RiskRule(id="r5", symbol=None)
    assert rule.matches("MESZ25")
