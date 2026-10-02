"""Compatibility import for the shared implementation in ati_shared_sdk.common.strategy_schedule."""

import sys
from importlib import import_module

_shared = import_module("ati_shared_sdk.common.strategy_schedule")
sys.modules[__name__] = _shared
