"""Compatibility import for ati_shared_sdk.common.log_reader."""
import sys
from importlib import import_module
_shared = import_module("ati_shared_sdk.common.log_reader")
sys.modules[__name__] = _shared
