"""Aggregate Tool_py translation status separately from official TRACTOR scores."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _pid_is_alive(value: Any) -> bool:
    try:
        pid = int(value)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def aggregate_run_reports(run_root: str | Path) -> dict[str, Any]:
    root = Path(run_root).expanduser().resolve(strict=False)
    translation_files = sorted(root.glob("cases/*/*/*/translation_state.json"))
    manifest = _read_json(root / "run_manifest.json") or {}
    try:
        selected_total = max(len(translation_files), int(manifest.get("case_count", 0) or 0))
    except (TypeError, ValueError):
        selected_total = len(translation_files)
    translation_pending = max(0, selected_total - len(translation_files))
    translation_passed = 0
    translation_failed = 0
    translation_running = 0
    translation_interrupted = 0
    elapsed = 0.0
    official_passed = 0
    official_failed = 0
    official_not_run = translation_pending
    vectors = {"tests": 0, "passed": 0, "failed": 0, "errors": 0, "skipped": 0}
    cases = []

    for state_path in translation_files:
        state = _read_json(state_path) or {"status": "incomplete"}
        status = str(state.get("status", "") or "incomplete")
        if status == "running" and not _pid_is_alive(state.get("owner_pid")):
            state = dict(state)
            state["status"] = "interrupted"
            state["interruption_reason"] = "translation owner process is not running"
            status = "interrupted"
        if status == "pass":
            translation_passed += 1
        elif status == "running":
            translation_running += 1
        elif status == "interrupted":
            translation_interrupted += 1
        else:
            translation_failed += 1
        try:
            elapsed += float(state.get("elapsed_seconds", 0) or 0)
        except (TypeError, ValueError):
            pass

        evaluation_path = state_path.parent / "evaluation/evaluation_report.json"
        evaluation = _read_json(evaluation_path)
        if evaluation is None:
            official_not_run += 1
        elif evaluation.get("status") == "pass":
            official_passed += 1
        else:
            official_failed += 1
        if evaluation:
            vector_report = evaluation.get("vectors")
            if not isinstance(vector_report, dict):
                vector_report = evaluation
            for key in vectors:
                try:
                    vectors[key] += int(vector_report.get(key, 0) or 0)
                except (TypeError, ValueError):
                    pass
        cases.append(
            {
                "case_root": str(state_path.parent),
                "translation": state,
                "official_evaluation": evaluation,
            }
        )

    report = {
        "schema_version": 1,
        "status": (
            "pass"
            if selected_total
            and translation_pending == 0
            and translation_failed == 0
            and translation_running == 0
            and translation_interrupted == 0
            and official_failed == 0
            else "fail"
        ),
        "translation": {
            "total": selected_total,
            "passed": translation_passed,
            "failed": translation_failed,
            "running": translation_running,
            "interrupted": translation_interrupted,
            "pending": translation_pending,
            "elapsed_seconds": round(elapsed, 3),
        },
        "official_evaluation": {
            "passed_cases": official_passed,
            "failed_cases": official_failed,
            "not_run_cases": official_not_run,
            "vectors": vectors,
        },
        "cases": cases,
    }
    root.mkdir(parents=True, exist_ok=True)
    (root / "aggregate_report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return report
