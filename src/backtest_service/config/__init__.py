"""Environment configuration primitives for the backtest service."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Mapping

from scripts.env._env_shared import _parse_env_file

__all__ = [
    "BacktestSettings",
    "BacktestScenario",
    "DataConfig",
    "MariaDbConfig",
    "RedisConfig",
    "SchedulerConfig",
    "ScenarioValidator",
    "load_backtest_settings",
    "load_backtest_example_defaults",
]

_ROOT_DIR = Path(__file__).resolve().parents[2]
_ENV_FILE = _ROOT_DIR / "config" / ".env.backtest"
_ENV_EXAMPLE = _ROOT_DIR / "config" / ".env.backtest.example"


@dataclass(slots=True, frozen=True)
class RedisConfig:
    """Connection details for the Redis instance used by backtests."""

    host: str = "127.0.0.1"
    port: int = 6379
    db: int = 0
    username: str | None = None
    password: str | None = None
    ssl: bool = False

    def url(self) -> str:
        """Return a redis:// style connection URL."""

        credentials: str = ""
        if self.username and self.password:
            credentials = f"{self.username}:{self.password}@"
        elif self.password and not self.username:
            credentials = f":{self.password}@"
        scheme = "rediss" if self.ssl else "redis"
        return f"{scheme}://{credentials}{self.host}:{self.port}/{self.db}"


@dataclass(slots=True, frozen=True)
class MariaDbConfig:
    """Connection details for the analytical MariaDB instance."""

    host: str = "127.0.0.1"
    port: int = 3306
    user: str = "backtest"
    password: str = "backtest"
    database: str = "backtest"
    connect_timeout: float = 10.0

    def dsn(self) -> str:
        """Return a DSN string usable by SQL connectors."""

        return (
            f"mariadb+mariadbconnector://{self.user}:{self.password}@"
            f"{self.host}:{self.port}/{self.database}?connect_timeout={self.connect_timeout}"
        )


@dataclass(slots=True, frozen=True)
class DataConfig:
    """Configuration controlling historical data loading."""

    source: str = "service"
    root: Path = Path("data/market-data")
    interpolation: str = "forward_fill"


@dataclass(slots=True, frozen=True)
class SchedulerConfig:
    """Runtime controls for the event scheduler."""

    loop_tick_ms: int = 50
    speed_multiplier: float = 1.0


@dataclass(slots=True, frozen=True)
class BacktestScenario:
    """High-level description of a backtest run."""

    scenario_id: str = "baseline"
    name: str = "Baseline Scenario"
    description: str | None = None
    dataset: str = "us_equity_minute"
    input_fields: tuple[str, ...] = ("market_data", "parameters", "budget", "trading_calendar")
    output_fields: tuple[str, ...] = ("orders", "positions", "performance", "analytics")
    permissions: tuple[str, ...] = ("data:read", "strategy:read", "orders:publish")
    start_date: date = date(2023, 1, 1)
    end_date: date = date(2023, 3, 31)
    initial_cash: float = 100_000.0
    base_currency: str = "USD"
    strategies: tuple[str, ...] = ("momentum", "long_short")
    result_channel: str = "backtest.results.baseline"
    report_path: str = "/data/backtests/baseline"

    def duration_days(self) -> int:
        """Return the inclusive number of days covered by the scenario."""

        return (self.end_date - self.start_date).days + 1


@dataclass(slots=True, frozen=True)
class BacktestSettings:
    """Aggregate configuration loaded from `.env.backtest`."""

    environment: str = "local"
    redis: RedisConfig = field(default_factory=RedisConfig)
    mariadb: MariaDbConfig = field(default_factory=MariaDbConfig)
    data: DataConfig = field(default_factory=DataConfig)
    scheduler: SchedulerConfig = field(default_factory=SchedulerConfig)
    scenario: BacktestScenario = field(default_factory=BacktestScenario)
    env_file: Path | None = None


