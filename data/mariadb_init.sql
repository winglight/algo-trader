-- Schema initialization for the algo-trader services.
--
-- This script provisions the MariaDB tables required by the
-- order management, configuration, and optimizer components.

CREATE TABLE IF NOT EXISTS config (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    config_key VARCHAR(191) NOT NULL,
    config_value LONGTEXT NULL,
    description TEXT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT uq_config_config_key UNIQUE KEY (config_key)
);

CREATE TABLE IF NOT EXISTS agents_chat_sessions (
    session_id VARCHAR(64) NOT NULL PRIMARY KEY,
    agent_id VARCHAR(128) NOT NULL,
    title VARCHAR(255) NOT NULL,
    state VARCHAR(64) NOT NULL,
    messages_json LONGTEXT NOT NULL,
    artifacts_json LONGTEXT NOT NULL,
    context_json LONGTEXT NOT NULL,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
    KEY idx_agents_chat_sessions_updated_at (updated_at),
    KEY idx_agents_chat_sessions_agent_id (agent_id)
);

CREATE TABLE IF NOT EXISTS agents_action_runs (
    run_id VARCHAR(64) NOT NULL PRIMARY KEY,
    session_id VARCHAR(64) NOT NULL,
    agent_id VARCHAR(128) NOT NULL,
    action_id VARCHAR(128) NOT NULL,
    status VARCHAR(32) NOT NULL,
    progress INT NOT NULL DEFAULT 0,
    steps_json LONGTEXT NOT NULL,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
    started_at DATETIME(6) NULL,
    finished_at DATETIME(6) NULL,
    estimated_duration_ms INT NULL,
    error_text TEXT NULL,
    KEY idx_agents_action_runs_session_id (session_id),
    KEY idx_agents_action_runs_updated_at (updated_at)
);

CREATE TABLE IF NOT EXISTS agents_run_events (
    event_id VARCHAR(64) NOT NULL PRIMARY KEY,
    run_id VARCHAR(64) NOT NULL,
    kind VARCHAR(128) NOT NULL,
    message_text TEXT NOT NULL,
    payload_json LONGTEXT NOT NULL,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    KEY idx_agents_run_events_run_id (run_id),
    KEY idx_agents_run_events_created_at (created_at)
);

CREATE TABLE IF NOT EXISTS studio_workflow_definitions (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    workflow_id VARCHAR(191) NOT NULL,
    name VARCHAR(255) NOT NULL,
    category VARCHAR(64) NOT NULL DEFAULT 'general',
    description TEXT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'draft',
    entry_workflow TINYINT(1) NOT NULL DEFAULT 1,
    current_version INT NOT NULL DEFAULT 1,
    source_workspace_id VARCHAR(191) NULL,
    workflow_json LONGTEXT NOT NULL,
    storage_mode VARCHAR(32) NOT NULL DEFAULT 'plaintext',
    encryption_policy_id VARCHAR(191) NULL,
    encrypted_workflow_ref TEXT NULL,
    workflow_ciphertext_hash VARCHAR(128) NULL,
    plaintext_workflow_hash VARCHAR(128) NULL,
    layout_json LONGTEXT NULL,
    settings_json LONGTEXT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    created_by VARCHAR(191) NULL,
    updated_by VARCHAR(191) NULL,
    CONSTRAINT uq_studio_workflow_definitions_workflow_id UNIQUE KEY (workflow_id)
);

CREATE TABLE IF NOT EXISTS studio_workflow_versions (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    workflow_id VARCHAR(191) NOT NULL,
    version INT NOT NULL,
    parent_version INT NULL,
    workflow_json LONGTEXT NOT NULL,
    storage_mode VARCHAR(32) NOT NULL DEFAULT 'plaintext',
    encryption_policy_id VARCHAR(191) NULL,
    encrypted_workflow_ref TEXT NULL,
    workflow_ciphertext_hash VARCHAR(128) NULL,
    plaintext_workflow_hash VARCHAR(128) NULL,
    change_note TEXT NULL,
    synced_to_preset TINYINT(1) NOT NULL DEFAULT 0,
    synced_to_preset_at DATETIME NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    created_by VARCHAR(191) NULL,
    CONSTRAINT uq_studio_workflow_versions_workflow_version UNIQUE KEY (workflow_id, version)
);


CREATE TABLE IF NOT EXISTS studio_workflow_runs (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    run_id VARCHAR(191) NOT NULL,
    workflow_id VARCHAR(191) NOT NULL,
    workflow_version INT NULL,
    status VARCHAR(32) NOT NULL,
    trigger_type VARCHAR(64) NULL,
    runtime_context_json LONGTEXT NULL,
    summary_json LONGTEXT NULL,
    output_artifact_id VARCHAR(191) NULL,
    error_text TEXT NULL,
    started_at DATETIME NOT NULL,
    finished_at DATETIME NULL,
    created_by VARCHAR(191) NULL,
    CONSTRAINT uq_studio_workflow_runs_run_id UNIQUE KEY (run_id)
);

CREATE TABLE IF NOT EXISTS studio_workflow_run_nodes (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    node_run_id VARCHAR(191) NOT NULL,
    run_id VARCHAR(191) NOT NULL,
    node_id VARCHAR(191) NOT NULL,
    node_type VARCHAR(191) NOT NULL,
    status VARCHAR(32) NOT NULL,
    attempt INT NOT NULL DEFAULT 1,
    input_preview_json LONGTEXT NULL,
    output_preview_json LONGTEXT NULL,
    input_artifact_id VARCHAR(191) NULL,
    output_artifact_id VARCHAR(191) NULL,
    metrics_json LONGTEXT NULL,
    error_text TEXT NULL,
    started_at DATETIME NULL,
    finished_at DATETIME NULL,
    CONSTRAINT uq_studio_workflow_run_nodes_node_run_id UNIQUE KEY (node_run_id)
);

CREATE TABLE IF NOT EXISTS studio_workflow_publish_bindings (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    binding_id VARCHAR(191) NOT NULL,
    workflow_id VARCHAR(191) NOT NULL,
    strategy_id VARCHAR(191) NULL,
    strategy_template VARCHAR(191) NULL,
    signal_contract_json LONGTEXT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'offline',
    published_at DATETIME NULL,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT uq_studio_workflow_publish_bindings_binding_id UNIQUE KEY (binding_id),
    CONSTRAINT uq_studio_workflow_publish_bindings_workflow_id UNIQUE KEY (workflow_id)
);

CREATE TABLE IF NOT EXISTS studio_workspace (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    workspace_id VARCHAR(191) NOT NULL,
    owner_user_id VARCHAR(191) NOT NULL,
    tenant_id VARCHAR(191) NOT NULL,
    name VARCHAR(255) NOT NULL,
    strategy_name VARCHAR(255) NOT NULL,
    selected_workflow_id VARCHAR(191) NULL,
    is_selected TINYINT(1) NOT NULL DEFAULT 0,
    workspace_json LONGTEXT NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT uq_studio_workspace_workspace_id UNIQUE KEY (workspace_id),
    KEY idx_studio_workspace_selected (is_selected),
    KEY idx_studio_workspace_updated_at (updated_at)
);


CREATE TABLE IF NOT EXISTS studio_artifacts (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    artifact_id VARCHAR(191) NOT NULL,
    run_id VARCHAR(191) NULL,
    node_id VARCHAR(191) NULL,
    artifact_type VARCHAR(64) NOT NULL,
    storage_type VARCHAR(64) NOT NULL,
    storage_path TEXT NULL,
    preview_json LONGTEXT NULL,
    metadata_json LONGTEXT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_studio_artifacts_artifact_id UNIQUE KEY (artifact_id)
);

CREATE TABLE IF NOT EXISTS studio_workflow_templates (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    template_id VARCHAR(191) NOT NULL,
    name VARCHAR(255) NOT NULL,
    category VARCHAR(64) NOT NULL DEFAULT 'general',
    description TEXT NULL,
    workflow_json LONGTEXT NOT NULL,
    parameter_schema_json LONGTEXT NULL,
    preview_image TEXT NULL,
    author_name VARCHAR(191) NULL,
    version VARCHAR(64) NOT NULL DEFAULT '1.0.0',
    installed_count INT NOT NULL DEFAULT 0,
    tags_json LONGTEXT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT uq_studio_workflow_templates_template_id UNIQUE KEY (template_id)
);

CREATE TABLE IF NOT EXISTS studio_preset (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    preset_id VARCHAR(191) NOT NULL,
    version_label VARCHAR(64) NOT NULL DEFAULT 'v1',
    revision_number INT NOT NULL,
    base_name VARCHAR(255) NULL,
    name VARCHAR(255) NOT NULL,
    category VARCHAR(64) NOT NULL DEFAULT 'general',
    description TEXT NULL,
    lifecycle_json LONGTEXT NULL,
    tags_json LONGTEXT NULL,
    parameters_json LONGTEXT NULL,
    workflow_json LONGTEXT NOT NULL,
    source VARCHAR(191) NULL,
    created_by VARCHAR(191) NULL,
    install_count INT NOT NULL DEFAULT 0,
    is_latest TINYINT(1) NOT NULL DEFAULT 0,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT uq_studio_preset_revision UNIQUE KEY (preset_id, revision_number),
    KEY idx_studio_preset_latest (preset_id, is_latest),
    KEY idx_studio_preset_updated_at (updated_at)
);

