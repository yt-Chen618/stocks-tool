from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

sys.path.append(str(Path(__file__).resolve().parents[1] / "scripts"))
import run_paper_session_gate as gate
import run_operator_platform_v8_gate as v8


ACCOUNT = "LBPT10087357"
TARGET = "http://127.0.0.1:19999"


def evidence():
    return {
        "workflow": "consistency-report", "status": "passed", "target": TARGET,
        "mode": "paper", "generated_at": datetime.now(timezone.utc).isoformat(),
        "paper_session_run_id": "this-run", "payload": {
            "account_id": ACCOUNT, "consistency": {"status": "pass", "check_count": 3},
            "broker_order_submit_allowed": False,
            "local_repair_executed": False, "destructive_actions_executed": False,
        },
    }


def run(tmp_path, *, report=None, prior=False):
    file = tmp_path / "test.json"
    if prior:
        file.write_text(json.dumps(evidence()), encoding="utf-8")
    source = "pass"
    if report is not None:
        source = f"from pathlib import Path; Path({str(file)!r}).write_text({report!r}, encoding='utf-8')"
    return gate.run_child(
        [sys.executable, "-c", source], file, timeout_seconds=10, workflow="consistency-report",
        account_id=ACCOUNT, base_url=TARGET, session_run_id="this-run",
    )


@pytest.mark.parametrize(("report", "prior"), [(None, True), (None, False), ("not JSON", False), ("{}", False)])
def test_missing_malformed_and_stale_reports_do_not_pass_on_exit_zero(tmp_path, report, prior):
    result = run(tmp_path, report=report, prior=prior)
    assert result["status"] == "failed" and result["error"]


@pytest.mark.parametrize("field,value", [
    ("workflow","other"), ("paper_session_run_id","old"), ("mode","executed"),
    ("target","another"), ("generated_at","2000-01-01T00:00:00Z"), ("status", "unknown"),
    ("account_id","other"), ("consistency",{}),
])
def test_child_identity_and_consistency_required(tmp_path, field, value):
    report = evidence()
    target = report["payload"] if field in report["payload"] else report
    target[field] = value
    assert run(tmp_path, report=json.dumps(report))["status"] == "failed"


def test_matching_paper_evidence_passes_and_flags_are_required(tmp_path):
    child = run(tmp_path, report=json.dumps(evidence()))
    assert child["status"] == "passed"
    child["name"] = "consistency-report"
    assert gate.strict_violations([child]) == []
    del child["local_repair_executed"]
    assert gate.strict_violations([child])


def test_v8_requires_head_match_and_model_check(tmp_path):
    specs = v8.child_specs(SimpleNamespace(base_url=TARGET, account_id=ACCOUNT), tmp_path)
    commands = {spec["name"]: spec["command"] for spec in specs}
    assert any("check_alembic_head_current.py" in str(arg) for arg in commands["alembic-head-current-match"])
    assert commands["alembic-model-check"][-2:] == ["alembic", "check"]


@pytest.mark.parametrize("workflow", [
    "bull-put-real-paper", "unattended-status", "bull-put-readiness", "audit-export",
    "zero-dte-lottery-drill", "bull-put-recovery-drill", "consistency-report",
])
def test_identity_alone_is_not_sufficient_without_workflow_evidence(tmp_path, workflow):
    report = evidence()
    report["workflow"] = gate.REPORT_WORKFLOWS.get(workflow, workflow)
    if workflow == "bull-put-real-paper":
        report["mode"] = "dry-run"
    report["payload"]["consistency"]["coverage_complete"] = False
    file = tmp_path / "fixture.json"
    file.write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(ValueError):
        gate.load_report(
            file, workflow=workflow, account_id=ACCOUNT, base_url=TARGET,
            session_run_id="this-run", started_at=datetime(2025, 1, 1, tzinfo=timezone.utc),
        )


def test_failed_browser_process_does_not_report_completed(monkeypatch):
    import run_mock_ui_order_regression as mock

    monkeypatch.setattr(mock, "resolve_playwright_core", lambda:"fake")
    monkeypatch.setattr(mock, "resolve_node", lambda:"node")
    monkeypatch.setattr(mock, "run_bounded_process", lambda *a, **k: SimpleNamespace(
        status="completed", returncode=1, stdout="", stderr="DOM assertion failed", cleanup=None,
    ))
    with pytest.raises(mock.RegressionError) as error:
        mock.run_browser_flow(TARGET)
    assert error.value.process_status == "failed"
