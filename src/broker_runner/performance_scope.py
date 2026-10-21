"""Read verified accounting identity without contacting or connecting a broker.

This is a reporting identity, never evidence of a healthy execution connection.
"""

from __future__ import annotations

import hmac
import re
from typing import Any

from .account_service import BrokerAccountManagementError


async def persisted_performance_scope(
    service: Any, profile_id: str, adapter_id: str
) -> dict[str, Any]:
    def unverified():
        return BrokerAccountManagementError(
            "ACCOUNT_SCOPE_UNVERIFIED",
            "The reporting account binding is not verified.",
            status_code=409,
        )

    if service is None or not profile_id or not adapter_id:
        raise unverified()

    async def read():
        profile = await service.repository.get_profile(profile_id)
        if (
            profile is None
            or profile.profile_id != profile_id
            or profile.adapter_type != adapter_id
            or not profile.current_broker_account_id
            or getattr(profile, "deleted_at", None) is not None
            or isinstance(profile.revision, bool)
            or not isinstance(profile.revision, int)
            or profile.revision < 1
        ):
            raise unverified()
        account = await service.repository.account_view(profile.current_broker_account_id)
        if (
            not account
            or account.get("profile_id") != profile.id
            or account.get("id") != profile.current_broker_account_id
            or account.get("status") != "verified"
            or account.get("deleted_at") is not None
        ):
            raise unverified()
        return profile, account

    try:
        before, account = await read()
        try:
            actual = service.cipher.decrypt_account_ref(profile_id, account["broker_account_ref_enc"])
            expected = str(account.get("broker_account_ref_hash") or "")
        except Exception:
            raise unverified() from None
        if (
            not actual
            or actual != actual.strip()
            or re.fullmatch(r"[0-9a-f]{64}", expected) is None
            or not hmac.compare_digest(
                service.cipher.account_ref_hash(adapter_id, actual),
                expected,
            )
        ):
            raise unverified()

        def identity(p, a):
            return (
                p.id,
                p.profile_id,
                p.adapter_type,
                p.revision,
                p.current_broker_account_id,
                a.get("broker_account_ref_hash"),
                bytes(a.get("broker_account_ref_enc") or b""),
            )

        observed = identity(before, account)
        after, second = await read()
        if observed != identity(after, second):
            raise BrokerAccountManagementError(
                "ACCOUNT_SCOPE_CHANGED",
                "The reporting account binding changed.",
                status_code=409,
            )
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
        # Neither decrypted identities nor database/crypto exception text is public.
        raise BrokerAccountManagementError(
            "ACCOUNT_SCOPE_UNAVAILABLE",
            "The reporting account binding is unavailable.",
            status_code=503,
        ) from None
