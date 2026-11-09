from src.server.order_views import order_list_view


def test_list_keeps_identity_and_ledger_quality_but_never_files_or_diagnostics():
    result = order_list_view({'id': 7, 'adapter_id': 'test', 'symbol': 'MNQ', 'deployment_id': 4,
        'pnl': None, 'pnl_quality': 'INCOMPLETE', 'raw_payload': {'file': 'large'},
        'metadata': {'file_bytes': 'large'}, 'pricing_trace_json': {'trace': 'large'},
        'adapter_metadata': {'broker': 'large'}, 'notes': 'detail only'})
    assert result == {'id': 7, 'adapter_id': 'test', 'symbol': 'MNQ', 'deployment_id': 4, 'pnl_quality': 'INCOMPLETE'}
