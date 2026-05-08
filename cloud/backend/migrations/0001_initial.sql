CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY,
  email TEXT NOT NULL UNIQUE,
  display_name TEXT,
  role TEXT NOT NULL DEFAULT 'user',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS plans (
  code TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  monthly_price_id TEXT,
  yearly_price_id TEXT,
  default_trial_days INTEGER NOT NULL DEFAULT 7,
  annual_discount_percent INTEGER NOT NULL DEFAULT 0,
  allowed_services_json TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS subscriptions (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL,
  plan_code TEXT NOT NULL,
  source TEXT NOT NULL,
  billing_interval TEXT NOT NULL,
  status TEXT NOT NULL,
  stripe_customer_id TEXT,
  stripe_subscription_id TEXT,
  current_period_end TEXT,
  trial_ends_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS environments (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL,
  subscription_id TEXT,
  machine_fingerprint_hash TEXT NOT NULL,
  install_id TEXT,
  hostname_hash TEXT,
  docker_host_hash TEXT,
  platform TEXT,
  status TEXT NOT NULL,
  last_seen_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runtime_leases (
  id TEXT PRIMARY KEY,
  environment_id TEXT NOT NULL,
  subscription_id TEXT,
  issued_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  offline_hard_deadline_at TEXT NOT NULL,
  payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS activation_sessions (
  id TEXT PRIMARY KEY,
  user_id TEXT,
  selected_plan_code TEXT NOT NULL,
  selected_billing_interval TEXT NOT NULL,
  machine_fingerprint_hash TEXT,
  install_id TEXT,
  status TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS waiting_list_entries (
  id TEXT PRIMARY KEY,
  email TEXT NOT NULL UNIQUE,
  requested_plan_code TEXT,
  note TEXT,
  status TEXT NOT NULL,
  created_at TEXT NOT NULL,
  notified_at TEXT
);

CREATE TABLE IF NOT EXISTS eula_records (
  id TEXT PRIMARY KEY,
  user_id TEXT,
  email TEXT,
  eula_version TEXT NOT NULL,
  agreed_at TEXT NOT NULL,
  ip_hash TEXT,
  user_agent_hash TEXT
);

CREATE TABLE IF NOT EXISTS stripe_settings (
  id TEXT PRIMARY KEY,
  mode TEXT NOT NULL,
  test_publishable_key TEXT,
  live_publishable_key TEXT,
  test_secret_configured INTEGER NOT NULL DEFAULT 0,
  live_secret_configured INTEGER NOT NULL DEFAULT 0,
  webhook_configured INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notification_events (
  id TEXT PRIMARY KEY,
  event_type TEXT NOT NULL,
  channel TEXT NOT NULL,
  recipient TEXT NOT NULL,
  status TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);

INSERT OR IGNORE INTO plans (
  code, name, monthly_price_id, yearly_price_id, default_trial_days, annual_discount_percent, allowed_services_json, updated_at
) VALUES
  ('starter', 'Starter', 'price_starter_monthly', 'price_starter_yearly', 7, 17, '["api","account","orders","market_data","risk","strategy","frontend","service-watchdog"]', datetime('now')),
  ('pro', 'Pro', 'price_pro_monthly', 'price_pro_yearly', 7, 17, '["api","account","orders","market_data","risk","strategy","frontend","service-watchdog","audit","agents","simulation","strategy_studio"]', datetime('now'));

INSERT OR IGNORE INTO stripe_settings (
  id, mode, test_publishable_key, live_publishable_key, test_secret_configured, live_secret_configured, webhook_configured, updated_at
) VALUES
  ('default', 'test', '', '', 0, 0, 0, datetime('now'));

