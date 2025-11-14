-- Add metrics_owner_id column to orders and backfill from raw_payload metadata.
ALTER TABLE orders ADD COLUMN metrics_owner_id VARCHAR(191) NULL;

UPDATE orders
SET metrics_owner_id = NULLIF(
        RTRIM(LTRIM(REPLACE(JSON_EXTRACT(raw_payload, '$.metrics_owner_id'), '"', ''))),
        ''
    )
WHERE metrics_owner_id IS NULL
  AND raw_payload IS NOT NULL
  AND JSON_EXTRACT(raw_payload, '$.metrics_owner_id') IS NOT NULL;

UPDATE orders
SET metrics_owner_id = NULLIF(
        RTRIM(LTRIM(REPLACE(JSON_EXTRACT(raw_payload, '$.metadata.metrics_owner_id'), '"', ''))),
        ''
    )
WHERE metrics_owner_id IS NULL
  AND raw_payload IS NOT NULL
  AND JSON_EXTRACT(raw_payload, '$.metadata.metrics_owner_id') IS NOT NULL;

CREATE INDEX idx_orders_metrics_owner ON orders (metrics_owner_id);
