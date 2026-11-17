"""Exit observations remain read-only and explain the actual effective EE gate."""
import json
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.schemas import compute_strategy_spec_hash
from src.strategy_spec_service.service import StrategySpecService
from src.strategy_spec_service import service as service_module
from tests.strategy_spec_service.test_runtime_signal_risk_batch import DEPLOYMENT, spec
from tests.strategy_spec_service.test_runtime_risk_gate import (
    _FakeOrdersClient, _FakeRepository, _FakeRiskClient,
    _RuntimeLogPublishRepository, StrategyStudioWorkflowEngine,
)


def diagnostic(effective, deployment=None, ml=None):
    return StrategySpecService._runtime_exit_observation_diagnostic(
        deployment=DEPLOYMENT if deployment is None else deployment,
        effective_spec=effective, ml_runtime_spec=ml,
    )


@pytest.mark.parametrize('state,reason', [
    ('missing', 'exit_engine_missing'),
    ('disabled', 'exit_engine_disabled'),
    ('strategy_missing', 'strategy_exit_policy_missing'),
    ('rule_missing', 'reverse_signal_rule_missing'),
    ('rule_disabled', 'reverse_signal_rule_disabled'),
    ('enabled', 'not_consumed_by_risk_route'),
    ('ml_spec', 'ml_authority'),
    ('ml_override', 'ml_authority'),
    ('ml_package', 'ml_authority'),
])
def test_diagnostic_matches_effective_gate_without_changing_policy(state, reason):
    effective = spec(reverse=state != 'rule_disabled')
    deployment = dict(DEPLOYMENT)
    ml = None
    if state == 'missing':
        effective.exit_engine_spec = None
    elif state == 'disabled':
        effective.exit_engine_spec.enabled = False
    elif state == 'strategy_missing':
        effective.exit_engine_spec.strategy_ee_spec = None
    elif state == 'rule_missing':
        effective.exit_engine_spec.strategy_ee_spec.layers.state[0].type = 'sessionClose'
    elif state == 'ml_spec':
        ml = object()
    elif state == 'ml_override':
        deployment['runtime_override'] = {'mlRuntime': {}}
    elif state == 'ml_package':
        deployment['package_type'] = 'ML_STRATEGY_PACKAGE'
    before = effective.model_dump(mode='json')
    result = diagnostic(effective, deployment, ml)
    assert result['observationReason'] == 'exit_signal_observation_' + reason
    assert effective.model_dump(mode='json') == before
    assert result['exitPolicy']['reverseSignalEnabled'] == StrategySpecService._runtime_reverse_signal_enabled(effective)


def test_identity_uses_effective_spec_hash_and_excludes_account_targets_and_parameters():
    effective = spec(reverse=False)
    ee = effective.exit_engine_spec
    ee.ee_spec_id = 'ee-effective-7'
    ee.strategy_ee_spec.template_id = 'template-selected'
    ee.strategy_ee_spec.target = {'account': 'DO_NOT_LOG_ACCOUNT', 'balance': 'DO_NOT_LOG_BALANCE'}
    ee.strategy_ee_spec.layers.state[0].params['privateExtra'] = 'DO_NOT_LOG_PARAMETER'
    result = diagnostic(effective)
    policy = result['exitPolicy']
    assert policy['diagnosticOnly'] is True
    assert policy['deploymentId'] == 3
    assert policy['specVersionId'] == 2
    assert policy['workflowId'] == 'test-workflow'
    assert policy['effectiveSpecHash'] == compute_strategy_spec_hash(effective)
    assert policy['effectiveSpecHash'] != 'deliberately-stale'
    assert policy['eeSpecId'] == 'ee-effective-7'
    assert policy['schemaVersion'] == 'ee.v2'
    assert policy['templateId'] == 'template-selected'
    assert policy['enabled'] is True
    assert policy['reverseSignalRules'] == [{
        'ruleId': 'not-a-semantic-name', 'semantic': 'reverse_signal.reduce_then_close', 'enabled': False,
    }]
    assert 'DO_NOT_LOG' not in json.dumps(result)


