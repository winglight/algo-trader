"""Evidence from the actual Orders writer wiring, never a caller-set flag."""

from datetime import datetime, timedelta, timezone

from ati_shared_sdk.common.options.admission_activation import OrdersAdmissionEvidence
from ati_shared_sdk.common.options.canonical import digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.errors import require

from .exposure_dispatch import LegacyExposureAdmission
from .exposure_planner import CashExposurePlanner
from .exposure_providers import ConfiguredCashPolicies, RunnerCashInstruments
from .options_group_service import OptionGroupService


async def admission_readiness(state, target):
    execution = getattr(state, "order_service", None)
    admission = getattr(execution, "_exposure_admission", None)
    runner = getattr(execution, "_guarded_runner_client", None)
    groups = getattr(state, "option_group_service", None)
    require(isinstance(admission, LegacyExposureAdmission) and isinstance(admission.planner, CashExposurePlanner)
            and isinstance(admission.planner.policies, ConfiguredCashPolicies)
            and isinstance(admission.planner.instruments, RunnerCashInstruments)
            and runner is not None and admission.planner.policies.runner is runner
            and admission.planner.instruments.runner is runner
            and admission.risk is not None and admission.planner.account is not None and admission.guard is not None
            and admission.repository is getattr(state, "exposure_dispatch_repository", None),
            "ADMISSION_WRITERS_INCOMPLETE", "The unified order entry needs configured policies, qualification and guarded dispatch.")
    require(isinstance(groups, OptionGroupService) and groups.guard is not None and groups.risk is not None
            and groups.runner is runner, "ADMISSION_WRITERS_INCOMPLETE", "Option group entry needs the same guarded Runner and Risk authority.")
    await admission.guard.guard(target)
    now = datetime.now(timezone.utc)
    rules = [rule for rule in admission.planner.policies.rules if (rule.broker, rule.environment, rule.account_id) ==
             (target.broker, target.environment, target.account_id)]
    require(bool(rules) and all(utc_datetime(rule.fees.as_of) <= now < utc_datetime(rule.fees.expires_at)
            and rule.fees.currency == "USD" and rule.fees.opening_fee_cash is not None and rule.fees.closing_fee_cash is not None
            for rule in rules), "EXPOSURE_POLICY_UNAVAILABLE", "Account needs current explicit cash fee coverage.")
    await groups.guard.guard(target)
    end = min(now + timedelta(seconds=5), *(utc_datetime(rule.fees.expires_at) for rule in rules))
    return OrdersAdmissionEvidence(context=target, all_order_writers_admission_version=1, generation_guard=True,
        cash_policy_hashes=sorted(digest(rule.model_dump(mode="json")) for rule in rules),
        checked_at=utc_string(now), valid_until=utc_string(end))
