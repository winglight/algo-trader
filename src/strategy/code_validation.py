"""Compatibility import for ati_shared_sdk.common.strategy.code_validation."""
import sys
from importlib import import_module
_shared = import_module("ati_shared_sdk.common.strategy.code_validation")
sys.modules[__name__] = _shared
