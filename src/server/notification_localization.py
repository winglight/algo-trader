"""Compatibility import for the shared implementation in ati_shared_sdk.common.notification_localization."""

import sys
from importlib import import_module

_shared = import_module("ati_shared_sdk.common.notification_localization")
sys.modules[__name__] = _shared
