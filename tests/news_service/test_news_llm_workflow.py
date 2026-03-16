from __future__ import annotations

from types import SimpleNamespace

from src.news_service.news_llm_workflow import parse_news_llm_signals_from_result


def test_parse_news_llm_signals_handles_wrapped_json_payload() -> None:
    result = SimpleNamespace(
        json_payload={
            "text": "{\"signals\":[{\"symbol\":\"MNQ\",\"action\":\"hold\",\"confidence\":0.68,\"strategy\":\"wait\"}]}",
            "json": {
                "signals": [
                    {
                        "symbol": "MNQ",
                        "action": "hold",
                        "confidence": 0.68,
                        "strategy": "wait",
                    }
                ]
            },
        },
        text=None,
    )

    _, signals, invalid_count = parse_news_llm_signals_from_result(result, "MNQ")

    assert invalid_count == 0
    assert len(signals) == 1
    assert signals[0].symbol == "MNQ"
    assert signals[0].action == "hold"


def test_parse_news_llm_signals_recovers_from_unbalanced_trailing_bracket() -> None:
    result = SimpleNamespace(
        json_payload=None,
        text='{"signals":{"symbol":"MNQ","action":"hold","confidence":0.68,"strategy":"wait"}}]}',
    )

    _, signals, invalid_count = parse_news_llm_signals_from_result(result, "MNQ")

    assert invalid_count == 0
    assert len(signals) == 1
    assert signals[0].symbol == "MNQ"
    assert signals[0].action == "hold"


def test_parse_news_llm_signals_recovers_from_nested_text_wrapper_payload() -> None:
    result = SimpleNamespace(
        json_payload={
            "text": "{\"signals\":{\"symbol\":\"MNQ\",\"action\":\"hold\",\"confidence\":0.64,\"strategy\":\"wait\"}]}",
            "json": None,
        },
        text=None,
    )

    _, signals, invalid_count = parse_news_llm_signals_from_result(result, "MNQ")

    assert invalid_count == 0
    assert len(signals) == 1
    assert signals[0].symbol == "MNQ"
    assert signals[0].action == "hold"
