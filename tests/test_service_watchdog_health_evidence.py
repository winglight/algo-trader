import json
from pathlib import Path

import pytest

from tools import service_watchdog as watchdog


def fake_docker(monkeypatch, payload, *, status=200, raw=None):
    calls = []
    body = json.dumps(payload).encode() if raw is None else raw

    class Response:
        def __init__(self):
            self.status = status

        def read(self, limit):
            calls.append(("read", limit))
            return body[:limit]

    class Connection:
        def __init__(self, path, timeout):
            calls.append(("connect", path, timeout))

        def request(self, *args):
            calls.append(args)

        def getresponse(self):
            return Response()

        def close(self):
            calls.append(("closed",))

    monkeypatch.setattr(watchdog, "_UnixSocketHTTPConnection", Connection)
    return calls


@pytest.mark.parametrize(("config", "status", "healthcheck", "health"), [
    ({"Healthcheck": {"Test": ["CMD", "probe"]}}, "healthy", "configured", "healthy"),
    ({"Healthcheck": {"Test": ["CMD-SHELL", "probe"]}}, "unhealthy", "configured", "unhealthy"),
    ({"Healthcheck": {"Test": ["CMD", "probe"]}}, "starting", "configured", "starting"),
    ({"Healthcheck": {"Test": ["CMD", "probe"]}}, None, "configured", None),
    ({"Healthcheck": {"Test": ["NONE"]}}, None, "disabled", None),
    ({}, None, "missing", None),
    ({"Healthcheck": None}, None, "missing", None),
    ({"Healthcheck": {}}, None, "missing", None),
    ({"Healthcheck": {"Test": []}}, None, "missing", None),
    (None, None, "unknown", None),
    ({"Healthcheck": "malformed"}, None, "unknown", None),
    ({"Healthcheck": {"Test": ["INVALID", "probe"]}}, None, "unknown", None),
    ({"Healthcheck": {"Test": [{}, "probe"]}}, None, "unknown", None),
    (None, "healthy", "configured", "healthy"),
    ({}, "healthy", "missing", None),
    ({"Healthcheck": {"Test": ["NONE"]}}, "healthy", "disabled", None),
    ({"Healthcheck": {"Test": ["CMD", "probe"]}}, "secret://health", "configured", None),
])
def test_inspect_distinguishes_health_and_configuration(monkeypatch, config, status, healthcheck, health):
    fake_docker(monkeypatch, {"Config": config, "State": {"Health": {"Status": status}}})
    result = watchdog._inventory_docker_health("a" * 64, timeout=0.5)
    assert result == {"health": health, "healthcheck": healthcheck, "healthSource": "docker_inspect"}


def test_inspect_is_bounded_get_only_and_outputs_only_safe_enums(monkeypatch):
    calls = fake_docker(monkeypatch, {
        "Config": {"Healthcheck": {"Test": ["CMD-SHELL", "curl https://private/?token=canary"]},
                   "Env": ["TOKEN=canary"]},
        "State": {"Health": {"Status": "unhealthy", "Log": [{"Output": "password=canary"}]}},
        "Mounts": ["/private/canary"], "NetworkSettings": {"private": "canary"},
    })
    result = watchdog._inventory_docker_health("a" * 64, timeout=0.25)
    assert calls == [
        ("connect", "/var/run/docker.sock", 0.25),
        ("GET", f"/containers/{'a' * 64}/json"),
        ("read", watchdog._INVENTORY_INSPECT_MAX_BYTES + 1),
        ("closed",),
    ]
    assert set(result) == {"health", "healthcheck", "healthSource"}
    assert all(value not in json.dumps(result) for value in ("canary", "Env", "Test", "Log", "https", "Mounts"))


@pytest.mark.parametrize(("status", "raw"), [
    (403, b"permission denied password=canary"),
    (404, b"not found"),
    (200, b"invalid JSON canary"),
    (200, b"[]"),
    (200, b"x" * (watchdog._INVENTORY_INSPECT_MAX_BYTES + 1)),
])
def test_inspect_rejects_failures_and_closes_connection(monkeypatch, status, raw):
    calls = fake_docker(monkeypatch, {}, status=status, raw=raw)
    with pytest.raises(ValueError):
        watchdog._inventory_docker_health("a" * 64, timeout=0.25)
    assert calls[-1] == ("closed",)


