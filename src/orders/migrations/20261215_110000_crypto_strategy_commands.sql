ALTER TABLE orders
    ADD COLUMN IF NOT EXISTS crypto_strategy_command_id VARCHAR(191)
        GENERATED ALWAYS AS (
            CASE WHEN JSON_EXTRACT(raw_payload, '$.metadata.cryptoStrategyMarket') IS NOT NULL
                 THEN command_id ELSE NULL END
        ) PERSISTENT,
    ADD UNIQUE KEY IF NOT EXISTS uq_orders_crypto_strategy_command (crypto_strategy_command_id);
