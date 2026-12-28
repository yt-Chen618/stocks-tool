from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Any

from regression_common import (
    ObservedRun,
    build_observed_child_report,
    build_report,
    default_child_timeout_seconds,
    emit_report,
)

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BASE_URL = "http://127.0.0.1:8000"
DEFAULT_ACCOUNT_ID = "LBPT10087357"
DEFAULT_MANIFEST = ROOT / "artifacts" / "operator-platform-v8-manifest.json"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the local Operator Platform Reliability V8 aggregate gate."
    )
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="Running local API base URL.")
    parser.add_argument("--account-id", default=DEFAULT_ACCOUNT_ID, help="Paper broker account id.")
    parser.add_argument(
        "--evidence-dir",
        default=str(ROOT / "artifacts" / "operator-platform-v8"),
        help="Directory for child JSON evidence.",
    )
    parser.add_argument("--json-output", default=str(DEFAULT_MANIFEST), help="Top-level manifest path.")
    return parser.parse_args()


def child_specs(args: argparse.Namespace, evidence_dir: Path) -> list[dict[str, Any]]:
    py_compile_paths = [
        str(path)
        for path in sorted((ROOT / "scripts").glob("*.py"))
        if path.name not in {"__init__.py"}
    ]
    static_dir = ROOT / "src" / "stocks_tool" / "ui" / "static"
    dashboard_js_paths = [
        path.relative_to(static_dir).as_posix()
        for path in sorted(static_dir.rglob("*.js"))
    ]
    dashboard_node_specs = [
        {
            "name": f"dashboard-node-check-{Path(filename).stem}",
            "command": ["node", "--check", str(ROOT / "src" / "stocks_tool" / "ui" / "static" / filename)],
            "cacheable": True,
        }
        for filename in dashboard_js_paths
    ]
    return [
        {"name": "pytest", "command": [sys.executable, "-m", "pytest", "-q"]},
        {
            "name": "py-compile-scripts",
            "command": [sys.executable, "-m", "py_compile", *py_compile_paths],
            "cacheable": True,
        },
        *dashboard_node_specs,
        {"name": "alembic-heads", "command": [sys.executable, "-m", "alembic", "heads"]},
        {"name": "alembic-current", "command": [sys.executable, "-m", "alembic", "current"]},
        {
            "name": "alembic-head-current-match",
            "command": [
                sys.executable, str(ROOT / "scripts" / "check_alembic_head_current.py"),
                "--json-output", str(evidence_dir / "alembic-head-current-match.json"),
            ],
        },
        {"name": "alembic-model-check", "command": [sys.executable, "-m", "alembic", "check"]},
        {
            "name": "worktree-release-inventory",
            "command": [
                sys.executable,
                str(ROOT / "scripts" / "run_regression.py"),
                "worktree-release-inventory",
                "--json-output",
                str(evidence_dir / "worktree-release-inventory.json"),
            ],
        },
        {
            "name": "mock-ui",
            "command": [
                sys.executable,
                str(ROOT / "scripts" / "run_regression.py"),
                "mock-ui",
                "--scenario",
                "all",
                "--json-output",
                str(evidence_dir / "mock-ui.json"),
            ],
        },
        {
            "name": "paper-session-gate",
            "command": [
                sys.executable,
                str(ROOT / "scripts" / "run_regression.py"),
                "paper-session-gate",
                "--base-url",
                args.base_url.rstrip("/"),
                "--account-id",
                args.account_id,
                "--session",
                "full",
                "--strict",
                "--evidence-dir",
                str(evidence_dir / "paper-session-gate"),
                "--json-output",
                str(evidence_dir / "paper-session-gate.json"),
            ],
        },
        {
            "name": "audit-export",
            "command": [
                sys.executable,
                str(ROOT / "scripts" / "run_regression.py"),
                "audit-export",
                "--base-url",
                args.base_url.rstrip("/"),
                "--account-id",
                args.account_id,
                "--json-output",
                str(evidence_dir / "audit-export.json"),
            ],
        },
        {
            "name": "consistency-report",
            "command": [
                sys.executable,
                str(ROOT / "scripts" / "run_regression.py"),
                "consistency-report",
                "--base-url",
                args.base_url.rstrip("/"),
                "--account-id",
                args.account_id,
                "--json-output",
                str(evidence_dir / "consistency-report.json"),
            ],
        },
        {"name": "git-diff-check", "command": ["git", "diff", "--check"], "cacheable": True},
    ]


def run_child(spec: dict[str, Any], observed_run: ObservedRun) -> dict[str, Any]:
    started = time.monotonic()
    child = observed_run.run_child(
        {**spec, "cwd": str(ROOT)},
        timeout_seconds=spec.get("timeout_seconds", default_child_timeout_seconds(spec["name"])),
    )
    return build_observed_child_report(spec, child, started_monotonic=started)


def main() -> None:
    args = parse_args()
    evidence_dir = Path(args.evidence_dir)
    evidence_dir.mkdir(parents=True, exist_ok=True)
    observed_run = ObservedRun(evidence_dir, source_root=ROOT)
    observed_run.start()
    children: list[dict[str, Any]] = []
    failed = False
    try:
        for spec in child_specs(args, evidence_dir):
            child = run_child(spec, observed_run)
            children.append(child)
            if child["returncode"] != 0:
                failed = True
    except Exception as error:
        failed = True
        observed_run.finish("failed", next_action="inspect observability state and child logs", error=str(error))
        raise
    else:
        observed_run.finish("failed" if failed else "passed")
    emit_report(
        build_report(
            script="run_operator_platform_v8_gate.py",
            workflow="operator-platform-v8",
            status="failed" if failed else "passed",
            mode="local",
            target=str(ROOT),
            summary=(
                f"Operator Platform V8 aggregate gate {'failed' if failed else 'passed'} "
                f"with {len(children)} child checks."
            ),
            payload={
                "base_url": args.base_url.rstrip("/"),
                "account_id": args.account_id,
                "evidence_dir": str(evidence_dir),
                "broker_submit_allowed_by_default": False,
                "confirmed_zero_dte_force_scan_included": False,
                "deepseek_call_included": False,
                "children": children,
                "observability": observed_run.payload(),
            },
        ),
        json_output=args.json_output,
    )
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
