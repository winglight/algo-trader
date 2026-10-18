-- Reviewed additive migration for the spec-owned exit admission path only.
-- Apply explicitly during an authorized maintenance window. Never auto-run at startup.
-- Legacy orders keep NULL keys and their existing execution behavior.
ALTER TABLE orders
    ADD COLUMN spec_exit_key CHAR(64) NULL,
    ADD COLUMN spec_exit_dispatch_state VARCHAR(16) NULL,
    ADD CONSTRAINT uq_orders_spec_exit_key UNIQUE KEY (spec_exit_key);
