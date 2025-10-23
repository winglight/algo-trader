"""DOM strategy implementations built on the production strategy templates."""

from __future__ import annotations

from dataclasses import dataclass
from src.strategy.types import StrategyIdentifier
from .templates import DomStructureStrategy

__all__ = ["DomStrategy"]


@dataclass
class DomStrategy(DomStructureStrategy):
    """Backwards compatible wrapper around :class:`DomStructureStrategy`.

    The legacy demo strategy exposed a ``DOMStrategy`` class.  Keeping a
    subclass with the same name helps users migrate existing code and
    documentation while leveraging the production-ready implementation
    provided by :class:`DomStructureStrategy`.
    """

    name: str = "DOM Strategy"
    identifier: StrategyIdentifier = "dom_strategy"
    description: str = (
        "DOM策略，仅在中间价触达支撑/压力区并满足≥3条盘口确认条件时入场，"
        "综合盘口堆叠、订单流偏向、扫单/吸收与价差变化过滤噪音，"
        "配合冷却期与断路器，结合RiskManager执行仓位与风控管理"
    )
    file_path: str = "src/strategies/dom_strategy.py"
    summary_points = [
        "仅在中间价触达支撑/压力区并满足≥3条盘口确认条件时入场",
        "综合盘口堆叠、订单流偏向、扫单/吸收与价差变化过滤噪音",
        "配合冷却期与断路器，结合RiskManager执行仓位与风控管理",
    ]


