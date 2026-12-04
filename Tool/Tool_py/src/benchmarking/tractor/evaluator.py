"""Invoke and parse the official TRACTOR Rust evaluator."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
import xml.etree.ElementTree as ET

from src.pipeline.managed_process import run_managed_argv


class TractorEvaluationError(RuntimeError):
    pass


def parse_junit_report(path: str | Path) -> dict[str, Any]:
    report_path = Path(path)
    root = ET.parse(report_path).getroot()
    testcases = list(root.iter("testcase"))
    failed = 0
    errors = 0
    skipped = 0
    non_pass = []
    for testcase in testcases:
        failure = testcase.find("failure")
        error = testcase.find("error")
        skip = testcase.find("skipped")
        if failure is not None:
            failed += 1
            non_pass.append(
                {
                    "name": testcase.get("name", ""),
                    "classname": testcase.get("classname", ""),
                    "kind": "failure",
                    "message": failure.get("message", "") or (failure.text or "").strip(),
                }
            )
        elif error is not None:
            errors += 1
            non_pass.append(
                {
                    "name": testcase.get("name", ""),
                    "classname": testcase.get("classname", ""),
                    "kind": "error",
                    "message": error.get("message", "") or (error.text or "").strip(),
                }
            )
        elif skip is not None:
            skipped += 1
    tests = len(testcases)
    passed = tests - failed - errors - skipped
    lifecycle_names = {"configure", "build", "execution"}
    vector_cases = [case for case in testcases if case.get("name", "") not in lifecycle_names]
    vector_failed = sum(case.find("failure") is not None for case in vector_cases)
    vector_errors = sum(case.find("error") is not None for case in vector_cases)
    vector_skipped = sum(case.find("skipped") is not None for case in vector_cases)
    vector_tests = len(vector_cases)
    return {
        "schema_version": 1,
        "status": "pass" if failed == 0 and errors == 0 else "fail",
        "tests": tests,
        "passed": passed,
        "failed": failed,
        "errors": errors,
        "skipped": skipped,
        "vectors": {
            "tests": vector_tests,
            "passed": vector_tests - vector_failed - vector_errors - vector_skipped,
            "failed": vector_failed,
            "errors": vector_errors,
            "skipped": vector_skipped,
        },
        "non_pass": non_pass,
        "junit_path": str(report_path.resolve(strict=False)),
    }


def evaluate_overlay(
    corpus_root: str | Path,
    overlay_root: str | Path,
    *,
    subset: str | Path,
    report_root: str | Path,
    build_timeout_seconds: int = 600,
    test_timeout_seconds: int = 120,
) -> dict[str, Any]:
    corpus = Path(corpus_root).expanduser().resolve(strict=False)
    overlay = Path(overlay_root).expanduser().resolve(strict=False)
    reports = Path(report_root).expanduser().resolve(strict=False)
    reports.mkdir(parents=True, exist_ok=True)
    runner = corpus / "deployment/scripts/github-actions/run_rust.sh"
    if not runner.is_file():
        raise TractorEvaluationError(f"official TRACTOR Rust runner not found: {runner}")
    junit = reports / "tractor.junit.xml"
    command = [
        str(runner),
        "--root",
        str(overlay),
        "--subset",
        str(subset),
        "--build-timeout",
        str(build_timeout_seconds),
        "--test-timeout",
        str(test_timeout_seconds),
        "--junit-xml",
        str(junit),
        "--keep-going",
        "--no-color",
    ]
    result = run_managed_argv(
        command,
        cwd=corpus,
        env=os.environ.copy(),
        timeout_seconds=max(2 * build_timeout_seconds + test_timeout_seconds + 60, 180),
        memory_limit_bytes=0,
    )
    (reports / "evaluator.stdout.log").write_text(result.stdout, encoding="utf-8")
    (reports / "evaluator.stderr.log").write_text(result.stderr, encoding="utf-8")
    if not junit.is_file():
        raise TractorEvaluationError(
            f"TRACTOR evaluator produced no JUnit report: rc={result.returncode}"
        )
    report = parse_junit_report(junit)
    report.update(
        {
            "command": command,
            "returncode": result.returncode,
            "elapsed_seconds": result.elapsed_seconds,
            "timed_out": result.timed_out,
        }
    )
    (reports / "evaluation_report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return report
