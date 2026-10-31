-- Serialize fee-review business commands independently of historical ledger keys.
-- Existing immutable receipts remain unchanged and are checked on first replay.
CREATE TABLE IF NOT EXISTS option_fee_review_command (
    command_id VARCHAR(128) COLLATE utf8mb4_bin PRIMARY KEY,
    request_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

ALTER TABLE option_account_fee_review ADD INDEX IF NOT EXISTS idx_option_fee_review_command (command_id);
