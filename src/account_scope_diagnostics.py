"""Public, value-free diagnostics for account-scoped historical reporting."""

from pymysql.err import MySQLError
from sqlalchemy.exc import DBAPIError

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


def log_account_scope_failure(logger, error: Exception, *, stage: str, elapsed_ms: int | None = None) -> None:
    """Retain the failure boundary without SQL, parameters or exception text."""
    driver = error.orig if isinstance(error, DBAPIError) else error
    args = getattr(driver, 'args', ())
    code = args[0] if isinstance(driver, MySQLError) and args and type(args[0]) is int else None
    evidence = {
        'event': 'account.scope.read_failed', 'stage': stage,
        'error_type': type(error).__name__, 'driver_error_type': type(driver).__name__,
        'database_error_code': code,
    }
    if elapsed_ms is not None:
        evidence["elapsed_ms"] = elapsed_ms
    logger.error(
        'Account scope read failed (stage=%s, error_type=%s, driver_error_type=%s, database_error_code=%s)',
        stage, evidence['error_type'], evidence['driver_error_type'], code, extra=evidence,
    )
