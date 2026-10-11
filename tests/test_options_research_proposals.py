"""The original pricing clock stays fixed while quote variants remain independent."""

import pytest

from ati_shared_sdk.common.options.errors import OptionDomainError
from src.options_service.research_proposals import model_proposals, pricing_clock


def test_imported_target_survives_refresh_and_model_gaps_are_explicit():
    target = "2026-10-08T15:00:00Z"
    origin = {"selection": {"target_at": target, "view": {
        "target_at": target, "target_price": "575", "iv_shift_decimal": "0"}}}
    before = pricing_clock(origin, None, "2026-10-08T14:00:00Z")
    after = pricing_clock(origin, None, "2026-10-08T16:00:00Z")
    assert before["target_at"] == after["target_at"] == target
    assert after["target_source"] == "IMPORTED_VIEW"
    evidence, variants = model_proposals(origin, after, [{"leg_id": "call-long"}])
    assert evidence["leg_inputs"] == [{"leg_id": "call-long", "reason_codes": ["IV_INPUT_UNAVAILABLE"]}]
    for variant in variants:
        assert not variant["available"] and variant["spec"] is None
        assert "TARGET_EXPIRED" in variant["reason_codes"]
    assert "TARGET_VIEW_MISSING" not in variants[1]["reason_codes"]
    assert "TARGET_IV_SCENARIO_MISSING" not in variants[1]["reason_codes"]
    with pytest.raises(OptionDomainError, match="cannot move"):
        pricing_clock(origin, "2026-10-09T15:00:00Z", after["valuation_at"])
