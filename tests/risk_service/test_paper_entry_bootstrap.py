"""Execute the actual startup wiring block without starting any service."""
import ast
import asyncio
import os
from pathlib import Path
from types import SimpleNamespace as N

import pytest
from src.risk_service.options_entry_policies import OptionEntryPolicies
from src.risk_service.options_entry_service import OptionEntryService
from src.risk_service.paper_entry_policy import PaperNativeEntryPolicies


@pytest.mark.parametrize('injected', [False, True])
def test_default_native_model_follows_discovered_guardian_but_explicit_provider_wins(monkeypatch, injected):
    for key in ('RISK_OPTIONS_ENTRY_POLICIES', 'RISK_OPTIONS_ENTRY_POLICY_RULES'):
        monkeypatch.delenv(key, raising=False)
    tree = ast.parse((Path(__file__).parents[2] / 'src/risk_service/application.py').read_text())
    parent = next(node for node in ast.walk(tree) if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef))
        and any(isinstance(child, ast.Assign) and any(isinstance(target, ast.Name) and target.id == 'entry_policies'
            for target in child.targets) and not isinstance(child.value, ast.Constant) for child in node.body))
    index = next(i for i, node in enumerate(parent.body) if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == 'entry_policies' for target in node.targets) and not isinstance(node.value, ast.Constant))
    block = parent.body[index:index+3]
    assert isinstance(block[1], ast.If)
    program = ast.fix_missing_locations(ast.Module(body=[ast.AsyncFunctionDef(name='startup', args=ast.arguments(
        posonlyargs=[], args=[], kwonlyargs=[], kw_defaults=[], defaults=[]), body=block, decorator_list=[])], type_ignores=[]))
    original = N(policy='explicit-source') if injected else None
    guardian = N()
    app = N(state=N())
    namespace = dict(__name__='src.risk_service.bootstrap_test', __package__='src.risk_service', os=os,
        resources=N(option_entry_policy_provider=original), guardian=guardian, app=app,
        protection_repository=N(sessions=lambda: None), OptionEntryPolicies=OptionEntryPolicies, OptionEntryService=OptionEntryService)
    exec(compile(program, 'actual-application-startup', 'exec'), namespace)
    asyncio.run(namespace['startup']())
    actual = app.state.option_entry_service.policies
    assert guardian.entry_policy_provider is actual
    if injected:
        assert actual is original
    else:
        assert actual.initialized and not actual.rules and not actual.policies
        assert isinstance(actual.fallback, PaperNativeEntryPolicies)
        assert actual.fallback.guardian is guardian
        # Discovery binds the same object after this block, not a copied client.
        guardian.market = 'late-market'
        guardian.admission_activation = N(runner='late-runner')
        assert actual.fallback.guardian.admission_activation.runner == 'late-runner'
