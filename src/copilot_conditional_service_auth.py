"""A narrow Strategy→Orders bearer, not a platform-wide service credential."""
from hmac import compare_digest
import re

from ati_shared_sdk.common.options.errors import OptionDomainError, require
from pydantic import BaseModel, ConfigDict, Field

TOKEN_SETTING = "ATI_COPILOT_CONDITIONAL_ORDERS_TOKEN"
PREFIX = "/internal/copilot/conditional/v1"


def token_or_none(value, *, disallowed=()):
    if type(value) is not str or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", value):
        return None
    return None if value in disallowed else value


def require_strategy_role(headers, configured):
    expected = token_or_none(configured)
    require(expected is not None, "COPILOT_CONDITIONAL_SERVICE_AUTH_UNAVAILABLE",
            "Conditional Strategy service authentication is disabled.")
    scheme, _, token = (headers.get("authorization") or "").partition(" ")
    if scheme.lower() != "bearer" or token_or_none(token) is None or not compare_digest(expected, token):
        raise OptionDomainError("COPILOT_CONDITIONAL_SERVICE_AUTH_REQUIRED",
                                "The scoped Strategy service credential is required.", status=401)


class BindCommand(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, populate_by_name=True)
    command_id: str = Field(alias="commandId", pattern=r"^copilot-plan:[0-9a-f]{64}$")
    contract_id: int = Field(alias="contractId", gt=0)
    local_symbol: str = Field(alias="localSymbol", pattern=r"^[A-Z0-9]{1,20}$")
    expires_at: float = Field(alias="expiresAt", gt=0, allow_inf_nan=False)


class ReleaseAuthority(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, populate_by_name=True)
    token: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")
    risk_checked_at: float = Field(alias="riskCheckedAt", gt=0, allow_inf_nan=False)
    quote_checked_at: float = Field(alias="quoteCheckedAt", gt=0, allow_inf_nan=False)
