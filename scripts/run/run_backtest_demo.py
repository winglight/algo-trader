#!/usr/bin/env python3
"""Run a representative backtest and collect artefacts for acceptance review."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import tarfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from typing import Mapping

# Ensure the repository root is importable when executing the script directly.
ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.backtest_service.accounts.ledger import AccountLedger
from src.backtest_service.integration import (
    OrdersClientResolver,
    StrategyControlClient,
    StrategyRunRepository,
    StrategySessionManager,
)
from src.backtest_service.matching.order_matcher import BacktestOrder, OrderMatcher
from src.backtest_service.metrics import BacktestPerformanceRepository, MetricsEngine
from src.backtest_service.models import BacktestCreateRequest, RunRecord
from src.backtest_service.persistence import PersistenceManager
from src.backtest_service.publisher import RunStatePublisher
from src.backtest_service.repository import RunRepository
from src.backtest_service.service import BacktestService
from src.backtest_service.state import RunStateMachine, RunStatus
from src.backtest_service.tasks import BacktestTaskRegistry
from src.backtest_service.validation import compare_orders_csv_to_db
from src.database.engine import create_async_engine
from src.database.settings import DatabaseSettings
from src.strategy.base import BaseStrategy, StrategyManager
from src.strategy.metrics import InMemoryMetricsStore, StrategyPerformanceService

LOGGER = logging.getLogger(__name__)


class DemoClock:
    """Deterministic clock shared by ledger and matcher."""

    def __init__(self, start: datetime, step_seconds: int = 300) -> None:
        if start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
        self._next = start
        self._step = timedelta(seconds=step_seconds)
        self._last = start

    def __call__(self) -> datetime:
        current = self._next
        self._last = current
        self._next = current + self._step
        return current

    @property
    def last(self) -> datetime:
        return self._last


class DemoOrdersClient:
    """Lightweight orders client stand-in for the resolver."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")
        self._base_url_resolver = None

    def set_base_url_resolver(self, resolver) -> None:
        self._base_url_resolver = resolver


class DemoStrategy(BaseStrategy):
    """Minimal strategy with configurable quantity parameter."""

    def __post_init__(self) -> None:
        super().__post_init__()
        self.cooldown_seconds = 5.0
        self.signal_frequency_seconds = 15.0
        self.order_quantity = 1.0
        self.set_parameter_definitions(
            {
                "cooldown_seconds": {"type": "float", "default": 5.0},
                "signal_frequency_seconds": {"type": "float", "default": 15.0},
                "order_quantity": {"type": "float", "default": 1.0},
            }
        )


class RecordingPublisher:
    """Capture published payloads for later export."""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object]]] = []

    def reset(self) -> None:
        self.events.clear()

    async def publish(self, channel: str, payload: Mapping[str, object]) -> None:
        self.events.append((channel, dict(payload)))

    def channel_payloads(self, prefix: str) -> list[dict[str, object]]:
        return [dict(event) for chan, event in self.events if chan.startswith(prefix)]


class RecordingRunStatePublisher(RunStatePublisher):
    """Track backtest run state transitions."""

    def __init__(self) -> None:
        self.records: list[tuple[str, dict[str, object]]] = []

    async def publish(self, run_id: str, payload: Mapping[str, object]) -> None:
        self.records.append((run_id, dict(payload)))


@dataclass(slots=True)
class DemoContext:
    output_root: Path
    artifacts_root: Path
    service: BacktestService
    metrics_engine: MetricsEngine
    persistence: PersistenceManager
    publisher: RecordingPublisher
    state_publisher: RecordingRunStatePublisher
    matcher: OrderMatcher
    ledger: AccountLedger
    performance_repository: BacktestPerformanceRepository
    engine: object
    completion: asyncio.Event
    entry_price: float
    exit_price: float
    slippage_bps: float
    fee_rate: float
    quantity: float
    symbol: str
    initial_cash: float
    manager: StrategyManager


