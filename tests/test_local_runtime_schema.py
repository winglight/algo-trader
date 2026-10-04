import re
from pathlib import Path
import pytest

ROOT = Path(__file__).resolve().parents[1]
RETIRED_TABLES = {"strategies", "strategy_risk_settings", "sim_runs", "sim_results", "sim_templates", "optimizer_plans", "optimizer_jobs", "news_trade_signal", "news_trade_execution", "exec_plans", "strategy_runtime_simulation_runs", "audit_ai_reports", "audit_counterfactual_jobs"}

@pytest.mark.parametrize("path", [ROOT / "data/algo_trader.sql", ROOT / "public/algo_trader.sql"])
def test_new_install_schema_preserves_spec_without_retired_or_dangling_tables(path):
    sql = path.read_text()
    tables = set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", sql))
    references = set(re.findall(r"REFERENCES\s+(\w+)", sql))
    assert not tables & RETIRED_TABLES
    assert not references - tables
    assert {"strategy_packages", "strategy_package_versions", "strategy_deployments", "spec_runtime_events", "spec_runtime_period_reports"} <= tables
