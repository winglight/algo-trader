"""Read reporting identity without contacting or connecting a broker."""

from __future__ import annotations

from typing import Any
import logging

from src.account_scope_diagnostics import account_scope_detail, log_account_scope_failure
from .account_service import BrokerAccountManagementError

LOGGER = logging.getLogger(__name__)


class PerformanceAccountScopeError(BrokerAccountManagementError):
    def __init__(self, code: str, reason: str, *, status_code: int = 409):
        self.detail = account_scope_detail(code, reason)
        super().__init__(code, self.detail.get("message", code), status_code=status_code)


async def persisted_performance_scope(
    service: Any, profile_id: str, adapter_id: str
) -> dict[str, Any]:
    def unavailable(reason: str):
        return PerformanceAccountScopeError("ACCOUNT_SCOPE_UNAVAILABLE", reason, status_code=503)

    if service is None:
        raise unavailable("SERVICE_UNAVAILABLE")
    if not profile_id or not adapter_id:
        raise unavailable("ACTIVE_PROFILE_MISSING")

    stage = 'scope.validate'

    async def read():
        nonlocal stage
        stage = 'profile.read'
        profile = await service.repository.get_profile(profile_id)
        stage = 'scope.validate'
        if profile is None:
            raise unavailable("PROFILE_NOT_FOUND")
        if profile.profile_id != profile_id or profile.adapter_type != adapter_id:
            raise unavailable("PROFILE_IDENTITY_MISMATCH")
        if getattr(profile, "deleted_at", None) is not None:
            raise unavailable("PROFILE_DELETED")
        if isinstance(profile.revision, bool) or not isinstance(profile.revision, int) or profile.revision < 1:
            raise unavailable("PROFILE_REVISION_INVALID")
        if not profile.current_broker_account_id:
            raise unavailable("ACCOUNT_UNBOUND")
        stage = 'account.read'
        lookup = getattr(service.repository, "performance_account_view", None) or service.repository.account_view
        account = await lookup(profile.current_broker_account_id)
        stage = 'scope.validate'
        if not account:
            raise unavailable("ACCOUNT_NOT_FOUND")
        if account.get("profile_id") != profile.id:
            raise unavailable("ACCOUNT_PROFILE_MISMATCH")
        if account.get("id") != profile.current_broker_account_id:
            raise unavailable("ACCOUNT_IDENTITY_MISMATCH")
        if account.get("deleted_at") is not None:
            raise unavailable("ACCOUNT_DELETED")
        return profile, account

    try:
        before, account = await read()
        actual = account.get("broker_account_ref")
        if not isinstance(actual, str) or not actual or actual != actual.strip():
            raise unavailable("ACCOUNT_VALUE_INVALID")

        def identity(p, a):
            return (
                p.id, p.profile_id, p.adapter_type, p.revision, p.current_broker_account_id,
                a.get("broker_account_ref"),
            )

        observed = identity(before, account)
        after, second = await read()
        if observed != identity(after, second):
            reason = "PROFILE_REVISION_CHANGED" if observed[3] != after.revision else "BINDING_CHANGED"
            raise PerformanceAccountScopeError("ACCOUNT_SCOPE_CHANGED", reason)
        environment = account.get("environment")
        environment_confirmed = (
            isinstance(environment, str) and environment in ("PAPER", "LIVE")
            and account.get("environment_source") == second.get("environment_source") == "USER_CONFIRMED"
            and environment == second.get("environment")
            and account.get("performance_ref_unique") == second.get("performance_ref_unique") == 1
        )
        return {
            "schemaVersion": "performance-account-scope.v1",
            "adapterId": adapter_id,
            "profileId": profile_id,
            "profileRevision": after.revision,
            "brokerAccountId": after.current_broker_account_id,
            "account": actual,
            **({"brokerEnvironment": environment} if environment_confirmed else {}),
        }
    except BrokerAccountManagementError:
        raise
    except Exception as error:
        log_account_scope_failure(LOGGER, error, stage=stage)
        raise PerformanceAccountScopeError(
            "ACCOUNT_SCOPE_UNAVAILABLE", "DATABASE_UNAVAILABLE", status_code=503,
        ) from None
