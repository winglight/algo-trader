"""Bounded refusal details from verified native Account evidence only."""
from copy import deepcopy
import logging
import re
from pydantic import ValidationError

from ati_shared_sdk.common.options.account_client import AccountEvidenceSnapshot
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest
from ati_shared_sdk.common.options.errors import OptionDomainError, require


GENERIC_CODE='ACCOUNT_RECONCILIATION_REQUIRED'
OMITTED_CODE='ACCOUNT_BLOCKING_REASONS_OMITTED'
MAX_BLOCKING_CODES=98  # Generic + these codes + omission marker fit Outcome's 100.
MAX_UNOWNED_REFS=16
_CODE=re.compile(r'[A-Z][A-Z0-9_]{0,127}\Z')
_REF=re.compile(r'[A-Za-z0-9_.:-]{1,128}\Z')
LOGGER=logging.getLogger(__name__)


class AccountEvidenceIncomplete(OptionDomainError):
    """Internal typed refusal, never inferred from a remote error message."""
    def __init__(self, account: AccountEvidenceSnapshot):
        # A model_copy/construct or an incomplete checkpoint must not become
        # trusted diagnostics merely because it has the expected Python type.
        require(isinstance(account,AccountEvidenceSnapshot),'ACCOUNT_EVIDENCE_INVALID','Incomplete-account details require verified native Account evidence.')
        try:
            verified=AccountEvidenceSnapshot.model_validate(account.model_dump(mode='json'))
        except ValidationError as exc:
            raise OptionDomainError('ACCOUNT_EVIDENCE_INVALID','Native Account evidence checkpoint or structure is invalid.') from exc
        require(not verified.complete,'ACCOUNT_EVIDENCE_INVALID','Complete account evidence cannot produce an incomplete-account refusal.')
        super().__init__(GENERIC_CODE,'Independent account evidence is incomplete.')
        actual=verified.blocking_reasons
        selected=[]
        omitted=0
        for code in actual:
            if code==GENERIC_CODE:
                continue
            if not _CODE.fullmatch(code) or len(selected)>=MAX_BLOCKING_CODES:
                omitted+=1
                continue
            selected.append(code)
        self.reason_codes=tuple(dict.fromkeys([GENERIC_CODE,*selected,*([OMITTED_CODE] if omitted else [])]))
        references=verified.unowned_order_refs
        self._diagnostic=dict(account_checkpoint=verified.checkpoint,
            blocking_reasons=list(self.reason_codes[1:]),blocking_reason_count=len(actual),
            omitted_blocking_reason_count=omitted,
            unowned_order_refs=[ref if _REF.fullmatch(ref) else 'sha256:'+digest(ref)
                for ref in references[:MAX_UNOWNED_REFS]],
            unowned_order_ref_count=len(references),
            omitted_unowned_order_ref_count=max(0,len(references)-MAX_UNOWNED_REFS))

    def diagnostic(self):
        return deepcopy(self._diagnostic)


def _refusal(account,phase):
    error=AccountEvidenceIncomplete(account)
    # Fixed message + bounded structured fields; never interpolate a complete
    # broker snapshot, arbitrary reason text, account response or credentials.
    phase=phase if phase in {'admission_activation','option_entry'} else 'account_evidence'
    diagnostic=error.diagnostic()
    LOGGER.warning('Independent Account evidence rejected option entry: %s',
        canonical_bytes(dict(phase=phase,**diagnostic)).decode('utf-8'),extra={
            'account_evidence_phase':phase,'account_evidence_diagnostic':diagnostic})
    return error


def require_complete_account(account,*,phase):
    if not account.complete:
        if isinstance(account,AccountEvidenceSnapshot):
            raise _refusal(account,phase)
        # A generic/malformed boundary object must still refuse entry, without
        # trusting ad-hoc attributes as native diagnostic evidence.
        raise OptionDomainError(GENERIC_CODE,'Independent account evidence is incomplete.')


def entry_account_refusal(error,account,target):
    """Enrich only the exact shared account-completeness rejection.

    Leave earlier policy/identity/freshness refusals and ordinary upstream
    OptionDomainErrors intact. The shared assessment remains the gate owner.
    """
    if (error.code==GENERIC_CODE and isinstance(account,AccountEvidenceSnapshot)
            and account.observation.execution_target==target and not account.complete):
        return _refusal(account,'option_entry')
    return error


def refusal_reasons(error):
    return list(error.reason_codes) if isinstance(error,AccountEvidenceIncomplete) else [error.code]
