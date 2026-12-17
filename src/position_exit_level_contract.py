"""Position Details exit-price write shared by Trader Gateway and Risk."""
from __future__ import annotations

from typing import Annotated, Any, Literal, Self

from pydantic import Field, StrictFloat, model_validator

from ati_shared_sdk.common.risk_api import PositionExitLevelUpdate as _SDKPositionExitLevelUpdate


class PositionExitLevelUpdate(_SDKPositionExitLevelUpdate):
    """Select an identified lifecycle or the explicitly requested current manual net."""

    position_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    position_scope: Literal["manual_net"] | None = None
    expected_position_quantity: StrictFloat | None = Field(default=None, allow_inf_nan=False)
    field: Literal["sl", "tp"] | None = None
    price: float | None = Field(default=None, gt=0)
    levels: dict[Literal["sl", "tp"], Annotated[StrictFloat, Field(gt=0)]] | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def validate_position_selector(self) -> Self:
        if self.position_id is not None:
            if self.position_scope is not None or self.expected_position_quantity is not None:
                raise ValueError("position_id cannot be combined with a manual_net selector")
        elif self.position_scope != "manual_net" or not self.expected_position_quantity:
            raise ValueError("manual_net requires an explicit nonzero signed expected_position_quantity")
        if self.levels is not None:
            if self.position_id is None or self.field is not None or self.price is not None:
                raise ValueError("levels requires a position_id and replaces field and price")
        elif self.field is None or self.price is None:
            raise ValueError("field and price are required")
        return self

    def model_dump(self, **kwargs: Any) -> dict[str, Any]:
        # Keep the existing SDK RPC serializer and legacy wire keys unchanged.
        kwargs.setdefault("exclude_none", True)
        return super().model_dump(**kwargs)
