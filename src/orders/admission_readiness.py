"""Evidence from the actual Orders writer wiring, never a caller-set flag."""

from datetime import datetime, timedelta, timezone

from ati_shared_sdk.common.options.admission_activation import OrdersAdmissionEvidence
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import require

from .options_group_service import OptionGroupService


async def admission_readiness(state, target):
    groups = getattr(state, "option_group_service", None)
    require(isinstance(groups, OptionGroupService) and groups.guard is not None and groups.risk is not None
            and groups.runner is not None, 'ADMISSION_WRITERS_INCOMPLETE',
            'Option group entry needs its independent guarded Runner and Risk authority.')
    await groups.guard.guard(target)
    now = datetime.now(timezone.utc)
    return OrdersAdmissionEvidence(context=target, all_order_writers_admission_version=1, generation_guard=True,
        # Retain legacy wire fields; they certify option group writers only.
        cash_policy_hashes=[], checked_at=utc_string(now), valid_until=utc_string(now+timedelta(seconds=5)))
