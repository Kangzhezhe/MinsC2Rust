import json
import os
from pathlib import Path

from src.benchmarking.tractor.report import aggregate_run_reports


def test_aggregate_keeps_translation_and_official_status_separate(tmp_path: Path) -> None:
    case_a = tmp_path / "cases/Public-Tests/B01/a"
    case_b = tmp_path / "cases/Public-Tests/B01/b"
    case_a.mkdir(parents=True)
    case_b.mkdir(parents=True)
    (case_a / "translation_state.json").write_text(
        json.dumps({"status": "pass", "elapsed_seconds": 12.0})
    )
    (case_a / "evaluation/evaluation_report.json").parent.mkdir()
    (case_a / "evaluation/evaluation_report.json").write_text(
        json.dumps(
            {
                "status": "fail",
                "tests": 3,
                "passed": 2,
                "failed": 1,
                "errors": 0,
                "skipped": 0,
                "vectors": {"tests": 2, "passed": 1, "failed": 1, "errors": 0, "skipped": 0},
            }
        )
    )
    (case_b / "translation_state.json").write_text(
        json.dumps({"status": "fail", "elapsed_seconds": 4.0})
    )

    report = aggregate_run_reports(tmp_path)

    assert report["translation"]["passed"] == 1
    assert report["translation"]["failed"] == 1
    assert report["official_evaluation"]["passed_cases"] == 0
    assert report["official_evaluation"]["failed_cases"] == 1
    assert report["official_evaluation"]["not_run_cases"] == 1
    assert report["official_evaluation"]["vectors"]["passed"] == 1


def test_aggregate_marks_dead_running_owner_as_interrupted(tmp_path: Path) -> None:
    case = tmp_path / "cases/Public-Tests/B01/stale"
    case.mkdir(parents=True)
    (case / "translation_state.json").write_text(
        json.dumps(
            {
                "status": "running",
                "owner_pid": 999_999_999,
                "started_at_unix": 1,
                "last_heartbeat_unix": 2,
            }
        )
    )

    report = aggregate_run_reports(tmp_path)

    assert report["translation"]["running"] == 0
    assert report["translation"]["interrupted"] == 1
    assert report["cases"][0]["translation"]["status"] == "interrupted"


def test_aggregate_keeps_live_running_owner_as_running(tmp_path: Path) -> None:
    case = tmp_path / "cases/Public-Tests/B01/live"
    case.mkdir(parents=True)
    (case / "translation_state.json").write_text(
        json.dumps({"status": "running", "owner_pid": os.getpid()})
    )

    report = aggregate_run_reports(tmp_path)

    assert report["translation"]["running"] == 1
    assert report["translation"]["interrupted"] == 0


def test_aggregate_uses_run_manifest_for_pending_case_denominator(tmp_path: Path) -> None:
    (tmp_path / "run_manifest.json").write_text(
        json.dumps({"schema_version": 1, "case_count": 3, "cases": []}),
        encoding="utf-8",
    )
    case = tmp_path / "cases/Public-Tests/B01/one"
    case.mkdir(parents=True)
    (case / "translation_state.json").write_text(
        json.dumps({"status": "pass"}),
        encoding="utf-8",
    )

    report = aggregate_run_reports(tmp_path)

    assert report["translation"]["total"] == 3
    assert report["translation"]["pending"] == 2
    assert report["official_evaluation"]["not_run_cases"] == 3
