"""Native SDK construction must stay inside the Runner adapter boundary."""
import ast
from pathlib import Path
import pytest

ROOT=Path(__file__).resolve().parents[1]
SERVICES=('options_service','market_data','orders','risk_service','account','strategy_spec_service')


@pytest.mark.parametrize('module', ['profile_registry','profile_settings','catalog_manifest','account_service','database_registry','application','settings'])
def test_core_profile_management_does_not_name_native_providers(module):
    path=ROOT/'src'/'broker_runner'/(module+'.py')
    identities={'ibkr_paper','alpaca_paper','ccxt_crypto','projectx_topstep','IBKR','ALPACA'}
    assert not [node.value for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node,ast.Constant) and isinstance(node.value,str) and node.value in identities]


@pytest.mark.parametrize('service',SERVICES)
def test_business_services_do_not_import_native_sdk_or_adapter_packages(service):
    violations=[]
    for path in (ROOT/'src'/service).rglob('*.py'):
        for node in ast.walk(ast.parse(path.read_text())):
            names=[node.module or ''] if isinstance(node,ast.ImportFrom) else ([alias.name for alias in node.names] if isinstance(node,ast.Import) else [])
            for name in names:
                root=name.split('.')[0]
                if (root in {'ib_async','ib_insync','alpaca','ccxt'}
                        or root.startswith('algo_trader_broker_adapter_')
                        or name.startswith('ati_shared_sdk.broker_adapters')):
                    violations.append(f'{path.relative_to(ROOT)}:{node.lineno}: {name}')
    assert not violations,'Native provider code escaped the adapter boundary:\n'+'\n'.join(violations)


def test_runtime_and_scripts_have_no_legacy_native_client_imports():
    violations=[]
    for root in ('src','scripts'):
        for path in (ROOT/root).rglob('*.py'):
            if 'broker_adapters' in path.parts:
                continue
            for node in ast.walk(ast.parse(path.read_text())):
                names=[node.module or ''] if isinstance(node,ast.ImportFrom) else ([alias.name for alias in node.names] if isinstance(node,ast.Import) else [])
                for name in names:
                    if name.split('.')[0] in {'ib_async','ib_insync','alpaca','ccxt'} or name=='src.ib' or name.startswith('src.ib.'):
                        violations.append(f'{path.relative_to(ROOT)}:{node.lineno}: {name}')
    assert not violations,violations


def test_switch_orchestrator_does_not_name_native_providers():
    path=ROOT/'src'/'server'/'broker_switch.py'
    identities={'ibkr_paper','alpaca_paper','ccxt_crypto','projectx_topstep','IBKR','ALPACA'}
    assert not [node.value for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node,ast.Constant) and isinstance(node.value,str) and node.value in identities]
