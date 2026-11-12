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
