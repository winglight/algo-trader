from __future__ import annotations

from io import StringIO

from scripts.validation.phase4_log_audit import audit_stream


SECRETS = ("api-key-12345678", "secret-12345678", "passphrase-12345678")


def test_clean_read_only_log_counts_retries_without_failing_secret_scan() -> None:
    stats = audit_stream(
        StringIO(
            '{"message":"Broker stream iterator failed; retrying stream"}\n'
            'INFO "POST /broker/market/snapshot HTTP/1.1" 200\n'
        ),
        secrets=SECRETS,
    )

    assert stats.public_stream_retries == 1
    assert stats.mutation_requests == 0
    assert stats.exact_secret_matches == 0
    assert stats.sensitive_header_matches == 0


def test_audit_detects_exact_secret_headers_signatures_mutations_and_anomalies() -> None:
    stats = audit_stream(
        StringIO(
            'leak=api-key-12345678\n'
            'OK-ACCESS-SIGN: redacted\n'
            'request_signature=redacted\n'
            'INFO "POST /broker/v2/orders HTTP/1.1" 200\n'
            'event=broker.crypto.order_unknown\n'
        ),
        secrets=SECRETS,
    )

    assert stats.exact_secret_matches == 1
    assert stats.sensitive_header_matches == 1
    assert stats.signed_material_matches == 1
    assert stats.mutation_requests == 1
    assert stats.anomaly_events["broker.crypto.order_unknown"] == 1
