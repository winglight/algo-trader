"""V1 preset definitions expressed only in the unified logical schema."""

from __future__ import annotations

from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .capabilities import ScreenerCapabilityProfile
from .compiler import ScreenerDefinition


class SmallCapHodPresetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    screenerId: str = Field(default="small-cap-hod-momentum", min_length=1, max_length=191)
    name: str = Field(default="Small Cap - High of Day Momentum", min_length=1, max_length=255)
    connectionProfileId: str | None = Field(default=None, max_length=191)
    priceAbove: float = Field(default=2.0, gt=0)
    priceBelow: float = Field(default=20.0, gt=0)
    floatSharesBelow: int | None = Field(default=20_000_000, gt=0)
    relativeVolumeAtLeast: float = Field(default=5.0, gt=0)
    requireNews: bool = True
    maxRowsPerSource: int = Field(default=50, ge=1, le=500)

    @model_validator(mode="after")
    def _price_range(self) -> "SmallCapHodPresetRequest":
        if self.priceAbove >= self.priceBelow:
            raise ValueError("screener_preset_price_range_invalid")
        return self


def build_small_cap_hod_preset(
    request: SmallCapHodPresetRequest,
    *,
    capability: ScreenerCapabilityProfile,
    catalog_version: str,
) -> ScreenerDefinition:
    native_parameters: dict[str, float | int] = {
        "priceAbove": request.priceAbove,
        "priceBelow": request.priceBelow,
    }
    if request.floatSharesBelow is not None:
        native_parameters["floatSharesBelow"] = request.floatSharesBelow
    fields = [
        {"key": "price"},
        {"key": "sessionCumVolume"},
        {"key": "high_of_day"},
    ]
    if request.floatSharesBelow is not None:
        # The native condition is only a discovery predicate. Fetch and expose
        # the asset's actual float as a separate supplemental result field.
        fields.append({"key": "float_shares"})
    filters: list[dict[str, object]] = [
        {
            "fieldKey": "relative_volume",
            "operator": "GTE",
            "value": request.relativeVolumeAtLeast,
        },
    ]
    if request.requireNews:
        fields.append({"key": "has_news"})
        filters.append({"fieldKey": "has_news", "operator": "EQ", "value": True})
    return ScreenerDefinition.model_validate(
        {
            "id": request.screenerId,
            "revision": 1,
            "name": request.name,
            "adapterBinding": {
                "bindingId": f"binding-{uuid4().hex}",
                "adapterId": capability.adapter.id,
                "provider": capability.adapter.provider,
                "environment": capability.adapter.environment,
                "connectionProfileId": (request.connectionProfileId or capability.adapter.id),
                "createdWithCapabilityVersion": capability.profileId,
            },
            "discoverySources": [
                {
                    "id": "primary-scan-code",
                    "catalogKey": "TOP_AFTER_HOURS_PERC_GAIN",
                    "catalogVersion": catalog_version,
                    "instrument": "STK",
                    "locationCode": "STK.US.MAJOR",
                    "maxRows": request.maxRowsPerSource,
                    "parameters": native_parameters,
                    "parameterOperators": {
                        "priceAbove": "GTE",
                        "priceBelow": "LTE",
                        **(
                            {"floatSharesBelow": "LTE"}
                            if request.floatSharesBelow is not None
                            else {}
                        ),
                    },
                }
            ],
            "combination": "ALL",
            "fields": fields,
            "customFields": [
                {
                    "key": "relative_volume",
                    "name": "Relative Volume",
                    "expression": (
                        "sessionCumVolume / " "mean_by_session_time(sessionCumVolume, 20)"
                    ),
                }
            ],
            "filters": filters,
            "filterCombination": "ALL",
            "detector": {
                "type": "NEW_HIGH_OF_DAY",
                "minBreakPct": 0,
                "cooldownSeconds": 60,
            },
            "runtime": {
                "mode": "SESSION",
                "timezone": "America/New_York",
                "sessionStart": "04:00",
                "sessionEnd": "16:00",
                "scanIntervalSeconds": 300,
                "resultLimit": 3,
                "candidateTtlSeconds": 60,
            },
            "actions": {
                "mode": "MANUAL",
                "browserNotification": True,
                "telegramNotification": False,
            },
        }
    )


__all__ = ["SmallCapHodPresetRequest", "build_small_cap_hod_preset"]
