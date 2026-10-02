"""Compatibility import for the shared implementation in ati_shared_sdk.common.risk.pre_entry."""

import sys
from importlib import import_module

_shared = import_module("ati_shared_sdk.common.risk.pre_entry")
sys.modules[__name__] = _shared
