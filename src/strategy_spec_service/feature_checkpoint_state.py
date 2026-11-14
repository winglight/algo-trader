"""Feature-state owner using the existing deployment runtime slot.

Initial state starts at the service's existing admitted live warmup prefix.
This is not a research-dataset origin claim. Later windows may not cold-reset it.
"""

from __future__ import annotations
import copy
import hashlib
import json
from collections.abc import Mapping


def _hash(value):
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False, default=str
        ).encode()
    ).hexdigest()


def owns_checkpoint(workflow):
    return any(
        n.enabled
        and n.type == "feature.state_machine"
        and n.config.get("version") == "feature_state_machine.registered.v1"
        for n in workflow.nodes
    )


def _windows(workflow, inputs):
    windows = {}
    for node in workflow.nodes:
        if not node.enabled or node.type not in {
            "source.market_bars",
            "input.market_bars",
        }:
            continue
        packet = inputs.get(node.node_id)
        rows = packet.get("bars") if isinstance(packet, Mapping) else packet
        if not isinstance(rows, list) or not rows:
            raise ValueError("feature_checkpoint_source_missing")
        stamps = [str(row.get("timestamp") or "") for row in rows]
        if not all(stamps) or len(set(stamps)) != len(stamps):
            raise ValueError("feature_checkpoint_source_clock_invalid")
        windows[node.node_id] = {
            "origin": stamps[0],
            "last": stamps[-1],
            "rows": {stamp: _hash(row) for stamp, row in zip(stamps, rows)},
        }
    return windows


class FeatureEvaluation:
    def __init__(self, workflow, deployment, inputs, variables, trigger):
        from ati_shared_sdk.common.workflow_runtime.feature_checkpoint_replay import (
            decode_replay_state,
        )

        self.deployment = deployment
        # Scope this change to the newly registered program. Existing DSL
        # producers keep their existing execution semantics, not a new replay.
        self.owned_nodes = {
            n.node_id
            for n in workflow.nodes
            if n.enabled
            and n.type == "feature.state_machine"
            and n.config.get("version") == "feature_state_machine.registered.v1"
        }
        self.identity = _hash(
            {
                "workflow": workflow.model_dump(mode="json", by_alias=True),
                "version": deployment.get("version_id"),
                "run": deployment.get("run_id"),
                "contract": variables.get("contractIdentity"),
            }
        )
        self.previous = copy.deepcopy(
            (deployment.get("runtime_state") or {}).get("featureCheckpointState")
        )
        self.revision = self.previous.get("revision", 0) if self.previous else 0
        self.trigger = copy.deepcopy(trigger)
        if self.previous and self.previous.get("identity") != self.identity:
            raise ValueError("feature_checkpoint_identity_changed")
        self.pending = (
            self.previous
            if self.previous and self.previous.get("phase") == "pending"
            else None
        )
        self.inputs = copy.deepcopy(inputs)
        self.windows = (
            copy.deepcopy(self.previous["sources"])
            if self.pending
            else _windows(workflow, inputs)
        )
        self.states = (
            decode_replay_state(self.previous["payload"])
            if self.previous
            else {"checkpoints": {}, "previousRows": {}, "computations": {}}
        )
        self.pending = (
            self.previous
            if self.previous and self.previous.get("phase") == "pending"
            else None
        )
        if not self.pending and self.previous:
            for key, old in self.previous["sources"].items():
                new = self.windows.get(key)
                if new is None or old["last"] not in new["rows"]:
                    raise ValueError("feature_checkpoint_source_gap_requires_replay")
                if any(
                    new["rows"][t] != digest
                    for t, digest in old["rows"].items()
                    if t in new["rows"]
                ):
                    raise ValueError(
                        "feature_checkpoint_source_revision_requires_replay"
                    )
                new["origin"] = old["origin"]

    def restored_result(self):
        if self.pending is None:
            return None
        from ati_shared_sdk.common.workflow_runtime.schemas import (
            StrategyStudioWorkflowRunState,
        )

        if self.trigger != self.pending["trigger"]:
            raise ValueError("feature_checkpoint_pending_trigger_mismatch")
        return StrategyStudioWorkflowRunState.model_validate(self.pending["result"])

    def restored_inputs(self):
        from ati_shared_sdk.common.workflow_runtime.feature_checkpoint_replay import (
            decode_replay_state,
        )

        if not self.pending or "inputs" not in self.pending:
            raise ValueError("feature_checkpoint_pending_inputs_missing")
        self.restored_result()  # verify trigger before exposing persisted context
        return decode_replay_state(self.pending["inputs"])

    def variables(self, original):
        return {
            **original,
            "__statefulIncrementalReplay__": True,
            "stateMachineCheckpoints": self.states["checkpoints"],
            "stateMachinePreviousRows": self.states["previousRows"],
        }

    def proposal(self, result):
        from ati_shared_sdk.common.workflow_runtime.feature_checkpoint_replay import (
            encode_replay_state,
        )

        if result.status != "completed":
            raise ValueError("feature_checkpoint_incomplete_result")
        for node in result.node_runs:
            output = node.output
            if not isinstance(output, Mapping):
                continue
            artifacts = output.get("artifacts") or {}
            if (
                node.node_id in self.owned_nodes
                and "stateMachineCheckpoints" in artifacts
            ):
                self.states["checkpoints"][node.node_id] = copy.deepcopy(
                    artifacts["stateMachineCheckpoints"]
                )
                latest = (output.get("data") or {}).get("latest")
                if latest is not None:
                    self.states["previousRows"][node.node_id] = copy.deepcopy(latest)
        return {
            "revision": self.revision + 1,
            "identity": self.identity,
            "phase": "pending",
            "trigger": self.trigger,
            "sources": self.windows,
            "payload": encode_replay_state(self.states),
            "inputs": encode_replay_state(self.inputs),
            "result": result.model_dump(mode="json", by_alias=True),
        }


async def save_snapshot(
    repository, deployment, snapshot, expected_revision, *, complete=False
):
    runtime = copy.deepcopy(deployment.get("runtime_state") or {})
    runtime["featureCheckpointState"] = snapshot
    if complete:
        trigger = snapshot.get("trigger") or {}
        sid = trigger.get("subscriptionId")
        stamp = trigger.get("timestamp")
        if sid and stamp:
            for key in ("lastProcessedBarTimestamps", "lastSucceededBarTimestamps"):
                runtime.setdefault(key, {})[sid] = stamp
    try:
        return await repository.commit_feature_runtime(
            int(deployment["deployment_id"]),
            run_id=str(deployment.get("run_id") or ""),
            version_id=int(deployment["version_id"]),
            expected_revision=expected_revision,
            runtime_state=runtime,
        )
    except Exception:
        # A lost response does not prove rollback. Resolve by exact readback,
        # never by blindly advancing the kernel or issuing a second write.
        current = await repository.get_deployment(int(deployment["deployment_id"]))
        if (
            current
            and (current.get("runtime_state") or {}).get("featureCheckpointState")
            == snapshot
        ):
            return current
        raise
