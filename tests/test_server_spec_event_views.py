from src.server.spec_views import runtime_event_workspace_view


def test_event_list_omits_payload_files_and_unused_identifiers():
    source = {'items': [{'id': 1, 'deploymentId': 25, 'eventName': 'HOLD',
                         'severity': 'info', 'occurredAt': '2026-11-10T00:00:00Z',
                         'payload': {'file': 'sensitive evidence body'}, 'runId': 'private-run',
                         'correlationId': 'unused'}]}
    assert runtime_event_workspace_view(source) == {'items': [{
        'id': 1, 'deploymentId': 25, 'eventName': 'HOLD', 'severity': 'info',
        'occurredAt': '2026-11-10T00:00:00Z'}]}
    assert 'payload' in source['items'][0]
