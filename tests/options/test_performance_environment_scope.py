"""Default holdings include owned rounds without choosing an execution environment."""
import csv
import io
from copy import deepcopy
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.options.canonical import digest, strict_json_loads
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.options_service.performance import PerformanceQuery, performance_page
from src.options_service.repository import wire
from tests.options.test_performance_grouping import record, Repository


def test_http_query_schema_has_no_implicit_paper_default():
    from fastapi import Depends, FastAPI
    app = FastAPI()

    @app.get('/performance')
    def endpoint(query: PerformanceQuery = Depends()):
        return query

    # The native MCP facade derives query properties from these OpenAPI parameters.
    parameter = next(item for item in app.openapi()['paths']['/performance']['get']['parameters']
        if item['name'] == 'environment')
    assert parameter['required'] is False
    assert parameter['schema'].get('default') is None
    assert {'type':'null'} in parameter['schema']['anyOf']


def scoped_record(identity, environment, subject='owner', **kwargs):
    item = record(identity, basket_id='basket-' + identity, **kwargs)
    item['subject'] = subject
    for payload, hashed in [('round_payload', 'round_hash'), ('payload', 'payload_hash'),
            ('origin_payload', 'origin_hash')]:
        if item[payload] is None:
            continue
        value = strict_json_loads(item[payload])
        if payload == 'round_payload':
            value['entry_request']['context']['environment'] = environment
        elif payload == 'payload':
            value['execution_target']['environment'] = environment
        else:
            value['subject'] = subject
        item.update({payload:wire(value), hashed:digest(value)})
    return item


class ScopedRepository(Repository):
    """Capture real query SQL and apply its subject/environment predicates to fixtures."""
    async def execute(self, sql, params):
        self.calls.append((sql, params))
        assert 'b.subject=:subject' in sql
        assert ('j.environment=:environment' in sql) == ('environment' in params)
        selected = [deepcopy(item) for item in self.records if item['subject'] == params['subject']
            and ('environment' not in params or strict_json_loads(item['round_payload'])[
                'entry_request']['context']['environment'] == params['environment'])]
        return SimpleNamespace(mappings=lambda:SimpleNamespace(all=lambda:selected))


@pytest.mark.asyncio
async def test_default_rounds_keep_both_environments_and_immutable_economic_facts():
    repo = ScopedRepository([scoped_record('paper', 'PAPER', net='11'),
        scoped_record('live', 'LIVE', net='-4'), scoped_record('foreign', 'LIVE', subject='other')])
    query = PerformanceQuery(view='rounds', include_position_legs=True)
    assert query.environment is None
    result = await performance_page(repo, 'owner', query)
    assert [(v['round_id'], v['execution_target']['environment'], v['net_pnl'])
        for v in result['items']] == [('paper', 'PAPER', '11'), ('live', 'LIVE', '-4')]
    assert result['environment'] is None and result['filters']['environment'] is None
    rows = list(csv.DictReader(io.StringIO(await performance_page(repo, 'owner', query, export=True))))
    assert [(v['round_id'], v['environment']) for v in rows] == [('paper', 'PAPER'), ('live', 'LIVE')]
    other = await performance_page(repo, 'other', query)
    assert [v['round_id'] for v in other['items']] == ['foreign']


@pytest.mark.asyncio
@pytest.mark.parametrize('environment', ['PAPER', 'LIVE'])
@pytest.mark.parametrize('view', ['rounds', 'structures', 'baskets'])
async def test_explicit_historical_filter_and_dropdowns_keep_environment_scope(environment, view):
    repo = ScopedRepository([scoped_record('paper', 'PAPER'),
        scoped_record('live', 'LIVE', structure='LONG_PUT'), scoped_record('foreign', environment, subject='other')])
    result = await performance_page(repo, 'owner', PerformanceQuery(view=view, environment=environment))
    assert len(result['items']) == 1
    assert result['summary']['closed_rounds'] == 1
    assert all(params['environment'] == environment for _, params in repo.calls)
    if view != 'rounds':
        assert [v['id'] for v in result['strategy_templates']] == [
            'LONG_CALL' if environment == 'PAPER' else 'LONG_PUT']


@pytest.mark.asyncio
@pytest.mark.parametrize('view', ['rounds', 'structures', 'baskets'])
async def test_missing_closed_and_dropdowns_work_without_environment(view):
    repo = ScopedRepository([scoped_record('paper', 'PAPER'), scoped_record('live', 'LIVE', pending=True),
        scoped_record('stale', 'LIVE', stale=True), scoped_record('foreign', 'LIVE', subject='other', pending=True)])
    result = await performance_page(repo, 'owner', PerformanceQuery(view=view))
    assert result['summary']['pending_closed_rounds'] == 2
    assert result['summary']['coverage'] == 'PARTIAL'
    assert result['pending_projection_rounds'] == 2
    assert all('environment' not in params for _, params in repo.calls)


@pytest.mark.asyncio
async def test_cursor_cannot_cross_environment_filter_or_subject():
    repo = ScopedRepository([scoped_record('paper', 'PAPER'), scoped_record('live', 'LIVE')])
    query = PerformanceQuery(view='rounds', limit=1)
    first = await performance_page(repo, 'owner', query)
    cursor = first['next_cursor']
    second = await performance_page(repo, 'owner', query.model_copy(update={'cursor':cursor}))
    assert [v['round_id'] for v in second['items']] == ['live']
    for subject, environment in [('owner', 'PAPER'), ('owner', 'LIVE'), ('other', None)]:
        with pytest.raises(OptionDomainError) as error:
            await performance_page(repo, subject, query.model_copy(update={'cursor':cursor, 'environment':environment}))
        assert error.value.code == 'QUERY_CURSOR_INVALID'