async def _initialise_schema(session_factory) -> None:
    """Create the minimal tables required for the demo run."""

    async with session_factory() as session:
        await session.execute(
            """
            CREATE TABLE IF NOT EXISTS runs (
                id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                run_id VARCHAR(255) NOT NULL,
                status VARCHAR(64) NOT NULL,
                strategy_id VARCHAR(255) NOT NULL,
                strategy_version VARCHAR(255),
                created_at VARCHAR(64) NOT NULL,
                updated_at VARCHAR(64) NOT NULL,
                UNIQUE KEY uq_runs_run_id (run_id)
            )
            """
        )
        await session.execute(
            """
            CREATE TABLE IF NOT EXISTS run_configs (
                id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                run_id VARCHAR(255) NOT NULL,
                payload TEXT NOT NULL,
                created_at VARCHAR(64) NOT NULL,
                updated_at VARCHAR(64) NOT NULL,
                UNIQUE KEY uq_run_configs_run_id (run_id)
            )
            """
        )
        await session.execute(
            """
            CREATE TABLE IF NOT EXISTS fills (
                id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                run_id VARCHAR(255) NOT NULL,
                order_id VARCHAR(255) NOT NULL,
                symbol VARCHAR(64) NOT NULL,
                side VARCHAR(8) NOT NULL,
                quantity DOUBLE NOT NULL,
                price DOUBLE NOT NULL,
                fee DOUBLE NOT NULL,
                slippage DOUBLE NOT NULL,
                timestamp VARCHAR(64) NOT NULL,
                KEY idx_fills_run_id (run_id)
            )
            """
        )
        await session.execute(
            """
            CREATE TABLE IF NOT EXISTS strategy_runs (
                id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                run_id VARCHAR(255) NOT NULL,
                strategy_id VARCHAR(255) NOT NULL,
                mode VARCHAR(32) NOT NULL,
                status VARCHAR(64) NOT NULL,
                parameters TEXT NOT NULL,
                error TEXT,
                created_at VARCHAR(64) NOT NULL,
                updated_at VARCHAR(64) NOT NULL,
                completed_at VARCHAR(64),
                UNIQUE KEY uq_strategy_runs_run_id (run_id)
            )
            """
        )


