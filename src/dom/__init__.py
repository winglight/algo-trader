"""DOM (depth-of-market) service components."""

from .cache import DomCacheHistory, DomCacheManager
from .depth_subscriber import DepthSubscriber, DepthSubscriptionError
from .optimizer import (
    AutomationDefaults,
    DomOptimizationOrchestrator,
    get_dom_optimization_orchestrator,
)
from .service import DomDepthUpdate, DomLevel, DomService, DomSnapshot, DomSymbolConfig
from .signal_tracker import DomSignalTracker, resolve_outcome_config
from .stats import DomStatsAggregator
from .settings import (
    DEFAULT_OUTCOME_DELAY_SECONDS,
    DEFAULT_OUTCOME_THRESHOLD,
    DOMAutomationDefaults,
    DOMLoggingSettings,
    DOMOutcomeSettings,
    get_automation_defaults,
    get_logging_settings,
    get_outcome_settings,
    is_parameter_tuner_enabled,
)
from .tuner import DomParameterTuner

__all__ = [
    "DomCacheHistory",
    "DomCacheManager",
    "DomStatsAggregator",
    "DomParameterTuner",
    "DomSignalTracker",
    "DomOptimizationOrchestrator",
    "AutomationDefaults",
    "get_dom_optimization_orchestrator",
    "DomService",
    "DomSymbolConfig",
    "DomDepthUpdate",
    "DomSnapshot",
    "DomLevel",
    "DepthSubscriber",
    "DepthSubscriptionError",
    "resolve_outcome_config",
    "DOMOutcomeSettings",
    "DOMLoggingSettings",
    "DOMAutomationDefaults",
    "get_outcome_settings",
    "get_logging_settings",
    "get_automation_defaults",
    "DEFAULT_OUTCOME_DELAY_SECONDS",
    "DEFAULT_OUTCOME_THRESHOLD",
    "is_parameter_tuner_enabled",
]
