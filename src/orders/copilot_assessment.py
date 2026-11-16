"""Projection of normalized native submissions; never accepts browser policy."""
def asset_class(sec_type):
    kind=str(sec_type or 'STK').upper()
    if kind in {'OPT','FOP'}:return 'OPTIONS'
    if kind=='FUT':return 'FUTURE'
    if kind.startswith('CRYPTO'):return 'CRYPTO'
    return 'STOCK'


def subject(submission,sec_type):
    def value(item):return item.value if hasattr(item,'value') else item
    return dict(instrument=submission.symbol,assetClass=asset_class(sec_type),order={
        name:value(getattr(submission,name,None)) for name in ('side','quantity','order_type','limit_price','stop_price','sec_type',
            'local_symbol','last_trade_date','contract_fingerprint','currency','exchange','tif','strategy','workflow_id','spec_hash','deployment_id')})


async def post_event(gate,record,event,*,event_time=None,fill_delta=None):
    """A committed native order/fill triggers an opinion; never admission."""
    if gate is None or record.reduce_only:return
    import logging
    from ati_shared_sdk.common.copilot_assessments import digest
    payload=dict(orderId=record.id,orderReference=record.command_id,
        instrument=record.underlying_symbol or record.symbol,event=event,eventTime=event_time,
        order=dict(symbol=record.symbol,side=record.side.value if record.side else record.action,
            quantity=record.quantity_decimal or record.quantity,filledQuantity=record.filled_quantity,
            averageFillPrice=record.avg_fill_price,fillDelta=fill_delta,status=record.status.value,
            source=record.order_source.value if record.order_source else None,localSymbol=record.local_symbol))
    try:
        policy=await gate.repository.policy()
        if policy.mode=='OFF' or (event=='SUBMITTED' and policy.mode!='ADVISORY'):return
        identity=digest([record.id,event,event_time,record.filled_quantity,fill_delta])
        await gate.admit(asset_class(record.sec_type),'order-event:'+identity,payload,event_type='ORDER_EVENT')
    except Exception:
        logging.getLogger(__name__).exception('copilot.post_assessment.unavailable',extra={'orders.order_id':record.id,'copilot.event_type':event})
