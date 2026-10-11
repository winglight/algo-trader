"""CSV downloads of the same owner-scoped, filtered workbench summaries."""
import csv
import io

from ati_shared_sdk.common.options.errors import OptionDomainError, require
from .calendar_views import calendar_page
from .operations_views import audit_page
from .queries import LocalQueries
from .repository import row, wire


COMMON = ['basket_id', 'underlying', 'broker', 'environment', 'account_id', 'plan_id', 'plan_version']
FIELDS = {
    'imports': ['import_id', 'bundle_id', 'underlying', 'broker', 'environment', 'account_id',
        'status', 'selection_count', 'resource_version', 'created_at'],
    'baskets': COMMON + ['status', 'template_pins', 'resource_version', 'created_at'],
    'rounds': COMMON + ['round_id', 'trade_date', 'round_no', 'state', 'entry_counted', 'template_pins',
        'resource_version', 'created_at', 'reasons', 'actual_legs', 'effective_stop_value', 'local_observation', 'protection_observation'],
    'calendar': COMMON + ['event_id', 'round_id', 'kind', 'label', 'at', 'expiry_date', 'trade_date',
        'status', 'source', 'overnight', 'template_pins', 'resource_version'],
    'audit': COMMON + ['sequence', 'event_id', 'event_type', 'event_time', 'aggregate_type',
        'aggregate_id', 'aggregate_version'],
}


def csv_cell(value):
    if isinstance(value, (dict, list)):
        value = wire(value)
    if isinstance(value, str) and (value.startswith(('\t','\r','\n')) or value.lstrip().startswith(('=', '+', '-', '@'))):
        return "'" + value
    return value


async def export_list(repository, subject, query, kind):
    require(query.cursor is None, 'EXPORT_CURSOR_UNSUPPORTED', 'Export uses the complete filter, without a page cursor.')
    async def revision():
        async with repository.sessions() as session:
            head = await row(session, 'SELECT sequence FROM option_local_event_cursor WHERE subject=:subject', {'subject':subject})
            return head['sequence'] if head else 0

    expected = await revision()
    def check_revision(actual):
        if actual != expected:
            raise OptionDomainError('EXPORT_SOURCE_CHANGED', 'Records changed during export. Refresh and export again.', status=409)
    cursor, items, as_of = None, [], None
    while True:
        current = query.model_copy(update={'cursor':cursor, 'limit':100})
        if kind == 'imports':
            from .inbox_queries import inbox_page
            page = await inbox_page(repository, subject, current)
        elif kind == 'calendar':
            page = await calendar_page(repository, subject, current)
        elif kind == 'audit':
            page = await audit_page(repository, subject, current)
        else:
            page = await LocalQueries(repository).list(subject, current, rounds=kind == 'rounds')
        check_revision(page['projection_revision'])
        as_of = as_of or page['as_of']
        items.extend(page['items'])
        require(len(items) <= 10000, 'EXPORT_TOO_LARGE', 'Narrow the export to at most 10000 records.')
        cursor = page['next_cursor']
        if cursor is None:
            break
        require(len(items) < 10000, 'EXPORT_TOO_LARGE', 'Narrow the export to at most 10000 records.')
    check_revision(await revision())
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=['report_as_of', 'projection_revision', 'report_filters'] + FIELDS[kind])
    writer.writeheader()
    filters = query.model_dump(mode='json', exclude={'cursor','limit'}, exclude_none=True)
    for item in items:
        values = {**(item.get('protection') or {}), **item, **(item.get('execution_target') or {})}
        cells = {name:csv_cell(values.get(name)) for name in FIELDS[kind]}
        writer.writerow(dict(report_as_of=as_of, projection_revision=expected, report_filters=wire(filters), **cells))
    return output.getvalue(), {'Content-Disposition':f'attachment; filename="options-{kind}.csv"',
        'Cache-Control':'no-store', 'X-Options-As-Of':as_of, 'X-Options-Projection-Revision':str(expected),
        'X-Options-Row-Count':str(len(items))}
