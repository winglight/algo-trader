"""Public, value-free diagnostics for account-scoped historical reporting."""

ACCOUNT_SCOPE_REASONS = frozenset({
    "SERVICE_UNAVAILABLE", "ACTIVE_PROFILE_MISSING", "PROFILE_NOT_FOUND",
    "PROFILE_IDENTITY_MISMATCH", "PROFILE_DISABLED", "PROFILE_DELETED",
    "PROFILE_REVISION_INVALID", "ACCOUNT_UNBOUND", "ACCOUNT_NOT_FOUND",
    "ACCOUNT_PROFILE_MISMATCH", "ACCOUNT_IDENTITY_MISMATCH",
    "ACCOUNT_DELETED",
    "ACCOUNT_VALUE_INVALID",
    "BINDING_CHANGED", "PROFILE_REVISION_CHANGED", "ACTIVE_PROFILE_CHANGED",
    "DATABASE_UNAVAILABLE", "PROVIDER_UNAVAILABLE", "PROVIDER_TIMEOUT",
    "SCOPE_RESPONSE_INVALID", "SCOPE_FIELDS_INVALID", "SCOPE_REVISION_INVALID",
    "LEDGER_SCOPE_CHANGED", "UPSTREAM_UNAVAILABLE", "UPSTREAM_AUTHENTICATION_REQUIRED",
})


def account_scope_detail(code: str, reason: str | None = None) -> dict[str, str]:
    detail = {"code": code}
    if isinstance(reason, str) and reason in ACCOUNT_SCOPE_REASONS:
        detail.update(reason=reason, message=f"{code}: {reason}")
    return detail
