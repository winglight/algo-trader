from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest
import redis
from tools.studio_worker_desired import WorkerDesiredConfig, KEY, CHANNEL, APPLIED_KEY, SCHEMA


def config(revision=1, count=1, concurrency=8):
    return {
        "schemaVersion": SCHEMA,
        "initializationId": "1" * 32,
        "initializationSeedHash": "2" * 64,
        "revision": revision,
        "config": {
            "enabled": True,
            "poolEnabled": True,
            "containerCount": count,
            "containerConcurrency": concurrency,
        },
    }


@pytest.fixture
def broker():
    executable = shutil.which("redis-server")
    if not executable:
        pytest.skip("local redis-server is required")
    with tempfile.TemporaryDirectory(prefix="ati-worker-desired-", dir="/tmp") as directory:
        socket = str(Path(directory) / "redis.sock")
        process = subprocess.Popen(
            [executable, "--port", "0", "--unixsocket", socket, "--save", "", "--appendonly", "no"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        client = redis.Redis(unix_socket_path=socket, decode_responses=True)
        for _ in range(100):
            try:
                if client.ping():
                    break
            except redis.ConnectionError:
                time.sleep(0.01)
        else:
            pytest.fail("isolated Redis did not start")
        try:
            yield "unix://" + socket, client
        finally:
            client.close()
            process.terminate()
            process.wait(timeout=3)


async def until(predicate, timeout=2):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_real_subscription_updates_reconnect_and_missing_key_fail_closed(broker):
    url, client = broker
    client.set(KEY, json.dumps(config()))
    source = WorkerDesiredConfig(url)
    stop = asyncio.Event()
    task = asyncio.create_task(
        source.run(stop_event=stop, heartbeat_interval=0.05, heartbeat_timeout=0.1)
    )
    try:
        await until(lambda: source.snapshot() is not None)
        assert source.snapshot()["config"]["containerConcurrency"] == 8
        new = config(2, 2, 4)
        client.set(KEY, json.dumps(new))
        client.publish(CHANNEL, json.dumps(new))
        await until(lambda: source.snapshot() and source.snapshot()["revision"] == 2)
        client.publish(CHANNEL, json.dumps(config()))
        await asyncio.sleep(0.03)
        assert source.snapshot()["revision"] == 2
        client.delete(KEY)
        assert client.client_kill_filter(_type="pubsub") == 1
        await until(lambda: source.snapshot() is None)
        # A queued stale publish cannot establish a missing authority after ACK.
        await asyncio.sleep(0.6)
        client.publish(CHANNEL, json.dumps(new))
        await asyncio.sleep(0.05)
        assert source.snapshot() is None
        restored = config(3, 2, 4)
        client.set(KEY, json.dumps(restored))
        client.publish(CHANNEL, json.dumps(restored))
        await until(lambda: source.snapshot() and source.snapshot()["revision"] == 3)
    finally:
        stop.set()
        await asyncio.wait_for(task, 2)


def test_same_revision_conflict_cannot_restore_ready():
    source = WorkerDesiredConfig("unused")
    assert source.accept(config())
    assert not source.accept(config(1, 2, 4))
    assert source.snapshot() is None
    assert not source.accept(config(0))
    assert source.accept(config(2, 2, 4), snapshot=True)
    assert source.snapshot()["config"]["containerCount"] == 2


def test_old_action_ack_cannot_overwrite_new_revision(broker):
    url, client = broker
    source = WorkerDesiredConfig(url)
    assert source.record_applied({"desiredRevision": 2, "phase": "APPLIED"})
    assert not source.record_applied({"desiredRevision": 1, "phase": "APPLIED"})
    assert json.loads(client.get(APPLIED_KEY))["desiredRevision"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", ["revision", "gap"])
async def test_new_authority_revokes_old_management_before_second_action_and_releases(
    cause, tmp_path
):
    from tools.studio_worker_desired import run_pinned_action, DesiredActionRevoked
    import sys

    source = WorkerDesiredConfig("unused")
    source.accept(config())
    began = tmp_path / "began"
    owned = tmp_path / "owned-fence"
    retired = tmp_path / "second-worker-stopped"
    # A real child process with the same TERM/owned-fence cleanup boundary as
    # the pool CLI. It performs one action, pauses, then could retire worker 2.
    script = "\n".join(
        [
            "import pathlib, signal, sys, time",
            f"owned=pathlib.Path({str(owned)!r})",
            "def cleanup(*_):",
            "    owned.unlink(missing_ok=True)",
            "    sys.exit(143)",
            "signal.signal(signal.SIGTERM, cleanup)",
            "owned.write_text('this-action-only')",
            f"pathlib.Path({str(began)!r}).write_text('first-action')",
            "time.sleep(20)",
            f"pathlib.Path({str(retired)!r}).write_text('stop')",
        ]
    )
    task = asyncio.create_task(
        asyncio.to_thread(
            run_pinned_action,
            source,
            1,
            [sys.executable, "-c", script],
            timeout=25,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    )
    await until(began.exists)
    if cause == "revision":
        source.accept(config(2, 2, 4))
    else:
        source.unavailable("ConnectionLost")
    with pytest.raises(DesiredActionRevoked):
        await asyncio.wait_for(task, 2)
    assert not retired.exists() and not owned.exists()
    if cause == "gap":
        source.accept(config(2, 2, 4), snapshot=True)
    # Continuous Save/reconnect remains live after the old token is released.
    result = await asyncio.to_thread(
        run_pinned_action,
        source,
        2,
        [sys.executable, "-c", "print('new-revision-applied')"],
        timeout=2,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert result.returncode == 0 and "new-revision-applied" in result.stdout


def make_collector(tmp_path, script, source):
    from tools.service_watchdog import EventCollector, CollectorConfig, StudioWorkerPoolConfig

    collector = EventCollector(
        CollectorConfig(
            enabled=False,
            host="127.0.0.1",
            port=0,
            max_buffer=10,
            flush_batch_size=1,
            forward_timeout=1,
            audit_service_url="",
            queue_path=str(tmp_path / "audit.jsonl"),
        ),
        studio_worker_pool=StudioWorkerPoolConfig(
            enabled=True,
            script_path=str(script),
            cwd=str(tmp_path),
            timeout=3,
            container_count=9,
            container_concurrency=9,
        ),
    )
    collector._worker_desired = source
    return collector


def test_actual_periodic_actions_keep_event_desired_and_require_real_applied_report(
    tmp_path, broker
):
    import sys

    url, client = broker
    source = WorkerDesiredConfig(url)
    source.accept(config())
    journal = tmp_path / "actions.jsonl"
    script = tmp_path / "pool"
    script.write_text(
        "\n".join(
            [
                "#!" + sys.executable,
                "import os, sys, json",
                f"journal={str(journal)!r}",
                "with open(journal, 'a') as output: output.write(json.dumps([sys.argv[1:], os.environ['STRATEGY_STUDIO_WORKER_POOL_CONTAINER_CONCURRENCY']])+'\\n')",
                "print('worker_pool_result='+json.dumps({'schemaVersion':'studio-worker-pool-action.v1','action':sys.argv[1],'succeeded':True,'applied':True,'deferred_active':0,'preserved_unreachable':0,'draining':0,'ready':int(sys.argv[2])}))",
            ]
        )
        + "\n"
    )
    script.chmod(0o755)
    collector = make_collector(tmp_path, script, source)
    assert collector.reconcile_studio_worker_pool_from_config()["phase"] == "APPLIED"
    source.accept(config(2, 2, 4))
    for _ in range(2):
        result = collector.reconcile_studio_worker_pool_from_config()
        assert result["phase"] == "APPLIED" and result["desired_revision"] == 2
    assert [json.loads(x) for x in journal.read_text().splitlines()] == [
        [["reconcile", "1"], "8"],
        [["reconcile", "2"], "4"],
        [["reconcile", "2"], "4"],
    ]
    assert json.loads(client.get(APPLIED_KEY))["desiredRevision"] == 2
    source.unavailable("ConnectionLost")
    assert collector.reconcile_studio_worker_pool_from_config()["phase"] == "UNKNOWN"
    assert len(journal.read_text().splitlines()) == 3


@pytest.mark.parametrize(
    "report",
    [
        None,
        {"applied": True},
        {
            "schemaVersion": "studio-worker-pool-action.v1",
            "action": "reconcile",
            "succeeded": True,
            "applied": True,
            "deferred_active": 1,
            "preserved_unreachable": 0,
            "draining": 0,
        },
    ],
)
def test_exit_zero_does_not_claim_pool_applied(tmp_path, report):
    import sys

    source = WorkerDesiredConfig("unused")
    source.accept(config())
    observed = []
    source.record_applied = lambda value: observed.append(value)
    script = tmp_path / "pool"
    script.write_text(
        "#!"
        + sys.executable
        + "\nprint("
        + repr("no-result" if report is None else "worker_pool_result=" + json.dumps(report))
        + ")\n"
    )
    script.chmod(0o755)
    result = make_collector(tmp_path, script, source).reconcile_studio_worker_pool_from_config()
    assert result["succeeded"] is True and result["phase"] == "PENDING"
    assert observed[0]["desiredRevision"] == 1 and observed[0]["phase"] == "PENDING"


@pytest.mark.asyncio
async def test_foreign_initialization_event_and_reconnect_cannot_replace_pinned_authority(broker):
    url, client = broker
    client.set(KEY, json.dumps(config()))
    source = WorkerDesiredConfig(url)
    stop = asyncio.Event()
    task = asyncio.create_task(source.run(stop_event=stop))
    try:
        await until(lambda: source.snapshot() is not None)
        foreign = {**config(2, 2, 4), "initializationId": "f" * 32}
        client.set(KEY, json.dumps(foreign))
        client.publish(CHANNEL, json.dumps(foreign))
        await until(lambda: source.snapshot() is None)
        assert client.client_kill_filter(_type="pubsub") == 1
        await asyncio.sleep(0.65)
        assert source.snapshot() is None
        client.set(KEY, json.dumps(config(3, 2, 4)))
        client.publish(CHANNEL, "{}")
        await until(lambda: source.snapshot() and source.snapshot()["revision"] == 3)
    finally:
        stop.set()
        await asyncio.wait_for(task, 2)


def test_management_timeout_runs_owned_term_cleanup_before_kill(tmp_path):
    import sys
    from tools.studio_worker_desired import run_pinned_action

    source = WorkerDesiredConfig("unused")
    source.accept(config())
    owned = tmp_path / "owned-token"
    script = "\n".join(
        [
            "import pathlib, signal, sys, time",
            f"owned=pathlib.Path({str(owned)!r})",
            "def cleanup(*_):",
            "    owned.unlink(missing_ok=True)",
            "    sys.exit(143)",
            "signal.signal(signal.SIGTERM,cleanup)",
            "owned.write_text('owned')",
            "time.sleep(20)",
        ]
    )
    with pytest.raises(subprocess.TimeoutExpired):
        run_pinned_action(
            source,
            1,
            [sys.executable, "-c", script],
            timeout=0.1,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    assert not owned.exists()
