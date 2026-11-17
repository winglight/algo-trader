"""Whitelisted source clocks for entry diagnostics, never financial payloads."""
from datetime import datetime, timezone
import json
import logging
import re
from time import perf_counter

from ati_shared_sdk.common.options.canonical import utc_datetime, utc_string

LOGGER = logging.getLogger(__name__)
CODE = re.compile(r'[A-Z][A-Z0-9_]{0,95}\Z')
STAGES = {'ACCOUNT_REQUEST_REFUSED', 'ACCOUNT_RETURNED', 'ORDERS_RETURNED', 'INPUTS_RECORDED',
          'AUTHORITY_REFUSED', 'CURRENT_PROTECTION_REFUSED'}


def _field(value, *names):
    for name in names:
        value = getattr(value, name, None)
    return value


def _clock(value):
    if type(value) is not str:
        return None
    try:
        utc_datetime(value)
    except Exception:
        return None
    return value


def source_timing(account, details, command, *, phase, stage, started=None, code=None, at=None):
    now = at or datetime.now(timezone.utc)
    clock = lambda *names: _clock(_field(account, *names))
    funds = clock('observation', 'as_of')
    ownership = clock('ownership', 'as_of')
    state = _field(details, 'session', 'status')
    reasons = _field(details, 'health_reasons')
    return dict(phase=phase if phase in {'CLAIM', 'SEND'} else 'UNKNOWN', stage=stage if stage in STAGES else 'UNKNOWN',
        checked_at=utc_string(now), elapsed_ms=None if started is None else int((perf_counter()-started)*1000),
        funds_as_of=funds, funds_received_at=clock('observation', 'received_at'), ownership_as_of=ownership,
        funds_age_ms=None if funds is None else int((now-utc_datetime(funds)).total_seconds()*1000),
        ownership_age_ms=None if ownership is None else int((now-utc_datetime(ownership)).total_seconds()*1000),
        capabilities_valid_until=clock('capabilities', 'valid_until'),
        command_expires_at=_clock(_field(command, 'expires_at')),
        account_present=account is not None, protection_account_present=_field(details, 'account_evidence') is not None,
        protection_status=state if type(state) is str and CODE.fullmatch(state) else None,
        health_reasons=[value for value in reasons[:16] if type(value) is str and CODE.fullmatch(value)] if type(reasons) is list else [],
        code=code if type(code) is str and CODE.fullmatch(code) else None)


def log_source_timing(account, details, command, **kwargs):
    # Diagnostics may never alter an original financial result or exception.
    try:
        timing = source_timing(account, details, command, **kwargs)
        log = LOGGER.warning if kwargs.get('code') or (timing.get('elapsed_ms') or 0) > 1000 else LOGGER.info
        log('Option entry source timing %s', json.dumps(timing, separators=(',', ':')))
    except Exception:
        LOGGER.warning('Option entry source timing unavailable')
