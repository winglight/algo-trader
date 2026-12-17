"""Local async preparation adapter for the shared parity-verified historical core.

Only frozen JSON enters run_prepared; it has no repository, broker, order, risk
service or HTTP client. Publishing complete day results belongs to the fenced job
repository. The release gate is code-reviewed, not an environment override.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import json
import math
from typing import Any, Mapping

from ati_shared_sdk.common.history_requirements import HistoryRequirement
from ati_shared_sdk.common.execution_feedback import has_execution_feedback
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.strategy_v3_runtime import normalize_persisted_strategy_v3_risk_overlay
from .combination_history import CachedReportHistoryProvider
from .combination_jobs import canonical
from .combination_refresh import ReportInputsUnavailable, ReportReplayCapability

# Flip only after shared Cloud/local parity and independent review pass together.
REPORT_HISTORICAL_PARITY_VERIFIED = True


@dataclass(frozen=True)
class PreparedReportInstance:
    payload_json: str
    manifest: Mapping[str, Any]
    feature_checkpoint: Mapping[str, Any] | None = None


class LocalCombinationReplayEngine:
    supports_feature_checkpoints = True
    def __init__(self, *, workflow_builder, market_data_client_provider, kernel=None, calendar=None, clock=None):
        self.workflow_builder = workflow_builder
        self.market_data_client_provider = market_data_client_provider
        self.kernel = kernel
        self.calendar = calendar
        self.clock = clock

    def _workflow(self, bundle, symbol=None):
        if has_execution_feedback(bundle):
            raise ReportInputsUnavailable('REPORT_EXECUTION_FEEDBACK_UNSUPPORTED')
        spec = bundle.normalized_spec
        if getattr(spec.metadata, "usage", None) == "SCREENER":
            # Dedicated templates require the shared multi-instrument execution
            # owner. Never publish the legacy sum of isolated fixed-size runs
            # as the performance of a portfolio-constrained template.
            raise ReportInputsUnavailable('REPORT_SCREENER_PORTFOLIO_RUNTIME_REQUIRED')
        subscriptions = spec.data_subscription_spec.subscriptions
        if (not subscriptions or any(item.stream != 'bars' for item in subscriptions)
                or len({item.symbol for item in subscriptions}) != 1
                or len({item.timeframe for item in subscriptions}) != 1):
            raise ReportInputsUnavailable('REPORT_SINGLE_ASSET_BAR_INPUT_REQUIRED')
        def validate_source_contract(value):
            if isinstance(value, list):
                for item in value:
                    validate_source_contract(item)
            elif isinstance(value, dict):
                for key, item in value.items():
                    token = key.replace('_', '').lower()
                    if token in {'adjustmentview', 'adjustmentmode', 'priceadjustment', 'dataview', 'adjusttype'} and item is not None:
                        # This cache API supplies no split/dividend adjustment
                        # attestation. Never silently satisfy an explicit view.
                        raise ReportInputsUnavailable('REPORT_REQUIRED_PRICE_VIEW_UNPROVEN')
                    if token in {'allowedsymbols', 'allowedinstruments'} and item:
                        raise ReportInputsUnavailable('REPORT_FIXED_UNIVERSE_UNSUPPORTED')
                    if token in {'assetclass', 'sectype'} and item is not None and str(item).upper() not in {'STK', 'STOCK', 'EQUITY', 'ETF'}:
                        raise ReportInputsUnavailable('REPORT_ASSET_CLASS_UNSUPPORTED')
                    validate_source_contract(item)
        validate_source_contract(bundle.manifest.model_dump(mode='json', by_alias=True))
        validate_source_contract(spec.data_subscription_spec.model_dump(mode='json', by_alias=True))
        validate_source_contract([node.config for node in spec.stage_graph_spec.nodes])
        projection = spec.strategy_v3_projection
        if spec.spec_layering_mode != 'strategy_v3' or not isinstance(projection, dict):
            raise ReportInputsUnavailable('REPORT_STRATEGY_V3_PROJECTION_REQUIRED')
        # Existing SPEC model conversion is pure; no deployment is created.
        value = self.workflow_builder(bundle, {'symbol_override': symbol})
        payload = value.model_dump(mode='json', by_alias=True)
        risk = projection.get('riskOverlay', projection.get('risk_overlay'))
        exits = projection.get('exitLifecycle', projection.get('exit_lifecycle'))
        if not isinstance(risk, dict) or not isinstance(exits, dict):
            raise ReportInputsUnavailable('REPORT_STRATEGY_V3_PROJECTION_REQUIRED')
        payload['specLayeringMode'] = 'strategy_v3'
        payload['runtimeSpecs'] = {**payload.get('runtimeSpecs', {}),
            'riskSpec': normalize_persisted_strategy_v3_risk_overlay(risk), 'eeSpec': exits}
        payload['executionProfile']['mode'] = 'backtest'
        if isinstance(payload.get('workflowConfig'), dict):
            payload['workflowConfig']['runtimeMode'] = 'backtest'
        return StrategyStudioWorkflowDefinition.model_validate(payload)

    def capability(self, bundle, execution):
        if self.kernel is None or not REPORT_HISTORICAL_PARITY_VERIFIED:
            return ReportReplayCapability(False, 'REPORT_HISTORICAL_ENGINE_UNVERIFIED')
        if self.market_data_client_provider() is None:
            return ReportReplayCapability(False, 'REPORT_HISTORY_PROVIDER_UNAVAILABLE')
        try:
            contract = getattr(bundle.normalized_spec, 'screener_strategy_spec', None)
            if contract is not None:
                from ati_shared_sdk.common.historical_runtime import screener
                screener.validate_execution(execution)
                if contract.risk.max_positions != 1:
                    raise ReportInputsUnavailable('REPORT_SCREENER_V1_SINGLE_POSITION_REQUIRED')
                return ReportReplayCapability(True, None, self._screener_engine_digest())
            workflow = self._workflow(bundle)
            result = self.kernel.capability(workflow, execution)
            reason = result.get('reason')
            if reason:
                reason = 'REPORT_' + ''.join(c if c.isalnum() else '_' for c in reason.upper())[:175]
            return ReportReplayCapability(result['available'] is True, reason, result.get('engineDigest'))
        except ReportInputsUnavailable as exc:
            return ReportReplayCapability(False, exc.code)
        except Exception:
            return ReportReplayCapability(False, 'REPORT_BUNDLE_REPLAY_UNSUPPORTED')

    async def prepare_instance(self, *, bundle, execution, instrument, instrument_id, instrument_spec,
                               symbol, selected_at, calendar, history_anchor=None, feature_checkpoint=None,
                               history_alias=None):
        capability = await asyncio.to_thread(self.capability, bundle, execution)
        if not capability.available:
            raise ReportInputsUnavailable(capability.reason or 'REPORT_REPLAY_UNSUPPORTED')
        dedicated = getattr(bundle.normalized_spec, 'screener_strategy_spec', None)
        workflow = None if dedicated else await asyncio.to_thread(self._workflow, bundle, symbol)
        metadata = instrument_spec
        if not isinstance(metadata, dict):
            raise ReportInputsUnavailable('REPORT_INSTRUMENT_EVIDENCE_MISSING')
        if (metadata.get('source') != 'broker-contract-details'
                or metadata.get('instrumentId') != instrument_id
                or metadata.get('conId') != instrument.get('conId')
                or metadata.get('symbol') != symbol or instrument.get('symbol') != symbol
                or metadata.get('secType') != 'STK' or instrument.get('secType') != 'STK'
                or metadata.get('currency') != 'USD' or instrument.get('currency') != 'USD'
                or metadata.get('pointValue') != 1):
            raise ReportInputsUnavailable('REPORT_INSTRUMENT_IDENTITY_UNSUPPORTED')
        tick = metadata.get('tickSize')
        if isinstance(tick, bool) or not isinstance(tick, (float, int)) or not math.isfinite(tick) or tick <= 0:
            raise ReportInputsUnavailable('REPORT_TICK_SIZE_EVIDENCE_MISSING')
        observed = datetime.fromisoformat(str(metadata.get('observedAt', '')).replace('Z', '+00:00'))
        from .combination_instruments import CURRENT_REFERENCE
        reference = metadata.get('usagePolicy') == CURRENT_REFERENCE
        if reference and (not metadata.get('referenceRequest') or metadata.get('historicalValidity') != 'not-attested'):
            raise ReportInputsUnavailable('REPORT_INSTRUMENT_REFERENCE_INVALID')
        cutoff = (self.clock() if self.clock else datetime.now(timezone.utc)) if reference else selected_at
        if observed.tzinfo is None or observed.astimezone(timezone.utc) > cutoff:
            raise ReportInputsUnavailable('REPORT_INSTRUMENT_EVIDENCE_NOT_CAUSAL')
        normalized_instrument = {'instrumentId': instrument_id, 'symbol': symbol,
            'assetClass': 'equity', 'currency': 'USD', 'pointValue': 1, 'tickSize': tick,
            'contract': instrument, 'metadataEvidence': metadata}
        requirements = {} if dedicated else await asyncio.to_thread(self.kernel.history_requirements, workflow)
        requirement = HistoryRequirement.bars(15) if dedicated else HistoryRequirement().union(*requirements.values())
        client = self.market_data_client_provider()
        if client is None:
            raise ReportInputsUnavailable('REPORT_HISTORY_PROVIDER_UNAVAILABLE')
        history = await CachedReportHistoryProvider(client, calendar=self.calendar, clock=self.clock).prepare(
            symbol=symbol, timeframe='5m' if dedicated else workflow.execution_profile.timeframe, selected_at=selected_at,
            session=calendar, requirement=requirement,
            history_anchor=datetime.fromisoformat(calendar['sessionOpen']) if dedicated else history_anchor,
            rth_context_only=bool(dedicated), history_alias=history_alias,
            require_contiguous_context=False if dedicated else any(n.type == "feature.state_machine" for n in workflow.nodes))
        if dedicated:
            from ati_shared_sdk.common.historical_runtime import screener
            from .combination_jobs import input_digest
            payload = {'contract': dedicated.model_dump(mode='json', by_alias=True), 'execution': execution,
                'instrument': normalized_instrument, 'bars': list(history.bars),
                'warmup_bars': list(history.warmup_bars), 'session': calendar, 'selected_at': selected_at.isoformat()}
            return PreparedReportInstance(canonical(payload), {'preparedHash': input_digest(payload),
                'engineVersion': screener.ENGINE_VERSION, 'engineDigest': capability.engine_digest,
                'executionScope': 'SCREENER_PORTFOLIO', 'history': history.manifest,
                'instrument': normalized_instrument, 'selectedAt': selected_at.isoformat()})
        payload = {'workflow': workflow.model_dump(mode='json', by_alias=True), 'execution': execution,
                   'instrument': normalized_instrument, 'bars': list(history.bars),
                   'warmup_bars': list(history.warmup_bars), 'session': calendar,
                   'selected_at': selected_at.isoformat()}
        manifest = await asyncio.to_thread(self.kernel.prepared_manifest, **payload)
        if manifest.get('engineDigest') != capability.engine_digest:
            raise ReportInputsUnavailable('REPORT_ENGINE_CHANGED_DURING_PREPARATION')
        return PreparedReportInstance(canonical(payload), {**manifest, 'history': history.manifest,
            'instrument': normalized_instrument, 'selectedAt': selected_at.isoformat()}, feature_checkpoint)

    def _screener_engine_digest(self):
        import hashlib
        from ati_shared_sdk.common.historical_runtime.screener import ENGINE_VERSION
        return hashlib.sha256((ENGINE_VERSION + self.kernel.engine_digest()).encode()).hexdigest()

    def run_portfolio(self, instances, *, contract, execution, session, initial_cash, cancelled):
        from ati_shared_sdk.common.historical_runtime import screener
        from .combination_jobs import input_digest
        digest = self._screener_engine_digest()
        payloads = []
        for instance in instances:
            payload = json.loads(instance.payload_json)
            if (instance.manifest.get('preparedHash') != input_digest(payload)
                    or instance.manifest.get('engineDigest') != digest
                    or payload['contract'] != contract or payload['execution'] != execution or payload['session'] != session):
                raise ReportInputsUnavailable('REPORT_SCREENER_PORTFOLIO_PROVENANCE_MISMATCH')
            payloads.append(payload)
        try:
            result = screener.run_portfolio(contract=contract, execution=execution, instances=payloads,
                session=session, initial_cash=initial_cash, cancelled=cancelled)
        except ValueError as exc:
            code = str(exc)
            raise ReportInputsUnavailable(code if code.startswith('REPORT_') else 'REPORT_SCREENER_EXECUTION_UNSUPPORTED') from exc
        return {**result, 'engineDigest': digest}

    def run_prepared(self, instance, *, cancelled):
        payload = json.loads(instance.payload_json)
        expected = {key: instance.manifest[key] for key in ('preparedHash', 'engineDigest', 'engineVersion')}
        try:
            result = self.kernel.run_prepared(**payload, expected_manifest=expected, cancellation=cancelled,
                **({'feature_checkpoint': instance.feature_checkpoint} if instance.feature_checkpoint is not None else {}))
        except asyncio.CancelledError as exc:
            raise ReportInputsUnavailable('REPORT_CANCELLED') from exc
        if (result.get('preparedHash') != expected['preparedHash']
                or result.get('engineDigest') != expected['engineDigest']
                or result.get('positionFlat') is not True):
            raise ReportInputsUnavailable('REPORT_INSTANCE_PROVENANCE_MISMATCH')
        rounds = result.get('roundCount')
        if type(rounds) is not int or rounds < 0:
            raise ReportInputsUnavailable('REPORT_ROUND_ACCOUNTING_INCOMPLETE')
        try:
            gross = sum((Decimal(str(trade['grossPnl'])) for trade in result['trades']), Decimal(0))
            fees = sum((Decimal(str(trade['commission'])) for trade in result['trades']), Decimal(0))
            net = Decimal(str(result['netPnl']))
            if (not gross.is_finite() or not fees.is_finite() or not net.is_finite() or fees < 0
                    or abs(gross-fees-net) > Decimal('0.000001')):
                raise ValueError('accounting mismatch')
        except (ValueError, KeyError, TypeError) as exc:
            raise ReportInputsUnavailable('REPORT_GROSS_FEE_EVIDENCE_MISSING') from exc
        return {**result, 'complete': True, 'netRealizedPnl': str(result['netPnl']),
                'grossRealizedPnl': str(gross), 'fees': str(fees),
                'priceView': instance.manifest['history']['adjustmentView'],
                'tradeCount': rounds, 'closedLotCount': len(result['trades']),
                'inputManifest': instance.manifest}


def create_report_replay_engine(*, workflow_builder, market_data_client_provider):
    try:
        from ati_shared_sdk.common.historical_runtime import prepared
    except ImportError:
        prepared = None
    return LocalCombinationReplayEngine(workflow_builder=workflow_builder,
        market_data_client_provider=market_data_client_provider, kernel=prepared)
