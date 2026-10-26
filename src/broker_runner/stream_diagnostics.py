"""Allowlisted read-only provider stream identity; never acquire a stream."""

from datetime import datetime, timezone
import re

from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError, require


async def option_stream_diagnostics(active, context):
    read = getattr(active, 'option_stream_identities', None)
    rows = read() if callable(read) else []
    require(isinstance(rows, list) and len(rows) <= 2,
        'STREAM_DIAGNOSTIC_INVALID', 'Adapter stream diagnostic is invalid.')
    streams = []
    for row in rows:
        require(isinstance(row, dict) and row.get('feed') in {'indicative', 'opra'}
            and row.get('provider_endpoint') == 'ALPACA_OPTIONS_V1BETA1'
            and type(row.get('configured')) is bool
            and isinstance(row.get('stream_identity'), str)
            and re.fullmatch('[0-9a-f]{64}', row['stream_identity']) is not None,
            'STREAM_DIAGNOSTIC_INVALID', 'Adapter stream diagnostic is invalid.')
        streams.append({key: row[key] for key in ('stream_identity', 'feed', 'provider_endpoint', 'configured')})
    target, error = None, None
    if context is None:
        error = 'OPTION_CONTEXT_REQUIRED'
    else:
        try:
            target = await context.diagnostic_target(active)
        except OptionDomainError as exc:
            error = exc.code if re.fullmatch('[A-Z][A-Z0-9_]{0,127}', exc.code) else 'CONTEXT_UNAVAILABLE'
    return dict(schema='broker.option-stream-diagnostics/v1',
        observed_at=utc_string(datetime.now(timezone.utc)), streams=streams,
        execution_target=None if target is None else target.model_dump(mode='json'),
        context_status='CURRENT' if target is not None else 'UNAVAILABLE', context_error=error,
        identity_basis='SHA256_JCS_API_KEY_ID_LOWERCASE_FEED',
        provider_connection_created=False, entry_authorized=False)
