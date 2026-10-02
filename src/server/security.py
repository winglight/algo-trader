"""Compatibility import for ati_shared_sdk.common.http_security."""
import sys
from importlib import import_module
_shared = import_module("ati_shared_sdk.common.http_security")
sys.modules[__name__] = _shared
