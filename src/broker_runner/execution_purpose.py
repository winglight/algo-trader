"""Resolve business execution-purpose restrictions at the native writer only."""
from ati_shared_sdk.common.broker.errors import BrokerError


def verify_execution_purpose(active, purpose=None):
    if purpose in (None, 'TRADING'):
        return
    environment = active.manifest().environment
    permitted = {'LEDGER_TRADING': {'PAPER', 'LIVE'},
                 'ML_VALIDATION': {'PAPER'}, 'VALIDATION': {'PAPER', 'SIMULATED'}}
    if purpose not in permitted:
        raise BrokerError('Unknown execution purpose.', code='execution_purpose_invalid')
    if environment not in permitted[purpose]:
        raise BrokerError('The selected connection cannot execute this business purpose.',
                          code='execution_purpose_not_authorized')
