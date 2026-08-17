-- Phase 5 expand-only migration. Applying this file requires the separate
-- schema gate approval documented in phase-5-runbook.md.

ALTER TABLE orders
    ADD COLUMN IF NOT EXISTS execution_policy_id VARCHAR(191) NULL AFTER execution_target_id,
    ADD COLUMN IF NOT EXISTS reduce_only TINYINT(1) NOT NULL DEFAULT 0 AFTER execution_policy_id,
    ADD COLUMN IF NOT EXISTS margin_mode VARCHAR(32) NULL AFTER reduce_only,
    ADD COLUMN IF NOT EXISTS leverage_decimal DECIMAL(38,18) NULL AFTER margin_mode;

CREATE TABLE IF NOT EXISTS funding_ledger (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    funding_entry_id VARCHAR(191) NOT NULL,
    broker_ledger_id VARCHAR(191) NOT NULL,
    account_id VARCHAR(191) NOT NULL,
    execution_target_id VARCHAR(191) NOT NULL,
    instrument_id VARCHAR(191) NOT NULL,
    position_group_id VARCHAR(191) NULL,
    signed_contracts_decimal DECIMAL(38,18) NOT NULL,
    mark_notional_decimal DECIMAL(38,18) NOT NULL,
    funding_rate_decimal DECIMAL(38,18) NOT NULL,
    amount_decimal DECIMAL(38,18) NOT NULL,
    currency VARCHAR(16) NOT NULL,
    source VARCHAR(32) NOT NULL,
    event_time DATETIME(3) NOT NULL,
    available_at DATETIME(3) NOT NULL,
    reconciled_at DATETIME(3) NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT uq_funding_ledger_target_broker
        UNIQUE KEY (execution_target_id, broker_ledger_id),
    KEY idx_funding_ledger_account_instrument_event
        (account_id, instrument_id, event_time)
);
