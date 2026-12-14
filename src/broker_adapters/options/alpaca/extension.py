"""Resolve native Alpaca callback positions using retained contract metadata."""
from ..base import OptionHostExtension


class AlpacaOptionHostExtension(OptionHostExtension):
    provider_id = 'ALPACA'

    def read_kwargs(self, archive, scope, method, resolve_contract):
        if method == 'option_account_state':
            return {'resolve_contract': resolve_contract}
        return {}
