from __future__ import annotations

import pytest

from src.news_service.news_llm_router import _build_run_responses
from src.news_service.schemas import NewsLlmSignalEntry


@pytest.mark.asyncio
async def test_build_run_responses_marks_hold_signal_as_skipped() -> None:
    runs = [
        {
            "run_id": "run-hold",
            "trigger": "resend_strategy",
            "status": "success",
            "signals": [
                {
                    "signalId": "signal-hold",
                    "symbol": "MNQ",
                    "action": "hold",
                    "confidence": 0.64,
                }
            ],
            "signal_ids": ["signal-hold"],
            "request_payload": {},
        }
    ]

    items = await _build_run_responses(runs, repository=None)

    assert len(items) == 1
    assert len(items[0].signals) == 1
    assert items[0].signals[0].execution_status == "skipped"
    assert items[0].signals[0].execution_reason == "hold_action_no_order"


@pytest.mark.asyncio
async def test_build_run_responses_marks_regenerate_signal_as_not_dispatched() -> None:
    runs = [
        {
            "run_id": "run-regenerate",
            "trigger": "regenerate_signals",
            "status": "success",
            "signals": [
                {
                    "signalId": "signal-buy",
                    "symbol": "MNQ",
                    "action": "buy",
                    "confidence": 0.82,
                }
            ],
            "signal_ids": ["signal-buy"],
            "request_payload": {"source_run_id": "x"},
        }
    ]

    items = await _build_run_responses(runs, repository=None)

    assert len(items) == 1
    assert len(items[0].signals) == 1
    assert items[0].signals[0].execution_status == "not_dispatched"
    assert items[0].signals[0].execution_reason == "regenerate_only_no_strategy_dispatch"


def test_news_llm_signal_entry_accepts_run_store_signal_shape() -> None:
    payload = {
        "signalId": "signal-x",
        "symbol": "MNQ",
        "action": "hold",
        "confidence": 0.64,
        "strategy": "wait",
    }

    signal = NewsLlmSignalEntry.model_validate(payload)

    assert signal.signal_id == "signal-x"
    assert signal.action == "hold"