def test_named_template_or_rule_id_does_not_claim_reverse_enabled():
    effective = spec()
    effective.exit_engine_spec.strategy_ee_spec.template_id = 'reverse_signal.reduce_then_close'
    rule = effective.exit_engine_spec.strategy_ee_spec.layers.state[0]
    rule.rule_id = 'reverse_signal.reduce_then_close'
    rule.type = 'sessionClose'
    result = diagnostic(effective)
    assert result['exitPolicy']['reverseSignalRules'] == []
    assert result['observationReason'].endswith('reverse_signal_rule_missing')


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['EXIT_LONG', 'EXIT_SHORT', 'UNKNOWN'])
async def test_actual_flow_preserves_entry_rejection_and_emits_exit_diagnostic_only(monkeypatch, action):
    repository = _FakeRepository()
    risk = _FakeRiskClient(permitted=True)
    orders = _FakeOrdersClient()
    service = StrategySpecService(repository=repository, risk_client=risk, orders_client=orders)
    effective = spec(reverse=False)
    signal = {'symbol': 'MNQ', 'action': action, 'timestamp': '2026-10-19T12:20:00Z'}

    async def run(*_args, **_kwargs):
        return SimpleNamespace(status='completed', error=None, node_runs=[], output={
            'runtimeSignals': [signal], 'data': {'runtimeSignals': [signal]},
        })

    monkeypatch.setattr(StrategyStudioWorkflowEngine, 'run', run)
    monkeypatch.setattr(service, '_resolve_signal_node_id', lambda _bundle: 'signal-output')
    monkeypatch.setattr(service, '_effective_spec_for_deployment', lambda *_args: effective)
    service._build_workflow_definition = lambda *_args, **_kwargs: SimpleNamespace(
        workflow_id='test-workflow', nodes=[], execution_profile=SimpleNamespace(symbol='MNQ', timeframe='5m'),
    )
    await service._emit_runtime_signal_flow(
        deployment=dict(DEPLOYMENT), bundle=SimpleNamespace(normalized_spec=effective),
    )
    events = [row for row in repository.events if row['event_type'] == 'signal']
    assert len(events) == 1
    event = events[0]
    assert event['event_name'] == 'signal.ignored'
    assert event['payload']['reason'] == 'action_not_supported_by_entry_order_path'
    assert event['payload']['orderSubmitted'] is False
    assert not risk.requests and not orders.intents
    if action.startswith('EXIT_'):
        assert event['severity'] == 'info'
        assert event['payload']['observationReason'].endswith('reverse_signal_rule_disabled')
        assert event['payload']['exitPolicy']['effectiveSpecHash'] == compute_strategy_spec_hash(effective)
    else:
        assert event['severity'] == 'warning'
        assert 'exitPolicy' not in event['payload']


@pytest.mark.asyncio
@pytest.mark.parametrize('compact', [True, False])
async def test_existing_runtime_log_read_retains_diagnostic(compact):
    repository = _RuntimeLogPublishRepository({**DEPLOYMENT, 'status': 'stopped'})
    payload = {'action': 'EXIT_SHORT', 'symbol': 'MNQ', 'orderSubmitted': False,
               'reason': 'action_not_supported_by_entry_order_path', **diagnostic(spec(False))}
    await repository.record_event(
        deployment_id=3, event_type='signal', event_scope='runtime', event_name='signal.ignored',
        severity='info', payload=payload,
    )
    result = await StrategySpecService(repository=repository).get_runtime_log_groups(
        3, compact_payload=compact, load_history_snapshots=False,
    )
    assert len(result.signal) == 1
    assert result.signal[0].payload['observationReason'] == payload['observationReason']
    assert result.signal[0].payload['exitPolicy'] == payload['exitPolicy']


def test_hash_diagnostic_failure_is_explicit_and_does_not_interrupt_observation(monkeypatch):
    def broken_hash(_spec):
        raise RuntimeError('DO_NOT_LOG_INTERNAL_POLICY')

    monkeypatch.setattr(service_module, 'compute_strategy_spec_hash', broken_hash)
    result = diagnostic(spec(False))
    assert result['exitPolicy']['effectiveSpecHash'] is None
    assert result['exitPolicy']['effectiveSpecHashStatus'] == 'UNAVAILABLE'
    assert result['observationReason'].endswith('reverse_signal_rule_disabled')
    assert 'DO_NOT_LOG' not in json.dumps(result)
