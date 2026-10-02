"""Compatibility import for ati_shared_sdk.common.strategy.exit."""
import sys
from importlib import import_module
_shared = import_module("ati_shared_sdk.common.strategy.exit")
sys.modules[__name__] = _shared
