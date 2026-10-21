"""References stay attached to the confirmed inputs, independently of drafts."""
from copy import deepcopy
import json
from pathlib import Path

from options_service.plan_snapshot import PlanReferenceSnapshot, freeze_references


def inputs():
    root = Path(__file__).resolve().parents[2]
    plan = json.loads((root / "ati-shared-sdk/tests/options/fixtures/golden-lifecycle.json").read_text())["plan"]
    return plan, deepcopy(plan["spec"])


def test_confirmation_keeps_adopted_quote_and_manual_references_after_draft_edit():
    plan, reviewed = inputs()
    legs = reviewed["legs"]
    draft = dict(spec=deepcopy(reviewed), price_layers=[
        dict(leg_id=legs[0]["leg_id"], selected_source="A", effective_reference_price="4.2300",
            a=dict(as_of="2026-10-05T14:00:00Z")),
        dict(leg_id=legs[1]["leg_id"], selected_source="MANUAL", effective_reference_price="2.93", a=None)])
    frozen = freeze_references(plan, reviewed, draft)
    draft["price_layers"][0]["effective_reference_price"] = "99"
    draft["spec"]["plan_version"] += 1
    retained = PlanReferenceSnapshot.model_validate(frozen).check(plan)
    assert [leg.entry_reference_price for leg in retained.legs] == ["4.23", "2.93"]
    assert retained.legs[0].quote_as_of == "2026-10-05T14:00:00Z"
    assert retained.legs[1].selected_source == "MANUAL" and retained.legs[1].quote_as_of is None


def test_unrelated_draft_or_missing_quote_never_supplies_a_confirmed_price():
    plan, reviewed = inputs()
    draft = dict(spec=deepcopy(reviewed), price_inputs=[dict(leg_id=leg["leg_id"], selected_source="A") for leg in reviewed["legs"]])
    assert all(leg["entry_reference_price"] is None for leg in freeze_references(plan, reviewed, draft)["legs"])
    draft["spec"]["groups"] += 1
    draft["price_layers"] = [dict(leg_id=leg["leg_id"], selected_source="MANUAL", effective_reference_price="99") for leg in reviewed["legs"]]
    assert all(leg["selected_source"] is None and leg["entry_reference_price"] is None
               for leg in freeze_references(plan, reviewed, draft)["legs"])


def test_conditional_confirmation_keeps_its_pending_entry_basis():
    plan, reviewed = inputs()
    frozen=freeze_references(plan,reviewed,None,preparation_review_hash='b'*64)
    assert frozen['confirmation_basis']=='CONDITIONAL_PLAN_PREPARATION'
    assert frozen['preparation_review_hash']=='b'*64
    assert 'preparation_review_hash' not in freeze_references(plan,reviewed,None)