CREATE TABLE IF NOT EXISTS strategy_packages (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    package_key VARCHAR(191) NOT NULL,
    name VARCHAR(255) NOT NULL,
    description TEXT NULL,
    schema_version VARCHAR(32) NOT NULL DEFAULT 'spec.v2',
    package_type VARCHAR(64) NOT NULL DEFAULT 'STRATEGY_DEFINITION_PACKAGE',
    lifecycle_status VARCHAR(32) NOT NULL DEFAULT 'published',
    source_type VARCHAR(32) NOT NULL DEFAULT 'import',
    current_draft_version_id BIGINT UNSIGNED NULL,
    latest_published_version_id BIGINT UNSIGNED NULL,
    metadata_json LONGTEXT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT uq_strategy_packages_package_key UNIQUE KEY (package_key)
);

CREATE TABLE IF NOT EXISTS strategy_package_versions (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    package_id BIGINT UNSIGNED NOT NULL,
    version_no INT NOT NULL,
    version_label VARCHAR(64) NOT NULL,
    state VARCHAR(32) NOT NULL DEFAULT 'published',
    schema_version VARCHAR(32) NOT NULL DEFAULT 'spec.v2',
    package_manifest_json LONGTEXT NOT NULL,
    normalized_spec_json LONGTEXT NOT NULL,
    compiled_spec_json LONGTEXT NULL,
    compile_diagnostics_json LONGTEXT NULL,
    simulation_summary_json LONGTEXT NULL,
    compatibility_reports_json LONGTEXT NULL,
    release_metadata_json LONGTEXT NOT NULL,
    ui_layout_json LONGTEXT NULL,
    spec_hash CHAR(64) NOT NULL,
    compiler_version VARCHAR(64) NULL,
    import_source VARCHAR(32) NOT NULL DEFAULT 'manual_upload',
    import_bundle_hash CHAR(64) NOT NULL,
    imported_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    imported_by VARCHAR(191) NULL,
    remote_package_key VARCHAR(191) NULL,
    remote_version_label VARCHAR(64) NULL,
    remote_published_at DATETIME NULL,
    update_channel VARCHAR(64) NULL,
    installed_from_release_uri TEXT NULL,
    import_diagnostics_json LONGTEXT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT uq_strategy_package_versions_package_version UNIQUE KEY (package_id, version_no),
    CONSTRAINT uq_strategy_package_versions_package_label UNIQUE KEY (package_id, version_label)
);


CREATE TABLE IF NOT EXISTS strategy_deployments (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    package_id BIGINT UNSIGNED NOT NULL,
    version_id BIGINT UNSIGNED NOT NULL,
    runtime_profile_key VARCHAR(128) NOT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'draft',
    symbol_override VARCHAR(64) NULL,
    runtime_override_json LONGTEXT NULL,
    compatibility_snapshot_json LONGTEXT NULL,
    deployment_validation_json LONGTEXT NULL,
    started_at DATETIME NULL,
    stopped_at DATETIME NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    run_id VARCHAR(64) NULL,
    runtime_state_json LONGTEXT NULL,
    subscription_bindings_json LONGTEXT NULL,
    last_heartbeat_at DATETIME NULL,
    deployment_version INT NOT NULL DEFAULT 1,
    KEY idx_strategy_deployments_status_updated (status, updated_at, id)
);

CREATE TABLE IF NOT EXISTS position_groups (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    group_key VARCHAR(64) NOT NULL,
    package_id BIGINT UNSIGNED NOT NULL,
    version_id BIGINT UNSIGNED NOT NULL,
    deployment_id BIGINT UNSIGNED NOT NULL,
    asset_family VARCHAR(32) NOT NULL DEFAULT 'NON_OPTION',
    underlying_symbol VARCHAR(64) NOT NULL,
    instrument_type VARCHAR(32) NOT NULL DEFAULT 'UNKNOWN',
    grouping_mode VARCHAR(32) NOT NULL DEFAULT 'STRATEGY_SYMBOL',
    status VARCHAR(32) NOT NULL DEFAULT 'open',
    entry_order_id BIGINT UNSIGNED NULL,
    exit_order_id BIGINT UNSIGNED NULL,
    net_quantity DECIMAL(24,8) NULL,
    avg_entry_price DECIMAL(24,8) NULL,
    avg_exit_price DECIMAL(24,8) NULL,
    realized_pnl DECIMAL(24,8) NULL,
    unrealized_pnl DECIMAL(24,8) NULL,
    metadata_json LONGTEXT NULL,
    opened_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    closed_at DATETIME NULL,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT uq_position_groups_group_key UNIQUE KEY (group_key),
    KEY idx_position_groups_deployment_updated (deployment_id, updated_at, id)
);

CREATE TABLE IF NOT EXISTS spec_runtime_events (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    package_id BIGINT UNSIGNED NULL,
    version_id BIGINT UNSIGNED NULL,
    deployment_id BIGINT UNSIGNED NULL,
    event_scope VARCHAR(64) NOT NULL,
    event_type VARCHAR(64) NOT NULL,
    event_name VARCHAR(128) NOT NULL,
    severity VARCHAR(16) NOT NULL DEFAULT 'info',
    payload_json LONGTEXT NULL,
    occurred_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    simulation_run_id BIGINT UNSIGNED NULL,
    run_id VARCHAR(64) NULL,
    trace_type VARCHAR(64) NULL,
    trace_id VARCHAR(191) NULL,
    node_id VARCHAR(128) NULL,
    order_id BIGINT UNSIGNED NULL,
    position_group_id BIGINT UNSIGNED NULL,
    correlation_id VARCHAR(191) NULL,
    INDEX idx_spec_runtime_events_occurred_id (occurred_at, id),
    KEY idx_spec_runtime_events_trace_event (trace_type, trace_id, event_name),
    KEY idx_spec_runtime_events_deployment_type_occurred (deployment_id, event_type, occurred_at, id)
);


CREATE TABLE IF NOT EXISTS orders (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    command_id VARCHAR(191) NULL,
    client_order_id VARCHAR(191) NULL,
    ib_order_id VARCHAR(191) NULL,
    ib_perm_id VARCHAR(191) NULL,
    symbol VARCHAR(64) NOT NULL,
    action VARCHAR(64) NULL,
    side VARCHAR(16) NULL,
    quantity DOUBLE NULL,
    order_type VARCHAR(32) NULL,
    price DOUBLE NULL,
    limit_price DOUBLE NULL,
    stop_price DOUBLE NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'Submitted',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    executed_at DATETIME NULL,
    order_timestamp DATETIME NULL,
    fill_price DOUBLE NULL,
    filled_quantity DOUBLE NULL,
    remaining_quantity DOUBLE NULL,
    avg_fill_price DOUBLE NULL,
    order_source VARCHAR(32) NULL,
    strategy VARCHAR(191) NULL,
    strategy_name VARCHAR(191) NULL,
    metrics_owner_id VARCHAR(191) NULL,
    rule_id VARCHAR(191) NULL,
    ib_open_close VARCHAR(16) NULL,
    position_effect VARCHAR(16) NULL,
    parent_order_id VARCHAR(191) NULL,
    exchange VARCHAR(64) NULL,
    sec_type VARCHAR(64) NULL,
    last_trade_date VARCHAR(32) NULL,
    strike DOUBLE NULL,
    option_right VARCHAR(8) NULL,
    underlying_symbol VARCHAR(64) NULL,
    primary_exchange VARCHAR(64) NULL,
    local_symbol VARCHAR(191) NULL,
    trading_class VARCHAR(64) NULL,
    contract_fingerprint VARCHAR(191) NULL,
    position_side VARCHAR(16) NULL,
    position_opened_at DATETIME NULL,
    entry_order_links LONGTEXT NULL,
    entry_strategy_ids LONGTEXT NULL,
    entry_strategy_names LONGTEXT NULL,
    notes TEXT NULL,
    commission DOUBLE NULL,
    pnl DOUBLE NULL,
    realized_pnl DOUBLE NULL,
    unrealized_pnl DOUBLE NULL,
    rejection_reason TEXT NULL,
    invoker VARCHAR(191) NULL,
    invoker_type VARCHAR(191) NULL,
    invoker_status VARCHAR(191) NULL,
    invoker_price DOUBLE NULL,
    account VARCHAR(191) NULL,
    source VARCHAR(191) NULL,
    raw_payload JSON NULL,
    pricing_trace_json LONGTEXT NULL,
    workflow_id VARCHAR(191) NULL,
    spec_hash VARCHAR(191) NULL,
    decision_trace_id VARCHAR(191) NULL,
    sim_run_id VARCHAR(191) NULL,
    exec_plan_id VARCHAR(191) NULL,
    package_id BIGINT UNSIGNED NULL,
    package_version_id BIGINT UNSIGNED NULL,
    deployment_id BIGINT UNSIGNED NULL,
    position_group_id BIGINT UNSIGNED NULL,
    order_spec_id VARCHAR(128) NULL,
    signal_node_id VARCHAR(128) NULL,
    ee_rule_id VARCHAR(128) NULL,
    intent_type VARCHAR(64) NULL,
    intent_id VARCHAR(128) NULL,
    correlation_id VARCHAR(191) NULL,
    pricing_policy VARCHAR(64) NULL,
    is_deleted TINYINT(1) NOT NULL DEFAULT 0,
    CONSTRAINT uq_orders_ib_perm_id UNIQUE KEY (ib_perm_id),
    CONSTRAINT uq_orders_ib_order_id UNIQUE KEY (ib_order_id)
);


SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'orders'
      AND INDEX_NAME = 'idx_orders_symbol_status'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_orders_symbol_status ON orders (symbol, status)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'orders'
      AND INDEX_NAME = 'idx_orders_strategy'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_orders_strategy ON orders (strategy)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'orders'
      AND INDEX_NAME = 'idx_orders_metrics_owner'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_orders_metrics_owner ON orders (metrics_owner_id)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'orders'
      AND INDEX_NAME = 'idx_orders_created_at'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_orders_created_at ON orders (created_at)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'orders'
      AND INDEX_NAME = 'idx_orders_pnl_calendar_window'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_orders_pnl_calendar_window ON orders (is_deleted, created_at, parent_order_id)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'orders'
      AND INDEX_NAME = 'idx_orders_pnl_calendar_executed_window'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_orders_pnl_calendar_executed_window ON orders (is_deleted, executed_at, parent_order_id)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'orders'
      AND INDEX_NAME = 'idx_orders_pnl_calendar_updated_window'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_orders_pnl_calendar_updated_window ON orders (is_deleted, updated_at, parent_order_id)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'orders'
      AND INDEX_NAME = 'idx_orders_decision_trace_id'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_orders_decision_trace_id ON orders (decision_trace_id)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'orders'
      AND INDEX_NAME = 'idx_orders_sim_run_id'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_orders_sim_run_id ON orders (sim_run_id)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'orders'
      AND INDEX_NAME = 'idx_orders_exec_plan_id'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_orders_exec_plan_id ON orders (exec_plan_id)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

DELIMITER //
CREATE PROCEDURE backfill_orders_metrics_owner()
BEGIN
    DECLARE raw_payload_exists INT DEFAULT 0;
    DECLARE metrics_owner_exists INT DEFAULT 0;
    DECLARE decision_trace_exists INT DEFAULT 0;
    DECLARE sim_run_exists INT DEFAULT 0;
    DECLARE exec_plan_exists INT DEFAULT 0;

    SELECT COUNT(*) INTO raw_payload_exists
    FROM INFORMATION_SCHEMA.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'orders'
      AND COLUMN_NAME = 'raw_payload';

    SELECT COUNT(*) INTO metrics_owner_exists
    FROM INFORMATION_SCHEMA.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'orders'
      AND COLUMN_NAME = 'metrics_owner_id';

    SELECT COUNT(*) INTO decision_trace_exists
    FROM INFORMATION_SCHEMA.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'orders'
      AND COLUMN_NAME = 'decision_trace_id';

    SELECT COUNT(*) INTO sim_run_exists
    FROM INFORMATION_SCHEMA.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'orders'
      AND COLUMN_NAME = 'sim_run_id';

    SELECT COUNT(*) INTO exec_plan_exists
    FROM INFORMATION_SCHEMA.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'orders'
      AND COLUMN_NAME = 'exec_plan_id';

    IF raw_payload_exists > 0 AND metrics_owner_exists > 0 THEN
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
    END IF;

    IF raw_payload_exists > 0 AND decision_trace_exists > 0 THEN
        UPDATE orders
        SET decision_trace_id = NULLIF(
                RTRIM(LTRIM(REPLACE(JSON_EXTRACT(raw_payload, '$.decision_trace_id'), '"', ''))),
                ''
            )
        WHERE decision_trace_id IS NULL
          AND raw_payload IS NOT NULL
          AND JSON_EXTRACT(raw_payload, '$.decision_trace_id') IS NOT NULL;
    END IF;

    IF raw_payload_exists > 0 AND sim_run_exists > 0 THEN
        UPDATE orders
        SET sim_run_id = NULLIF(
                RTRIM(LTRIM(REPLACE(JSON_EXTRACT(raw_payload, '$.sim_run_id'), '"', ''))),
                ''
            )
        WHERE sim_run_id IS NULL
          AND raw_payload IS NOT NULL
          AND JSON_EXTRACT(raw_payload, '$.sim_run_id') IS NOT NULL;
    END IF;

    IF raw_payload_exists > 0 AND exec_plan_exists > 0 THEN
        UPDATE orders
        SET exec_plan_id = NULLIF(
                RTRIM(LTRIM(REPLACE(JSON_EXTRACT(raw_payload, '$.exec_plan_id'), '"', ''))),
                ''
            )
        WHERE exec_plan_id IS NULL
          AND raw_payload IS NOT NULL
          AND JSON_EXTRACT(raw_payload, '$.exec_plan_id') IS NOT NULL;
    END IF;
END//
DELIMITER ;
CALL backfill_orders_metrics_owner();
DROP PROCEDURE backfill_orders_metrics_owner;

CREATE TABLE IF NOT EXISTS order_fills (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    order_id BIGINT UNSIGNED NOT NULL,
    exec_id VARCHAR(191) NOT NULL,
    fill_time DATETIME NOT NULL,
    quantity DOUBLE NULL,
    price DOUBLE NULL,
    commission DOUBLE NULL,
    realized_pnl DOUBLE NULL,
    currency VARCHAR(16) NULL,
    commission_currency VARCHAR(16) NULL,
    pnl_currency VARCHAR(16) NULL,
    price_multiplier DOUBLE NULL,
    source_hash VARCHAR(64) NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uq_order_fills_exec (exec_id),
    KEY idx_order_fills_order_id (order_id),
    CONSTRAINT fk_order_fills_orders FOREIGN KEY (order_id)
        REFERENCES orders(id)
        ON DELETE CASCADE
        ON UPDATE CASCADE
);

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
    system_strategy_improvement TEXT NULL,
    llm_log_id VARCHAR(64) NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
);

SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'trade_logs'
      AND INDEX_NAME = 'idx_trade_logs_date_type'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_trade_logs_date_type ON trade_logs (`date`, `type`)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'trade_logs'
      AND INDEX_NAME = 'idx_trade_logs_user_id'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_trade_logs_user_id ON trade_logs (user_id)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'trade_logs'
      AND INDEX_NAME = 'idx_trade_logs_account_id'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_trade_logs_account_id ON trade_logs (account_id)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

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

CREATE TABLE IF NOT EXISTS news_trade_signal (
    signal_id VARCHAR(191) NOT NULL PRIMARY KEY,
    symbol VARCHAR(64) NOT NULL,
    action VARCHAR(32) NOT NULL,
    quantity DOUBLE NULL,
    stop_loss DOUBLE NULL,
    take_profit DOUBLE NULL,
    confidence DOUBLE NULL,
    prompt_template_id VARCHAR(191) NULL,
    news_ref LONGTEXT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
);

SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'news_trade_signal'
      AND INDEX_NAME = 'idx_news_trade_signal_symbol_created_at'
);
SET @sql = IF(
    @idx_exists = 0,
    'CREATE INDEX idx_news_trade_signal_symbol_created_at ON news_trade_signal (symbol, created_at)',
    'DO 0'
);
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

CREATE TABLE IF NOT EXISTS news_trade_execution (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    signal_id VARCHAR(191) NOT NULL,
    status VARCHAR(32) NOT NULL,
    order_id BIGINT UNSIGNED NULL,
    reason TEXT NULL,
    filled_qty DOUBLE NULL,
    filled_price DOUBLE NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    KEY idx_news_trade_execution_signal_id (signal_id),
    KEY idx_news_trade_execution_order_id (order_id),
    CONSTRAINT fk_news_trade_execution_order_id FOREIGN KEY (order_id)
        REFERENCES orders(id)
        ON DELETE SET NULL
        ON UPDATE CASCADE
);

CREATE TABLE IF NOT EXISTS risk_rules (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    symbol VARCHAR(191) NULL,
    enabled TINYINT(1) NOT NULL DEFAULT 1,
    position_limit JSON NULL,
    loss_limit JSON NULL,
    stop_loss_offset DOUBLE NULL DEFAULT NULL,
    take_profit_offset DOUBLE NULL DEFAULT NULL,
    stop_loss_price DOUBLE NULL DEFAULT NULL,
    take_profit_price DOUBLE NULL DEFAULT NULL,
    max_loss_percent DOUBLE NULL DEFAULT NULL,
    max_time_span INT NULL DEFAULT NULL,
    trailing_stop JSON NULL DEFAULT NULL,
    auto_trailing TINYINT(1) NOT NULL DEFAULT 0,
    atr_params JSON NULL DEFAULT NULL,
    atr_day_percentage DOUBLE NULL DEFAULT NULL,
    session_decay DOUBLE NULL DEFAULT NULL,
    rule_type VARCHAR(64) NOT NULL DEFAULT 'fixed',
    min_adx DOUBLE NULL DEFAULT NULL,
    max_adx DOUBLE NULL DEFAULT NULL,
    min_atr_ratio DOUBLE NULL DEFAULT NULL,
    max_atr_ratio DOUBLE NULL DEFAULT NULL,
    max_bullish_fractals DOUBLE NULL DEFAULT NULL,
    max_bearish_fractals DOUBLE NULL DEFAULT NULL,
    notes TEXT NULL DEFAULT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
);

SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'risk_rules'
      AND INDEX_NAME = 'idx_risk_rules_symbol_rule_type'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_risk_rules_symbol_rule_type ON risk_rules (symbol, rule_type)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'risk_rules'
      AND INDEX_NAME = 'idx_risk_rules_enabled'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_risk_rules_enabled ON risk_rules (enabled)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

CREATE TABLE IF NOT EXISTS optimizer_plans (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    name VARCHAR(255) NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    algorithm VARCHAR(64) NOT NULL,
    base_metrics JSON NULL,
    feature_metrics JSON NULL,
    parameters JSON NULL,
    start_date VARCHAR(32) NULL,
    end_date VARCHAR(32) NULL,
    frequency_minutes INT NULL,
    iterations INT NULL,
    created_at VARCHAR(64) NOT NULL,
    updated_at VARCHAR(64) NOT NULL,
    is_active TINYINT(1) NOT NULL DEFAULT 0,
    last_run_at VARCHAR(64) NULL
);

CREATE TABLE IF NOT EXISTS optimizer_jobs (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    optimizer_plan_id BIGINT UNSIGNED NOT NULL,
    objective VARCHAR(128) NOT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'pending',
    progress DOUBLE NOT NULL DEFAULT 0,
    metadata JSON NULL,
    parameter_space JSON NULL,
    result_payload JSON NULL,
    error TEXT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT fk_optimizer_jobs_plan FOREIGN KEY (optimizer_plan_id) REFERENCES optimizer_plans (id)
);

SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'optimizer_jobs'
      AND INDEX_NAME = 'idx_optimizer_jobs_status'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_optimizer_jobs_status ON optimizer_jobs (status)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'optimizer_jobs'
      AND INDEX_NAME = 'idx_optimizer_jobs_optimizer_plan_id'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_optimizer_jobs_optimizer_plan_id ON optimizer_jobs (optimizer_plan_id)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'optimizer_jobs'
      AND INDEX_NAME = 'idx_optimizer_jobs_created_at'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_optimizer_jobs_created_at ON optimizer_jobs (created_at)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

CREATE TABLE IF NOT EXISTS notifications (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    message TEXT NOT NULL,
    level VARCHAR(32) NOT NULL DEFAULT 'info',
    category VARCHAR(64) NOT NULL DEFAULT 'general',
    title VARCHAR(191) NULL,
    metadata JSON NULL,
    is_read TINYINT(1) NOT NULL DEFAULT 0,
    read_at DATETIME NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
);

SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'notifications'
      AND INDEX_NAME = 'idx_notifications_created_at'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_notifications_created_at ON notifications (created_at)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'notifications'
      AND INDEX_NAME = 'idx_notifications_is_read'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_notifications_is_read ON notifications (is_read)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

CREATE TABLE IF NOT EXISTS strategies (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    strategy_type VARCHAR(191) NOT NULL,
    strategy_origin VARCHAR(32) NOT NULL DEFAULT 'internal',
    title VARCHAR(191) NOT NULL,
    description TEXT NULL,
    file_path TEXT NULL,
    enabled TINYINT(1) NOT NULL DEFAULT 1,
    parameters JSON NULL,
    schedule JSON NULL,
    screener_profile JSON NULL,
    screener_schedule JSON NULL,
    scanner_filter_definitions TEXT NULL,
    child_strategy_type VARCHAR(191) NULL,
    child_parameters JSON NULL,
    max_children INT NULL,
    selection_limit INT NULL,
    scanner_tag_filters TEXT NULL,
    primary_symbol VARCHAR(191) NULL,
    data_source VARCHAR(191) NULL,
    trigger_count INT NOT NULL DEFAULT 0,
    last_triggered_at DATETIME NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
);


SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'strategies'
      AND INDEX_NAME = 'idx_strategies_enabled'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_strategies_enabled ON strategies (enabled)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'strategies'
      AND INDEX_NAME = 'idx_strategies_updated_at'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_strategies_updated_at ON strategies (updated_at)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

CREATE TABLE IF NOT EXISTS screener_results (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    strategy_ref_id BIGINT UNSIGNED NOT NULL,
    run_id VARCHAR(64) NOT NULL,
    run_at DATETIME NOT NULL,
    trading_date DATE NOT NULL,
    screener_profile JSON NULL,
    screener_schedule JSON NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT fk_screener_results_strategy FOREIGN KEY (strategy_ref_id) REFERENCES strategies (id)
);

SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'screener_results'
      AND INDEX_NAME = 'idx_screener_results_strategy'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_screener_results_strategy ON screener_results (strategy_ref_id, run_at)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

CREATE TABLE IF NOT EXISTS screener_result_symbols (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    result_ref_id BIGINT UNSIGNED NOT NULL,
    symbol VARCHAR(191) NOT NULL,
    rank INT NULL,
    metadata JSON NULL,
    open_price DOUBLE NULL,
    close_price DOUBLE NULL,
    return_rate DOUBLE NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT fk_screener_symbols_result FOREIGN KEY (result_ref_id) REFERENCES screener_results (id) ON DELETE CASCADE
);

SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'screener_result_symbols'
      AND INDEX_NAME = 'idx_screener_result_symbols_result'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_screener_result_symbols_result ON screener_result_symbols (result_ref_id, rank)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

CREATE TABLE IF NOT EXISTS watchlist_groups (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    name VARCHAR(191) NOT NULL,
    group_type VARCHAR(32) NOT NULL DEFAULT 'manual',
    strategy_ref_id BIGINT UNSIGNED NULL,
    sort_order INT NOT NULL DEFAULT 0,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT uq_watchlist_groups_strategy UNIQUE KEY (strategy_ref_id),
    CONSTRAINT fk_watchlist_groups_strategy FOREIGN KEY (strategy_ref_id)
        REFERENCES strategies (id)
        ON DELETE CASCADE
);

SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'watchlist_groups'
      AND INDEX_NAME = 'idx_watchlist_groups_sort'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_watchlist_groups_sort ON watchlist_groups (sort_order, id)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'watchlist_groups'
      AND INDEX_NAME = 'idx_watchlist_groups_type'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_watchlist_groups_type ON watchlist_groups (group_type)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

CREATE TABLE IF NOT EXISTS watchlist_items (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    group_ref_id BIGINT UNSIGNED NOT NULL,
    symbol VARCHAR(64) NOT NULL,
    sort_order INT NOT NULL DEFAULT 0,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT uq_watchlist_items_group_symbol UNIQUE KEY (group_ref_id, symbol),
    CONSTRAINT fk_watchlist_items_group FOREIGN KEY (group_ref_id)
        REFERENCES watchlist_groups (id)
        ON DELETE CASCADE
);

SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'watchlist_items'
      AND INDEX_NAME = 'idx_watchlist_items_group_sort'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_watchlist_items_group_sort ON watchlist_items (group_ref_id, sort_order, id)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

CREATE TABLE IF NOT EXISTS strategy_risk_settings (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    strategy_ref_id BIGINT UNSIGNED NOT NULL,
    max_position INT NULL,
    forbid_pyramiding TINYINT(1) NOT NULL DEFAULT 0,
    loss_threshold DOUBLE NULL,
    loss_duration_minutes INT NULL,
    notify_on_breach TINYINT(1) NOT NULL DEFAULT 1,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT uq_strategy_risk_settings_strategy_ref_id UNIQUE KEY (strategy_ref_id),
    CONSTRAINT fk_strategy_risk_settings_strategy FOREIGN KEY (strategy_ref_id) REFERENCES strategies (id)
);

-- =========================================================
-- Audit service tables (main/live schema)
-- =========================================================

CREATE TABLE IF NOT EXISTS audit_events (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    event_id VARCHAR(64) NOT NULL,
    event_time DATETIME NOT NULL,
    event_name VARCHAR(191) NOT NULL,
    service VARCHAR(64) NOT NULL,
    stage VARCHAR(64) NOT NULL,
    level VARCHAR(16) NOT NULL DEFAULT 'info',
    correlation_id VARCHAR(128) NULL,
    strategy_id VARCHAR(128) NULL,
    symbols_json JSON NULL,
    client_id VARCHAR(128) NULL,
    session_id VARCHAR(128) NULL,
    params_json JSON NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT uq_audit_events_event_id UNIQUE KEY (event_id)
);

