"""Standalone worker entry point for Strategy Studio simulations."""

from __future__ import annotations

import argparse
import asyncio
import os


async def _run(run_id: str) -> None:
    os.environ["STUDIO_SIMULATION_WORKER_MODE"] = "1"
    os.environ["STUDIO_SIM_EXECUTION_MODE"] = "inline"
    os.environ["STUDIO_SIM_SKIP_INTERRUPTED_MARK"] = "1"
    os.environ["STUDIO_BACKTEST_SKIP_INTERRUPTED_MARK"] = "1"
    os.environ["STRATEGY_STUDIO_SERVICE_REGISTRY_ENABLED"] = "false"

    from .application import create_app
    from .simulation_runner import StudioSimulationRunner

    app = create_app()
    async with app.router.lifespan_context(app):
        runner = getattr(app.state, "strategy_studio_simulation_runner", None)
        if not isinstance(runner, StudioSimulationRunner):
            raise RuntimeError("Strategy Studio simulation runner unavailable")
        await runner._run_locked(run_id)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run one Strategy Studio simulation")
    parser.add_argument("run_id")
    args = parser.parse_args()
    asyncio.run(_run(args.run_id))


if __name__ == "__main__":
    main()
