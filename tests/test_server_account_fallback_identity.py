from src.server.routes.account import (
    _fallback_positions_response,
    _fallback_summary_response,
)


def test_degraded_account_responses_do_not_invent_an_account_identity() -> None:
    assert _fallback_summary_response().account == ""
    assert _fallback_positions_response().account == ""
