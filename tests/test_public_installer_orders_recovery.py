from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_public_update_enables_narrow_offline_orders_preflight() -> None:
    installer = (ROOT / "public" / "setup_and_run.sh").read_text(encoding="utf-8")

    update_branch = """if [ "$UPDATE_MODE" = "1" ]; then
  # A legacy Orders schema can make the new Orders image exit before the
  # watchdog performs its maintenance preflight. Enable the deliberately
  # narrow offline recovery path for updates; it still requires the complete
  # legacy schema, zero active orders, and all other trading-safety checks.
  env_set "$ROOT_CANDIDATE" SERVICE_WATCHDOG_PHASE1_OFFLINE_ORDERS_PREFLIGHT 1
else
  env_set "$ROOT_CANDIDATE" SERVICE_WATCHDOG_PHASE1_OFFLINE_ORDERS_PREFLIGHT 0
fi"""

    assert update_branch in installer
