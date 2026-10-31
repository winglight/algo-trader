from datetime import datetime, timezone
from types import SimpleNamespace

from ati_shared_sdk.common.screener_report_replay import CANDIDATE_ARCHIVE_VERSION, CONFIRMED_SELECTION_VERSION
from src.strategy_spec_service.combination_scan_coverage import scan_coverage, normalize_candidate_coverage


def test_optional_enrichment_does_not_mark_candidate_pnl_incomplete():
    archive = {'archiveVersion': CANDIDATE_ARCHIVE_VERSION,
        'events': [{'cycleId': str(i), 'instrumentId': 'A', 'availableAt': '2026-10-23T14:00:00+00:00',
                    'status': status} for i, status in enumerate(['PENDING_FIELDS', 'PENDING', 'PARTIAL_DATA', 'ERROR'])]}
    result = scan_coverage(archive, SimpleNamespace(session_close=datetime(2026, 10, 23, 20, tzinfo=timezone.utc)))
    assert result['complete'] is True
    assert result['unknownRows'] == 0
    assert result['optionalEnrichmentPendingRows'] == 4


def test_previously_calculated_candidate_results_have_same_semantics_without_rewriting_economics():
    old = {'scope': CONFIRMED_SELECTION_VERSION, 'unknownRows': 102, 'complete': False,
           'missingScans': 0, 'partialScans': 0}
    result = normalize_candidate_coverage(old)
    assert result['complete'] is True
    assert result['unknownRows'] == 0
    assert result['optionalEnrichmentPendingRows'] == 102
    assert old['complete'] is False


def test_real_archive_gaps_remain_incomplete():
    old = {'scope': CONFIRMED_SELECTION_VERSION, 'unknownRows': 10, 'complete': False,
           'missingScans': 1, 'partialScans': 0}
    assert normalize_candidate_coverage(old)['complete'] is False
    legacy = {'scope': 'legacy-scan', 'unknownRows': 1, 'complete': False}
    assert normalize_candidate_coverage(legacy) is legacy
