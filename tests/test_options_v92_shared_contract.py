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
