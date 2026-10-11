"""Bounded CSV downloads of the same owner-scoped round evidence queries."""
import csv
import io

from ati_shared_sdk.common.options.errors import require
from .delivery_views import delivery_page
from .execution_views import round_orders_evidence
from .list_exports import csv_cell
from .reconciliation_views import lifecycle_page, reconciliation_page
from .repository import wire
from .round_queries import round_filters


FIELDS = {
    'reconciliation':['kind','source','identity','reasons','facts','evidence_sources'],
    'lifecycle':['sequence','event_ref','kind','source','revision','correction_of_revision','contract_id','effective_at',
        'effective_date','allocated_at','disposition','review_required','signed_option_contracts_delta','delivered_shares','cash_delta','reversed'],
    'deliveries':['lot_id','source_option_lot_id','delivery_event_id','event_ref','contract_id','leg_id','underlying','source','revision',
        'signed_delivered_shares','signed_remaining_shares','closed_shares','reserved_close_shares','available_shares','cash_delta',
        'effective_at','effective_date','allocated_at','financial_sequence'],
}


def round_csv(page, query, kind):
    common = ['report_as_of','report_filters','checkpoint','snapshot_financial_sequence','source_state','round_id','basket_id',
        'broker','environment','account_id','round_state','trade_date','underlying','plan_id','plan_version','template_pins']
    fields = common + [name for name in FIELDS[kind] if name not in common]
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=fields)
    writer.writeheader()
    metadata = {**page, **page['execution_target'], 'report_as_of':page['as_of'],
        'report_filters':wire(query.model_dump(mode='json', exclude={'cursor','limit'}, exclude_none=True))}
    for item in page['items']:
        values = {**metadata, **item}
        writer.writerow({name:csv_cell(values.get(name)) for name in fields})
    return output.getvalue(), {'Content-Disposition':f'attachment; filename="options-{kind}.csv"',
        'Cache-Control':'no-store', 'X-Options-As-Of':page['as_of'], 'X-Options-Row-Count':str(len(page['items']))}


async def round_export(service, round_id, subject, query, kind):
    round_filters(query)
    require(query.cursor is None, 'EXPORT_CURSOR_UNSUPPORTED', 'Export uses the complete filter, without a page cursor.')
    if kind == 'reconciliation':
        # Current issues are assembled once; never stitch mutable observations.
        page = await reconciliation_page(service,round_id,subject,query=query.model_copy(update={'limit':10001}))
        require(len(page['items']) <= 10000 and page['next_cursor'] is None, 'EXPORT_TOO_LARGE', 'At most 10000 issues can be exported.')
        page['as_of'] = page['checked_at']
        return round_csv(page,query,kind)
    head, observed_at = None, None
    if kind == 'lifecycle':
        _, _, evidence = await round_orders_evidence(service,round_id,subject)
        head = evidence.protection.financial_sequence if evidence is not None else 0
        observed_at = evidence.protection.ownership.as_of if evidence is not None else None
    cursor, items, scanned, first = None, [], 0, None
    while True:
        current = query.model_copy(update={'cursor':cursor,'limit':min(100,10000-scanned)})
        page = await (lifecycle_page if kind == 'lifecycle' else delivery_page)(service,round_id,subject,query=current)
        first = first or page
        scanned += page['source_count']
        require(scanned <= 10000, 'EXPORT_TOO_LARGE', 'This export scans at most 10000 source records.')
        items.extend(item for item in page['items'] if head is None or item['sequence'] <= head)
        require(len(items) <= 10000, 'EXPORT_TOO_LARGE', 'At most 10000 records can be exported.')
        following = page['next_cursor']
        if following is None or head is not None and page.get('account_sequence',0) >= head:
            break
        require(scanned < 10000, 'EXPORT_TOO_LARGE', 'This export scans at most 10000 source records.')
        require(following != cursor, 'QUERY_CURSOR_INVALID', 'Export source cursor did not advance.')
        cursor = following
    first = {**first, 'items':items, 'next_cursor':None}
    if head is not None:
        first['snapshot_financial_sequence'] = head
        if observed_at is not None:
            first['as_of'] = observed_at
    return round_csv(first,query,kind)
