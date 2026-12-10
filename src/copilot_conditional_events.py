"""Internal Redis topics for finalized bar input and private status wakeups."""

import json
import re

CLOSE_CHANNEL = "market.copilot.conditional_close"
STATUS_TOPIC = "copilot.conditional.changed"
CHANGE_STREAM = "ati:copilot:changes"
TURN_CHANGED = "copilot.turn.changed"
RUN_CHANGED = "copilot.automation.run.changed"


def automation_run_identity(subject):
    try:
        run_id, principal = json.loads(subject)
    except (ValueError, TypeError):
        return None
    if isinstance(run_id, str) and re.fullmatch(r"[0-9a-f]{32}", run_id) and isinstance(principal, str) and principal:
        return run_id, principal
    return None


async def push_automation_runs(hub, subjects):
    if subjects is None:
        await hub.broadcast(STATUS_TOPIC, {"automation": True, "resync": True})
        return
    for subject in subjects:
        identity = automation_run_identity(subject)
        if identity is not None:
            run_id, username = identity
            await hub.broadcast_to_user(STATUS_TOPIC, {"automation": True, "runId": run_id},
                                        username=username, require_authenticated=True)
