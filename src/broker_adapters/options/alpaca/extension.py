"""Alpaca-specific native exercise and assignment revision state."""
from ..base import OptionHostExtension


class AlpacaOptionHostExtension(OptionHostExtension):
    provider_id = 'ALPACA'

    def read_kwargs(self, archive, scope, method, resolve_contract):
        from .options_lifecycle_revisions import LifecycleRevisions
        return dict(lifecycle_state=LifecycleRevisions(archive.sessions,scope))
