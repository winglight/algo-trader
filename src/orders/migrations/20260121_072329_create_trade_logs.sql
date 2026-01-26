CREATE TABLE IF NOT EXISTS trade_logs (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    user_id BIGINT UNSIGNED NULL,
    account_id BIGINT UNSIGNED NULL,
    `date` DATE NOT NULL,
    `type` VARCHAR(16) NOT NULL,
    trades_count INT NULL,
    overall_feeling TEXT NULL,
    fact_record TEXT NULL,
    learning_points TEXT NULL,
    improvement_direction TEXT NULL,
    self_affirmation TEXT NULL,
    associated_trades JSON NULL,
    weekly_total_trades INT NULL,
    weekly_pnl_result DOUBLE NULL,
    weekly_max_win DOUBLE NULL,
    weekly_max_loss DOUBLE NULL,
    weekly_win_rate DOUBLE NULL,
    follows_daily_limit TINYINT(1) NULL,
    success_planned_trades JSON NULL,
    mistake_violated_plans JSON NULL,
    mistake_emotional_factors JSON NULL,
    next_good_habit TEXT NULL,
    next_mistake_to_avoid TEXT NULL,
    next_specific_actions TEXT NULL,
    weekly_affirmation TEXT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
);

CREATE INDEX idx_trade_logs_date_type ON trade_logs (`date`, `type`);
CREATE INDEX idx_trade_logs_user_id ON trade_logs (user_id);
CREATE INDEX idx_trade_logs_account_id ON trade_logs (account_id);

DELIMITER //
CREATE PROCEDURE add_trade_logs_foreign_keys()
BEGIN
    IF EXISTS (
        SELECT 1
        FROM INFORMATION_SCHEMA.TABLES
        WHERE TABLE_SCHEMA = DATABASE()
          AND TABLE_NAME = 'users'
    ) THEN
        IF NOT EXISTS (
            SELECT 1
            FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS
            WHERE TABLE_SCHEMA = DATABASE()
              AND TABLE_NAME = 'trade_logs'
              AND CONSTRAINT_NAME = 'fk_trade_logs_user'
        ) THEN
            ALTER TABLE trade_logs
                ADD CONSTRAINT fk_trade_logs_user FOREIGN KEY (user_id)
                    REFERENCES users(id)
                    ON DELETE SET NULL
                    ON UPDATE CASCADE;
        END IF;
    END IF;

    IF EXISTS (
        SELECT 1
        FROM INFORMATION_SCHEMA.TABLES
        WHERE TABLE_SCHEMA = DATABASE()
          AND TABLE_NAME = 'accounts'
    ) THEN
        IF NOT EXISTS (
            SELECT 1
            FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS
            WHERE TABLE_SCHEMA = DATABASE()
              AND TABLE_NAME = 'trade_logs'
              AND CONSTRAINT_NAME = 'fk_trade_logs_account'
        ) THEN
            ALTER TABLE trade_logs
                ADD CONSTRAINT fk_trade_logs_account FOREIGN KEY (account_id)
                    REFERENCES accounts(id)
                    ON DELETE SET NULL
                    ON UPDATE CASCADE;
        END IF;
    END IF;
END//
DELIMITER ;

CALL add_trade_logs_foreign_keys();
DROP PROCEDURE add_trade_logs_foreign_keys;
