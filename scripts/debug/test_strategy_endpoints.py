#!/usr/bin/env python3
import json
import sys
from urllib import request

BASE = "http://127.0.0.1:8000"
DOWNSTREAM = "http://127.0.0.1:8104"

def _http(method: str, url: str, *, headers: dict[str, str] | None = None, data: dict | None = None) -> tuple[int, dict | list | None, str | None]:
    body: bytes | None = None
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        headers = dict(headers or {})
        headers.setdefault("Content-Type", "application/json")
    req = request.Request(url, method=method, headers=headers or {}, data=body)
    try:
        with request.urlopen(req, timeout=10) as resp:
            status = resp.status
            text = resp.read().decode("utf-8")
            try:
                payload = json.loads(text) if text else None
            except Exception:
                payload = None
            return status, payload, None
    except Exception as exc:
        return 0, None, str(exc)

def _login(base: str) -> str | None:
    status, payload, err = _http("POST", f"{base}/login", data={"username": "admin", "password": "admin"})
    if status == 200 and isinstance(payload, dict):
        return str(payload.get("access_token") or "") or None
    status2, payload2, err2 = _http("POST", f"{base}/auth/login", data={"username": "admin", "password": "admin"})
    if status2 == 200 and isinstance(payload2, dict):
        return str(payload2.get("access_token") or "") or None
    return None

def _format_result(name: str, status: int, err: str | None) -> str:
    ok = status and status < 400
    return f"[{ 'OK' if ok else 'FAIL' }] {name} status={status or '-'} error={err or ''}"

def main() -> int:
    token = _login(BASE)
    if not token:
        print("[FAIL] login status=- error=unable to obtain token", file=sys.stderr)
        return 1
    auth = {"Authorization": f"Bearer {token}"}

    targets = [
        ("GET", f"{BASE}/strategies", None, "agg:list"),
        ("GET", f"{BASE}/strategies/templates", None, "agg:templates"),
        ("GET", f"{BASE}/strategies/files", None, "agg:files"),
        ("GET", f"{BASE}/strategies/screener/metadata", None, "agg:screener.metadata"),
    ]

    status, payload, err = _http("GET", f"{BASE}/strategies", headers=auth)
    print(_format_result("agg:list", status, err))
    sid: str | int = "1"
    if isinstance(payload, dict) and isinstance(payload.get("strategies"), list) and payload["strategies"]:
        first = payload["strategies"][0]
        sid = first.get("id") or first.get("strategy_id") or first.get("name") or sid

    dynamic = [
        ("GET", f"{BASE}/strategies/{sid}", None, "agg:detail"),
        ("GET", f"{BASE}/strategies/{sid}/metrics?period=day", None, "agg:metrics"),
        ("GET", f"{BASE}/strategies/{sid}/runtime", None, "agg:runtime"),
        ("GET", f"{BASE}/strategies/{sid}/risk-settings", None, "agg:risk-settings"),
        ("GET", f"{BASE}/strategies/{sid}/risk-logs?page=1&page_size=50", None, "agg:risk-logs"),
        ("GET", f"{BASE}/strategies/{sid}/performance/summary?period=day", None, "agg:perf.summary"),
        ("GET", f"{BASE}/strategies/{sid}/performance/orders?period=day&page=1&page_size=50", None, "agg:perf.orders"),
        ("GET", f"{BASE}/strategies/{sid}/performance/charts?period=day", None, "agg:perf.charts"),
        ("GET", f"{BASE}/strategies/{sid}/performance/calendar?period=day", None, "agg:perf.calendar"),
    ]

    for method, url, data, name in targets:
        status, _, err = _http(method, url, headers=auth, data=data)
        print(_format_result(name, status, err))
    for method, url, data, name in dynamic:
        status, _, err = _http(method, url, headers=auth, data=data)
        print(_format_result(name, status, err))

    # Downstream spot checks (list, detail, risk)
    ds_list = _http("GET", f"{DOWNSTREAM}/strategies")[0]
    print(_format_result("ds:list", ds_list, None))
    ds_detail = _http("GET", f"{DOWNSTREAM}/strategies/{sid}")[0]
    print(_format_result("ds:detail", ds_detail, None))
    ds_risk = _http("GET", f"{DOWNSTREAM}/strategies/{sid}/risk-settings")[0]
    print(_format_result("ds:risk-settings", ds_risk, None))

    return 0

if __name__ == "__main__":
    raise SystemExit(main())
