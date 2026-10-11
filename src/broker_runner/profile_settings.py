"""Strict, profile-scoped Broker Runner configuration parsing."""

from __future__ import annotations

from typing import Mapping

from ati_shared_sdk.common.execution_templates import TOPSTEP_SUPPORTED_FUTURE_ROOTS

from src.broker_runner.profile_models import AdapterProfileError


_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def parse_strict_bool(value: str | None, *, name: str, default: bool) -> bool:
    if value is None:
        return default
    normalized = str(value).strip().lower()
    if normalized in _TRUE:
        return True
    if normalized in _FALSE:
        return False
    raise AdapterProfileError(
        "broker_profile_configuration_invalid",
        f"{name} must be an explicit boolean value",
    )


def parse_enabled_profiles(value: str | None) -> tuple[str, ...]:
    if value is None or not str(value).strip():
        raise AdapterProfileError(
            "broker_enabled_profiles_missing",
            "BROKER_RUNNER_ENABLED_ADAPTERS is required in registry mode",
        )
    values = tuple(item.strip() for item in str(value).split(",") if item.strip())
    if not values:
        raise AdapterProfileError(
            "broker_enabled_profiles_missing",
            "BROKER_RUNNER_ENABLED_ADAPTERS cannot be empty",
        )
    if len(set(values)) != len(values):
        raise AdapterProfileError(
            "broker_enabled_profiles_duplicate",
            "BROKER_RUNNER_ENABLED_ADAPTERS contains duplicate profile IDs",
        )
    return values


