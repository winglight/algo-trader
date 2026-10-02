"""Compatibility import for the shared implementation in ati_shared_sdk.common.service_client_retry."""

import sys
from importlib import import_module

_shared = import_module("ati_shared_sdk.common.service_client_retry")
sys.modules[__name__] = _shared
