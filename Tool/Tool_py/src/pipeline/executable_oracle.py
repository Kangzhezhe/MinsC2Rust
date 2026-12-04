"""Independent certification for agent-generated executable oracles."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import shlex
from pathlib import Path
from typing import Any

from .executable_blackbox import run_acceptance_plan


T1_AGENT_INFERRED = "T1_agent_inferred"
T2_GENERATED_C_VALIDATED = "T2_generated_c_validated"
T3_C_DIFFERENTIAL = "T3_c_differential"


def certify_generated_oracle(
    plan: dict[str, Any],
    *,
    oracle_root: os.PathLike[str] | str,
    repeat_count: int = 3,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate an inferred oracle against repeated executions of original C."""
    certified = copy.deepcopy(plan or {})
    oracle = certified.get("oracle")
    if not isinstance(oracle, dict) or oracle.get("kind") != "generated_c_baseline":
        result = _result("not_applicable", repeat_count=0, stable=False, runs=[])
        return certified, result

    oracle["trust_level"] = T1_AGENT_INFERRED
    root = Path(oracle_root).resolve(strict=False)
    binary = root / "bin" / "c_oracle"
    oracle["binary_path"] = str(binary)
    build_command = str(oracle.get("build_command", "") or "").strip()
    if not build_command:
        result = _result("invalid", repeat_count=0, stable=False, runs=[])
        oracle["validation"] = result
        return certified, result
    binary.parent.mkdir(parents=True, exist_ok=True)

    source_root = Path(str(certified.get("source_root", ""))).resolve(strict=False)
    project_root = Path(str(certified.get("project_root", ""))).resolve(strict=False)
    build_roots = [source_root]
    if project_root != source_root:
        build_roots.append(project_root)

    for build_root_index, build_root in enumerate(build_roots):
        baseline_plan = _build_c_baseline_plan(
            certified,
            build_command=build_command,
            binary=binary,
            build_root=build_root,
        )
        runs = []
        fingerprints = []
        failed_report = None
        for index in range(max(1, int(repeat_count))):
            report = run_acceptance_plan(baseline_plan, blackbox_root=root / f"run_{index + 1}")
            runs.append(_run_summary(report))
            fingerprints.append(_observable_fingerprint(report))
            if report.get("status") != "pass":
                failed_report = report
                break

        if failed_report is not None:
            status = "build_failed" if (failed_report.get("build") or {}).get("status") == "fail" else "rejected"
            can_retry_from_project = build_root_index + 1 < len(build_roots)
            if status == "build_failed" and can_retry_from_project and _build_input_is_missing(failed_report):
                continue
            result = _result(status, repeat_count=len(runs), stable=False, runs=runs)
            oracle["validation"] = result
            return certified, result

        oracle["build_cwd"] = str(build_root)
        stable = len(set(fingerprints)) == 1
        status = "validated" if stable else "unstable"
        result = _result(status, repeat_count=len(runs), stable=stable, runs=runs)
        oracle["validation"] = result
        if stable:
            oracle["trust_level"] = (
                T3_C_DIFFERENTIAL if certified.get("strategy") == "differential" else T2_GENERATED_C_VALIDATED
            )
            _write_oracle_bundle(certified, root=root, result=result)
        return certified, result

    result = _result("build_failed", repeat_count=0, stable=False, runs=[])
    oracle["validation"] = result
    return certified, result


def _build_c_baseline_plan(
    plan: dict[str, Any],
    *,
    build_command: str,
    binary: Path,
    build_root: Path,
) -> dict[str, Any]:
    baseline = copy.deepcopy(plan)
    is_differential = str(plan.get("strategy", "") or "") == "differential"
    rendered_build = build_command.replace("{oracle_binary}", shlex.quote(str(binary)))
    baseline["strategy"] = "inline"
    baseline["rust_project_root"] = str(build_root)
    baseline["rust_binary"] = {
        "build_command": rendered_build,
        "path": str(binary),
        "timeout_seconds": int((plan.get("oracle") or {}).get("timeout_seconds", 120) or 120),
    }
    baseline["oracle"] = {
        "kind": "baseline_execution",
        "build_command": "",
        "binary_path": "",
        "timeout_seconds": 120,
    }
    for case in baseline.get("cases") or []:
        if not isinstance(case, dict):
            continue
        case["kind"] = "command"
        case.pop("oracle_command", None)
        if is_differential:
            rule = case.get("pass") or {}
            rule_type = str(rule.get("type", "returncode") or "returncode")
            if rule_type in {"stdout_eq", "stderr_eq"} and "expected" not in rule:
                case["pass"] = {
                    "type": "returncode",
                    "expected": int(rule.get("expected_returncode", 0) or 0),
                }
            elif rule_type == "returncode" and "expected" not in rule:
                case["pass"] = {
                    "type": "returncode",
                    "expected": int(rule.get("expected_returncode", 0) or 0),
                }
    return baseline