class ScenarioValidator:
    """Validate scenario definitions before execution."""

    def validate(self, scenario: BacktestScenario) -> None:
        errors: list[str] = []

        if not scenario.scenario_id.strip():
            errors.append("scenario_id must not be empty")
        if scenario.start_date > scenario.end_date:
            errors.append("start_date must be before or equal to end_date")
        if scenario.initial_cash <= 0:
            errors.append("initial_cash must be a positive number")
        if not scenario.dataset.strip():
            errors.append("dataset must not be empty")
        if not scenario.strategies:
            errors.append("at least one strategy must be declared")
        if any(not item.strip() for item in scenario.strategies):
            errors.append("strategies must not contain blank entries")
        if not scenario.input_fields:
            errors.append("input_fields must not be empty")
        if len(set(field.lower() for field in scenario.input_fields)) != len(
            scenario.input_fields
        ):
            errors.append("input_fields must be unique (case-insensitive)")
        if not scenario.output_fields:
            errors.append("output_fields must not be empty")
        if len(set(field.lower() for field in scenario.output_fields)) != len(
            scenario.output_fields
        ):
            errors.append("output_fields must be unique (case-insensitive)")
        if not scenario.permissions:
            errors.append("permissions must not be empty")
        if any(not perm.strip() for perm in scenario.permissions):
            errors.append("permissions must not contain blank entries")
        if not scenario.base_currency or len(scenario.base_currency.strip()) != 3:
            errors.append("base_currency must be a three-letter code")
        if not scenario.result_channel.strip():
            errors.append("result_channel must not be empty")
        if not scenario.report_path.strip():
            errors.append("report_path must not be empty")

        if errors:
            raise ValueError("; ".join(errors))


def _normalise_env(env: Mapping[str, object] | None) -> dict[str, str]:
    if env is None:
        return {}
    normalised: dict[str, str] = {}
    for key, value in env.items():
        if value is None:
            continue
        normalised[key] = value if isinstance(value, str) else str(value)
    return normalised


def _split_csv(value: str | None) -> tuple[str, ...]:
    if not value:
        return tuple()
    return tuple(item.strip() for item in value.split(",") if item.strip())


def _coerce_bool(value: str | None, *, default: bool) -> bool:
    if value is None:
        return default
    token = value.strip().lower()
    if token in {"1", "true", "yes", "on"}:
        return True
    if token in {"0", "false", "no", "off"}:
        return False
    return default


def _coerce_int(value: str | None, *, default: int) -> int:
    if value is None:
        return default
    try:
        return int(value.strip())
    except (TypeError, ValueError):
        return default


def _coerce_float(value: str | None, *, default: float) -> float:
    if value is None:
        return default
    try:
        return float(value.strip())
    except (TypeError, ValueError):
        return default


def _coerce_date(value: str | None, *, default: date) -> date:
    if value is None:
        return default
    token = value.strip()
    if not token:
        return default
    try:
        return datetime.strptime(token, "%Y-%m-%d").date()
    except ValueError:
        return default


def _stringify(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (tuple, list)):
        return ",".join(str(item) for item in value)
    return "" if value is None else str(value)


