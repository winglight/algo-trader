-- Ensure risk_rules table includes stop-loss/take-profit price fields and offsets.
ALTER TABLE risk_rules ADD COLUMN IF NOT EXISTS stop_loss_offset DOUBLE NULL;
ALTER TABLE risk_rules ADD COLUMN IF NOT EXISTS take_profit_offset DOUBLE NULL;
ALTER TABLE risk_rules ADD COLUMN IF NOT EXISTS stop_loss_price DOUBLE NULL;
ALTER TABLE risk_rules ADD COLUMN IF NOT EXISTS take_profit_price DOUBLE NULL;
ALTER TABLE risk_rules ADD COLUMN IF NOT EXISTS max_loss_percent DOUBLE NULL;
ALTER TABLE risk_rules ADD COLUMN IF NOT EXISTS max_time_span INT NULL;
ALTER TABLE risk_rules ADD COLUMN IF NOT EXISTS trailing_stop JSON NULL;
ALTER TABLE risk_rules ADD COLUMN IF NOT EXISTS auto_trailing TINYINT(1) NOT NULL DEFAULT 0;
ALTER TABLE risk_rules ADD COLUMN IF NOT EXISTS atr_params JSON NULL;
ALTER TABLE risk_rules ADD COLUMN IF NOT EXISTS rule_type VARCHAR(64) NOT NULL DEFAULT 'fixed';
ALTER TABLE risk_rules ADD COLUMN IF NOT EXISTS notes TEXT NULL;