def profile_settings(profile_id: str, source: Mapping[str, str]) -> dict[str, object]:
    if profile_id == "sim":
        return {
            "account": source.get("BROKER_RUNNER_SIM_ACCOUNT", "SIM-001"),
            "currency": source.get("BROKER_RUNNER_SIM_CURRENCY", "USD"),
            "initial_cash": _strict_float(
                source.get("BROKER_RUNNER_SIM_INITIAL_CASH"),
                name="BROKER_RUNNER_SIM_INITIAL_CASH",
                default=1_000_000.0,
                minimum=0.0,
            ),
            "commission_per_order": _strict_float(
                source.get("BROKER_RUNNER_SIM_COMMISSION_PER_ORDER"),
                name="BROKER_RUNNER_SIM_COMMISSION_PER_ORDER",
                default=1.0,
                minimum=0.0,
            ),
            "slippage_bps": _strict_float(
                source.get("BROKER_RUNNER_SIM_SLIPPAGE_BPS"),
                name="BROKER_RUNNER_SIM_SLIPPAGE_BPS",
                default=1.0,
                minimum=0.0,
            ),
            "seed": _strict_int(
                source.get("BROKER_RUNNER_SIM_SEED"),
                name="BROKER_RUNNER_SIM_SEED",
                default=20260701,
            ),
        }
    if profile_id == "ibkr_paper":
        prefix = "BROKER_RUNNER_IB_"
        environment = str(source.get(f"{prefix}ENVIRONMENT", "paper")).strip().lower()
        account = str(source.get(f"{prefix}ACCOUNT") or "").strip()
        if environment not in {"paper", "live"} or (environment == "live" and not account.startswith("U")):
            raise AdapterProfileError(
                "broker_profile_configuration_invalid",
                "IB trading environment must be paper or live; Live requires an explicit native account",
            )
        host = str(source.get(f"{prefix}GATEWAY_HOST", "127.0.0.1")).strip()
        if not host:
            raise AdapterProfileError(
                "broker_profile_configuration_invalid",
                f"{prefix}GATEWAY_HOST cannot be empty",
            )
        settings: dict[str, object] = {
            "ib_environment": environment,
            "ib_gateway_host": host,
            "ib_gateway_port": _strict_int(
                source.get(f"{prefix}GATEWAY_PORT"),
                name=f"{prefix}GATEWAY_PORT",
                default=4004,
                minimum=1,
                maximum=65535,
            ),
            "ib_client_id": _strict_int(
                source.get(f"{prefix}CLIENT_ID"),
                name=f"{prefix}CLIENT_ID",
                default=40,
                minimum=0,
            ),
            "ib_read_only": parse_strict_bool(
                source.get(f"{prefix}READ_ONLY"),
                name=f"{prefix}READ_ONLY",
                default=False,
            ),
        }
        for key, value in source.items():
            if key.startswith(prefix):
                settings.setdefault(key.removeprefix("BROKER_RUNNER_").lower(), value)
        return settings

    if profile_id == "alpaca_paper":
        prefix = "BROKER_RUNNER_ALPACA_"
        api_key_id = str(source.get(f"{prefix}API_KEY_ID") or "").strip()
        secret_key = str(source.get(f"{prefix}SECRET_KEY") or "").strip()
        if not api_key_id:
            raise AdapterProfileError(
                "broker_profile_configuration_invalid",
                f"{prefix}API_KEY_ID is required",
            )
        if not secret_key:
            raise AdapterProfileError(
                "broker_profile_configuration_invalid",
                f"{prefix}SECRET_KEY is required",
            )
        data_feed = str(source.get(f"{prefix}DATA_FEED") or "iex").strip().lower()
        if data_feed not in {"iex", "sip"}:
            raise AdapterProfileError(
                "broker_profile_configuration_invalid",
                f"{prefix}DATA_FEED must be iex or sip",
            )
        return {
            "alpaca_api_key_id": api_key_id,
            "alpaca_secret_key": secret_key,
            "alpaca_data_feed": data_feed,
            "alpaca_request_timeout_seconds": _strict_float(
                source.get(f"{prefix}REQUEST_TIMEOUT_SECONDS"),
                name=f"{prefix}REQUEST_TIMEOUT_SECONDS",
                default=15.0,
                minimum=1.0,
                maximum=60.0,
            ),
            "alpaca_reconcile_lookback_hours": _strict_int(
                source.get(f"{prefix}RECONCILE_LOOKBACK_HOURS"),
                name=f"{prefix}RECONCILE_LOOKBACK_HOURS",
                default=72,
                minimum=1,
                maximum=720,
            ),
            "alpaca_max_concurrency": _strict_int(
                source.get(f"{prefix}MAX_CONCURRENCY"),
                name=f"{prefix}MAX_CONCURRENCY",
                default=8,
                minimum=1,
                maximum=32,
            ),
            "alpaca_stream_queue_size": _strict_int(
                source.get(f"{prefix}STREAM_QUEUE_SIZE"),
                name=f"{prefix}STREAM_QUEUE_SIZE",
                default=512,
                minimum=32,
                maximum=4096,
            ),
        }

    if profile_id == "ccxt_crypto":
        prefix = "BROKER_RUNNER_CCXT_CRYPTO_"
        exchange_id = str(source.get(f"{prefix}EXCHANGE_ID") or "okx").strip().lower()
        sandbox = parse_strict_bool(
            source.get(f"{prefix}SANDBOX"), name=f"{prefix}SANDBOX", default=True
        )
        live = parse_strict_bool(
            source.get(f"{prefix}LIVE"), name=f"{prefix}LIVE", default=False
        )
        if exchange_id != "okx" or not sandbox or live:
            raise AdapterProfileError(
                "broker_profile_configuration_invalid",
                "CCXT Crypto Phase 4 requires exchange=okx, SANDBOX=true, LIVE=false",
            )
        allowed_symbols = tuple(
            item.strip().upper()
            for item in str(
                source.get(f"{prefix}ALLOWED_SYMBOLS") or "BTC/USDT,ETH/USDT"
            ).split(",")
            if item.strip()
        )
        if not allowed_symbols or set(allowed_symbols) - {"BTC/USDT", "ETH/USDT"}:
            raise AdapterProfileError(
                "broker_profile_configuration_invalid",
                f"{prefix}ALLOWED_SYMBOLS must be a subset of BTC/USDT,ETH/USDT",
            )
        api_key = str(source.get(f"{prefix}API_KEY") or "").strip()
        secret = str(source.get(f"{prefix}SECRET") or "").strip()
        passphrase = str(source.get(f"{prefix}PASSPHRASE") or "").strip()
        if not all((api_key, secret, passphrase)):
            raise AdapterProfileError(
                "broker_profile_configuration_invalid",
                "OKX Demo requires API_KEY, SECRET, and PASSPHRASE",
            )
        execution_target_id = str(
            source.get(f"{prefix}EXECUTION_TARGET_ID") or "okx-spot-demo-paper-1"
        ).strip()
        market_data_target_id = str(
            source.get(f"{prefix}MARKET_DATA_TARGET_ID") or "okx-spot-demo-market-1"
        ).strip()
        if (
            execution_target_id != "okx-spot-demo-paper-1"
            or market_data_target_id != "okx-spot-demo-market-1"
        ):
            raise AdapterProfileError(
                "broker_profile_configuration_invalid",
                "CCXT Crypto target IDs must match the reviewed Phase 4 identities",
            )
        perpetual_prefix = f"{prefix}PERPETUAL_"
        perpetual_symbols = tuple(
            item.strip().upper()
            for item in str(
                source.get(f"{perpetual_prefix}ALLOWED_SYMBOLS")
                or "BTC/USDT:USDT,ETH/USDT:USDT"
            ).split(",")
            if item.strip()
        )
        if not perpetual_symbols or set(perpetual_symbols) - {
            "BTC/USDT:USDT",
            "ETH/USDT:USDT",
        }:
            raise AdapterProfileError(
                "broker_profile_configuration_invalid",
                f"{perpetual_prefix}ALLOWED_SYMBOLS is outside the Phase 5 allowlist",
            )
        position_mode = str(
            source.get(f"{perpetual_prefix}POSITION_MODE") or "ONE_WAY"
        ).strip().upper()
        margin_mode = str(
            source.get(f"{perpetual_prefix}MARGIN_MODE") or "ISOLATED"
        ).strip().upper()
        fixed_leverage = _strict_int(
            source.get(f"{perpetual_prefix}FIXED_LEVERAGE"),
            name=f"{perpetual_prefix}FIXED_LEVERAGE",
            default=2,
            minimum=1,
            maximum=2,
        )
        if position_mode != "ONE_WAY" or margin_mode != "ISOLATED" or fixed_leverage != 2:
            raise AdapterProfileError(
                "broker_profile_configuration_invalid",
                "CCXT Crypto perpetual context requires ONE_WAY, ISOLATED, fixed 2x",
            )
        perpetual_execution_target_id = str(
            source.get(f"{perpetual_prefix}EXECUTION_TARGET_ID")
            or "okx-perpetual-demo-paper-1"
        ).strip()
        perpetual_market_data_target_id = str(
            source.get(f"{perpetual_prefix}MARKET_DATA_TARGET_ID")
            or "okx-perpetual-demo-market-1"
        ).strip()
        if (
            perpetual_execution_target_id != "okx-perpetual-demo-paper-1"
            or perpetual_market_data_target_id != "okx-perpetual-demo-market-1"
        ):
            raise AdapterProfileError(
                "broker_profile_configuration_invalid",
                "CCXT Crypto perpetual target IDs must match the Phase 5 identities",
            )
        return {
            "exchange_id": exchange_id,
            "sandbox": sandbox,
            "live": live,
            "api_key": api_key,
            "secret": secret,
            "passphrase": passphrase,
            "allowed_symbols": allowed_symbols,
            "execution_target_id": execution_target_id,
            "market_data_target_id": market_data_target_id,
            "perpetual_enabled": True,
            "perpetual_allowed_symbols": perpetual_symbols,
            "perpetual_execution_target_id": perpetual_execution_target_id,
            "perpetual_market_data_target_id": perpetual_market_data_target_id,
            "perpetual_position_mode": position_mode,
            "perpetual_margin_mode": margin_mode,
            "perpetual_fixed_leverage": fixed_leverage,
            "rest_max_concurrency": _strict_int(
                source.get(f"{prefix}REST_MAX_CONCURRENCY"),
                name=f"{prefix}REST_MAX_CONCURRENCY",
                default=4,
                minimum=1,
                maximum=4,
            ),
            "request_timeout_ms": _strict_int(
                source.get(f"{prefix}REQUEST_TIMEOUT_MS"),
                name=f"{prefix}REQUEST_TIMEOUT_MS",
                default=30000,
                minimum=5000,
                maximum=60000,
            ),
            "reconcile_interval_seconds": _strict_int(
                source.get(f"{prefix}RECONCILE_INTERVAL_SECONDS"),
                name=f"{prefix}RECONCILE_INTERVAL_SECONDS",
                default=60,
                minimum=15,
                maximum=3600,
            ),
            "full_reconcile_interval_seconds": _strict_int(
                source.get(f"{prefix}FULL_RECONCILE_INTERVAL_SECONDS"),
                name=f"{prefix}FULL_RECONCILE_INTERVAL_SECONDS",
                default=900,
                minimum=60,
                maximum=86400,
            ),
            "clock_skew_block_ms": _strict_int(
                source.get(f"{prefix}CLOCK_SKEW_BLOCK_MS"),
                name=f"{prefix}CLOCK_SKEW_BLOCK_MS",
                default=1000,
                minimum=250,
                maximum=5000,
            ),
            "minimum_notional": _strict_float(
                source.get(f"{prefix}MINIMUM_NOTIONAL"),
                name=f"{prefix}MINIMUM_NOTIONAL",
                default=5.0,
                minimum=0.01,
                maximum=1000.0,
            ),
        }

    if profile_id == "projectx_topstep":
        prefix = "BROKER_RUNNER_PROJECTX_"
        execution_mode = str(source.get(f"{prefix}EXECUTION_MODE") or "dry_run").strip().lower()
        if execution_mode not in {"dry_run", "read_only", "provider_api"}:
            raise AdapterProfileError(
                "broker_profile_configuration_invalid",
                f"{prefix}EXECUTION_MODE must be dry_run, read_only, or provider_api",
            )
        market_data_mode = str(
            source.get(f"{prefix}MARKET_DATA_MODE")
            or ("local" if execution_mode == "dry_run" else "provider_read_only")
        ).strip().lower()
        if market_data_mode not in {"local", "provider_read_only"}:
            raise AdapterProfileError(
                "broker_profile_configuration_invalid",
                f"{prefix}MARKET_DATA_MODE must be local or provider_read_only",
            )
        if execution_mode == "read_only" and market_data_mode != "provider_read_only":
            raise AdapterProfileError(
                "broker_profile_configuration_invalid",
                "read_only requires provider_read_only market data",
            )
        allowed_roots = tuple(
            item.strip().upper()
            for item in str(
                source.get(f"{prefix}ALLOWED_ROOTS")
                or (
                    ",".join(TOPSTEP_SUPPORTED_FUTURE_ROOTS)
                    if execution_mode == "dry_run" and market_data_mode == "local"
                    else "MNQ"
                )
            ).split(",")
            if item.strip()
        )
        unsupported_roots = sorted(set(allowed_roots) - set(TOPSTEP_SUPPORTED_FUTURE_ROOTS))
        if not allowed_roots or unsupported_roots:
            raise AdapterProfileError(
                "broker_profile_configuration_invalid",
                f"{prefix}ALLOWED_ROOTS contains unsupported roots: {unsupported_roots or ['<empty>']}",
            )
        settings: dict[str, object] = {
            "execution_mode": execution_mode,
            "market_data_mode": market_data_mode,
            "account": str(source.get(f"{prefix}ACCOUNT") or "TOPSTEP-DRYRUN-50K").strip(),
            "currency": "USD",
            "initial_cash": _strict_float(
                source.get(f"{prefix}INITIAL_CASH"),
                name=f"{prefix}INITIAL_CASH",
                default=50_000.0,
                minimum=1.0,
            ),
            "fee_profile_id": "fee_profile.topstepx_index_futures.2026_08_02",
            "allowed_roots": allowed_roots,
            "state_path": str(
                source.get(f"{prefix}DRY_RUN_STATE_PATH")
                or "logs/projectx_topstep/dry_run_state.json"
            ).strip(),
            "slippage_bps": _strict_float(
                source.get(f"{prefix}SLIPPAGE_BPS"),
                name=f"{prefix}SLIPPAGE_BPS",
                default=0.0,
                minimum=0.0,
            ),
            "seed": _strict_int(
                source.get(f"{prefix}SEED"),
                name=f"{prefix}SEED",
                default=20260721,
            ),
        }
        if not settings["account"]:
            raise AdapterProfileError(
                "broker_profile_configuration_invalid",
                f"{prefix}ACCOUNT cannot be empty",
            )
        if execution_mode != "dry_run" or market_data_mode == "provider_read_only":
            explicit_account = str(source.get(f"{prefix}ACCOUNT") or "").strip()
            api_base_url = str(source.get(f"{prefix}API_BASE_URL") or "").strip()
            username = str(source.get(f"{prefix}USERNAME") or "").strip()
            api_key = str(source.get(f"{prefix}API_KEY") or "").strip()
            account_required = execution_mode != "dry_run"
            if (account_required and not explicit_account) or not api_base_url or not username or not api_key:
                raise AdapterProfileError(
                    "broker_profile_configuration_invalid",
                    f"ProjectX provider market data requires API base URL, username and API key; account is additionally required for {execution_mode}",
                )
            settings.update(
                {
                    "account": explicit_account if account_required else settings["account"],
                    "api_base_url": api_base_url,
                    "rtc_base_url": str(
                        source.get(f"{prefix}RTC_BASE_URL") or "https://rtc.topstepx.com"
                    ).strip(),
                    "username": username,
                    "api_key": api_key,
                    "active_contract_id": str(
                        source.get(f"{prefix}ACTIVE_CONTRACT_ID") or ""
                    ).strip(),
                    "live": parse_strict_bool(
                        source.get(f"{prefix}LIVE"),
                        name=f"{prefix}LIVE",
                        default=False,
                    ),
                    "request_timeout_seconds": _strict_float(
                        source.get(f"{prefix}REQUEST_TIMEOUT_SECONDS"),
                        name=f"{prefix}REQUEST_TIMEOUT_SECONDS",
                        default=15.0,
                        minimum=1.0,
                        maximum=60.0,
                    ),
                    "reconcile_interval_seconds": _strict_int(
                        source.get(f"{prefix}RECONCILE_INTERVAL_SECONDS"),
                        name=f"{prefix}RECONCILE_INTERVAL_SECONDS",
                        default=60,
                        minimum=5,
                        maximum=3600,
                    ),
                    "full_reconcile_interval_seconds": _strict_int(
                        source.get(f"{prefix}FULL_RECONCILE_INTERVAL_SECONDS"),
                        name=f"{prefix}FULL_RECONCILE_INTERVAL_SECONDS",
                        default=900,
                        minimum=60,
                        maximum=86400,
                    ),
                }
            )
        if execution_mode == "provider_api":
            from ati_shared_sdk.common.execution_templates import RISK_TOPSTEP_50K

            activation_enabled = parse_strict_bool(
                source.get(f"{prefix}PROVIDER_API_ACTIVATION_ENABLED"),
                name=f"{prefix}PROVIDER_API_ACTIVATION_ENABLED",
                default=False,
            )
            local_attested = parse_strict_bool(
                source.get(f"{prefix}LOCAL_PERSONAL_DEVICE_ATTESTED"),
                name=f"{prefix}LOCAL_PERSONAL_DEVICE_ATTESTED",
                default=False,
            )
            remote_execution = parse_strict_bool(
                source.get(f"{prefix}REMOTE_EXECUTION"),
                name=f"{prefix}REMOTE_EXECUTION",
                default=False,
            )
            device_id = str(source.get(f"{prefix}LOCAL_DEVICE_ID") or "").strip()
            contract_id = str(settings.get("active_contract_id") or "").strip()
            template_hash = str(source.get(f"{prefix}TEMPLATE_HASH") or "").strip()
            equity_floor = _strict_float(
                source.get(f"{prefix}PROVIDER_EQUITY_FLOOR"),
                name=f"{prefix}PROVIDER_EQUITY_FLOOR",
                default=0.0,
                minimum=0.0,
            )
            if (
                not activation_enabled
                or not local_attested
                or remote_execution
                or not device_id
                or not contract_id
                or template_hash != RISK_TOPSTEP_50K.template_hash
                or equity_floor <= 0
            ):
                raise AdapterProfileError(
                    "broker_profile_configuration_invalid",
                    "provider_api requires explicit activation, local-device attestation, active contract, current template hash and equity floor",
                )
            settings.update(
                {
                    "provider_api_activation_enabled": True,
                    "local_personal_device_attested": True,
                    "local_device_id": device_id,
                    "confirmed_account": settings["account"],
                    "template_hash": template_hash,
                    "provider_equity_floor": equity_floor,
                    "provider_risk_state_path": str(
                        source.get(f"{prefix}PROVIDER_RISK_STATE_PATH")
                        or "logs/projectx_topstep/provider_risk_state.json"
                    ).strip(),
                    "provider_pending_state_path": str(
                        source.get(f"{prefix}PROVIDER_PENDING_STATE_PATH")
                        or "logs/projectx_topstep/provider_pending_intents.json"
                    ).strip(),
                }
            )
        return settings

    prefix = f"BROKER_RUNNER_{profile_id.upper()}_"
    return {
        key.removeprefix("BROKER_RUNNER_").lower(): value
        for key, value in source.items()
        if key.startswith(prefix)
    }


