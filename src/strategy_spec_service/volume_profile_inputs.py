"""Causal Volume Profile input admission and committed-change retry hints.

This gate never repairs bars or relaxes the shared evaluator's integrity rules.
The complete graph still validates its complete historical frame before trading.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime, timedelta, timezone
from collections.abc import Mapping, Sequence

from ati_shared_sdk.common.strategy_semantics.price_distribution import PriceDistributionError
from ati_shared_sdk.common.strategy_semantics.volume_profile import (
    compile_volume_profile_config, evaluate_volume_profile,
)
from ati_shared_sdk.common.workflow_timeframes import (
    normalize_workflow_timeframe_token, workflow_timeframe_seconds,
)

WAIT_CODES = frozenset({"volume_profile_distribution_incomplete", "volume_profile_volume_mismatch"})


def stamp(value):
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        return stamp(datetime.fromisoformat(str(value).replace('Z', '+00:00')))
    except (TypeError, ValueError):
        return None


def _rows(source, inputs):
    raw = inputs.get(source['nodeId']) or []
    if isinstance(raw, Mapping):
        raw = raw.get('bars') or []
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    seconds = workflow_timeframe_seconds(source['timeframe'])
    result = []
    for row in raw:
        if not isinstance(row, Mapping):
            continue
        start = stamp(row.get('timestamp') or row.get('time'))
        end = stamp(row.get('end')) or (start + timedelta(seconds=seconds) if start else None)
        if start is None or end is None:
            continue
        result.append({**row, 'symbol': row.get('symbol') or source['symbol'],
                       'timeframe': row.get('timeframe') or source['timeframe'],
                       'timestamp': start.isoformat(), 'end': end.isoformat()})
    return result


def bindings(workflow):
    """Only direct, explicit bar edges can be pre-admitted; other graphs retain native validation."""
    nodes = {n.node_id: n for n in getattr(workflow, 'nodes', [])}
    for node in nodes.values():
        if node.type != 'feature.volume_profile' or not node.enabled:
            continue
        if node.config.get('distributionInputMode') != 'distribution_bars':
            continue
        sources = {}
        for edge in getattr(workflow, 'edges', []):
            source = nodes.get(edge.from_node_id)
            if (edge.to_node_id != node.node_id or edge.to_input_key not in {'anchorBars', 'distributionBars'}
                    or source is None or source.type not in {'source.market_bars', 'input.market_bars'}
                    or edge.from_path not in {'$.data.bars', '$.bars'}):
                continue
            if edge.to_input_key in sources:
                sources[edge.to_input_key] = None
                continue
            sources[edge.to_input_key] = {'nodeId': source.node_id,
                'symbol': str(source.config.get('symbol') or workflow.execution_profile.symbol or '').upper(),
                'timeframe': normalize_workflow_timeframe_token(source.config.get('timeframe') or workflow.execution_profile.timeframe)}
        if all(sources.get(port) and workflow_timeframe_seconds(sources[port]['timeframe'])
               for port in ('anchorBars', 'distributionBars')):
            yield node, sources


def fingerprint(wait, inputs):
    """Hash the exact blocked bucket; future/open bars cannot cause a retry."""
    start, end = stamp(wait['anchorStart']), stamp(wait['anchorEnd'])
    packet = []
    for source in wait['sources']:
        rows = []
        for row in _rows(source, inputs):
            if (stamp(row['end']) <= end and stamp(row['timestamp']) >= start
                    and row.get('is_closed', row.get('isClosed', True)) is not False):
                evidence = {k: row.get(k) for k in ('symbol', 'timestamp', 'end', 'open', 'high', 'low', 'close', 'volume')}
                for key in ('availableAt', 'revisionAvailableAt'):
                    if key in row:
                        evidence[key] = row[key]
                rows.append(evidence)
        packet.append({'nodeId': source['nodeId'], 'rows': rows})
    return hashlib.sha256(json.dumps(packet, sort_keys=True, default=str, separators=(',', ':')).encode()).hexdigest()


def inspect_inputs(workflow, inputs, *, failed_node_id=None, anchor_index=None):
    """Defer a pending decision until its anchor and constituent bars agree.

    The shared evaluator checks the same saved coverage and volume tolerances.
    Its one-anchor invocation skips profile history calculation, not validation.
    """
    for node, sources in bindings(workflow):
        if failed_node_id is not None and node.node_id != failed_node_id:
            continue
        anchors = _rows(sources['anchorBars'], inputs)
        distributions = _rows(sources['distributionBars'], inputs)
        if not anchors or not distributions:
            # Preserve the existing missing-history recovery path. Rendezvous
            # only applies after both source histories have been admitted.
            continue
        index = len(anchors) - 1 if anchor_index is None else anchor_index
        if not 0 <= index < len(anchors):
            continue
        anchor = anchors[index]
        seconds = workflow_timeframe_seconds(sources['anchorBars']['timeframe'])
        detail_seconds = workflow_timeframe_seconds(sources['distributionBars']['timeframe'])
        end = stamp(anchor['end'])
        start = end - timedelta(seconds=seconds)
        detail = [r for r in distributions
                  if start - timedelta(seconds=detail_seconds) < stamp(r['end']) <= end]
        wait = {'nodeId': node.node_id, 'anchorStart': start.isoformat(), 'anchorEnd': end.isoformat(),
                'sources': [sources['anchorBars'], sources['distributionBars']]}
        try:
            spec = compile_volume_profile_config(node.config)
            # Missing leading constituents must not be confused with the
            # evaluator's allowed incomplete *historical-prefix* warmup.
            members = [r for r in detail if stamp(r['end']) > start]
            expected = seconds // detail_seconds if detail_seconds and seconds % detail_seconds == 0 else 0
            if expected and len(members) / expected + 1e-12 < spec.minimum_coverage_ratio:
                raise PriceDistributionError('volume_profile_distribution_incomplete',
                    f'Closed anchor has {len(members)}/{expected} constituent bars; waiting for committed source data.', path='distributionBars')
            evaluate_volume_profile([anchor], detail or None, spec)
        except PriceDistributionError as exc:
            if exc.code not in WAIT_CODES:
                continue  # Configuration, clock and other faults retain native failure semantics.
            wait.update(code=exc.code, detail=str(exc), inputFingerprint=fingerprint(wait, inputs))
            return wait
    return None


def inspect_failed_inputs(workflow, inputs, node_runs):
    for run in node_runs or []:
        if getattr(run, 'node_type', None) != 'feature.volume_profile' or run.status != 'failed':
            continue
        error = str(run.error or '')
        if not any(error.startswith(code) for code in WAIT_CODES):
            continue
        index = re.search(r'anchorBars\[(\d+)\]', error)
        if index:
            return inspect_inputs(workflow, inputs, failed_node_id=run.node_id,
                                  anchor_index=int(index.group(1)))
    return None


async def changed_wait_inputs(wait, cache, *, now=None):
    """Read only a bounded tail covering this bucket, after a committed hint."""
    now = now or datetime.now(timezone.utc)
    start = stamp(wait['anchorStart'])
    inputs = {}
    for source in wait['sources']:
        seconds = workflow_timeframe_seconds(source['timeframe'])
        limit = max(2, math.ceil(max(0, (now - start).total_seconds()) / seconds) + 2)
        inputs[source['nodeId']] = await cache.read_bars(
            symbol=source['symbol'], timeframe=source['timeframe'], limit=limit)
    return fingerprint(wait, inputs) != wait['inputFingerprint']


async def wait_for_input_change(cursor, deployment_id, subjects):
    """Block on push only; ordinary bar revisions never need a polling timer."""
    while True:
        hints = await cursor.wait()
        if any(topic == 'runtime.resync' or topic == 'strategy_spec.deployment'
               and subject in {str(deployment_id), '*'} for topic, subject in hints):
            return 'deployment'
        if any(topic == 'market.history' and subject in subjects for topic, subject in hints):
            return 'history'
