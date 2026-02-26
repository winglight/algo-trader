-- Backtest isolated schema initialisation
-- This script assumes the live schema (default: algo_trader) has already been initialised.
--
-- Usage example:
--   mysql -h <host> -P <port> -u <user> -p < /app/public/mariadb_backtest_init.sql

CREATE DATABASE IF NOT EXISTS algo_trader_backtest CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

-- Reuse strategy-related table structures from live schema.
CREATE TABLE IF NOT EXISTS algo_trader_backtest.strategies LIKE algo_trader.strategies;
CREATE TABLE IF NOT EXISTS algo_trader_backtest.strategy_risk_settings LIKE algo_trader.strategy_risk_settings;

-- Backtest runtime and report tables.
CREATE TABLE IF NOT EXISTS algo_trader_backtest.backtest_runs (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    run_id VARCHAR(64) NOT NULL UNIQUE,
    strategy_id BIGINT NULL,
    strategy_name VARCHAR(255) NULL,
    symbol VARCHAR(32) NULL,
    timeframe VARCHAR(32) NULL,
    started_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at TIMESTAMP NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'running',
    config_json JSON NULL,
    report_json JSON NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    INDEX idx_backtest_runs_strategy (strategy_id),
    INDEX idx_backtest_runs_status (status),
    INDEX idx_backtest_runs_started_at (started_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS algo_trader_backtest.backtest_run_events (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    run_id VARCHAR(64) NOT NULL,
    event_time TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    stage VARCHAR(64) NOT NULL,
    event_name VARCHAR(128) NOT NULL,
    level VARCHAR(16) NOT NULL DEFAULT 'info',
    payload JSON NULL,
    INDEX idx_backtest_run_events_run (run_id),
    INDEX idx_backtest_run_events_time (event_time)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS algo_trader_backtest.backtest_orders (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    run_id VARCHAR(64) NULL,
    order_id VARCHAR(64) NULL,
    symbol VARCHAR(32) NOT NULL,
    side VARCHAR(16) NOT NULL,
    quantity DECIMAL(18,6) NOT NULL,
    order_type VARCHAR(16) NOT NULL,
    status VARCHAR(32) NOT NULL,
    avg_fill_price DECIMAL(18,6) NULL,
    filled_quantity DECIMAL(18,6) NOT NULL DEFAULT 0,
    strategy_name VARCHAR(255) NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    INDEX idx_backtest_orders_run (run_id),
    INDEX idx_backtest_orders_symbol (symbol),
    INDEX idx_backtest_orders_created_at (created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS algo_trader_backtest.backtest_fills (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    run_id VARCHAR(64) NULL,
    backtest_order_id BIGINT NULL,
    symbol VARCHAR(32) NOT NULL,
    side VARCHAR(16) NOT NULL,
    quantity DECIMAL(18,6) NOT NULL,
    fill_price DECIMAL(18,6) NOT NULL,
    fill_time TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_backtest_fills_run (run_id),
    INDEX idx_backtest_fills_order (backtest_order_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS algo_trader_backtest.backtest_reports (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    run_id VARCHAR(64) NOT NULL UNIQUE,
    report_json JSON NOT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_backtest_reports_created_at (created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
