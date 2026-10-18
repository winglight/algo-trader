"""Validated historical identities for read-only reporting, never execution permits."""
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.models import ProtectionSession, Reservation, OptionExecutionSpec
from ati_shared_sdk.common.options.entry_client import OptionEntryPrepared
from ati_shared_sdk.common.options.errors import require


def retained_reporting_preparation(request, raw):
    """Read a hashed historical preparation without re-running today's admission.

    This identity is only for financial reporting. Execution continues to use
    OptionEntryPrepared and the current independent Account/Risk validators.
    """
    protection = raw.get('protection', {})
    authority = protection.get('entry_authorization') or {}
    evidence = authority.get('risk_evidence') or {}
    require(isinstance(evidence, dict) and isinstance(evidence.get('account'),dict)
        and isinstance(evidence.get('metrics'),dict), 'PERFORMANCE_PREPARATION_INVALID', 'Retained admission evidence is missing.')
    session = ProtectionSession.model_validate(protection.get('session'))
    reservation = Reservation.model_validate(raw.get('reservation'))
    plan = OptionExecutionSpec.model_validate(protection.get('spec'))
    body = request.model_dump(mode='json')
    require(raw.get('request_hash') == digest(body) and evidence.get('request') == body
        and evidence.get('evidence_hash') == digest({k:v for k,v in evidence.items() if k!='evidence_hash'})
        and plan == request.spec and session.plan_hash == content_hash('OptionExecutionSpec',body['spec'])
        and session.execution_target == request.context and session.round_id == request.round_id
        and reservation.execution_target == request.context and reservation.owner_domain=='OPTIONS'
        and reservation.owner_id == request.round_id and reservation.command_id == request.command_id
        and protection.get('reservation_id') == reservation.reservation_id
        and reservation.claim_hash == authority.get('claim_hash')
        and reservation.account_checkpoint == evidence['account'].get('checkpoint')
        and reservation.held_bp_cash == evidence['metrics'].get('required_buying_power')
        and reservation.held_risk_cash == evidence['metrics'].get('incremental_max_loss_cash')
        and reservation.status=='HELD' and session.status=='PREPARED',
        'PERFORMANCE_PREPARATION_INVALID','Retained preparation scope, hash or financial amounts changed.')
    return session, reservation


def round_preparation_session(current, entry):
    """Closed archives use their original hashed scope; active rounds stay strict."""
    if current['state'] == 'CLOSED':
        session, _ = retained_reporting_preparation(entry, current['preparation'])
        return session
    return OptionEntryPrepared.model_validate(current['preparation']).check(entry).protection.session
