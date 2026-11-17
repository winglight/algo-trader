"""Frozen Risk/EE records for native orders owned by a Screener binding."""

import hashlib
import json
from ati_shared_sdk.common.schemas.strategy_spec import RiskManagementSpec
from ati_shared_sdk.common.strategy_v3_runtime import compile_strategy_v3_exit


def build(binding, contract, symbol):
    rules = [
        dict(
            ruleId="screener-stop",
            layer="risk",
            semantic="hard_stop.reference_price",
            enabled=True,
            triggerParams=dict(mode="reference_price", reference="screenerStop"),
        ),
        dict(
            ruleId="screener-target",
            layer="profit",
            semantic="take_profit.reference_price",
            enabled=True,
            triggerParams=dict(mode="reference_price", reference="screenerTarget"),
        ),
    ]
    risk = RiskManagementSpec.model_validate(
        {
            "rules": {
                "position": [
                    {
                        "ruleId": "screener-day-flat",
                        "type": "no_overnight_positions",
                        "enabled": True,
                        "action": "mitigate",
                        "hardConstraint": True,
                        "params": {
                            "noEntryBeforeCloseMinutes": 5,
                            "forceCloseBeforeCloseMinutes": 5,
                        },
                    }
                ]
            }
        }
    )
    ee = compile_strategy_v3_exit(
        {"schemaVersion": "strategy-exit-lifecycle.v3", "rules": rules},
        timeframe=contract.timeframe,
    )
    value = dict(
        workflowId="screener-binding:" + binding["binding_id"] + ":" + symbol,
        strategyId="screener:" + binding["binding_id"],
        status="running",
        riskManagementSpec=risk.model_dump(mode="json", by_alias=True),
        exitEngineSpec=ee.model_dump(mode="json", by_alias=True),
        metadata=dict(
            kind="screener_binding",
            symbol=symbol,
            symbols=[symbol],
            metricsOwnerId="screener-binding:" + binding["binding_id"],
            strategyName=contract.name,
            packageId=binding["package_id"],
            packageVersionId=binding["version_id"],
        ),
    )
    value["specHash"] = hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return value


async def active_records(service, symbol):
    rows = await service.repository.fetch_all(
        """SELECT DISTINCT protection_json FROM screener_strategy_intents
        WHERE state IN ('PREPARED','SUBMITTED')
        AND JSON_UNQUOTE(JSON_EXTRACT(protection_json,'$.metadata.symbol'))=?""",
        (symbol,),
    )
    if not rows:
        return []
    packet = await service._orders_client.get_current_strategy_positions(symbol)
    if packet.get("schemaVersion") != "strategy-positions.v1" or not isinstance(
        packet.get("positions"), list
    ):
        raise ValueError("SCREENER_POSITION_OWNERSHIP_UNAVAILABLE")
    owners = {p["ownerId"] for p in packet["positions"] if not p.get("issues")}
    return [
        value
        for row in rows
        if (value := json.loads(row["protection_json"]))["metadata"]["metricsOwnerId"] in owners
    ]
