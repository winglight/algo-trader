"""Exercise the actual lifespan discovery registration and binding fragments.

Extract these fragments to avoid starting Redis/DB, never launch a service or
perform broker I/O. Native what-if safety is covered by test_broker_plan_preview.
"""
import ast
import os
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import Mock
import pytest

SOURCE=Path(__file__).parents[2]/'src/risk_service/application.py'


def runner_registration():
    tree=ast.parse(SOURCE.read_text())
    matches=[node for node in ast.walk(tree) if isinstance(node,ast.If)
        and any(isinstance(child,ast.keyword) and child.arg=='state_attr'
            and isinstance(child.value,ast.Constant) and child.value.value=='account_admission_runner'
            for statement in node.body for child in ast.walk(statement))
        and 'resources.account_admission_runner' in ast.unparse(node.test)]
    assert len(matches)==1
    return compile(ast.fix_missing_locations(ast.Module(body=matches,type_ignores=[])),str(SOURCE),'exec')


@pytest.mark.parametrize('rules',[(),('configured-rule',)])
@pytest.mark.parametrize('token',['','service-token'])
@pytest.mark.parametrize('injected',[False,True])
def test_runner_discovery_does_not_depend_on_activation_rules(rules,token,injected):
    explicit=object() if injected else None
    factory=Mock(side_effect=lambda resolver,**kwargs:N(resolver=resolver,**kwargs))
    scope=dict(os=os,admission_policies=N(rules=rules),risk_token=token,
        resources=N(account_admission_runner=explicit),exposure_specs=(),
        DiscoveredServiceClientSpec=lambda **kwargs:N(**kwargs),BrokerRunnerClient=factory)
    exec(runner_registration(),scope)
    specs=scope['exposure_specs']
    assert len(specs)==(1 if token and not injected else 0)
    assert scope['resources'].account_admission_runner is explicit
    if specs:
        spec=specs[0];assert spec.state_attr=='account_admission_runner'
        resolver=object();client=spec.factory(resolver)
        assert client.resolver is resolver and client.options_service_token==token
        factory.assert_called_once_with(resolver,options_service_token=token)


@pytest.mark.parametrize('injected',[False,True])
def test_discovered_runner_binds_to_preview_activation_without_overriding_explicit(injected):
    tree=ast.parse(SOURCE.read_text())
    callback=next(n for n in ast.walk(tree) if isinstance(n,ast.AsyncFunctionDef) and n.name=='_bind_discovered_clients')
    statement=next(n for n in callback.body if isinstance(n,ast.If) and ast.unparse(n.test)=='resources.account_admission_runner is None')
    explicit=object() if injected else None;discovered=object()
    activation=N(runner=explicit)
    scope=dict(resources=N(account_admission_runner=explicit),admission_activation=activation,
        clients={'account_admission_runner':discovered})
    exec(compile(ast.fix_missing_locations(ast.Module(body=[statement],type_ignores=[])),str(SOURCE),'exec'),scope)
    assert activation.runner is (explicit if injected else discovered)
