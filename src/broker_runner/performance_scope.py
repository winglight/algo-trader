"""Read reporting identity without contacting or connecting a broker."""

from __future__ import annotations

import hmac
import re
from typing import Any

from src.account_scope_diagnostics import account_scope_detail
from .account_service import BrokerAccountManagementError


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

    async def read():
        profile = await service.repository.get_profile(profile_id)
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
        account = await service.repository.account_view(profile.current_broker_account_id)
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
        if not account.get("broker_account_ref_enc"):
            raise unavailable("CIPHERTEXT_MISSING")
        try:
            actual = service.cipher.decrypt_account_ref(profile_id, account["broker_account_ref_enc"])
        except Exception:
            raise unavailable("CIPHERTEXT_INVALID") from None
        if not actual or actual != actual.strip():
            raise unavailable("ACCOUNT_VALUE_INVALID")
        expected = account.get("broker_account_ref_hash")
        if not isinstance(expected, str) or re.fullmatch(r"[0-9a-f]{64}", expected) is None:
            raise unavailable("ACCOUNT_HASH_INVALID")
        if not hmac.compare_digest(service.cipher.account_ref_hash(adapter_id, actual), expected):
            raise unavailable("ACCOUNT_HASH_MISMATCH")

        def identity(p, a):
            return (
                p.id, p.profile_id, p.adapter_type, p.revision, p.current_broker_account_id,
                a.get("broker_account_ref_hash"), bytes(a.get("broker_account_ref_enc") or b""),
            )

        observed = identity(before, account)
        after, second = await read()
        if observed != identity(after, second):
            reason = "PROFILE_REVISION_CHANGED" if observed[3] != after.revision else "BINDING_CHANGED"
            raise PerformanceAccountScopeError("ACCOUNT_SCOPE_CHANGED", reason)
        return {
            "schemaVersion": "performance-account-scope.v1",
            "adapterId": adapter_id,
            "profileId": profile_id,
            "profileRevision": after.revision,
            "brokerAccountId": after.current_broker_account_id,
            "account": actual,
        }
    except BrokerAccountManagementError:
        raise
    except Exception:
        raise PerformanceAccountScopeError(
            "ACCOUNT_SCOPE_UNAVAILABLE", "DATABASE_UNAVAILABLE", status_code=503,
        ) from None
