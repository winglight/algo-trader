from __future__ import annotations

import json
import os
from argparse import Namespace
from pathlib import Path

import pytest

from scripts.validation.phase8_broker_e2e import (
    EvidenceRecorder,
    Phase8Error,
    account_fingerprint,
    build_parser,
    latest_price,
    position_quantity,
    read_secret_file,
    require_paper_approval,
    require_switch_approval,
    sanitize,
)


def _secret(tmp_path: Path, value: str = "value") -> Path:
    path = tmp_path / "secret"
    path.write_text(value, encoding="utf-8")
    path.chmod(0o600)
    return path


def test_secret_file_requires_regular_single_line_mode_600_or_400(tmp_path: Path) -> None:
    path = _secret(tmp_path)
    assert read_secret_file(str(path)) == "value"
    path.chmod(0o400)
    assert read_secret_file(str(path)) == "value"
    path.chmod(0o644)
    with pytest.raises(Phase8Error, match="0400 or 0600"):
        read_secret_file(str(path))


def test_secret_file_rejects_symlink_empty_and_multiline(tmp_path: Path) -> None:
    target = _secret(tmp_path)
    link = tmp_path / "link"
    link.symlink_to(target)
    with pytest.raises(Phase8Error, match="non-symlink"):
        read_secret_file(str(link))
    target.write_text("", encoding="utf-8")
    with pytest.raises(Phase8Error, match="exactly one"):
        read_secret_file(str(target))
    target.write_text("a\nb\n", encoding="utf-8")
    with pytest.raises(Phase8Error, match="exactly one"):
        read_secret_file(str(target))


def test_sanitize_redacts_secrets_and_fingerprints_accounts() -> None:
    payload = {
        "password": "pw",
        "access_token": "token",
        "nested": {"secret_key": "secret", "account": "paper-account"},
    }
    result = sanitize(payload, "run-1")
    assert result["password"] == "[REDACTED]"
    assert result["access_token"] == "[REDACTED]"
    assert result["nested"]["secret_key"] == "[REDACTED]"
    assert result["nested"]["account"].startswith("account_fp:")
    assert result["nested"]["account"] == account_fingerprint("paper-account", "run-1")


def test_sanitize_preserves_structured_account_service_projection() -> None:
    payload = {
        "services": {
            "account": {
                "name": "account",
                "url": "http://account-service:8100",
                "access_token": "must-not-leak",
            }
        }
    }
    result = sanitize(payload, "run-1")
    assert result["services"]["account"]["name"] == "account"
    assert result["services"]["account"]["url"] == "http://account-service:8100"
    assert result["services"]["account"]["access_token"] == "[REDACTED]"


def test_evidence_is_mode_600_and_tracks_only_same_run_orders(tmp_path: Path) -> None:
    recorder = EvidenceRecorder(tmp_path, "run-1")
    recorder.emit("limit_order_submitted", {"order": {"id": 42, "account": "acct"}})
    assert recorder.submitted_order_ids() == {42}
    assert oct(os.stat(recorder.path).st_mode & 0o777) == "0o600"
    content = recorder.path.read_text(encoding="utf-8")
    assert "acct" not in content
    record = json.loads(content)
    assert record["payload"]["order"]["account"].startswith("account_fp:")


@pytest.mark.parametrize("run_id", ["../escape", "/absolute", " space", "", "a" * 65])
def test_evidence_rejects_unsafe_run_id(tmp_path: Path, run_id: str) -> None:
    with pytest.raises(Phase8Error, match="run-id"):
        EvidenceRecorder(tmp_path, run_id)


def test_approval_guards_fail_closed() -> None:
    with pytest.raises(Phase8Error, match="paper-orders-approved"):
        require_paper_approval(Namespace(paper_orders_approved=False, approval_reference="approved"))
    with pytest.raises(Phase8Error, match="approval-reference"):
        require_paper_approval(Namespace(paper_orders_approved=True, approval_reference=""))
    with pytest.raises(Phase8Error, match="switches-approved"):
        require_switch_approval(Namespace(switches_approved=False, approval_reference="approved"))
    with pytest.raises(Phase8Error, match="approval-reference"):
        require_switch_approval(Namespace(switches_approved=True, approval_reference=""))


def test_positions_support_account_and_runner_shapes() -> None:
    assert position_quantity({"positions": [{"symbol": "AAPL", "position": 1}]}, "AAPL") == 1
    assert position_quantity([{"symbol": "AAPL", "qty": "2"}], "AAPL") == 2
    assert position_quantity({"items": [{"symbol": "SPY", "quantity": -1}]}, "SPY") == -1
    assert position_quantity([], "AAPL") == 0


def test_latest_price_requires_positive_numeric_value() -> None:
    assert latest_price({"price": "123.45"}) == 123.45
    assert latest_price({"last_price": 10}) == 10
    with pytest.raises(Phase8Error, match="positive"):
        latest_price({"price": 0})


def test_cli_has_no_plaintext_password_and_fixed_mutation_choices() -> None:
    parser = build_parser()
    help_text = parser.format_help()
    assert "--admin-password-file" in help_text
    assert "--admin-password " not in help_text
    args = parser.parse_args(
        [
            "--admin-password-file",
            "/secure/password",
            "--run-id",
            "run-1",
            "submit-market",
            "--symbol",
            "AAPL",
            "--side",
            "BUY",
        ]
    )
    assert args.symbol == "AAPL"
    assert args.side == "BUY"
    with pytest.raises(SystemExit):
        parser.parse_args(
            [
                "--admin-password-file",
                "/secure/password",
                "--run-id",
                "run-1",
                "submit-market",
                "--symbol",
                "BTC",
                "--side",
                "BUY",
            ]
        )
