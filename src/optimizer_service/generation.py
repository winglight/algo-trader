"""Strategy code generation utilities used by the optimizer service."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from textwrap import dedent
from typing import Any, Mapping

__all__ = [
    "StrategyGenerationError",
    "StrategyGenerationRequest",
    "StrategyGenerationResult",
    "StrategyGenerator",
]


class StrategyGenerationError(RuntimeError):
    """Raised when strategy generation cannot be completed."""


@dataclass(slots=True)
class StrategyGenerationRequest:
    """Parameters controlling strategy code generation."""

    template: str
    class_name: str | None = None
    strategy_type: str | None = None
    file_name: str | None = None
    description: str | None = None
    symbol: str | None = None
    overwrite: bool = False


@dataclass(slots=True)
class StrategyGenerationResult:
    """Metadata describing a generated strategy module."""

    class_name: str
    file_path: Path
    module: str
    template: str
    strategy_type: str


@dataclass(slots=True)
class _TemplateSpec:
    identifier: str
    description: str
    body: str

    def render(self, context: Mapping[str, Any]) -> str:
        return dedent(self.body).format(**context)


def _to_snake_case(name: str) -> str:
    result = []
    previous_is_lower = False
    for char in name:
        if char.isupper() and previous_is_lower:
            result.append("_")
        result.append(char.lower())
        previous_is_lower = char.islower() or char.isdigit()
    return "".join(result).strip("_") or "strategy"


def _to_camel_case(name: str) -> str:
    tokens = [token for token in _to_snake_case(name).split("_") if token]
    if not tokens:
        return "GeneratedStrategy"
    return "".join(token.capitalize() for token in tokens)


_DOM_TEMPLATE = _TemplateSpec(
    identifier="dom",
    description="DOM subscription strategy skeleton",
    body='''
"""Auto-generated DOM strategy template."""

from __future__ import annotations

from typing import Mapping

from src.strategies.dom import DOMSubscriptionStrategy
from src.strategies.templates import StrategyTemplate

__all__ = ["{class_name}"]


class {class_name}(DOMSubscriptionStrategy, StrategyTemplate):
    """{description}"""

    strategy_type = "{strategy_type}"
    default_parameters = {{
        "symbol": "{symbol}",
        "pressure_threshold": 150.0,
        "order_quantity": 1.0,
        "cooldown_seconds": 5.0,
    }}
    parameter_definitions = {{
        "symbol": {{
            "type": "str",
            "default": "{symbol}",
            "description": "Trading symbol used for DOM subscription.",
        }},
        "pressure_threshold": {{
            "type": "float",
            "default": 150.0,
            "min": 0.0,
            "description": "Minimum DOM pressure difference required for signals.",
        }},
        "order_quantity": {{
            "type": "float",
            "default": 1.0,
            "min": 0.1,
            "description": "Order quantity to submit per signal.",
        }},
        "cooldown_seconds": {{
            "type": "float",
            "default": 5.0,
            "min": 0.0,
            "description": "Cooldown in seconds between consecutive orders.",
        }},
    }}

    async def on_market_event(self, event: Mapping[str, object]) -> None:
        if event.get("type") != "dom":
            return
        # TODO: implement DOM-driven trading logic.
"""
''',
)


_CANDLE_TEMPLATE = _TemplateSpec(
    identifier="candle",
    description="Candle subscription strategy skeleton",
    body='''
"""Auto-generated candle strategy template."""

from __future__ import annotations

from typing import Mapping

from src.strategies.candle import CandleSubscriptionStrategy
from src.strategies.templates import StrategyTemplate

__all__ = ["{class_name}"]


class {class_name}(CandleSubscriptionStrategy, StrategyTemplate):
    """{description}"""

    strategy_type = "{strategy_type}"
    default_parameters = {{
        "symbol": "{symbol}",
        "lookback": 20,
        "entry_zscore": 1.5,
        "exit_zscore": 0.5,
        "order_quantity": 1.0,
    }}
    parameter_definitions = {{
        "symbol": {{
            "type": "str",
            "default": "{symbol}",
            "description": "Trading symbol used for candle subscription.",
        }},
        "lookback": {{
            "type": "int",
            "default": 20,
            "min": 3,
            "description": "Rolling window size for statistics.",
        }},
        "entry_zscore": {{
            "type": "float",
            "default": 1.5,
            "min": 0.5,
            "description": "Z-score threshold for entering positions.",
        }},
        "exit_zscore": {{
            "type": "float",
            "default": 0.5,
            "min": 0.0,
            "description": "Z-score threshold for closing positions.",
        }},
        "order_quantity": {{
            "type": "float",
            "default": 1.0,
            "min": 0.1,
            "description": "Order quantity per trade.",
        }},
    }}

    async def on_market_event(self, event: Mapping[str, object]) -> None:
        if event.get("type") != "candle":
            return
        # TODO: implement candle-driven trading logic.
"""
''',
)


_TEMPLATE_REGISTRY = {
    "dom": _DOM_TEMPLATE,
    "candle": _CANDLE_TEMPLATE,
}


class StrategyGenerator:
    """Render strategy templates and persist them to the repository."""

    def __init__(self, output_dir: Path, *, package: str = "src.strategies") -> None:
        self.output_dir = output_dir
        self.package = package.rstrip(".")

    @classmethod
    def from_settings(
        cls,
        settings: Any,
        root: Path | None = None,
    ) -> "StrategyGenerator":
        base_path = root or Path(__file__).resolve().parents[2]
        raw_dir = getattr(settings, "strategy_output_dir", "src/strategies")
        output_path = Path(raw_dir)
        if not output_path.is_absolute():
            output_dir = (base_path / output_path).resolve()
        else:
            output_dir = output_path
        package = getattr(settings, "strategy_package", "src.strategies")
        return cls(output_dir, package=package)

    def generate(self, request: StrategyGenerationRequest) -> StrategyGenerationResult:
        spec = _TEMPLATE_REGISTRY.get(request.template)
        if spec is None:
            raise StrategyGenerationError(f"Unknown strategy template '{request.template}'")

        class_name = request.class_name or _to_camel_case(
            request.strategy_type or request.file_name or "generated_strategy"
        )
        strategy_type = request.strategy_type or _to_snake_case(class_name)

        file_stem = request.file_name or _to_snake_case(class_name)
        if file_stem.endswith(".py"):
            file_stem = file_stem[:-3]
        file_name = f"{file_stem}.py"

        symbol = (request.symbol or "ES").upper()
        description = request.description or f"Auto-generated strategy for {symbol}."

        context = {
            "class_name": class_name,
            "strategy_type": strategy_type,
            "symbol": symbol,
            "description": description,
        }
        code = spec.render(context)

        target = self.output_dir / file_name
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and not request.overwrite:
            raise FileExistsError(f"Strategy file {target} already exists")
        target.write_text(code, encoding="utf-8")

        module = ".".join(part for part in (self.package, file_stem) if part)
        return StrategyGenerationResult(
            class_name=class_name,
            file_path=target,
            module=module,
            template=spec.identifier,
            strategy_type=strategy_type,
        )
