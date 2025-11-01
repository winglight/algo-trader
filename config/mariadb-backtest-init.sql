-- MariaDB initialization for backtest analytics
CREATE DATABASE IF NOT EXISTS backtest CHARACTER SET = utf8mb4 COLLATE = utf8mb4_unicode_ci;
CREATE USER IF NOT EXISTS 'backtest'@'%' IDENTIFIED BY 'backtest';
GRANT ALL PRIVILEGES ON backtest.* TO 'backtest'@'%';
FLUSH PRIVILEGES;

USE backtest;

CREATE TABLE IF NOT EXISTS backtest_runs (
    id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    scenario_id VARCHAR(64) NOT NULL,
    run_id VARCHAR(64) NOT NULL,
    status VARCHAR(32) NOT NULL,
    started_at DATETIME NOT NULL,
    completed_at DATETIME NULL,
    initial_cash DECIMAL(20,4) NOT NULL,
    final_equity DECIMAL(20,4) NULL,
    report_path VARCHAR(255) NULL,
    metadata JSON NULL,
    INDEX idx_runs_scenario (scenario_id),
    UNIQUE KEY uq_runs (run_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS backtest_orders (
    id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    run_id VARCHAR(64) NOT NULL,
    filled_at DATETIME NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    side ENUM('BUY','SELL') NOT NULL,
    quantity DECIMAL(20,6) NOT NULL,
    price DECIMAL(20,6) NOT NULL,
    fees DECIMAL(20,6) DEFAULT 0,
    INDEX idx_orders_run (run_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS backtest_positions (
    id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    run_id VARCHAR(64) NOT NULL,
    snapshot_at DATETIME NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    quantity DECIMAL(20,6) NOT NULL,
    market_value DECIMAL(20,6) NOT NULL,
    INDEX idx_positions_run (run_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS backtest_performance (
    id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    run_id VARCHAR(64) NOT NULL,
    metric VARCHAR(64) NOT NULL,
    period VARCHAR(32) NOT NULL,
    value DECIMAL(32,12) NOT NULL,
    INDEX idx_performance_run_metric (run_id, metric)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
