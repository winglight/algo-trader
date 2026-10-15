#!/usr/bin/env python3
"""CLI entry point for the Runner adapter's explicit native account-policy diagnostic."""
from pathlib import Path
import sys

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from src.broker_adapters.ccxt_crypto.account_policy_gate import (
    _flat_baseline, _policy_row, _parse_args, main,
)

if __name__ == "__main__":
    raise SystemExit(main())
