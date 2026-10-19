"""Verified, read-only Broker Runner identity checks shared by Orders callers."""

from __future__ import annotations

import hashlib
import re
from typing import Any, Mapping, Sequence

ACCOUNT_IDENTITY_READ_TIMEOUT_SECONDS = 2.0


def verified_account_from_summary(
    rows: Sequence[Any],
    *,
    adapter_id: str,
    broker_account_id: str,
    account_fingerprint: str,
) -> str:
    """Return one actual account; failures never include account data."""
    adapter = str(adapter_id or "").strip().lower()
    logical = str(broker_account_id or "").strip()
    if (
        not adapter
        or not logical
        or re.fullmatch(r"[0-9a-f]{64}", account_fingerprint or "") is None
    ):
        raise ValueError("account identity not verified")

    def field(row: Any, name: str, *, strip: bool = True) -> str:
        value = row.get(name) if isinstance(row, Mapping) else getattr(row, name, None)
        text = str(value or "")
        return text.strip() if strip else text

    raw_accounts = {field(row, "account", strip=False) for row in rows}
    # SQL TRIM supports ordinary spaces. Refuse other edge whitespace instead
    # of certifying an empty history after a differing Python normalization.
    if any(account.strip(" ") != account.strip() for account in raw_accounts):
        raise ValueError("account identity not verified")
    accounts = {account.strip(" ") for account in raw_accounts}
    if len(accounts) != 1 or "" in accounts:
        raise ValueError("account identity not verified")
    account = next(iter(accounts))
    tags = {
        tag: {
            field(row, "value", strip=tag != "BrokerAccountIdentityVerified")
            for row in rows
            if field(row, "tag") == tag
        }
        for tag in (
            "BrokerAdapterId",
            "BrokerProfileId",
            "BrokerAccountId",
            "BrokerAccountIdentityVerified",
        )
    }
    if (
        tags["BrokerAdapterId"] != {adapter}
        # A profile is a user-selected connection name, not an adapter type.
        # Its DB binding was checked by the publisher; require one consistent
        # nonempty profile instead of incorrectly equating these namespaces.
        or len(tags["BrokerProfileId"]) != 1
        or "" in tags["BrokerProfileId"]
        or tags["BrokerAccountId"] != {logical}
        or tags["BrokerAccountIdentityVerified"] != {"true"}
        or hashlib.sha256(account.encode("utf-8")).hexdigest() != account_fingerprint
    ):
        raise ValueError("account identity not verified")
    return account