def load_backtest_example_defaults() -> dict[str, str]:
    """Return baseline environment values bundled with the repository."""

    if _ENV_EXAMPLE.exists():
        return _parse_env_file(_ENV_EXAMPLE)

    defaults = BacktestSettings()
    scenario = defaults.scenario

    baseline: dict[str, object] = {
        "BACKTEST_ENVIRONMENT": defaults.environment,
        "BACKTEST_REDIS_HOST": defaults.redis.host,
        "BACKTEST_REDIS_PORT": defaults.redis.port,
        "BACKTEST_REDIS_DB": defaults.redis.db,
        "BACKTEST_REDIS_USERNAME": defaults.redis.username or "",
        "BACKTEST_REDIS_PASSWORD": defaults.redis.password or "",
        "BACKTEST_REDIS_SSL": defaults.redis.ssl,
        "BACKTEST_MARIADB_HOST": defaults.mariadb.host,
        "BACKTEST_MARIADB_PORT": defaults.mariadb.port,
        "BACKTEST_MARIADB_USER": defaults.mariadb.user,
        "BACKTEST_MARIADB_PASSWORD": defaults.mariadb.password,
        "BACKTEST_MARIADB_DATABASE": defaults.mariadb.database,
        "BACKTEST_MARIADB_CONNECT_TIMEOUT": defaults.mariadb.connect_timeout,
        "BACKTEST_DATA_SOURCE": defaults.data.source,
        "BACKTEST_DATA_ROOT": defaults.data.root,
        "BACKTEST_DATA_INTERPOLATION": defaults.data.interpolation,
        "BACKTEST_EVENT_LOOP_TICK_MS": defaults.scheduler.loop_tick_ms,
        "BACKTEST_EVENT_SPEED": defaults.scheduler.speed_multiplier,
        "BACKTEST_SCENARIO_ID": scenario.scenario_id,
        "BACKTEST_SCENARIO_NAME": scenario.name,
        "BACKTEST_SCENARIO_DESCRIPTION": scenario.description or "",
        "BACKTEST_SCENARIO_DATASET": scenario.dataset,
        "BACKTEST_SCENARIO_INPUT_FIELDS": scenario.input_fields,
        "BACKTEST_SCENARIO_OUTPUT_FIELDS": scenario.output_fields,
        "BACKTEST_SCENARIO_PERMISSIONS": scenario.permissions,
        "BACKTEST_SCENARIO_START": scenario.start_date.isoformat(),
        "BACKTEST_SCENARIO_END": scenario.end_date.isoformat(),
        "BACKTEST_SCENARIO_INITIAL_CASH": scenario.initial_cash,
        "BACKTEST_SCENARIO_BASE_CURRENCY": scenario.base_currency,
        "BACKTEST_SCENARIO_STRATEGIES": scenario.strategies,
        "BACKTEST_SCENARIO_RESULT_CHANNEL": scenario.result_channel,
        "BACKTEST_SCENARIO_REPORT_PATH": scenario.report_path,
    }

    return {key: _stringify(value) for key, value in baseline.items()}


