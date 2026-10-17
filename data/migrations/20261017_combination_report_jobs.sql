-- Durable isolated report jobs. Apply only through the authorized deployment flow.
CREATE TABLE IF NOT EXISTS report_combination_jobs (
    job_id VARCHAR(64) PRIMARY KEY, combo_id VARCHAR(64) NOT NULL,
    session_date DATE NOT NULL, snapshot_hash VARCHAR(64) NOT NULL,
    input_hash VARCHAR(64) NOT NULL, input_json LONGTEXT NOT NULL,
    generation BIGINT NOT NULL,
    request_id VARCHAR(64) NULL,
    state VARCHAR(40) NOT NULL, attempt INT NOT NULL DEFAULT 0,
    lease_token VARCHAR(64) NULL, lease_until DATETIME(6) NULL,
    next_retry_at DATETIME(6) NULL, reason VARCHAR(191) NULL,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    UNIQUE KEY uq_report_day_generation(combo_id, session_date, generation),
    UNIQUE KEY uq_report_manual_request(combo_id,request_id),
    KEY ix_report_jobs_due(state, next_retry_at, lease_until)
);

CREATE TABLE IF NOT EXISTS report_combination_job_heads (
    combo_id VARCHAR(64) NOT NULL, session_date DATE NOT NULL,
    desired_job_id VARCHAR(64) NOT NULL, generation BIGINT NOT NULL,
    PRIMARY KEY(combo_id,session_date)
);

CREATE TABLE IF NOT EXISTS report_combination_day_results (
    job_id VARCHAR(64) PRIMARY KEY, combo_id VARCHAR(64) NOT NULL,
    session_date DATE NOT NULL, revision BIGINT NOT NULL,
    input_hash VARCHAR(64) NOT NULL, state VARCHAR(40) NOT NULL,
    net_pnl DECIMAL(28,10) NOT NULL, trade_count INT NOT NULL,
    gross_pnl DECIMAL(28,10) NOT NULL, fees DECIMAL(28,10) NOT NULL,
    price_view VARCHAR(64) NULL,
    evidence_json LONGTEXT NOT NULL,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    UNIQUE KEY uq_report_day_revision(combo_id, session_date, revision)
);
