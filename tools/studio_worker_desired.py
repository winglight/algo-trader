"""Event-maintained worker capacity; periodic reconciliation never reads APIs."""

from __future__ import annotations

import asyncio
import json
import re
import threading
from contextlib import suppress
from typing import Any

KEY = "cloud:studio:worker-pool:desired:v1"
CHANNEL = "cloud:studio:worker-pool:desired:changed:v1"
APPLIED_KEY = "cloud:studio:worker-pool:applied:v1"
SCHEMA = "studio-worker-pool-desired.v1"


def decode(raw):
    item = json.loads(raw) if isinstance(raw, (str, bytes)) else dict(raw)
    if (
        item.get("schemaVersion") != SCHEMA
        or type(item.get("revision")) is not int
        or item["revision"] < 1
    ):
        raise ValueError("desired_revision_invalid")
    if (
        not isinstance(item.get("initializationId"), str)
        or not re.fullmatch(r"[0-9a-f]{32}", item["initializationId"])
        or not isinstance(item.get("initializationSeedHash"), str)
        or not re.fullmatch(r"[0-9a-f]{64}", item["initializationSeedHash"])
    ):
        raise ValueError("desired_initialization_identity_invalid")
    config = item.get("config")
    if not isinstance(config, dict) or set(config) != {
        "enabled",
        "poolEnabled",
        "containerCount",
        "containerConcurrency",
    }:
        raise ValueError("desired_fields_invalid")
    if any(type(config[x]) is not bool for x in ("enabled", "poolEnabled")):
        raise ValueError("desired_boolean_invalid")
    for key, maximum in (("containerCount", 64), ("containerConcurrency", 128)):
        if type(config[key]) is not int or not 1 <= config[key] <= maximum:
            raise ValueError("desired_capacity_invalid")
    item["config"] = dict(config)
    return item


