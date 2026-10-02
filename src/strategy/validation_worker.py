"""Compatibility import for ati_shared_sdk.common.strategy.validation_worker."""
import sys
from importlib import import_module
_shared = import_module("ati_shared_sdk.common.strategy.validation_worker")
sys.modules[__name__] = _shared
if __name__ == "__main__":
    raise SystemExit(_shared.main())
