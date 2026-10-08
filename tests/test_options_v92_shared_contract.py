"""Runtime imports the independent SDK protocol without altering legacy specs."""
import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.options.execution_spec import OptionExecutionSpec
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.schemas.strategy_spec import StrategySpecDocument


def test_option_target_requires_explicit_account_environment_and_generation():
    target = {"account_id": "account", "broker": "IBKR", "environment": "PAPER",
              "profile_id": "ib-paper", "expected_generation": 1}
    assert ExecutionTarget.model_validate(target).model_dump() == target
    for field in target:
        with pytest.raises(ValidationError):
            ExecutionTarget.model_validate({k: v for k, v in target.items() if k != field})


def test_protocols_cannot_be_coerced_into_one_another():
    legacy = {"metadata": {"workflowId": "wf", "name": "old"}}
    StrategySpecDocument.model_validate(legacy)
    with pytest.raises(ValidationError):
        OptionExecutionSpec.model_validate(legacy)
    with pytest.raises(ValidationError, match="independent options"):
        StrategySpecDocument.model_validate({**legacy, "protocol": "option-execution/1.0"})


def test_research_consumer_recomputes_the_original_cash_walkthrough():
    import json
    from pathlib import Path
    from decimal import Decimal
    from ati_shared_sdk.common.options.contract import content_hash
    from ati_shared_sdk.common.options.models import IngestExecutionSample, OptionSelection
    from ati_shared_sdk.common.options.research_exchange import sample_projection

    fixture = json.loads((Path(__file__).resolve().parents[2] / "ati-shared-sdk/tests/options/fixtures/golden-lifecycle.json").read_text())
    sample, details = fixture["sample"], fixture["sample_details"]
    sample["environment"] = "PAPER"
    sample["content_hash"] = content_hash("OptionExecutionSample", sample)
    details["sample_ref"]["content_hash"] = sample["content_hash"]
    for fill in details["actual_fills"]:
        fill["source"] = "ALPACA"  # Explicit synthetic native-source fixture.
    result = sample_projection(IngestExecutionSample.model_validate(dict(sample=sample, details=details)),
        OptionSelection.model_validate(fixture["selection"]))
    assert (result.entry_cashflow, result.exit_cashflow, result.fees_cash, result.net_cashflow) == (
        Decimal("-260"), Decimal("340"), Decimal("5.2"), Decimal("74.8"))
    assert result.fill_count == 4 and not any(result.quantities.values())
