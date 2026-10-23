"""Declared Alpaca paper fee policy, distinct from a native fee receipt.

Alpaca paper trading excludes regulatory fees and self-directed API option
trades are commission free. Never apply this policy to live or other brokers.
https://docs.alpaca.markets/us/docs/paper-trading
https://alpaca.markets/disclosures/commission-fees
"""
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.models import FeeRevision
from .options_store import row

MODEL_REF = 'fee-model:alpaca-paper-options-v1'


async def apply_paper_fee(repository, session, target, account, fill, *, adapter_id):
    if (target.broker, target.environment, adapter_id, fill.source) != ('ALPACA', 'PAPER', 'alpaca_paper', 'ALPACA') or fill.is_bust:
        return False
    previous = await row(session, 'SELECT revision FROM option_fee_revision WHERE account_key=:key AND fill_id=:fill LIMIT 1',
        dict(key=account_key(target), fill=fill.fill_id))
    if previous:
        return False
    await repository.record_fee_in_transaction(session, target, account,
        fee=FeeRevision(fill_id=fill.fill_id, revision=1, fee_cash='0', currency='USD', status='FINAL', effective_at=fill.effective_at),
        raw_ref=MODEL_REF)
    return True