async def _run_executor(record: RunRecord, context: DemoContext) -> None:
    """Simulate a short trade sequence and persist artefacts."""

    publisher = context.publisher
    matcher = context.matcher
    ledger = context.ledger
    persistence = context.persistence
    metrics_engine = context.metrics_engine
    performance_repository = context.performance_repository
    run_id = record.run_id
    publisher.reset()

    config = dict(record.config)
    parameters = dict(config.get("parameters", {}))
    scenario = dict(config.get("scenario", {}))
    symbols = config.get("symbols") or [context.symbol]
    symbol = str(symbols[0]) if symbols else context.symbol
    quantity = float(parameters.get("order_quantity", context.quantity))
    entry_price = float(scenario.get("entry_price", context.entry_price))
    exit_price = float(scenario.get("exit_price", context.exit_price))
    initial_cash = float(config.get("initial_cash", context.initial_cash))
    slippage_bps = float(scenario.get("slippage_bps", context.slippage_bps))
    fee_rate = float(scenario.get("fee_rate", context.fee_rate))

    scenario.update(
        {
            "entry_price": entry_price,
            "exit_price": exit_price,
            "slippage_bps": slippage_bps,
            "fee_rate": fee_rate,
            "quantity": quantity,
        }
    )
    config["scenario"] = scenario

    # Update matcher configuration if overrides were provided
    matcher._slippage_bps = slippage_bps  # type: ignore[attr-defined]
    matcher._fee_rate = fee_rate  # type: ignore[attr-defined]

    run_dir = await persistence.create_run_directory(run_id, config)
    log_path = run_dir / "run.log"
    LOGGER.info("Starting demo run %s", run_id)

    await ledger.initialize(run_id, initial_cash=initial_cash)

    buy_order = BacktestOrder(
        run_id=run_id,
        order_id=f"{run_id}-buy",
        symbol=symbol,
        side="BUY",
        quantity=quantity,
        order_type="LIMIT",
        limit_price=entry_price + 0.5,
    )
    fills = await matcher.match_order(buy_order, price=entry_price, liquidity=max(quantity / 2, 1.0))
    for fill in fills:
        await ledger.apply_fill(fill)
    # complete the order
    fills = await matcher.match_order(buy_order, price=entry_price - 0.1)
    for fill in fills:
        await ledger.apply_fill(fill)
    await ledger.mark_to_market({symbol: entry_price})

    sell_order = BacktestOrder(
        run_id=run_id,
        order_id=f"{run_id}-sell",
        symbol=symbol,
        side="SELL",
        quantity=quantity,
        order_type="LIMIT",
        limit_price=exit_price - 0.2,
    )
    fills = await matcher.match_order(sell_order, price=exit_price, liquidity=quantity)
    for fill in fills:
        await ledger.apply_fill(fill)
    await ledger.mark_to_market({symbol: exit_price})

    account_events = [
        sample
        for channel, sample in publisher.events
        if channel.endswith(".account") and sample.get("run_id") == run_id
    ]
    account_events.sort(key=lambda item: item.get("timestamp", ""))

    async with performance_repository.session_factory() as session:
        result = await session.execute(
            "SELECT order_id, symbol, side, quantity, price, fee, slippage, timestamp "
            "FROM fills WHERE run_id = ? ORDER BY timestamp ASC, order_id ASC",
            (run_id,),
        )
        fill_rows = result.mappings().all()

    performance = await performance_repository.fetch_fills(run_id)

    strategy = context.manager.get(record.strategy_id)
    if getattr(strategy, "is_screener", False):
        periodic: dict[str, object] = {}
        snapshot: dict[str, object] = {}
    else:
        periodic = await metrics_engine.compute_periodic(run_id)
        snapshot = await metrics_engine.get_snapshot(run_id)

    fills_payload: list[dict[str, object]] = []
    events = list(performance.fills)
    if len(events) < len(fill_rows):
        events.extend([None] * (len(fill_rows) - len(events)))
    if len(events) > len(fill_rows):
        events = events[: len(fill_rows)]
    for row, event in zip(fill_rows, events):
        fills_payload.append(
            {
                "order_id": row["order_id"],
                "symbol": row["symbol"],
                "side": row["side"],
                "quantity": row["quantity"],
                "price": row["price"],
                "fee": row["fee"],
                "slippage": row["slippage"],
                "timestamp": row["timestamp"],
                "pnl": event.pnl if event is not None else 0.0,
            }
        )

    orders_path = await persistence.write_orders_csv(run_id, fills_payload)
    mismatches = await compare_orders_csv_to_db(
        performance_repository.session_factory, run_id, orders_path
    )
    if mismatches:
        details = "; ".join(mismatch.message for mismatch in mismatches)
        raise RuntimeError(f"orders CSV mismatch detected: {details}")
    account_path = await persistence.write_account_curve(run_id, account_events)
    metrics_path = await persistence.write_metrics_json(
        run_id,
        {
            "periodic": periodic,
            "snapshot": snapshot,
            "final_account": account_events[-1] if account_events else {},
        },
    )

    log_lines = [
        f"Run ID: {run_id}",
        f"Strategy: {record.strategy_id}",
        f"Symbol: {symbol}",
        f"Initial cash: {initial_cash:,.2f}",
        f"Quantity: {quantity}",
        f"Entry price: {entry_price}",
        f"Exit price: {exit_price}",
        "",
        "State transitions:",
    ]
    for _, payload in context.state_publisher.records:
        if payload.get("run_id") != run_id:
            continue
        status = payload.get("status")
        timestamp = payload.get("updated_at") or payload.get("created_at")
        log_lines.append(f"  - {timestamp}: {status}")
    if account_events:
        final_account = account_events[-1]
        log_lines.extend(
            [
                "",
                "Final account snapshot:",
                json.dumps(final_account, indent=2, ensure_ascii=False),
            ]
        )
    log_path.write_text("\n".join(log_lines), encoding="utf-8")

    await persistence.archive_logs(run_id, [log_path])

    manifest = {
        "run_id": run_id,
        "strategy_id": record.strategy_id,
        "symbol": symbol,
        "parameters": parameters,
        "scenario": scenario,
        "artifacts": {
            "orders_csv": orders_path.name,
            "account_curve": account_path.name,
            "metrics": metrics_path.name,
            "log_archive": PersistenceManager.LOG_ARCHIVE,
        },
        "metrics_summary": periodic.get("all", {}),
    }
    (run_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    archive_path = context.output_root / f"{run_id}_package.tar.gz"
    with tarfile.open(archive_path, "w:gz") as archive:
        archive.add(run_dir, arcname=run_dir.name)

    LOGGER.info("Demo run %s completed; package stored at %s", run_id, archive_path)
    context.completion.set()


def _parse_datetime(value: str | None, *, fallback: datetime) -> datetime:
    if not value:
        return fallback
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"Invalid datetime format: {value!r}") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dsn",
        type=str,
        default=None,
        help="MariaDB/MySQL DSN，例如 mariadb://user:pass@host:3306/db",
    )
    parser.add_argument(
        "--output-dir",
        default="data/backtest/demo",
        help="Directory used to store artefacts and the acceptance package.",
    )
    parser.add_argument("--strategy-id", default="demo-mean-reversion")
    parser.add_argument("--strategy-version", default="1.0.0")
    parser.add_argument("--symbol", default="AAPL")
    parser.add_argument("--initial-cash", type=float, default=100_000.0)
    parser.add_argument("--quantity", type=float, default=10.0)
    parser.add_argument("--entry-price", type=float, default=100.0)
    parser.add_argument("--exit-price", type=float, default=104.0)
    parser.add_argument("--slippage-bps", type=float, default=2.0)
    parser.add_argument("--fee-rate", type=float, default=0.0005)
    parser.add_argument(
        "--start-at",
        type=str,
        default=None,
        help="ISO timestamp for backtest start (defaults to 5 days ago).",
    )
    parser.add_argument(
        "--end-at",
        type=str,
        default=None,
        help="ISO timestamp for backtest end (defaults to 1 day ago).",
    )
    parser.add_argument(
        "--live-orders-url",
        default="http://live/orders",
        help="URL used by the strategy in live mode.",
    )
    parser.add_argument(
        "--backtest-orders-url",
        default="http://backtest/orders",
        help="Orders endpoint to apply during the demo run.",
    )
    return parser


