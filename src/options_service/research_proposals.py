"""Explain unavailable model proposals without inventing valuation inputs."""

from ati_shared_sdk.common.options.canonical import utc_datetime
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.account_evidence import EvidenceModel
from ati_shared_sdk.common.options.model_pricing import ModelResearchInputs
from ati_shared_sdk.common.options.models import CreateProposal


class CreateResearchProposal(EvidenceModel):
    proposal: CreateProposal
    model_inputs: ModelResearchInputs


def pricing_clock(origin, requested_target, valuation_at):
    selection = (origin or {}).get("selection") or {}
    view = selection.get("view") or {}
    targets = [target for target in (selection.get("target_at"), view.get("target_at")) if target]
    require(not targets or all(utc_datetime(target) == utc_datetime(targets[0]) for target in targets),
            "TARGET_CHANGED", "Imported selection and view must have the same fixed target.")
    require(not targets or requested_target is None or utc_datetime(requested_target) == utc_datetime(targets[0]),
            "TARGET_CHANGED", "Generating proposals cannot move the imported view target.")
    return {"valuation_at": valuation_at, "target_at": targets[0] if targets else requested_target,
            "target_source": "IMPORTED_VIEW" if targets else "REQUEST" if requested_target else "NONE"}


def model_proposals(origin, clock, layers):
    # Market's quote-only contract carries no qualified valuation input set.
    # Native Greek observations are not substituted for IV/rate/dividend/calendar provenance.
    common = ["MODEL_NOT_CERTIFIED_FOR_ENTRY", "UNDERLYING_QUOTE_MISSING", "IV_INPUT_UNAVAILABLE",
              "RATE_CURVE_MISSING", "DIVIDEND_COVERAGE_UNKNOWN", "MODEL_CALENDAR_MISSING"]
    if clock["target_at"] is None:
        common.append("TARGET_AT_MISSING")
    elif utc_datetime(clock["target_at"]) <= utc_datetime(clock["valuation_at"]):
        common.append("TARGET_EXPIRED")
    view = ((origin or {}).get("selection") or {}).get("view") or {}
    view_missing = not view or not (view.get("target_price") or view.get("target_low") and view.get("target_high"))
    evidence = {"available": False, "research_only": True, "reason_codes": sorted(common),
                "valuation_at": clock["valuation_at"], "target_at": clock["target_at"],
                "leg_inputs": [{"leg_id": layer["leg_id"], "reason_codes": ["IV_INPUT_UNAVAILABLE"]} for layer in layers]}
    variants = []
    for kind, extra in (("T03", ["UNDERLYING_TRIGGER_MISSING", "TRIGGER_VALIDITY_MISSING"]),
                        ("T05", ["TARGET_PROFIT_MISSING",
                                 "ROUND_TRIP_FEE_BOUND_MISSING", "EXIT_SPREAD_BOUND_MISSING"]
                         + (["TARGET_VIEW_MISSING"] if view_missing else [])
                         + (["TARGET_IV_SCENARIO_MISSING"] if not view else []))):
        variants.append({"variant_id": kind, "entry_signed_limit": None, "spec": None,
                         "price_layers": layers, "expiry_risk_cash": None, "available": False,
                         "research_only": True, "requires_model": True,
                         "reason_codes": sorted(common + extra), "model_evidence": evidence,
                         **clock})
    return evidence, variants
