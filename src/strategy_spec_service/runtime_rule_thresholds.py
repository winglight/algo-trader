"""Scalar-only deployment edits of rules already present in the strategy."""
from copy import deepcopy
from math import isfinite

RISK_FIELDS = {
    "maxRiskPerTrade", "maxDailyLoss", "maxQuantity", "maxSymbolPosition",
    "maxOpenPositions", "maxTradesPerDay", "amount", "maxConsecutiveLosses",
    "maxPositionFraction", "maxGrossLeverage", "riskFraction", "maxLossStreak",
}
EE_FIELDS = {
    "value", "rr", "atrMultiple", "atrMultiplier", "riskRatio", "activateAtRR",
    "activationR", "offsetR", "offsetRR", "offsetPoints", "maxHoldingBars",
    "maxUnrealizedLoss", "givebackRatio", "minimumLockedR", "distance",
    "fraction", "bufferAtr", "threshold", "minimumBars", "minRangeAtr",
    "minCloseLocation", "minVolumeMultiple", "lockAtRR", "lockRatio",
}
INTEGER_FIELDS = {"maxOpenPositions", "maxTradesPerDay", "maxConsecutiveLosses", "maxLossStreak", "maxHoldingBars", "minimumBars"}
POSITIVE_FIELDS = {"value", "rr", "atrMultiple", "atrMultiplier", "riskRatio", "distance", "maxHoldingBars"}
SIGNED_FIELDS = {"offsetR", "offsetRR", "offsetPoints"}


def _threshold_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return number if isfinite(number) else None


def threshold_catalog(risk, ee):
    result = []

    def walk(value, path, section, rule, mode, allowed):
        if isinstance(value, dict):
            mode = str(value.get("mode") or value.get("unit") or mode)
            for key, item in value.items():
                child = [*path, key]
                if key in allowed and (number := _threshold_number(item)) is not None:
                    unit = "ATR" if key in {"atrMultiple", "atrMultiplier", "bufferAtr", "minRangeAtr"} or mode in {"atr", "atr_multiple"} else (
                        ("比例：0.01 = 1%" if key == "value" else "%") if mode in {"percent", "percentage"} else "R" if key in {"rr", "riskRatio", "activateAtRR", "activationR", "offsetR", "offsetRR", "minimumLockedR", "lockAtRR"} else (
                            "points" if mode == "fixed_points" else ""))
                    result.append({"key": "/".join(map(str, child)), "section": section,
                                   "rule": rule, "parameter": key, "unit": unit, "value": number,
                                   "minimum": None if key in SIGNED_FIELDS else 0, "exclusiveMinimum": key in POSITIVE_FIELDS,
                                   "integer": key in INTEGER_FIELDS, "path": child})
                elif isinstance(item, (dict, list)):
                    walk(item, child, section, rule, mode, allowed)
        elif isinstance(value, list):
            for index, item in enumerate(value):
                walk(item, [*path, index], section, rule, mode, allowed)

    for section, groups, prefix, allowed in (
        ("risk", (risk or {}).get("rules", {}), ["riskManagementSpec", "rules"], RISK_FIELDS),
        ("ee", (ee or {}).get("strategyEESpec", {}).get("layers", {}), ["exitEngineSpec", "strategyEESpec", "layers"], EE_FIELDS),
    ):
        for group, rules in groups.items():
            for index, rule in enumerate(rules):
                if rule.get("enabled", True) is False:
                    continue
                walk(rule.get("params", {}), [*prefix, group, index, "params"], section,
                     str(rule.get("ruleId") or rule.get("type")), "", allowed)
    return result


def apply_thresholds(payload, edits):
    catalog = {row["key"]: row for row in threshold_catalog(payload.get("riskManagementSpec"), payload.get("exitEngineSpec"))}
    result = deepcopy(payload)
    seen = set()
    for edit in edits:
        key, value = edit.key, edit.value
        if key in seen or key not in catalog:
            raise ValueError(f"Unknown or duplicate editable threshold: {key}")
        seen.add(key)
        item = catalog[key]
        if not isfinite(value) or (item["minimum"] is not None and value < item["minimum"]) or (item["exclusiveMinimum"] and value <= 0) or (item["integer"] and value != int(value)):
            raise ValueError(f"Invalid threshold value: {key}")
        target = result
        for token in item["path"][:-1]:
            target = target[token]
        target[item["path"][-1]] = int(value) if item["integer"] else value
    return result
