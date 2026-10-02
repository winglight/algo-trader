"""Compatibility import for shared strategy runtime telemetry."""
import sys
from importlib import import_module
_shared = import_module("ati_shared_sdk.common.strategy.runtime")
sys.modules[__name__] = _shared
