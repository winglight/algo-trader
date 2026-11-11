"""Compatibility import for the core AI provider implementation."""
import sys
from src.ai_provider import provider as _provider

sys.modules[__name__] = _provider
