"""Small current close authority reads; original Risk records remain complete."""
from urllib.parse import quote

from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.protection import OptionProtectionClient, ProtectionDetails


class OptionRiskClient(OptionProtectionClient):
    async def close_authority(self, session_id, target):
        target = ExecutionTarget.model_validate(target.model_dump(mode='json'))
        require(type(session_id) is str and 0 < len(session_id) <= 128,
            'PROTECTION_REQUEST_INVALID', 'An exact protection session is required.')
        raw = await self._response('/internal/options/v1/protection-sessions/' + quote(session_id, safe='')
            + '/close-authority', target)
        details = ProtectionDetails.model_validate(raw)
        require(details.session.execution_target == target and details.session.protection_session_id == session_id,
            'EXECUTION_TARGET_CHANGED', 'Risk returned another closing authority scope.')
        return details
