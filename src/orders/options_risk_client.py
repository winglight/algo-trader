"""Small current close authority reads; original Risk records remain complete."""
from copy import copy
from hashlib import sha256
import logging
import re
from time import perf_counter
from urllib.parse import quote
from uuid import uuid4

from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.protection import OptionProtectionClient, ProtectionDetails


LOGGER = logging.getLogger(__name__)


class _AuthorityGet:
    """Observe one SDK GET including its body transfer, using the existing connection pool."""
    def __init__(self, client):
        self.client = client
        self.read_id = uuid4().hex
        self.sent = self.received = None
        self.server_ms = None

    async def get(self, url, *, headers, **kwargs):
        self.sent = perf_counter()
        try:
            response = await self.client.get(url, headers={**headers, 'X-Request-ID': self.read_id}, **kwargs)
        finally:
            self.received = perf_counter()
        handler = re.fullmatch(r'close_authority;dur=([0-9]{1,8}\.[0-9])', response.headers.get('Server-Timing',''))
        if handler:
            self.server_ms = handler.group(1)
        return response


class OptionRiskClient(OptionProtectionClient):
    async def close_authority(self, session_id, target):
        target = ExecutionTarget.model_validate(target.model_dump(mode='json'))
        require(type(session_id) is str and 0 < len(session_id) <= 128,
            'PROTECTION_REQUEST_INVALID', 'An exact protection session is required.')
        started = perf_counter()
        model_started = None
        # Only this coroutine observes this GET. Keep the shared SDK's discovery,
        # auth, strict response decoding and native error translation intact.
        reader = copy(self)
        reader._client = exchange = _AuthorityGet(self._client)
        try:
            raw = await reader._response('/internal/options/v1/protection-sessions/' + quote(session_id, safe='')
                + '/close-authority', target)
            model_started = perf_counter()
            details = ProtectionDetails.model_validate(raw)
            require(details.session.execution_target == target and details.session.protection_session_id == session_id,
                'EXECUTION_TARGET_CHANGED', 'Risk returned another closing authority scope.')
            return details
        finally:
            end = perf_counter()
            if end - started > .3:
                LOGGER.warning('Option close authority client timing read=%s session_ref=%s total_ms=%d '
                    'before_http_ms=%d transport_ms=%d decode_ms=%d model_ms=%d server_handler_ms=%s', exchange.read_id,
                    sha256(session_id.encode()).hexdigest()[:16], (end-started)*1000,
                    ((exchange.sent or end)-started)*1000,
                    ((exchange.received or end)-exchange.sent)*1000 if exchange.sent is not None else 0,
                    ((model_started or end)-exchange.received)*1000 if exchange.received is not None else 0,
                    (end-model_started)*1000 if model_started is not None else 0,
                    exchange.server_ms or '-')
