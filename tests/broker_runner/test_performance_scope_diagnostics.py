"""Safe branch diagnostics: never include account values or cryptographic material."""

import asyncio
from copy import copy
from types import SimpleNamespace
import pytest
from src.account_scope_diagnostics import account_scope_detail
from src.broker_runner.account_security import BrokerCredentialCipher
from src.broker_runner.performance_scope import (
    persisted_performance_scope,
    PerformanceAccountScopeError,
)


@pytest.mark.parametrize(
    "case,reason",
    [
        ("service", "SERVICE_UNAVAILABLE"),
        ("active", "ACTIVE_PROFILE_MISSING"),
        ("profile", "PROFILE_NOT_FOUND"),
        ("profile-identity", "PROFILE_IDENTITY_MISMATCH"),
        ("disabled", "PROFILE_DISABLED"),
        ("profile-deleted", "PROFILE_DELETED"),
        ("revision", "PROFILE_REVISION_INVALID"),
        ("unbound", "ACCOUNT_UNBOUND"),
        ("account", "ACCOUNT_NOT_FOUND"),
        ("account-profile", "ACCOUNT_PROFILE_MISMATCH"),
        ("account-id", "ACCOUNT_IDENTITY_MISMATCH"),
        ("unverified", "ACCOUNT_NOT_VERIFIED"),
        ("deleted", "ACCOUNT_DELETED"),
        ("missing-cipher", "CIPHERTEXT_MISSING"),
        ("cipher", "CIPHERTEXT_INVALID"),
        ("value", "ACCOUNT_VALUE_INVALID"),
        ("hash-format", "ACCOUNT_HASH_INVALID"),
        ("hash", "ACCOUNT_HASH_MISMATCH"),
        ("revision-race", "PROFILE_REVISION_CHANGED"),
        ("binding-race", "BINDING_CHANGED"),
        ("database", "DATABASE_UNAVAILABLE"),
    ],
)
def test_exact_reason_and_no_sensitive_values(case, reason):
    cipher = BrokerCredentialCipher(b"t" * 32)
    profile = SimpleNamespace(
        id="row-private",
        profile_id="profile-private",
        adapter_type="ib",
        enabled=True,
        revision=1,
        current_broker_account_id="logical-private",
    )
    account = {
        "id": "logical-private",
        "profile_id": "row-private",
        "status": "verified",
        "broker_account_ref_enc": cipher.encrypt_account_ref("profile-private", "PRIVATE-ACCOUNT"),
        "broker_account_ref_hash": cipher.account_ref_hash("ib", "PRIVATE-ACCOUNT"),
    }
    reads = 0

    async def get_profile(_):
        nonlocal reads
        reads += 1
        if case == "database":
            raise RuntimeError("private SQL credential")
        if case == "profile":
            return None
        value = copy(profile)
        if case == "revision-race" and reads == 2:
            value.revision += 1
        return value

    async def account_view(_):
        value = dict(account)
        if case == "account":
            return None
        if case == "binding-race" and reads == 2:
            value["broker_account_ref_enc"] = b"changed-private"
        return value

    service = SimpleNamespace(
        cipher=cipher,
        repository=SimpleNamespace(get_profile=get_profile, account_view=account_view),
    )
    if case == "service":
        service = None
    if case == "profile-identity":
        profile.adapter_type = "other"
    if case == "disabled":
        profile.enabled = False
    if case == "profile-deleted":
        profile.deleted_at = "deleted"
    if case == "revision":
        profile.revision = True
    if case == "unbound":
        profile.current_broker_account_id = None
    if case == "account-profile":
        account["profile_id"] = "foreign-private"
    if case == "account-id":
        account["id"] = "foreign-private"
    if case == "unverified":
        account["status"] = "unverified"
    if case == "deleted":
        account["deleted_at"] = "deleted"
    if case == "missing-cipher":
        account.pop("broker_account_ref_enc")
    if case == "cipher":
        account["broker_account_ref_enc"] = b"private-invalid-cipher"
    if case == "value":
        account["broker_account_ref_enc"] = cipher.encrypt_account_ref("profile-private", "")
    if case == "hash-format":
        account["broker_account_ref_hash"] = "坏值-private"
    if case == "hash":
        account["broker_account_ref_hash"] = "0" * 64
    with pytest.raises(PerformanceAccountScopeError) as raised:
        asyncio.run(
            persisted_performance_scope(
                service, "" if case == "active" else "profile-private", "ib"
            )
        )
    error = raised.value
    assert error.detail["reason"] == reason
    assert error.status_code == (503 if case == "database" else 409)
    assert set(error.detail) == {"code", "reason", "message"}
    assert "PRIVATE" not in str(error.detail) and "private" not in str(error.detail)
    assert account.get("broker_account_ref_hash", "not-a-hash") not in str(error.detail)


def test_unknown_reason_never_crosses_boundary():
    assert account_scope_detail("ACCOUNT_SCOPE_UNVERIFIED", "PRIVATE-ACCOUNT") == {
        "code": "ACCOUNT_SCOPE_UNVERIFIED"
    }
