"""Capital carried only through published, current portfolio day revisions."""
import json
from decimal import Decimal

CAPITAL_QUERY = '''SELECT d.session_date,d.state,d.reason,d.active_revision,d.net_pnl,
    r.input_hash,r.evidence_json FROM report_combination_days d
    LEFT JOIN report_combination_day_results r ON r.combo_id=d.combo_id
        AND r.session_date=d.session_date AND r.revision=d.active_revision
    WHERE d.combo_id=? AND d.session_date<? ORDER BY d.session_date'''
COMPLETE = {'COMPLETE', 'COMPLETE_NO_SELECTION', 'COMPLETE_NO_TRADES'}


def excluded(reason):
    return str(reason or '').startswith('SCAN_') or reason in {
        'REPORT_SCAN_ARCHIVE_UNAVAILABLE', 'REPORT_SCREENER_REVISION_CHANGED', 'REPORT_BEFORE_FROZEN_ORIGIN'}


def capital_carry(rows, initial_cash, engine_digest, *, require_complete=True):
    cash = Decimal(str(initial_cash))
    dependencies, exclusions = [], []
    for row in rows:
        if excluded(row.get('reason')):
            exclusions.append({'date': str(row['session_date']), 'reason': row['reason']})
            continue
        ready = row['state'] in COMPLETE and row.get('net_pnl') is not None
        evidence = json.loads(row['evidence_json']) if row.get('evidence_json') else {}
        ready = ready and evidence.get('engineDigest') == engine_digest
        if require_complete and not ready:
            raise ValueError('REPORT_PORTFOLIO_PREVIOUS_DAY_PENDING')
        dependencies.append({'date': str(row['session_date']), 'revision': int(row['active_revision']),
                             'inputHash': row.get('input_hash')})
        if ready:
            cash += Decimal(str(row['net_pnl']))
    return {'initialCash': str(initial_cash), 'openingCash': str(cash),
            'dependencies': dependencies, 'excludedDates': exclusions}