def _build_input_is_missing(report: dict[str, Any]) -> bool:
    build = report.get("build") or {}
    result = build.get("result") or {}
    stderr = str(result.get("stderr", "") or "")
    return "No such file or directory" in stderr or "no input files" in stderr


def _observable_fingerprint(report: dict[str, Any]) -> str:
    observable = []
    for case in report.get("cases") or []:
        result = case.get("result") or {}
        observable.append(
            {
                "name": case.get("name"),
                "returncode": result.get("returncode"),
                "stdout": result.get("stdout", ""),
                "stderr": result.get("stderr", ""),
                "artifact_sha256": _case_artifact_sha256(case),
            }
        )
    payload = json.dumps(observable, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _case_artifact_sha256(case: dict[str, Any]) -> str:
    evaluation = case.get("pass_evaluation") or {}
    actual_path = str(evaluation.get("actual_path", "") or "").strip()
    if not actual_path:
        return ""
    path = Path(actual_path)
    if not path.is_file():
        return ""
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return ""
    return digest.hexdigest()


def _run_summary(report: dict[str, Any]) -> dict[str, Any]:
    case_results = []
    for case in report.get("cases") or []:
        result = case.get("result") or {}
        case_results.append(
            {
                "name": str(case.get("name", "") or ""),
                "status": str(case.get("status", "") or ""),
                "returncode": result.get("returncode"),
                "actual_stdout": result.get("stdout", ""),
                "actual_stderr": result.get("stderr", ""),
                "artifact_sha256": _case_artifact_sha256(case),
                "pass_evaluation": copy.deepcopy(case.get("pass_evaluation") or {}),
            }
        )
    build_result = (report.get("build") or {}).get("result") or {}
    return {
        "status": str(report.get("status", "") or ""),
        "semantic_status": str(report.get("semantic_status", "") or ""),
        "fingerprint": _observable_fingerprint(report),
        "case_count": len(report.get("cases") or []),
        "build_status": str((report.get("build") or {}).get("status", "") or ""),
        "build_stderr": str(build_result.get("stderr", "") or ""),
        "case_results": case_results,
    }


def _result(status: str, *, repeat_count: int, stable: bool, runs: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "status": status,
        "stable": stable,
        "repeat_count": repeat_count,
        "runs": runs,
    }


def _write_oracle_bundle(plan: dict[str, Any], *, root: Path, result: dict[str, Any]) -> None:
    source_root = Path(str(plan.get("source_root", "") or "")).resolve(strict=False)
    oracle = plan.get("oracle") or {}
    bundle = {
        "schema_version": 1,
        "trust_level": str(oracle.get("trust_level", "") or ""),
        "source_root": str(source_root),
        "source_hash": _hash_source_tree(source_root),
        "build_command": str(oracle.get("build_command", "") or ""),
        "binary_path": str(oracle.get("binary_path", "") or ""),
        "cases": copy.deepcopy(plan.get("cases") or []),
        "validation": copy.deepcopy(result),
    }
    root.mkdir(parents=True, exist_ok=True)
    (root / "oracle_bundle.json").write_text(
        json.dumps(bundle, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


def _hash_source_tree(source_root: Path) -> str:
    digest = hashlib.sha256()
    if not source_root.is_dir():
        return digest.hexdigest()
    for path in sorted(source_root.rglob("*")):
        relative_path = path.relative_to(source_root)
        if not path.is_file() or any(part in {".git", "Output"} for part in relative_path.parts):
            continue
        relative = relative_path.as_posix().encode("utf-8")
        digest.update(relative)
        digest.update(b"\0")
        try:
            digest.update(path.read_bytes())
        except OSError:
            continue
        digest.update(b"\0")
    return digest.hexdigest()
