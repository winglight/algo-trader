-- MariaDB initialization for backtest analytics
CREATE DATABASE IF NOT EXISTS backtest CHARACTER SET = utf8mb4 COLLATE = utf8mb4_unicode_ci;
CREATE USER IF NOT EXISTS 'backtest'@'%' IDENTIFIED BY 'backtest';
GRANT ALL PRIVILEGES ON backtest.* TO 'backtest'@'%';
FLUSH PRIVILEGES;

USE backtest;

CREATE TABLE IF NOT EXISTS runs (
    run_id VARCHAR(64) NOT NULL,
    status VARCHAR(32) NOT NULL,
    strategy_id VARCHAR(128) NOT NULL,
    strategy_version VARCHAR(64) NULL,
    created_at VARCHAR(32) NOT NULL,
    updated_at VARCHAR(32) NOT NULL,
    PRIMARY KEY (run_id),
    INDEX idx_runs_created_at (created_at),
    INDEX idx_runs_strategy (strategy_id, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS run_configs (
    run_id VARCHAR(64) NOT NULL,
    payload JSON NOT NULL,
    created_at VARCHAR(32) NOT NULL,
    updated_at VARCHAR(32) NOT NULL,
    PRIMARY KEY (run_id),
    CONSTRAINT fk_run_configs_runs
        FOREIGN KEY (run_id) REFERENCES runs(run_id)
        ON DELETE CASCADE ON UPDATE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS fills (
    id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    run_id VARCHAR(64) NOT NULL,
    order_id VARCHAR(64) NULL,
    symbol VARCHAR(64) NOT NULL,
    side VARCHAR(8) NOT NULL,
    quantity DECIMAL(24,10) NOT NULL,
    price DECIMAL(24,10) NOT NULL,
    fee DECIMAL(24,10) NOT NULL DEFAULT 0,
    slippage DECIMAL(24,10) NOT NULL DEFAULT 0,
    timestamp VARCHAR(32) NOT NULL,
    INDEX idx_fills_run_timestamp (run_id, timestamp),
    INDEX idx_fills_run_order (run_id, order_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS strategy_runs (
    run_id VARCHAR(64) NOT NULL,
    strategy_id VARCHAR(128) NOT NULL,
    mode VARCHAR(32) NOT NULL,
    status VARCHAR(32) NOT NULL,
    parameters JSON NOT NULL,
    error TEXT NULL,
    created_at VARCHAR(32) NOT NULL,
    updated_at VARCHAR(32) NOT NULL,
    completed_at VARCHAR(32) NULL,
    PRIMARY KEY (run_id),
    INDEX idx_strategy_runs_strategy (strategy_id, created_at),
    INDEX idx_strategy_runs_status (status, updated_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Schema initialization for the strategy service tables.
--
-- This script provisions the strategy-centric tables so that the
-- strategy service can operate in an isolated MariaDB schema that is
-- shared with the backtest service.

CREATE TABLE IF NOT EXISTS strategies (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    strategy_type VARCHAR(191) NOT NULL,
    strategy_origin VARCHAR(32) NOT NULL DEFAULT 'internal',
    title VARCHAR(191) NOT NULL,
    description TEXT NULL,
    file_path TEXT NULL,
    enabled TINYINT(1) NOT NULL DEFAULT 1,
    parameters JSON NULL,
    schedule JSON NULL,
    screener_profile JSON NULL,
    screener_schedule JSON NULL,
    primary_symbol VARCHAR(191) NULL,
    data_source VARCHAR(191) NULL,
    trigger_count INT NOT NULL DEFAULT 0,
    last_triggered_at DATETIME NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
);

CREATE INDEX idx_strategies_enabled ON strategies (enabled);
CREATE INDEX idx_strategies_updated_at ON strategies (updated_at);

CREATE TABLE IF NOT EXISTS screener_results (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    strategy_ref_id BIGINT UNSIGNED NOT NULL,
    run_id VARCHAR(64) NOT NULL,
    run_at DATETIME NOT NULL,
    trading_date DATE NOT NULL,
    screener_profile JSON NULL,
    screener_schedule JSON NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT fk_screener_results_strategy FOREIGN KEY (strategy_ref_id) REFERENCES strategies (id)
);

CREATE INDEX idx_screener_results_strategy ON screener_results (strategy_ref_id, run_at);

CREATE TABLE IF NOT EXISTS screener_result_symbols (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    result_ref_id BIGINT UNSIGNED NOT NULL,
    symbol VARCHAR(191) NOT NULL,
    rank INT NULL,
    metadata JSON NULL,
    open_price DOUBLE NULL,
    close_price DOUBLE NULL,
    return_rate DOUBLE NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT fk_screener_symbols_result FOREIGN KEY (result_ref_id) REFERENCES screener_results (id)
);

CREATE INDEX idx_screener_result_symbols_result ON screener_result_symbols (result_ref_id, rank);

CREATE TABLE IF NOT EXISTS strategy_risk_settings (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    strategy_ref_id BIGINT UNSIGNED NOT NULL,
    max_position INT NULL,
    forbid_pyramiding TINYINT(1) NOT NULL DEFAULT 0,
    loss_threshold DOUBLE NULL,
    loss_duration_minutes INT NULL,
    notify_on_breach TINYINT(1) NOT NULL DEFAULT 1,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT uq_strategy_risk_settings_strategy_ref_id UNIQUE KEY (strategy_ref_id),
    CONSTRAINT fk_strategy_risk_settings_strategy FOREIGN KEY (strategy_ref_id) REFERENCES strategies (id)
);
