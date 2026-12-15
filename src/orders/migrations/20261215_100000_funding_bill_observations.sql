ALTER TABLE funding_ledger
    MODIFY COLUMN signed_contracts_decimal DECIMAL(38,18) NULL,
    MODIFY COLUMN mark_notional_decimal DECIMAL(38,18) NULL,
    MODIFY COLUMN funding_rate_decimal DECIMAL(38,18) NULL;
