from __future__ import annotations

import os
import re
from pathlib import Path


def _log_path() -> Path:
    base = os.environ.get("LOG_DIR") or os.environ.get("LOG_DIRECTORY") or "logs"
    return Path(base) / "orders_service" / "orders_service.log"


def _read_lines(path: Path, limit: int = 20000) -> list[str]:
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()
    except FileNotFoundError:
        return []
    if limit > 0 and len(lines) > limit:
        return lines[-limit:]
    return lines


def _match_lines(lines: list[str], patterns: list[re.Pattern[str]]) -> list[str]:
    results: list[str] = []
    for line in lines:
        for pat in patterns:
            if pat.search(line):
                results.append(line.rstrip())
                break
    return results


def main() -> None:
    order_id = os.environ.get("TRACE_IB_ORDER_ID")
    perm_id = os.environ.get("TRACE_IB_PERM_ID")
    patterns: list[re.Pattern[str]] = []
    if order_id:
        patterns.append(re.compile(rf"orderId\D+{re.escape(order_id)}", re.IGNORECASE))
        patterns.append(re.compile(rf"order_id\D+{re.escape(order_id)}", re.IGNORECASE))
    if perm_id:
        patterns.append(re.compile(rf"permId\D+{re.escape(perm_id)}", re.IGNORECASE))
        patterns.append(re.compile(rf"perm_id\D+{re.escape(perm_id)}", re.IGNORECASE))
    patterns.append(re.compile(r"execDetailsEvent|commissionReportEvent|orderStatusEvent", re.IGNORECASE))

    path = _log_path()
    lines = _read_lines(path)
    if not lines:
        print(f"No logs found at {path}")
        return

    matched = _match_lines(lines, patterns)
    print(f"Log file: {path}")
    for line in matched[-500:]:
        print(line)


if __name__ == "__main__":
    main()