@pytest.mark.parametrize("identity", ["../logs", "abc", "A" * 64, "a" * 64 + "?x=1"])
def test_inspect_rejects_non_container_identity_before_connecting(monkeypatch, identity):
    calls = fake_docker(monkeypatch, {})
    with pytest.raises(ValueError):
        watchdog._inventory_docker_health(identity, timeout=0.25)
    assert calls == []


def inventory_fixture(monkeypatch, tmp_path, *, group="cloud", services=None):
    import yaml
    services = services or {"api": {}, "worker": {}, "other": {}}
    path = tmp_path / "docker" / "compose.yml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(yaml.safe_dump({"services": services}))
    rows = [
        {"Id": char * 64, "Names": ["/" + name], "State": "running", "Status": "Up 1 hour",
         "Labels": {"com.docker.compose.project": "fixture", "com.docker.compose.service": name,
                    "com.docker.compose.project.config_files": "/host/docker/compose.yml"}}
        for char, name in zip("abcdefghi", services)
    ]
    monkeypatch.setenv("SERVICE_WATCHDOG_COMPOSE_INVENTORY",
                       json.dumps([{"path": str(path), "project": "fixture", "group": group}]))
    monkeypatch.setattr(watchdog, "_inventory_docker_containers", lambda: rows)
    return rows


def test_inspect_failure_is_local_and_keeps_only_real_list_health(monkeypatch, tmp_path, capsys):
    rows = inventory_fixture(monkeypatch, tmp_path)
    rows[0]["Status"] = "Up 1 hour (healthy) password=canary"
    calls = []

    def inspect(identity, *, timeout):
        calls.append((identity, timeout))
        if identity == "b" * 64:
            return {"health": "unhealthy", "healthcheck": "configured", "healthSource": "docker_inspect"}
        raise OSError("https://private/?secret=canary")

    monkeypatch.setattr(watchdog, "_inventory_docker_health", inspect)
    result = watchdog._container_inventory()
    by_service = {row["composeService"]: row for row in result["items"]}
    assert result["available"] and len(calls) == 3
    assert all(0 < timeout <= watchdog._INVENTORY_INSPECT_TIMEOUT for _, timeout in calls)
    assert (by_service["api"]["health"], by_service["api"]["healthSource"]) == ("healthy", "docker_list")
    assert by_service["worker"]["health"] == "unhealthy"
    assert by_service["other"]["health"] is None
    assert by_service["other"]["healthcheck"] == "unknown"
    assert by_service["other"]["healthSource"] is None
    assert "canary" not in json.dumps(result) + capsys.readouterr().out


def test_inspect_overrides_list_and_missing_is_not_healthy(monkeypatch, tmp_path):
    rows = inventory_fixture(monkeypatch, tmp_path, services={"api": {}})
    rows[0]["Status"] = "Up 1 hour (healthy)"
    monkeypatch.setattr(watchdog, "_inventory_docker_health",
                        lambda *args, **kwargs: {"health": None, "healthcheck": "missing", "healthSource": "docker_inspect"})
    row = watchdog._container_inventory()["items"][0]
    assert row["state"] == "running" and row["health"] is None
    assert row["healthcheck"] == "missing" and row["healthSource"] == "docker_inspect"


@pytest.mark.parametrize(("limit", "budget", "expected_calls"), [(128, 0, 0), (1, 2, 1)])
def test_inspect_budget_and_count_limit_do_not_claim_absent_checks(monkeypatch, tmp_path, limit, budget, expected_calls):
    inventory_fixture(monkeypatch, tmp_path)
    monkeypatch.setattr(watchdog, "_INVENTORY_INSPECT_LIMIT", limit)
    monkeypatch.setattr(watchdog, "_INVENTORY_INSPECT_BUDGET", budget)
    calls = []

    def inspect(identity, *, timeout):
        calls.append(identity)
        raise TimeoutError("private secret")

    monkeypatch.setattr(watchdog, "_inventory_docker_health", inspect)
    result = watchdog._container_inventory()
    assert len(calls) == expected_calls and result["available"]
    assert all(row["healthcheck"] == "unknown" and row["health"] is None for row in result["items"])