def _load_env_files(*paths: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for path in paths:
        if path.exists():
            values.update(_parse_env_file(path))
    return values


def load_backtest_settings(
    env: Mapping[str, object] | None = None,
    *,
    env_file: Path | None = None,
    validate: bool = True,
) -> BacktestSettings:
    """Load :class:`BacktestSettings` from environment sources."""

    baseline = load_backtest_example_defaults()

    env_paths: list[Path] = []
    if env_file is None:
        env_paths.append(_ENV_FILE)
    else:
        candidate = Path(env_file)
        if candidate != _ENV_FILE:
            env_paths.append(_ENV_FILE)
        env_paths.append(candidate)

    env_from_files = _load_env_files(*env_paths)

    combined: dict[str, str] = dict(baseline)
    combined.update(env_from_files)
    combined.update({key: value for key, value in os.environ.items() if key.startswith("BACKTEST_")})
    combined.update(_normalise_env(env))

    environment = combined.get("BACKTEST_ENVIRONMENT", "local")

    redis_defaults = RedisConfig()
    redis = RedisConfig(
        host=combined.get("BACKTEST_REDIS_HOST", redis_defaults.host),
        port=_coerce_int(combined.get("BACKTEST_REDIS_PORT"), default=redis_defaults.port),
        db=_coerce_int(combined.get("BACKTEST_REDIS_DB"), default=redis_defaults.db),
        username=combined.get("BACKTEST_REDIS_USERNAME") or None,
        password=combined.get("BACKTEST_REDIS_PASSWORD") or None,
        ssl=_coerce_bool(combined.get("BACKTEST_REDIS_SSL"), default=redis_defaults.ssl),
    )

    mariadb_defaults = MariaDbConfig()
    mariadb = MariaDbConfig(
        host=combined.get("BACKTEST_MARIADB_HOST", mariadb_defaults.host),
        port=_coerce_int(combined.get("BACKTEST_MARIADB_PORT"), default=mariadb_defaults.port),
        user=combined.get("BACKTEST_MARIADB_USER", mariadb_defaults.user),
        password=combined.get("BACKTEST_MARIADB_PASSWORD", mariadb_defaults.password),
        database=combined.get("BACKTEST_MARIADB_DATABASE", mariadb_defaults.database),
        connect_timeout=_coerce_float(
            combined.get("BACKTEST_MARIADB_CONNECT_TIMEOUT"),
            default=mariadb_defaults.connect_timeout,
        ),
    )

    scenario_defaults = BacktestScenario()
    base_currency_raw = combined.get(
        "BACKTEST_SCENARIO_BASE_CURRENCY", scenario_defaults.base_currency
    )
    base_currency = (
        base_currency_raw.strip().upper()
        if isinstance(base_currency_raw, str) and base_currency_raw.strip()
        else scenario_defaults.base_currency
    )

    scenario = BacktestScenario(
        scenario_id=combined.get("BACKTEST_SCENARIO_ID", scenario_defaults.scenario_id),
        name=combined.get("BACKTEST_SCENARIO_NAME", scenario_defaults.name),
        description=combined.get("BACKTEST_SCENARIO_DESCRIPTION") or None,
        dataset=combined.get("BACKTEST_SCENARIO_DATASET", scenario_defaults.dataset),
        input_fields=_split_csv(combined.get("BACKTEST_SCENARIO_INPUT_FIELDS"))
        or scenario_defaults.input_fields,
        output_fields=_split_csv(combined.get("BACKTEST_SCENARIO_OUTPUT_FIELDS"))
        or scenario_defaults.output_fields,
        permissions=_split_csv(combined.get("BACKTEST_SCENARIO_PERMISSIONS"))
        or scenario_defaults.permissions,
        start_date=_coerce_date(
            combined.get("BACKTEST_SCENARIO_START"), default=scenario_defaults.start_date
        ),
        end_date=_coerce_date(
            combined.get("BACKTEST_SCENARIO_END"), default=scenario_defaults.end_date
        ),
        initial_cash=_coerce_float(
            combined.get("BACKTEST_SCENARIO_INITIAL_CASH"),
            default=scenario_defaults.initial_cash,
        ),
        base_currency=base_currency,
        strategies=_split_csv(combined.get("BACKTEST_SCENARIO_STRATEGIES"))
        or scenario_defaults.strategies,
        result_channel=combined.get(
            "BACKTEST_SCENARIO_RESULT_CHANNEL", scenario_defaults.result_channel
        ),
        report_path=combined.get("BACKTEST_SCENARIO_REPORT_PATH", scenario_defaults.report_path),
    )

    data_defaults = DataConfig()
    data_source_raw = combined.get("BACKTEST_DATA_SOURCE", data_defaults.source)
    data_source = (
        data_source_raw.strip().lower()
        if isinstance(data_source_raw, str) and data_source_raw.strip()
        else data_defaults.source
    )
    data_root_raw = combined.get("BACKTEST_DATA_ROOT")
    data_root = (
        Path(data_root_raw).expanduser()
        if isinstance(data_root_raw, str) and data_root_raw.strip()
        else data_defaults.root
    )
    interpolation_raw = combined.get(
        "BACKTEST_DATA_INTERPOLATION", data_defaults.interpolation
    )
    interpolation = (
        interpolation_raw.strip().lower()
        if isinstance(interpolation_raw, str) and interpolation_raw.strip()
        else data_defaults.interpolation
    )
    data_config = DataConfig(
        source=data_source,
        root=data_root,
        interpolation=interpolation,
    )

    scheduler_defaults = SchedulerConfig()
    scheduler_config = SchedulerConfig(
        loop_tick_ms=_coerce_int(
            combined.get("BACKTEST_EVENT_LOOP_TICK_MS"),
            default=scheduler_defaults.loop_tick_ms,
        ),
        speed_multiplier=_coerce_float(
            combined.get("BACKTEST_EVENT_SPEED"),
            default=scheduler_defaults.speed_multiplier,
        ),
    )

    settings = BacktestSettings(
        environment=environment,
        redis=redis,
        mariadb=mariadb,
        data=data_config,
        scheduler=scheduler_config,
        scenario=scenario,
        env_file=_ENV_FILE if env_file is None else env_file,
    )

    if validate:
        ScenarioValidator().validate(settings.scenario)

    return settings

