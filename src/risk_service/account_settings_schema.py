"""Explicit account policy validation, shared by storage reads and writes."""
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field
from ati_shared_sdk.common.position_limits import PositionQuantityCaps


class AccountRiskSettingsPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    max_drawdown_ratio: float = Field(ge=0, le=1)
    max_loss_streak_trades: int = Field(ge=1)
    consecutive_loss_days_threshold: int = Field(ge=1)
    halt_duration_days: int = Field(ge=1)
    single_trade_max_loss: float | None = Field(gt=0)
    daily_max_loss: float | None = Field(gt=0)
    weekend_force_close: bool
    stop_loss_execution: Literal["broker_stp", "risk_market"] = "broker_stp"
    position_quantity_limits: PositionQuantityCaps = Field(default_factory=dict)

