"""Bounded, allowlisted diagnostics from retained owner-scoped Local facts."""

import re

from ati_shared_sdk.common.options.canonical import digest, utc_datetime
from ati_shared_sdk.common.options.errors import OptionDomainError
from .operations_views import AuditQuery, audit_page, health_view
from .queries import ListOptions


def code(value):
    return value if isinstance(value, str) and re.fullmatch(r'[A-Z][A-Z0-9_]{0,127}', value) else None


def timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        utc_datetime(value)
    except OptionDomainError:
        return None
    return value


async def diagnostic_report(service, subject, workers, round_id=None):
    # Authorize before reading selected-round content. No service/broker calls,
    # retries or consent writes are part of this export.
    selected = await service.repository.round(round_id, subject) if round_id else None
    basket = selected['basket_id'] if selected else None
    health = await health_view(service, subject, ListOptions(basket_id=basket, limit=50), workers)
    audit = await audit_page(service.repository, subject, AuditQuery(basket_id=basket, limit=50, sort='time'), include_trace=True)
    def alias(value):
        return digest(['options-diagnostics/v1', subject, value]) if value is not None else None
    round_page = health['rounds']
    report = dict(schema='option.local-diagnostics/v1', as_of=health['as_of'],
        owner_ref=alias(subject), scope='ROUND' if selected else 'USER',
        observation_basis='LOCAL_RETAINED_FACTS_AND_CURRENT_PROCESS',
        database_status=health['database_status'],
        new_entry_enabled=health['new_entry_enabled'],
        workers={name:dict(state=code(item.get('state')), last_cycle_at=timestamp(item.get('last_cycle_at')),
            last_error=(code(item.get('last_error')) or 'UNCLASSIFIED_ERROR') if item.get('last_error') else None)
            for name,item in health['workers'].items()},
        dependencies=health['dependencies'], controls=health['controls'], research_outbox=health['research_outbox'],
        round_states=health['round_states'],
        rounds=[dict(round_ref=alias(item['round_id']), basket_ref=alias(item['basket_id']),
            state=code(item['state']), resource_version=item['resource_version'], round_no=item['round_no'],
            plan_version=item['plan_version'],
            local_observation=dict(last_successful_at=timestamp((item.get('local_observation') or {}).get('last_successful_at')),
                last_attempt_at=timestamp((item.get('local_observation') or {}).get('last_attempt_at')),
                last_error=code((item.get('local_observation') or {}).get('last_error'))), reasons=[code(reason) or 'UNCLASSIFIED_ERROR' for reason in item.get('reasons',[])])
            for item in round_page['items']],
        audit=[dict(sequence=item['sequence'], event_ref=alias(item['event_id']), event_type=item['event_type'],
            event_time=item['event_time'], object_type=item['aggregate_type'], object_ref=alias(item['aggregate_id']),
            object_version=item['aggregate_version'], command_ref=alias(item['causation_command_id']),
            input_hash=item['payload_hash']) for item in audit['items']],
        coverage=dict(round_limit=50, more_rounds=round_page['next_cursor'] is not None,
            audit_limit=50, more_audit=audit['next_cursor'] is not None, audit_as_of=audit['as_of'],
            atomic_snapshot=False), selected_round=None)
    if selected:
        preparation = selected.get('preparation') or {}
        protection = selected.get('protection') or preparation.get('protection') or {}
        session = protection.get('session') or {}
        authority = preparation.get('protection',{}).get('entry_authorization') or {}
        evidence = authority.get('risk_evidence') or {}
        market = protection.get('market_evidence') or evidence.get('market') or {}
        observed = timestamp(market.get('observed_at'))
        age = (utc_datetime(health['as_of']) - utc_datetime(observed)).total_seconds() if observed else None
        report['selected_round'] = dict(round_ref=alias(round_id), basket_ref=alias(basket),
            resource_version=selected['resource_version'], state=code(selected['state']),
            input_hash=preparation.get('request_hash'), risk_evidence_hash=evidence.get('evidence_hash'),
            plan_hash=session.get('plan_hash'), market_snapshot_hash=market.get('snapshot_hash'),
            capability_revision_ref=alias(market.get('capability_revision')),
            orders_checkpoint_ref=alias(session.get('orders_checkpoint')), account_checkpoint_ref=alias(session.get('account_checkpoint')),
            close_intent_ref=alias(protection.get('active_close_intent_id')),
            close_authorization_hash=digest(protection['close_authorization']) if protection.get('close_authorization') else None,
            session_ref=alias(session.get('protection_session_id')), reservation_ref=alias(protection.get('reservation_id')),
            local_observation=dict(last_successful_at=timestamp((selected.get('local_observation') or {}).get('last_successful_at')),
                last_attempt_at=timestamp((selected.get('local_observation') or {}).get('last_attempt_at')),
                last_error=code((selected.get('local_observation') or {}).get('last_error'))),
            protection_evaluated_at=timestamp((protection.get('last_evaluation') or {}).get('evaluated_at')),
            protection_state=code(session.get('status')), protection_version=session.get('resource_version'),
            protection_lease_expires_at=timestamp(session.get('lease_expires_at')),
            market_observed_at=observed, market_age_at_export_ms=int(age*1000) if age is not None and age >= 0 else None,
            reasons=[code(reason) or 'UNCLASSIFIED_ERROR' for reason in selected.get('reasons',[])])
    report['content_hash'] = digest(report)
    return report
