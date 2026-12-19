"""Compact, causal recommendation observations shared by Screeners and reports."""

from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

RECOMMENDATION_STATUSES = frozenset({"PENDING_FIELDS", "PENDING", "PARTIAL_DATA", "WATCHING", "ERROR"})


@dataclass(frozen=True, slots=True)
class RecommendationObservation:
    symbol_key: str
    status: str
    input_payload: dict[str, Any]
    output_payload: dict[str, Any]
    observation_key: str = field(default_factory=lambda: uuid4().hex, compare=False)


CREATE_RECOMMENDATIONS_SQL = """
CREATE TABLE IF NOT EXISTS screeners_recommendation_events (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    session_run_id BIGINT UNSIGNED NOT NULL,
    observation_key CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    symbol_key VARCHAR(255) NOT NULL,
    status VARCHAR(64) NOT NULL,
    input_json JSON NOT NULL,
    output_json JSON NOT NULL,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    UNIQUE KEY uq_screener_recommendation_observation (observation_key),
    KEY ix_screener_recommendation_run (session_run_id, id),
    CONSTRAINT fk_screener_recommendation_run FOREIGN KEY (session_run_id)
        REFERENCES screeners_runs(id) ON DELETE RESTRICT ON UPDATE CASCADE
) ENGINE=InnoDB
"""

# Match the old immutable RESULTS shape so existing dates, cycle navigation
# and report evidence hashes keep working while new writers bypass the trace.
RECOMMENDATION_ROWS_SQL = """
    SELECT result.id, stage.run_id, result.symbol_key, result.status,
           result.input_json, result.output_json, result.reason_code,
           result.error_json, result.created_at, run.session_date, 0 AS recommendation_source
    FROM screeners_stage_symbol_results result
    JOIN screeners_run_stages stage ON stage.id=result.stage_id AND stage.stage_key='RESULTS'
    JOIN screeners_runs run ON run.run_id=stage.run_id
    JOIN screeners_definitions definition ON definition.id=run.definition_id
    WHERE definition.screener_id=? AND run.mode='SESSION' AND {date_filter}
    UNION ALL
    SELECT event.id, run.run_id, event.symbol_key, event.status,
           event.input_json, event.output_json, NULL, NULL, event.created_at, run.session_date, 1
    FROM screeners_recommendation_events event
    JOIN screeners_runs run ON run.id=event.session_run_id
    JOIN screeners_definitions definition ON definition.id=run.definition_id
    WHERE definition.screener_id=? AND run.mode='SESSION' AND {date_filter}
"""
