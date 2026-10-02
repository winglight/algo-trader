"""Core risk management engine and configuration helpers.

This module intentionally avoids importing submodules at import time to prevent
expensive dependency chains and potential circular imports. Public objects are
exposed via lazy attribute resolution (PEP 562) so that consumers can continue
to use ``from src.risk import RiskEngine`` style imports without eager loading
the entire package.
"""

__all__ = [
    "RiskEngineSettings",
    "load_risk_settings",
    "OrderEvaluationContext",
    "PositionRiskContext",
    "RiskDecision",
    "RiskEngine",
    "RiskManager",
    "LossLimit",
    "PositionLimit",
    "RiskAction",
    "RiskActionType",
    "RiskEvent",
    "RiskEventLevel",
    "RiskRule",
    "TrailingStopConfig",
    "RiskRuleRepository",
    "StrategyOrderRequest",
    "StrategyRiskConfig",
    "StrategyRiskTierConfig",
    "StrategyRiskEvaluationResult",
    "StrategyRiskDecision",
    "StrategyRiskManager",
    "StrategyViolation",
    "RiskManagerSettings",
    "AtrTrailingConfig",
    "CircuitBreakerConfig",
    "NewsHaltConfig",
    "RiskOrderRequest",
    "OrderExecutor",
]

_EXPORTS = {
    # config
    "RiskEngineSettings": ("ati_shared_sdk.common.risk.config", "RiskEngineSettings"),
    "load_risk_settings": ("ati_shared_sdk.common.risk.config", "load_risk_settings"),
    # engine
    "OrderEvaluationContext": ("ati_shared_sdk.common.risk.engine", "OrderEvaluationContext"),
    "PositionRiskContext": ("ati_shared_sdk.common.risk.engine", "PositionRiskContext"),
    "RiskDecision": ("ati_shared_sdk.common.risk.engine", "RiskDecision"),
    "RiskEngine": ("ati_shared_sdk.common.risk.engine", "RiskEngine"),
    # manager
    "AtrTrailingConfig": ("ati_shared_sdk.common.risk.manager", "AtrTrailingConfig"),
    "CircuitBreakerConfig": ("ati_shared_sdk.common.risk.manager", "CircuitBreakerConfig"),
    "NewsHaltConfig": ("ati_shared_sdk.common.risk.manager", "NewsHaltConfig"),
    "OrderExecutor": ("ati_shared_sdk.common.risk.manager", "OrderExecutor"),
    "RiskManager": ("ati_shared_sdk.common.risk.manager", "RiskManager"),
    "RiskManagerSettings": ("ati_shared_sdk.common.risk.manager", "RiskManagerSettings"),
    "RiskOrderRequest": ("ati_shared_sdk.common.risk.manager", "RiskOrderRequest"),
    # models
    "LossLimit": ("ati_shared_sdk.common.risk.models", "LossLimit"),
    "PositionLimit": ("ati_shared_sdk.common.risk.models", "PositionLimit"),
    "RiskAction": ("ati_shared_sdk.common.risk.models", "RiskAction"),
    "RiskActionType": ("ati_shared_sdk.common.risk.models", "RiskActionType"),
    "RiskEvent": ("ati_shared_sdk.common.risk.models", "RiskEvent"),
    "RiskEventLevel": ("ati_shared_sdk.common.risk.models", "RiskEventLevel"),
    "RiskRule": ("ati_shared_sdk.common.risk.models", "RiskRule"),
    "TrailingStopConfig": ("ati_shared_sdk.common.risk.models", "TrailingStopConfig"),
    # repository
    "RiskRuleRepository": ("ati_shared_sdk.common.risk.repository", "RiskRuleRepository"),
    # strategy manager
    "StrategyOrderRequest": ("ati_shared_sdk.common.risk.strategy_manager", "StrategyOrderRequest"),
    "StrategyRiskConfig": ("ati_shared_sdk.common.risk.strategy_manager", "StrategyRiskConfig"),
    "StrategyRiskTierConfig": ("ati_shared_sdk.common.risk.strategy_manager", "StrategyRiskTierConfig"),
    "StrategyRiskEvaluationResult": ("ati_shared_sdk.common.risk.strategy_manager", "StrategyRiskEvaluationResult"),
    "StrategyRiskDecision": ("ati_shared_sdk.common.risk.strategy_manager", "StrategyRiskDecision"),
    "StrategyRiskManager": ("ati_shared_sdk.common.risk.strategy_manager", "StrategyRiskManager"),
    "StrategyViolation": ("ati_shared_sdk.common.risk.strategy_manager", "StrategyViolation"),
}


def __getattr__(name: str):
    module_attr = _EXPORTS.get(name)
    if module_attr is None:
        raise AttributeError(f"module 'src.risk' has no attribute {name!r}")
    module_path, attr = module_attr
    # Import the submodule lazily and return the requested attribute
    if module_path.startswith("."):
        full_module = f"{__name__}{module_path}"
    else:
        full_module = module_path
    module = __import__(full_module, globals(), locals(), [attr], 0)
    return getattr(module, attr)


def __dir__():  # pragma: no cover - for introspection only
    return sorted(set(list(globals().keys()) + __all__))
