"""Compatibility import for ati_shared_sdk.common.predictive_models.config."""
import sys
from importlib import import_module
_shared = import_module("ati_shared_sdk.common.predictive_models.config")
sys.modules[__name__] = _shared