def test_budget_expiry_skips_remaining_containers(monkeypatch, tmp_path):
    inventory_fixture(monkeypatch, tmp_path)
    clock = iter([10.0, 10.2, 13.0, 13.1])
    monkeypatch.setattr(watchdog.time, "monotonic", lambda: next(clock))
    calls = []

    def inspect(identity, *, timeout):
        calls.append(identity)
        raise TimeoutError

    monkeypatch.setattr(watchdog, "_inventory_docker_health", inspect)
    assert len(watchdog._container_inventory()["items"]) == 3
    assert calls == ["a" * 64]


def test_no_inspect_for_unrelated_or_retired_trading_containers(monkeypatch, tmp_path):
    services = {"strategy": {}, "simulation-service": {}, "strategy-spec": {}, "studio-backtest-worker": {}}
    rows = inventory_fixture(monkeypatch, tmp_path, group="algo_trading", services=services)
    rows.append({**rows[-1], "Id": "f" * 64, "Labels": {"com.docker.compose.project": "unrelated"}})
    calls = []

    def inspect(identity, *, timeout):
        calls.append(identity)
        raise OSError

    monkeypatch.setattr(watchdog, "_inventory_docker_health", inspect)
    result = watchdog._container_inventory()
    assert {row["composeService"] for row in result["items"]} == {"strategy-spec", "studio-backtest-worker"}
    assert calls == ["c" * 64, "d" * 64]
    rows.clear()
    assert {row["composeService"] for row in watchdog._container_inventory()["items"]} == {"strategy-spec", "studio-backtest-worker"}


def test_cloud_names_are_not_removed_from_container_inventory(monkeypatch, tmp_path):
    inventory_fixture(monkeypatch, tmp_path, services={"strategy": {}, "simulation": {}})
    monkeypatch.setattr(watchdog, "_INVENTORY_INSPECT_LIMIT", 0)
    assert {row["composeService"] for row in watchdog._container_inventory()["items"]} == {"strategy", "simulation"}


@pytest.mark.parametrize("group", [None, "algo_trading"])
def test_old_trading_probe_configuration_omits_only_exact_retired_names(monkeypatch, group):
    if group is None:
        monkeypatch.delenv("WATCHDOG_SERVICE_GROUP", raising=False)
    else:
        monkeypatch.setenv("WATCHDOG_SERVICE_GROUP", group)
    names = ["strategy", "strategy-service", "simulation", "simulation-service",
             "strategy-spec", "studio-backtest-worker", "simulation-helper", "api"]
    raw = ";".join(f"{name}|http://fixture/healthz|true" for name in names)
    assert [target.name for target in watchdog._parse_services(raw)] == names[4:]


def test_cloud_probe_configuration_keeps_exact_strategy_and_simulation_names(monkeypatch):
    monkeypatch.setenv("WATCHDOG_SERVICE_GROUP", "cloud")
    names = ["strategy", "strategy-service", "simulation", "simulation-service",
             "strategy-spec", "studio-backtest-worker"]
    raw = ";".join(f"{name}|http://fixture/healthz|true" for name in names)
    assert [target.name for target in watchdog._parse_services(raw)] == names


def test_shipped_probe_defaults_do_not_reintroduce_retired_services():
    root = Path(__file__).resolve().parents[1]
    raw_configs = [watchdog.DEFAULT_SERVICES]
    for path in (root / "config").glob("service_watchdog*.env.example"):
        raw_configs += [line.partition("=")[2] for line in path.read_text().splitlines()
                        if line.startswith("SERVICE_WATCHDOG_SERVICES=")]
    for raw in raw_configs:
        names = {entry.partition("|")[0] for entry in raw.split(";") if entry}
        assert not names.intersection(watchdog._RETIRED_TRADING_SERVICES)
