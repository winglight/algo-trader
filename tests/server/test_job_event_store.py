from __future__ import annotations

from src.server.ai_model_ops_store import JobEventStore


def test_event_store_enforces_maximum_and_filters() -> None:
    store = JobEventStore(max_events_per_job=3)
    for index in range(5):
        store.append_event(
            "ai_model_ops.progress" if index % 2 == 0 else "ai_model_ops.result",
            {"job_id": "job-a", "status": "ok", "stage": f"stage-{index}"},
        )
    assert store.count_events("job-a") == 3
    events = store.list_events("job-a", limit=2)
    assert [event.sequence for event in events] == [3, 4]
    result_events = store.list_events("job-a", event_type="result")
    assert all(event.event_type == "result" for event in result_events)