CREATE TABLE IF NOT EXISTS audit_rollups_daily (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    rollup_date DATE NOT NULL,
    service VARCHAR(64) NOT NULL,
    stage VARCHAR(64) NOT NULL,
    strategy_id VARCHAR(128) NULL,
    total_events INT NOT NULL DEFAULT 0,
    error_events INT NOT NULL DEFAULT 0,
    warn_events INT NOT NULL DEFAULT 0,
    conversion_rate DOUBLE NULL,
    metrics_json JSON NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS audit_issues (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    issue_key VARCHAR(191) NOT NULL,
    issue_type VARCHAR(64) NOT NULL,
    severity VARCHAR(16) NOT NULL DEFAULT 'warn',
    stage VARCHAR(64) NOT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'open',
    title VARCHAR(255) NOT NULL,
    description TEXT NULL,
    strategy_id VARCHAR(128) NULL,
    correlation_id VARCHAR(128) NULL,
    payload_json JSON NULL,
    detected_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    resolved_at DATETIME NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT uq_audit_issues_issue_key UNIQUE KEY (issue_key)
);

CREATE TABLE IF NOT EXISTS audit_ai_reports (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    report_id VARCHAR(64) NOT NULL,
    from_time DATETIME NULL,
    to_time DATETIME NULL,
    strategy_id VARCHAR(128) NULL,
    summary TEXT NULL,
    suggestions_json JSON NULL,
    payload_json JSON NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_audit_ai_reports_report_id UNIQUE KEY (report_id)
);

CREATE TABLE IF NOT EXISTS audit_config_changes (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    service VARCHAR(64) NOT NULL,
    config_key VARCHAR(191) NOT NULL,
    old_value_json JSON NULL,
    new_value_json JSON NULL,
    changed_by VARCHAR(128) NULL,
    changed_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    correlation_id VARCHAR(128) NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS audit_counterfactual_jobs (
    job_id VARCHAR(191) NOT NULL PRIMARY KEY,
    status VARCHAR(32) NOT NULL,
    scenario VARCHAR(64) NOT NULL,
    request_json TEXT NULL,
    result_json TEXT NULL,
    rows_count INT NOT NULL DEFAULT 0,
    requested_by VARCHAR(191) NULL,
    error TEXT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    started_at DATETIME NULL,
    finished_at DATETIME NULL,
    updated_at DATETIME NOT NULL
);

SET @idx_exists = (
    SELECT COUNT(*)
    FROM information_schema.statistics
    WHERE table_schema = DATABASE()
      AND table_name = 'audit_counterfactual_jobs'
      AND index_name = 'idx_audit_counterfactual_jobs_status'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_audit_counterfactual_jobs_status ON audit_counterfactual_jobs (status)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @idx_exists = (
    SELECT COUNT(*)
    FROM information_schema.statistics
    WHERE table_schema = DATABASE()
      AND table_name = 'audit_counterfactual_jobs'
      AND index_name = 'idx_audit_counterfactual_jobs_created_at'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_audit_counterfactual_jobs_created_at ON audit_counterfactual_jobs (created_at)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

-- =========================================================
-- Backtest isolated schema and tables
-- =========================================================

CREATE DATABASE IF NOT EXISTS algo_trader_backtest CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS algo_trader_backtest.strategies (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    strategy_type VARCHAR(191) NOT NULL,
    strategy_origin VARCHAR(32) NOT NULL DEFAULT 'internal',
    title VARCHAR(191) NOT NULL,
    description TEXT NULL,
    file_path TEXT NULL,
    enabled TINYINT(1) NOT NULL DEFAULT 1,
    parameters JSON NULL,
    schedule JSON NULL,
    screener_profile JSON NULL,
    screener_schedule JSON NULL,
    scanner_filter_definitions TEXT NULL,
    child_strategy_type VARCHAR(191) NULL,
    child_parameters JSON NULL,
    max_children INT NULL,
    selection_limit INT NULL,
    scanner_tag_filters TEXT NULL,
    primary_symbol VARCHAR(191) NULL,
    data_source VARCHAR(191) NULL,
    trigger_count INT NOT NULL DEFAULT 0,
    last_triggered_at DATETIME NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    KEY idx_strategies_enabled (enabled),
    KEY idx_strategies_updated_at (updated_at)
);

CREATE TABLE IF NOT EXISTS algo_trader_backtest.strategy_risk_settings (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    strategy_ref_id BIGINT UNSIGNED NOT NULL,
    max_position INT NULL,
    forbid_pyramiding TINYINT(1) NOT NULL DEFAULT 0,
    loss_threshold DOUBLE NULL,
    loss_duration_minutes INT NULL,
    notify_on_breach TINYINT(1) NOT NULL DEFAULT 1,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT uq_strategy_risk_settings_strategy_ref_id UNIQUE KEY (strategy_ref_id)
);

CREATE TABLE IF NOT EXISTS algo_trader_backtest.backtest_runs (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    run_id VARCHAR(64) NOT NULL,
    strategy_id BIGINT UNSIGNED NULL,
    strategy_name VARCHAR(191) NOT NULL,
    symbols_json JSON NULL,
    timeframe VARCHAR(32) NULL,
    start_time DATETIME NULL,
    end_time DATETIME NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'running',
    config_json JSON NULL,
    report_json JSON NULL,
    started_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at DATETIME NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT uq_backtest_runs_run_id UNIQUE KEY (run_id)
);

CREATE TABLE IF NOT EXISTS algo_trader_backtest.backtest_run_events (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    run_id VARCHAR(64) NOT NULL,
    event_time DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    stage VARCHAR(64) NOT NULL,
    event_name VARCHAR(128) NOT NULL,
    level VARCHAR(16) NOT NULL DEFAULT 'info',
    message TEXT NULL,
    payload_json JSON NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS algo_trader_backtest.backtest_orders (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    run_id VARCHAR(64) NULL,
    order_id VARCHAR(64) NULL,
    symbol VARCHAR(32) NOT NULL,
    side VARCHAR(16) NOT NULL,
    quantity DECIMAL(18,6) NOT NULL,
    order_type VARCHAR(16) NOT NULL,
    status VARCHAR(32) NOT NULL,
    filled_quantity DECIMAL(18,6) NOT NULL DEFAULT 0,
    avg_fill_price DECIMAL(18,6) NULL,
    strategy_name VARCHAR(191) NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS algo_trader_backtest.backtest_fills (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    run_id VARCHAR(64) NULL,
    backtest_order_id BIGINT UNSIGNED NULL,
    symbol VARCHAR(32) NOT NULL,
    side VARCHAR(16) NOT NULL,
    quantity DECIMAL(18,6) NOT NULL,
    fill_price DECIMAL(18,6) NOT NULL,
    fill_time DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS algo_trader_backtest.backtest_reports (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    run_id VARCHAR(64) NOT NULL,
    report_json JSON NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_backtest_reports_run_id UNIQUE KEY (run_id)
);

CREATE TABLE IF NOT EXISTS sim_runs (
    sim_run_id VARCHAR(191) NOT NULL PRIMARY KEY,
    correlation_id VARCHAR(191) NOT NULL,
    decision_trace_id VARCHAR(191) NULL,
    run_mode VARCHAR(32) NOT NULL DEFAULT 'sync',
    status VARCHAR(32) NOT NULL DEFAULT 'completed',
    priority INT NOT NULL DEFAULT 0,
    timeout_ms INT NULL,
    budget_json JSON NULL,
    model_version_map_json JSON NULL,
    trade_candidate_json JSON NULL,
    payoff_spec_json JSON NULL,
    exec_plan_id VARCHAR(191) NULL,
    error TEXT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    started_at DATETIME NULL,
    finished_at DATETIME NULL,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
);

SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'sim_runs'
      AND INDEX_NAME = 'idx_sim_runs_correlation_id'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_sim_runs_correlation_id ON sim_runs (correlation_id)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'sim_runs'
      AND INDEX_NAME = 'idx_sim_runs_decision_trace_id'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_sim_runs_decision_trace_id ON sim_runs (decision_trace_id)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'sim_runs'
      AND INDEX_NAME = 'idx_sim_runs_exec_plan_id'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_sim_runs_exec_plan_id ON sim_runs (exec_plan_id)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'sim_runs'
      AND INDEX_NAME = 'idx_sim_runs_created_run_id'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_sim_runs_created_run_id ON sim_runs (created_at, sim_run_id)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

CREATE TABLE IF NOT EXISTS sim_results (
    sim_run_id VARCHAR(191) NOT NULL PRIMARY KEY,
    status VARCHAR(32) NOT NULL DEFAULT 'completed',
    summary_json JSON NULL,
    recommendations_json JSON NULL,
    diagnostics_json JSON NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT fk_sim_results_runs FOREIGN KEY (sim_run_id)
        REFERENCES sim_runs(sim_run_id)
        ON DELETE CASCADE
        ON UPDATE CASCADE
);

CREATE TABLE IF NOT EXISTS sim_templates (
    template_id VARCHAR(191) NOT NULL PRIMARY KEY,
    name VARCHAR(255) NOT NULL,
    enabled TINYINT(1) NOT NULL DEFAULT 1,
    config_json JSON NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS exec_plans (
    exec_plan_id VARCHAR(191) NOT NULL PRIMARY KEY,
    sim_run_id VARCHAR(191) NULL,
    decision_trace_id VARCHAR(191) NULL,
    symbol VARCHAR(64) NULL,
    side VARCHAR(16) NULL,
    quantity DOUBLE NULL,
    plan_json JSON NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT fk_exec_plans_runs FOREIGN KEY (sim_run_id)
        REFERENCES sim_runs(sim_run_id)
        ON DELETE SET NULL
        ON UPDATE CASCADE
);

SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'exec_plans'
      AND INDEX_NAME = 'idx_exec_plans_sim_run_id'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_exec_plans_sim_run_id ON exec_plans (sim_run_id)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'exec_plans'
      AND INDEX_NAME = 'idx_exec_plans_decision_trace_id'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_exec_plans_decision_trace_id ON exec_plans (decision_trace_id)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

-- Cloud deployment service tables.
-- Keep this section in sync with cloud/data/mariadb_init.sql. public/mariadb_init.sql
-- must not include this section.

CREATE TABLE IF NOT EXISTS cloud_state_store (
    namespace VARCHAR(64) NOT NULL,
    state_key VARCHAR(128) NOT NULL,
    payload_json JSON NOT NULL,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
    PRIMARY KEY (namespace, state_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS cloud_notifications (
    id VARCHAR(64) NOT NULL PRIMARY KEY,
    tenant_id VARCHAR(191) NOT NULL,
    user_id VARCHAR(191) NOT NULL,
    message TEXT NOT NULL,
    level VARCHAR(32) NOT NULL DEFAULT 'info',
    category VARCHAR(128) NOT NULL DEFAULT 'general',
    title VARCHAR(191) NULL,
    metadata_json JSON NULL,
    is_read TINYINT(1) NOT NULL DEFAULT 0,
    read_at DATETIME(6) NULL,
    created_at DATETIME(6) NOT NULL,
    updated_at DATETIME(6) NOT NULL,
    KEY idx_cloud_notifications_created_at (created_at),
    KEY idx_cloud_notifications_user_unread (tenant_id, user_id, is_read, created_at),
    KEY idx_cloud_notifications_category (category, created_at)
);

CREATE TABLE IF NOT EXISTS cloud_notification_settings (
    tenant_id VARCHAR(191) NOT NULL,
    user_id VARCHAR(191) NOT NULL,
    settings_json JSON NOT NULL,
    created_at DATETIME(6) NOT NULL,
    updated_at DATETIME(6) NOT NULL,
    PRIMARY KEY (tenant_id, user_id)
);

SET @idx_exists = (
    SELECT COUNT(*)
    FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'cloud_state_store'
      AND INDEX_NAME = 'idx_cloud_state_store_updated_at'
);
SET @sql = IF(@idx_exists = 0, 'CREATE INDEX idx_cloud_state_store_updated_at ON cloud_state_store (updated_at)', 'DO 0');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

-- Current cloud_state_store namespaces:
-- - platform: users, tenants, memberships, roles, role bindings, sessions,
--   subscriptions, entitlement overrides, local environments, audit events,
--   admin revisions, billing/webhook state, and cloud admin state.
-- - studio: cloud Studio workspaces, workflows, packages,
--   deployments, runtime runs, and Studio audit events.
-- - agents: cloud Agents configuration, providers, prompt templates,
--   revisions, sessions, runs, and Agents audit events.

-- Strategy Studio Upgrade4 research automation tables.
CREATE TABLE IF NOT EXISTS studio_strategy_sources (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    source_id VARCHAR(191) NOT NULL,
    tenant_id VARCHAR(191) NOT NULL DEFAULT 'public-cloud',
    workspace_id VARCHAR(191) NOT NULL DEFAULT 'guest-default-workspace',
    owner_user_id VARCHAR(191) NOT NULL DEFAULT 'guest',
    source_type VARCHAR(64) NOT NULL,
    title VARCHAR(512) NOT NULL,
    url TEXT NULL,
    author VARCHAR(255) NULL,
    published_at DATETIME NULL,
    collected_at DATETIME NOT NULL,
    raw_content_ref TEXT NULL,
    raw_content_hash VARCHAR(128) NULL,
    symbols_json LONGTEXT NULL,
    timeframes_json LONGTEXT NULL,
    has_code TINYINT(1) NOT NULL DEFAULT 0,
    public_code TINYINT(1) NOT NULL DEFAULT 0,
    rights_status VARCHAR(64) NOT NULL,
    processing_status VARCHAR(64) NOT NULL,
    duplicate_of_source_id VARCHAR(191) NULL,
    source_json LONGTEXT NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT uq_studio_strategy_sources_source_id UNIQUE KEY (source_id),
    KEY idx_studio_strategy_sources_workspace_status (workspace_id, processing_status),
    KEY idx_studio_strategy_sources_scope_owner (tenant_id, workspace_id, owner_user_id, processing_status),
    KEY idx_studio_strategy_sources_collected_at (collected_at),
    KEY idx_studio_strategy_sources_hash (raw_content_hash)
);

CREATE TABLE IF NOT EXISTS studio_strategy_ai_evaluations (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    evaluation_id VARCHAR(191) NOT NULL,
    source_id VARCHAR(191) NOT NULL,
    llm_log_id VARCHAR(191) NULL,
    overall_score DOUBLE NOT NULL DEFAULT 0,
    research_value_score DOUBLE NOT NULL DEFAULT 0,
    clarity_score DOUBLE NOT NULL DEFAULT 0,
    implementability_score DOUBLE NOT NULL DEFAULT 0,
    risk_score DOUBLE NOT NULL DEFAULT 0,
    overfitting_risk_score DOUBLE NOT NULL DEFAULT 0,
    source_reliability_score DOUBLE NOT NULL DEFAULT 0,
    studio_compatibility_score DOUBLE NOT NULL DEFAULT 0,
    recommended_action VARCHAR(64) NOT NULL,
    evaluation_json LONGTEXT NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_studio_strategy_ai_evaluations_eval_id UNIQUE KEY (evaluation_id),
    KEY idx_studio_strategy_ai_evaluations_source_id (source_id),
    KEY idx_studio_strategy_ai_evaluations_score (overall_score)
);

CREATE TABLE IF NOT EXISTS studio_strategy_idea_actions (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    action_id VARCHAR(191) NOT NULL,
    source_id VARCHAR(191) NOT NULL,
    user_id VARCHAR(191) NOT NULL DEFAULT 'guest',
    action_type VARCHAR(64) NOT NULL,
    note TEXT NULL,
    linked_workflow_id VARCHAR(191) NULL,
    linked_preset_id VARCHAR(191) NULL,
    linked_strategy_id VARCHAR(191) NULL,
    metadata_json LONGTEXT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_studio_strategy_idea_actions_action_id UNIQUE KEY (action_id),
    KEY idx_studio_strategy_idea_actions_source_id (source_id),
    KEY idx_studio_strategy_idea_actions_type (action_type)
);


CREATE TABLE IF NOT EXISTS studio_research_settings (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    tenant_id VARCHAR(191) NOT NULL DEFAULT 'public-cloud',
    workspace_id VARCHAR(191) NOT NULL DEFAULT 'guest-default-workspace',
    settings_key VARCHAR(191) NOT NULL DEFAULT 'default',
    settings_json LONGTEXT NOT NULL,
    updated_by VARCHAR(191) NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT uq_studio_research_settings_scope UNIQUE KEY (tenant_id, workspace_id, settings_key)
);

CREATE TABLE IF NOT EXISTS studio_research_collect_runs (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    run_id VARCHAR(191) NOT NULL,
    tenant_id VARCHAR(191) NOT NULL DEFAULT 'public-cloud',
    workspace_id VARCHAR(191) NOT NULL DEFAULT 'guest-default-workspace',
    user_id VARCHAR(191) NOT NULL DEFAULT 'guest',
    status VARCHAR(64) NOT NULL,
    started_at DATETIME NOT NULL,
    finished_at DATETIME NULL,
    sources_requested_json LONGTEXT NOT NULL,
    total_found INT NOT NULL DEFAULT 0,
    total_created INT NOT NULL DEFAULT 0,
    total_duplicates INT NOT NULL DEFAULT 0,
    total_failed INT NOT NULL DEFAULT 0,
    run_json LONGTEXT NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT uq_studio_research_collect_runs_run_id UNIQUE KEY (run_id),
    KEY idx_studio_research_collect_runs_scope (tenant_id, workspace_id, user_id),
    KEY idx_studio_research_collect_runs_started_at (started_at),
    KEY idx_studio_research_collect_runs_status (status)
);

CREATE TABLE IF NOT EXISTS studio_research_batch_runs (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    run_id VARCHAR(191) NOT NULL,
    tenant_id VARCHAR(191) NOT NULL DEFAULT 'public-cloud',
    workspace_id VARCHAR(191) NOT NULL DEFAULT 'guest-default-workspace',
    user_id VARCHAR(191) NOT NULL DEFAULT 'guest',
    status VARCHAR(64) NOT NULL,
    started_at DATETIME NOT NULL,
    finished_at DATETIME NULL,
    current_source_id VARCHAR(191) NULL,
    llm_paused_until DATETIME NULL,
    total_ideas INT NOT NULL DEFAULT 0,
    need_crawl INT NOT NULL DEFAULT 0,
    need_evaluate INT NOT NULL DEFAULT 0,
    need_workflow INT NOT NULL DEFAULT 0,
    workflow_rate_over4 INT NOT NULL DEFAULT 0,
    success_count INT NOT NULL DEFAULT 0,
    failed_count INT NOT NULL DEFAULT 0,
    run_json LONGTEXT NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT uq_studio_research_batch_runs_run_id UNIQUE KEY (run_id),
    KEY idx_studio_research_batch_runs_started_at (started_at),
    KEY idx_studio_research_batch_runs_status (status),
    KEY idx_studio_research_batch_runs_scope (tenant_id, workspace_id, user_id)
);

CREATE TABLE IF NOT EXISTS studio_backtest_ai_evaluations (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    evaluation_id VARCHAR(191) NOT NULL,
    run_id VARCHAR(191) NOT NULL,
    status VARCHAR(64) NOT NULL,
    template_id VARCHAR(191) NULL,
    llm_log_id VARCHAR(191) NULL,
    recommendation VARCHAR(64) NULL,
    confidence_score DOUBLE NULL,
    input_summary_json LONGTEXT NOT NULL,
    evaluation_json LONGTEXT NULL,
    error_message TEXT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT uq_studio_backtest_ai_eval_id UNIQUE KEY (evaluation_id),
    KEY idx_studio_backtest_ai_eval_run_id (run_id),
    KEY idx_studio_backtest_ai_eval_status (status),
    KEY idx_studio_backtest_ai_eval_updated_at (updated_at)
);

CREATE TABLE IF NOT EXISTS studio_simulation_ai_evaluations (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    evaluation_id VARCHAR(191) NOT NULL,
    run_id VARCHAR(191) NOT NULL,
    status VARCHAR(64) NOT NULL,
    template_id VARCHAR(191) NULL,
    llm_log_id VARCHAR(191) NULL,
    verdict VARCHAR(64) NULL,
    recommendation VARCHAR(64) NULL,
    confidence_score DOUBLE NULL,
    input_summary_json LONGTEXT NOT NULL,
    evaluation_json LONGTEXT NULL,
    error_message TEXT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT uq_studio_sim_ai_eval_id UNIQUE KEY (evaluation_id),
    KEY idx_studio_sim_ai_eval_run_id (run_id),
    KEY idx_studio_sim_ai_eval_status (status),
    KEY idx_studio_sim_ai_eval_updated_at (updated_at)
);

CREATE TABLE IF NOT EXISTS studio_simulation_runs (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    run_id VARCHAR(191) NOT NULL,
    workflow_id VARCHAR(191) NOT NULL,
    workflow_version INT NULL,
    strategy_name VARCHAR(255) NOT NULL,
    template_id VARCHAR(191) NOT NULL,
    symbols_json LONGTEXT NOT NULL,
    timeframe VARCHAR(64) NOT NULL,
    timeframes_json LONGTEXT NOT NULL,
    start_time DATETIME NOT NULL,
    end_time DATETIME NOT NULL,
    request_json LONGTEXT NOT NULL,
    status VARCHAR(64) NOT NULL,
    progress DOUBLE NOT NULL DEFAULT 0,
    status_message TEXT NULL,
    verdict VARCHAR(64) NULL,
    confidence_score DOUBLE NULL,
    error_message TEXT NULL,
    created_at DATETIME NOT NULL,
    started_at DATETIME NULL,
    finished_at DATETIME NULL,
    updated_at DATETIME NOT NULL,
    CONSTRAINT uq_studio_simulation_runs_run_id UNIQUE KEY (run_id),
    KEY idx_studio_simulation_runs_workflow (workflow_id),
    KEY idx_studio_simulation_runs_status (status),
    KEY idx_studio_simulation_runs_created_at (created_at)
);

CREATE TABLE IF NOT EXISTS studio_simulation_logs (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    log_id VARCHAR(191) NOT NULL,
    run_id VARCHAR(191) NOT NULL,
    timestamp DATETIME NOT NULL,
    level VARCHAR(32) NOT NULL,
    message TEXT NOT NULL,
    context_json LONGTEXT NOT NULL,
    CONSTRAINT uq_studio_simulation_logs_log_id UNIQUE KEY (log_id),
    KEY idx_studio_simulation_logs_run_id (run_id),
    KEY idx_studio_simulation_logs_timestamp (timestamp)
);

CREATE TABLE IF NOT EXISTS studio_simulation_stages (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    run_id VARCHAR(191) NOT NULL,
    stage_id VARCHAR(191) NOT NULL,
    status VARCHAR(64) NOT NULL,
    progress DOUBLE NOT NULL DEFAULT 0,
    summary_json LONGTEXT NOT NULL,
    diagnostics_json LONGTEXT NOT NULL,
    started_at DATETIME NULL,
    finished_at DATETIME NULL,
    updated_at DATETIME NOT NULL,
    CONSTRAINT uq_studio_simulation_stage UNIQUE KEY (run_id, stage_id),
    KEY idx_studio_simulation_stages_run_id (run_id)
);

CREATE TABLE IF NOT EXISTS studio_simulation_reports (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    run_id VARCHAR(191) NOT NULL,
    verdict VARCHAR(64) NOT NULL,
    confidence_score DOUBLE NOT NULL,
    report_json LONGTEXT NOT NULL,
    generated_at DATETIME NOT NULL,
    CONSTRAINT uq_studio_simulation_reports_run_id UNIQUE KEY (run_id)
);

CREATE TABLE IF NOT EXISTS studio_simulation_signal_events (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    signal_id VARCHAR(191) NOT NULL,
    run_id VARCHAR(191) NOT NULL,
    stage_id VARCHAR(191) NULL,
    event_time DATETIME NULL,
    symbol VARCHAR(64) NULL,
    side VARCHAR(32) NULL,
    payload_json LONGTEXT NOT NULL,
    created_at DATETIME NOT NULL,
    CONSTRAINT uq_studio_simulation_signal_events_signal_id UNIQUE KEY (signal_id),
    KEY idx_studio_simulation_signal_events_run_id (run_id),
    KEY idx_studio_simulation_signal_events_stage_id (stage_id),
    KEY idx_studio_simulation_signal_events_event_time (event_time)
);

CREATE TABLE IF NOT EXISTS studio_simulation_risk_events (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    event_id VARCHAR(191) NOT NULL,
    run_id VARCHAR(191) NOT NULL,
    stage_id VARCHAR(191) NULL,
    event_time DATETIME NULL,
    symbol VARCHAR(64) NULL,
    side VARCHAR(32) NULL,
    payload_json LONGTEXT NOT NULL,
    created_at DATETIME NOT NULL,
    CONSTRAINT uq_studio_simulation_risk_events_event_id UNIQUE KEY (event_id),
    KEY idx_studio_simulation_risk_events_run_id (run_id),
    KEY idx_studio_simulation_risk_events_stage_id (stage_id),
    KEY idx_studio_simulation_risk_events_event_time (event_time)
);

CREATE TABLE IF NOT EXISTS studio_simulation_exit_events (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    event_id VARCHAR(191) NOT NULL,
    run_id VARCHAR(191) NOT NULL,
    stage_id VARCHAR(191) NULL,
    event_time DATETIME NULL,
    symbol VARCHAR(64) NULL,
    side VARCHAR(32) NULL,
    payload_json LONGTEXT NOT NULL,
    created_at DATETIME NOT NULL,
    CONSTRAINT uq_studio_simulation_exit_events_event_id UNIQUE KEY (event_id),
    KEY idx_studio_simulation_exit_events_run_id (run_id),
    KEY idx_studio_simulation_exit_events_stage_id (stage_id),
    KEY idx_studio_simulation_exit_events_event_time (event_time)
);

CREATE TABLE IF NOT EXISTS studio_simulation_order_events (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    event_id VARCHAR(191) NOT NULL,
    run_id VARCHAR(191) NOT NULL,
    stage_id VARCHAR(191) NULL,
    event_time DATETIME NULL,
    symbol VARCHAR(64) NULL,
    side VARCHAR(32) NULL,
    payload_json LONGTEXT NOT NULL,
    created_at DATETIME NOT NULL,
    CONSTRAINT uq_studio_simulation_order_events_event_id UNIQUE KEY (event_id),
    KEY idx_studio_simulation_order_events_run_id (run_id),
    KEY idx_studio_simulation_order_events_stage_id (stage_id),
    KEY idx_studio_simulation_order_events_event_time (event_time)
);

-- Strategy Spec Runtime evaluation tables.
CREATE TABLE IF NOT EXISTS spec_runtime_backtest_baselines (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    baseline_id VARCHAR(191) NOT NULL,
    deployment_id BIGINT UNSIGNED NULL,
    package_id VARCHAR(191) NULL,
    version_id VARCHAR(191) NULL,
    workflow_id VARCHAR(191) NULL,
    backtest_run_id VARCHAR(191) NULL,
    source_id VARCHAR(191) NULL,
    baseline_json LONGTEXT NOT NULL,
    imported_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_spec_runtime_backtest_baselines_baseline_id UNIQUE KEY (baseline_id),
    KEY idx_spec_runtime_backtest_baselines_deployment_id (deployment_id),
    KEY idx_spec_runtime_backtest_baselines_package_id (package_id)
);

CREATE TABLE IF NOT EXISTS spec_runtime_daily_performance (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    performance_id VARCHAR(191) NOT NULL,
    deployment_id BIGINT UNSIGNED NOT NULL,
    package_id VARCHAR(191) NULL,
    version_id VARCHAR(191) NULL,
    trade_date DATE NOT NULL,
    realized_pnl DOUBLE NOT NULL DEFAULT 0,
    unrealized_pnl DOUBLE NOT NULL DEFAULT 0,
    total_pnl DOUBLE NOT NULL DEFAULT 0,
    trade_count INT NOT NULL DEFAULT 0,
    win_rate DOUBLE NULL,
    average_win DOUBLE NULL,
    average_loss DOUBLE NULL,
    expectancy DOUBLE NULL,
    profit_factor DOUBLE NULL,
    max_drawdown DOUBLE NULL,
    consecutive_losses INT NULL,
    average_slippage DOUBLE NULL,
    order_rejections INT NOT NULL DEFAULT 0,
    kill_switch_events INT NOT NULL DEFAULT 0,
    metrics_json LONGTEXT NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT uq_spec_runtime_daily_performance_id UNIQUE KEY (performance_id),
    CONSTRAINT uq_spec_runtime_daily_performance_deployment_date UNIQUE KEY (deployment_id, trade_date),
    KEY idx_spec_runtime_daily_performance_date (trade_date)
);

CREATE TABLE IF NOT EXISTS spec_runtime_performance_reports (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    report_id VARCHAR(191) NOT NULL,
    deployment_id BIGINT UNSIGNED NULL,
    package_id VARCHAR(191) NULL,
    version_id VARCHAR(191) NULL,
    period_type VARCHAR(32) NOT NULL,
    period_start DATETIME NOT NULL,
    period_end DATETIME NOT NULL,
    recommendation VARCHAR(64) NOT NULL,
    drift_type VARCHAR(64) NULL,
    llm_log_id VARCHAR(191) NULL,
    report_json LONGTEXT NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_spec_runtime_performance_reports_report_id UNIQUE KEY (report_id),
    KEY idx_spec_runtime_performance_reports_deployment_period (deployment_id, period_type, period_start),
    KEY idx_spec_runtime_performance_reports_package_period (package_id, period_type, period_start),
    KEY idx_spec_runtime_performance_reports_created_at (created_at)
);

CREATE TABLE IF NOT EXISTS spec_runtime_period_reports (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    report_id VARCHAR(191) NOT NULL,
    schema_version VARCHAR(64) NOT NULL,
    period_type VARCHAR(32) NOT NULL,
    period_start DATETIME NOT NULL,
    period_end DATETIME NOT NULL,
    timezone VARCHAR(64) NOT NULL,
    status VARCHAR(32) NOT NULL,
    data_status VARCHAR(32) NOT NULL,
    trade_count INT NOT NULL DEFAULT 0,
    strategy_count INT NOT NULL DEFAULT 0,
    net_pnl DOUBLE NOT NULL DEFAULT 0,
    final_recommendation VARCHAR(64) NULL,
    llm_status VARCHAR(64) NULL,
    llm_log_id VARCHAR(191) NULL,
    report_json LONGTEXT NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_spec_runtime_period_reports_report_id UNIQUE KEY (report_id),
    KEY idx_spec_runtime_period_reports_period (period_type, period_start, period_end),
    KEY idx_spec_runtime_period_reports_created_at (created_at),
    KEY idx_spec_runtime_period_reports_status (status, data_status)
);

CREATE TABLE IF NOT EXISTS spec_runtime_report_task_runs (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    run_id VARCHAR(191) NOT NULL,
    trigger_type VARCHAR(32) NOT NULL,
    status VARCHAR(32) NOT NULL,
    started_at DATETIME NOT NULL,
    completed_at DATETIME NULL,
    generated_count INT NOT NULL DEFAULT 0,
    skipped_count INT NOT NULL DEFAULT 0,
    error_count INT NOT NULL DEFAULT 0,
    llm_log_ids_json LONGTEXT NULL,
    details_json LONGTEXT NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_spec_runtime_report_task_runs_run_id UNIQUE KEY (run_id),
    KEY idx_spec_runtime_report_task_runs_started_at (started_at),
    KEY idx_spec_runtime_report_task_runs_status (status)
);

CREATE TABLE IF NOT EXISTS spec_runtime_report_schedule_executions (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    execution_key VARCHAR(191) NOT NULL,
    trigger_type VARCHAR(32) NOT NULL,
    period_type VARCHAR(32) NOT NULL,
    period_start DATETIME NOT NULL,
    period_end DATETIME NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_spec_runtime_report_schedule_executions_key UNIQUE KEY (execution_key),
    KEY idx_spec_runtime_report_schedule_executions_period (trigger_type, period_type, period_start, period_end)
);

CREATE TABLE IF NOT EXISTS spec_runtime_evaluation_settings (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    settings_key VARCHAR(191) NOT NULL DEFAULT 'default',
    settings_json LONGTEXT NOT NULL,
    updated_by VARCHAR(191) NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT uq_spec_runtime_evaluation_settings_key UNIQUE KEY (settings_key)
);

CREATE TABLE IF NOT EXISTS strategy_runtime_simulation_runs (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    trace_id VARCHAR(191) NOT NULL,
    sim_run_id VARCHAR(191) NULL,
    exec_plan_id VARCHAR(191) NULL,
    decision_trace_id VARCHAR(191) NULL,
    workflow_id VARCHAR(191) NULL,
    spec_hash VARCHAR(191) NULL,
    strategy_id VARCHAR(191) NULL,
    strategy_name VARCHAR(255) NULL,
    symbol VARCHAR(64) NULL,
    side VARCHAR(32) NULL,
    quantity DOUBLE NULL,
    order_type VARCHAR(64) NULL,
    order_status VARCHAR(64) NULL,
    status VARCHAR(64) NOT NULL,
    action VARCHAR(64) NOT NULL,
    reason VARCHAR(255) NULL,
    enforcement_mode VARCHAR(64) NULL,
    summary_json LONGTEXT NOT NULL,
    recommendations_json LONGTEXT NOT NULL,
    breaches_json LONGTEXT NOT NULL,
    logs_json LONGTEXT NOT NULL,
    trace_json LONGTEXT NOT NULL,
    evaluated_at DATETIME NULL,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    CONSTRAINT uq_strategy_runtime_sim_trace UNIQUE KEY (trace_id),
    KEY idx_strategy_runtime_sim_created (created_at),
    KEY idx_strategy_runtime_sim_symbol (symbol),
    KEY idx_strategy_runtime_sim_strategy (strategy_id),
    KEY idx_strategy_runtime_sim_status (status)
);

CREATE TABLE IF NOT EXISTS studio_backtest_runs (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    run_id VARCHAR(191) NOT NULL,
    batch_id VARCHAR(191) NULL,
    workflow_id VARCHAR(191) NOT NULL,
    workflow_version INT NULL,
    strategy_name VARCHAR(255) NOT NULL,
    symbols_json LONGTEXT NOT NULL,
    timeframe VARCHAR(64) NOT NULL,
    timeframes_json LONGTEXT NOT NULL,
    start_time DATETIME NULL,
    end_time DATETIME NULL,
    ee_variant_id VARCHAR(191) NULL,
    request_json LONGTEXT NOT NULL,
    summary_json LONGTEXT NOT NULL,
    status VARCHAR(64) NOT NULL,
    progress DOUBLE NOT NULL DEFAULT 0,
    processed_bars INT NOT NULL DEFAULT 0,
    total_bars INT NOT NULL DEFAULT 0,
    status_message TEXT NULL,
    total_pnl DOUBLE NULL,
    win_rate DOUBLE NULL,
    spec_hash VARCHAR(128) NULL,
    error_message TEXT NULL,
    created_at DATETIME NOT NULL,
    started_at DATETIME NULL,
    finished_at DATETIME NULL,
    updated_at DATETIME NOT NULL,
    deleted_at DATETIME NULL,
    passed TINYINT(1) NOT NULL DEFAULT 0,
    CONSTRAINT uq_studio_backtest_runs_run_id UNIQUE KEY (run_id),
    KEY idx_studio_backtest_runs_workflow (workflow_id),
    KEY idx_studio_backtest_runs_status (status),
    KEY idx_studio_backtest_runs_created_at (created_at),
    KEY idx_studio_backtest_runs_deleted_at (deleted_at),
    KEY idx_studio_backtest_runs_deleted_created (deleted_at, created_at, id),
    KEY idx_studio_backtest_runs_passed (passed)
);


CREATE TABLE IF NOT EXISTS studio_backtest_logs (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    run_id VARCHAR(191) NOT NULL,
    log_index INT NOT NULL,
    timestamp DATETIME NOT NULL,
    level VARCHAR(32) NOT NULL,
    message TEXT NOT NULL,
    context_json LONGTEXT NOT NULL,
    CONSTRAINT uq_studio_backtest_logs_run_index UNIQUE KEY (run_id, log_index),
    KEY idx_studio_backtest_logs_run_id (run_id),
    KEY idx_studio_backtest_logs_timestamp (timestamp)
);

CREATE TABLE IF NOT EXISTS studio_backtest_trades (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    run_id VARCHAR(191) NOT NULL,
    trade_id VARCHAR(191) NOT NULL,
    symbol VARCHAR(64) NOT NULL,
    side VARCHAR(32) NOT NULL,
    quantity DOUBLE NOT NULL,
    entry_time DATETIME NOT NULL,
    exit_time DATETIME NOT NULL,
    pnl DOUBLE NOT NULL,
    payload_json LONGTEXT NOT NULL,
    CONSTRAINT uq_studio_backtest_trades_run_trade UNIQUE KEY (run_id, trade_id),
    KEY idx_studio_backtest_trades_run_id (run_id),
    KEY idx_studio_backtest_trades_exit_time (exit_time),
    KEY idx_studio_backtest_trades_pnl (pnl)
);

CREATE TABLE IF NOT EXISTS studio_backtest_reports (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    run_id VARCHAR(191) NOT NULL,
    report_json LONGTEXT NULL,
    report_summary_json LONGTEXT NULL,
    curves_json LONGTEXT NULL,
    chart_json LONGTEXT NULL,
    generated_at DATETIME NULL,
    updated_at DATETIME NOT NULL,
    CONSTRAINT uq_studio_backtest_reports_run_id UNIQUE KEY (run_id)
);

CREATE TABLE IF NOT EXISTS studio_backtest_chart_chunks (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    run_id VARCHAR(191) NOT NULL,
    chunk_index INT NOT NULL,
    bars_json LONGTEXT NOT NULL,
    updated_at DATETIME NOT NULL,
    CONSTRAINT uq_studio_backtest_chart_chunks_run_index UNIQUE KEY (run_id, chunk_index),
    KEY idx_studio_backtest_chart_chunks_run_id (run_id)
);

CREATE TABLE IF NOT EXISTS studio_backtest_curve_chunks (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    run_id VARCHAR(191) NOT NULL,
    curve_name VARCHAR(64) NOT NULL,
    chunk_index INT NOT NULL,
    points_json LONGTEXT NOT NULL,
    updated_at DATETIME NOT NULL,
    CONSTRAINT uq_studio_backtest_curve_chunks_run_name_index UNIQUE KEY (run_id, curve_name, chunk_index),
    KEY idx_studio_backtest_curve_chunks_run_id (run_id)
);

CREATE TABLE IF NOT EXISTS studio_backtest_signal_cache_chunks (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    cache_key VARCHAR(191) NOT NULL,
    chunk_index INT NOT NULL,
    signals_json LONGTEXT NOT NULL,
    signal_count INT NOT NULL,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    CONSTRAINT uq_studio_backtest_signal_cache_key_index UNIQUE KEY (cache_key, chunk_index),
    KEY idx_studio_backtest_signal_cache_key (cache_key)
);

CREATE TABLE IF NOT EXISTS studio_monte_carlo_runs (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    analysis_id VARCHAR(191) NOT NULL,
    source_type VARCHAR(32) NOT NULL,
    source_run_id VARCHAR(191) NOT NULL,
    workflow_id VARCHAR(191) NULL,
    workflow_version INT NULL,
    status VARCHAR(64) NOT NULL,
    progress DOUBLE NOT NULL DEFAULT 0,
    seed BIGINT NOT NULL,
    iteration_count INT NOT NULL,
    request_json LONGTEXT NOT NULL,
    input_hash VARCHAR(128) NULL,
    algorithm_version VARCHAR(64) NOT NULL,
    verdict VARCHAR(64) NULL,
    reliability_score DOUBLE NULL,
    error_message TEXT NULL,
    created_at DATETIME NOT NULL,
    started_at DATETIME NULL,
    finished_at DATETIME NULL,
    updated_at DATETIME NOT NULL,
    CONSTRAINT uq_studio_mc_runs_analysis_id UNIQUE KEY (analysis_id),
    KEY idx_studio_mc_runs_source (source_type, source_run_id),
    KEY idx_studio_mc_runs_status (status),
    KEY idx_studio_mc_runs_created_at (created_at)
);

CREATE TABLE IF NOT EXISTS studio_monte_carlo_reports (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    analysis_id VARCHAR(191) NOT NULL,
    report_json LONGTEXT NOT NULL,
    generated_at DATETIME NOT NULL,
    CONSTRAINT uq_studio_mc_reports_analysis_id UNIQUE KEY (analysis_id)
);

CREATE TABLE IF NOT EXISTS studio_monte_carlo_artifacts (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    analysis_id VARCHAR(191) NOT NULL,
    artifact_type VARCHAR(64) NOT NULL,
    payload_json LONGTEXT NOT NULL,
    created_at DATETIME NOT NULL,
    KEY idx_studio_mc_artifacts_analysis (analysis_id, artifact_type)
);
