"""Compatibility import for ati_shared_sdk.common.news_client."""
import sys
from importlib import import_module
_shared = import_module("ati_shared_sdk.common.news_client")
sys.modules[__name__] = _shared