def _strict_int(
    value: str | None,
    *,
    name: str,
    default: int,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    if value is None or str(value).strip() == "":
        parsed = default
    else:
        try:
            parsed = int(str(value).strip())
        except ValueError as exc:
            raise AdapterProfileError(
                "broker_profile_configuration_invalid",
                f"{name} must be an integer",
            ) from exc
    if minimum is not None and parsed < minimum:
        raise AdapterProfileError("broker_profile_configuration_invalid", f"{name} is too small")
    if maximum is not None and parsed > maximum:
        raise AdapterProfileError("broker_profile_configuration_invalid", f"{name} is too large")
    return parsed


def _strict_float(
    value: str | None,
    *,
    name: str,
    default: float,
    minimum: float | None = None,
    maximum: float | None = None,
) -> float:
    if value is None or str(value).strip() == "":
        parsed = default
    else:
        try:
            parsed = float(str(value).strip())
        except ValueError as exc:
            raise AdapterProfileError(
                "broker_profile_configuration_invalid",
                f"{name} must be numeric",
            ) from exc
    if minimum is not None and parsed < minimum:
        raise AdapterProfileError("broker_profile_configuration_invalid", f"{name} is too small")
    if maximum is not None and parsed > maximum:
        raise AdapterProfileError("broker_profile_configuration_invalid", f"{name} is too large")
    return parsed
