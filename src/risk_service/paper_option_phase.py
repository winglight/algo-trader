"""An independent cash-secured-put budget cannot finance other entries."""
from ati_shared_sdk.common.options.canonical import digest,strict_json_loads
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.semantics import structure_family

def active_phase(budget):
    if not budget.get('admission_evidence'):return None
    proof=strict_json_loads(budget['admission_evidence'])
    require(digest(proof)==budget['admission_evidence_hash'],'ADMISSION_EVIDENCE_INVALID','The active phase policy changed.')
    return proof['policy'].get('paper_phase')

def require_entry_phase(budget,spec):
    if active_phase(budget):
        require(spec.execution_target.environment=='PAPER'
            and structure_family([leg.model_dump(mode='json') for leg in spec.legs])=='CASH_SECURED_PUT',
            'PAPER_PHASE_RESTRICTED','The independent S19 phase permits only fully cash-secured puts; finish and restore the ordinary phase first.')

def require_claim_phase(budget,request):
    if active_phase(budget):
        require(request.owner_domain=='OPTIONS','PAPER_PHASE_RESTRICTED','The independent S19 phase cannot admit cash, manual or legacy entries.')