async def main_async(args: argparse.Namespace) -> dict[str, object]:
    output_root = Path(args.output_dir).resolve()
    artifacts_root = output_root / "artifacts"
    output_root.mkdir(parents=True, exist_ok=True)
    artifacts_root.mkdir(parents=True, exist_ok=True)

    dsn = args.dsn or (
        Path(".env").exists() and None
    )
    if args.dsn is None:
        import os
        dsn = os.environ.get("MARIADB_URL") or os.environ.get("DATABASE_URL")
    if not dsn:
        raise RuntimeError("Database DSN is required and must be MariaDB/MySQL.")
    settings = DatabaseSettings(dsn=str(dsn))
    engine = create_async_engine(settings)
    session_factory = engine.session_factory()

    await _initialise_schema(session_factory)

    manager = StrategyManager()
    strategy = DemoStrategy(name=args.strategy_id)
    manager.register(strategy)

    orders_client = DemoOrdersClient(args.live_orders_url)
    resolver = OrdersClientResolver(orders_client, live_endpoint=args.live_orders_url)
    strategy_repository = StrategyRunRepository(
        session_factory, retry_policy=settings.retry_policy
    )
    session_manager = StrategySessionManager(manager, strategy_repository)
    strategy_control = StrategyControlClient(
        manager,
        session_manager,
        resolver,
        backtest_orders_url=args.backtest_orders_url,
    )

    run_repository = RunRepository(session_factory, retry_policy=settings.retry_policy)
    state_machine = RunStateMachine()
    task_registry = BacktestTaskRegistry()

    now = datetime.now(timezone.utc)
    start_at = _parse_datetime(args.start_at, fallback=now - timedelta(days=5))
    end_at = _parse_datetime(args.end_at, fallback=now - timedelta(days=1))
    clock = DemoClock(start_at, step_seconds=900)

    publisher = RecordingPublisher()
    ledger = AccountLedger(publisher, clock=clock)
    matcher = OrderMatcher(
        session_factory,
        publisher,
        fee_rate=args.fee_rate,
        slippage_bps=args.slippage_bps,
        clock=clock,
    )

    metrics_store = InMemoryMetricsStore()
    performance_repository = BacktestPerformanceRepository(
        session_factory, retry_policy=settings.retry_policy
    )
    performance_service = StrategyPerformanceService(
        metrics_store,
        performance_repository,
        clock=clock,
    )
    metrics_engine = MetricsEngine(performance_service)
    persistence = PersistenceManager(artifacts_root)
    state_publisher = RecordingRunStatePublisher()

    service = BacktestService(
        run_repository,
        state_machine,
        task_registry,
        state_publisher,
        metrics_engine=metrics_engine,
        persistence_manager=persistence,
        strategy_control=strategy_control,
    )

    completion = asyncio.Event()
    context = DemoContext(
        output_root=output_root,
        artifacts_root=artifacts_root,
        service=service,
        metrics_engine=metrics_engine,
        persistence=persistence,
        publisher=publisher,
        state_publisher=state_publisher,
        matcher=matcher,
        ledger=ledger,
        performance_repository=performance_repository,
        engine=engine,
        completion=completion,
        entry_price=args.entry_price,
        exit_price=args.exit_price,
        slippage_bps=args.slippage_bps,
        fee_rate=args.fee_rate,
        quantity=args.quantity,
        symbol=args.symbol,
        initial_cash=args.initial_cash,
        manager=manager,
    )

    async def executor(record: RunRecord) -> None:
        try:
            await _run_executor(record, context)
        finally:
            completion.set()

    service._run_executor = executor  # type: ignore[attr-defined]

    payload = BacktestCreateRequest(
        strategy_id=args.strategy_id,
        strategy_version=args.strategy_version,
        symbols=[args.symbol],
        start_at=start_at,
        end_at=end_at,
        initial_cash=args.initial_cash,
        data_mode="historical",
        parameters={"order_quantity": args.quantity},
    )
    created = await service.create_run(payload)
    await service.start_run(created.run_id)

    await completion.wait()
    for _ in range(20):
        current = await service.get_run(created.run_id)
        if current.status in {RunStatus.COMPLETED, RunStatus.FAILED}:
            break
        await asyncio.sleep(0.1)

    final_run = await service.get_run(created.run_id)
    artifacts = context.persistence.list_artifacts(final_run.run_id)

    await engine.dispose()

    return {
        "run_id": final_run.run_id,
        "status": final_run.status.value,
        "orders_client_mode": resolver.current_mode,
        "orders_client_url": orders_client.base_url,
        "artifacts": artifacts,
        "package_dir": output_root.as_posix(),
    }


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = build_argument_parser()
    args = parser.parse_args()
    result = asyncio.run(main_async(args))

    print("\nBacktest demo complete:")
    print(f"  Run ID: {result['run_id']}")
    print(f"  Status: {result['status']}")
    print(f"  Orders client URL restored to: {result['orders_client_url']}")
    print("  Artifacts:")
    for artifact in result["artifacts"]:
        path = artifact.get("path")
        size = artifact.get("size")
        print(f"    - {path} ({size} bytes)")
    print(f"  Package directory: {result['package_dir']}")


if __name__ == "__main__":
    main()