class WorkerDesiredConfig:
    """Real SUBSCRIBE ACK -> one read; gaps suspend cached authority."""

    def __init__(self, redis_url: str, *, on_change=None):
        self.redis_url = redis_url
        self.on_change = on_change
        self._lock = threading.RLock()
        self._item = None
        self._ready = False
        self.error_type = "NotSubscribed"
        self.changed = threading.Event()
        self._thread = None
        self._action_callbacks = set()
        self._stop = threading.Event()

    def snapshot(self):
        with self._lock:
            return (
                {**self._item, "config": dict(self._item["config"])}
                if self._ready and self._item
                else None
            )

    def watch_action(self, revision, callback):
        with self._lock:
            valid = self._ready and self._item and self._item["revision"] == revision
            if valid:
                self._action_callbacks.add(callback)
        if not valid:
            callback()

        def unsubscribe():
            with self._lock:
                self._action_callbacks.discard(callback)

        return unsubscribe

    def unavailable(self, error_type):
        with self._lock:
            callbacks = tuple(self._action_callbacks) if self._ready else ()
            self._ready = False
            self.error_type = error_type
            if callbacks:
                self.changed.set()
        for callback in callbacks:
            callback()

    def accept(self, raw, *, snapshot=False):
        try:
            item = decode(raw)
            with self._lock:
                previous = self._item
                if previous:
                    if any(
                        previous[key] != item[key]
                        for key in ("initializationId", "initializationSeedHash")
                    ):
                        raise ValueError("DesiredAuthorityIdentityChanged")
                    if item["revision"] < previous["revision"]:
                        if snapshot:
                            raise ValueError("DesiredAuthorityRevisionRegressed")
                        return False
                    if (
                        item["revision"] == previous["revision"]
                        and item["config"] != previous["config"]
                    ):
                        raise ValueError("DesiredRevisionConflict")
                changed = previous is None or previous["revision"] != item["revision"]
                callbacks = tuple(self._action_callbacks) if previous and changed else ()
                recovered = not self._ready
                self._item = item
                self._ready = True
                self.error_type = None
                if changed or recovered:
                    self.changed.set()
            for callback in callbacks:
                callback()
            if (changed or recovered) and self.on_change:
                self.on_change(item)
            return True
        except (ValueError, TypeError, KeyError):
            self.unavailable("InvalidDesiredConfiguration")
            return False

    def start(self):
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=lambda: asyncio.run(self.run()),
            daemon=True,
            name="studio-worker-desired-subscription",
        )
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)

    async def run(self, *, stop_event=None, heartbeat_interval=30, heartbeat_timeout=10):
        from redis import asyncio as redis_asyncio

        delay = 0.5
        while not self._stop.is_set() and not (stop_event and stop_event.is_set()):
            client = stream = messages = None
            tasks = []
            self.unavailable("SubscriptionGap")
            try:
                client = redis_asyncio.from_url(
                    self.redis_url, decode_responses=False, socket_connect_timeout=5
                )
                stream = client.pubsub()
                async with asyncio.timeout(10):
                    await stream.subscribe(CHANNEL)
                    messages = stream.listen()
                    ack = await anext(messages)
                    if ack.get("type") != "subscribe" or ack.get("channel") not in (
                        CHANNEL,
                        CHANNEL.encode(),
                    ):
                        raise ConnectionError("DesiredSubscriptionNotConfirmed")
                    # Exactly one authoritative read after each actual ACK. A
                    # missing key keeps the transport subscribed, awaiting an
                    # explicit recovery event; it does not manufacture retries.
                    self.accept(await client.get(KEY), snapshot=True)
                delay = 0.5
                pong = asyncio.Event()

                async def receive():
                    async for message in messages:
                        kind = message.get("type")
                        if kind == "pong":
                            pong.set()
                        elif kind == "message":
                            # Events invalidate; delayed payloads cannot revive
                            # a missing or replaced authority.
                            self.unavailable("DesiredChangeEvent")
                            async with asyncio.timeout(10):
                                self.accept(await client.get(KEY), snapshot=True)
                        else:
                            raise ConnectionError("DesiredSubscriptionGap")
                    raise ConnectionError("DesiredStreamEnded")

                async def heartbeat():
                    while True:
                        await asyncio.sleep(heartbeat_interval)
                        pong.clear()
                        async with asyncio.timeout(heartbeat_timeout):
                            await stream.ping()
                            await pong.wait()

                async def stopped():
                    while not self._stop.is_set() and not (stop_event and stop_event.is_set()):
                        await asyncio.sleep(0.1)  # Transport shutdown only; no business reads.

                tasks = [
                    asyncio.create_task(receive()),
                    asyncio.create_task(heartbeat()),
                    asyncio.create_task(stopped()),
                ]
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self.unavailable(type(error).__name__)
            finally:
                self.unavailable("SubscriptionGap")
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                if messages is not None:
                    with suppress(Exception):
                        await messages.aclose()
                if stream is not None:
                    with suppress(Exception):
                        await stream.aclose()
                if client is not None:
                    with suppress(Exception):
                        await client.aclose()
            if not self._stop.is_set() and not (stop_event and stop_event.is_set()):
                await asyncio.sleep(delay)
                delay = min(30, delay * 2)

    def record_applied(self, result: dict[str, Any]):
        import redis

        script = """
        local raw = redis.call('GET', KEYS[1])
        if raw then
          local prior = cjson.decode(raw)
          if prior.desiredRevision > tonumber(ARGV[1]) then return 0 end
        end
        redis.call('SET', KEYS[1], ARGV[2])
        return 1
        """
        with redis.Redis.from_url(
            self.redis_url, socket_connect_timeout=2, socket_timeout=2
        ) as client:
            return bool(
                client.eval(
                    script,
                    1,
                    APPLIED_KEY,
                    result["desiredRevision"],
                    json.dumps(result, sort_keys=True),
                )
            )


class DesiredActionRevoked(RuntimeError):
    def __init__(self, stdout="", stderr=""):
        self.stdout, self.stderr = stdout, stderr
        super().__init__(
            "Desired worker configuration changed or became unavailable during maintenance"
        )


def run_pinned_action(source, revision, command, *, timeout, **kwargs):
    """A source event revokes the CLI; it never cancels a native worker task."""
    import subprocess

    holder = {}
    revoked = threading.Event()
    timers = []

    def revoke():
        revoked.set()
        process = holder.get("process")
        if process is None:
            return
        with suppress(OSError):
            process.terminate()
        # The CLI owns bounded token cleanup on TERM. Kill only that management
        # process if it cannot finish, and report the resulting partial unknown.
        timer = threading.Timer(10, lambda: process.kill() if process.poll() is None else None)
        timer.daemon = True
        timers.append(timer)
        timer.start()

    unsubscribe = source.watch_action(revision, revoke)
    process = None
    try:
        if revoked.is_set():
            raise DesiredActionRevoked()
        process = subprocess.Popen(command, **kwargs)
        holder["process"] = process
        if revoked.is_set():
            revoke()
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as expired:
            with suppress(OSError):
                process.terminate()
            try:
                stdout, stderr = process.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                stdout, stderr = process.communicate(timeout=3)
            raise subprocess.TimeoutExpired(
                command, timeout, output=stdout, stderr=stderr
            ) from expired
        if revoked.is_set():
            raise DesiredActionRevoked(stdout, stderr)
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
    finally:
        unsubscribe()
        for timer in timers:
            timer.cancel()
