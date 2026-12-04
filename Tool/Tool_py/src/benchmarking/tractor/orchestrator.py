"""Run the existing Tool_py method over isolated TRACTOR cases."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import time
from typing import Any, Callable, Iterable

from src.pipeline.managed_process import run_managed_argv

from .artifact import materialize_artifact
from .corpus import TractorCase, corpus_revision
from .evaluator import evaluate_overlay
from .prepare import PREPARED_CASE_SCHEMA_VERSION, PreparedCase, prepare_case
from .report import aggregate_run_reports


ProgressCallback = Callable[[dict[str, Any]], None]


def _emit_progress(callback: ProgressCallback | None, **event: Any) -> None:
    if callback is None:
        return
    try:
        callback(event)
    except Exception:
        pass


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temporary.replace(path)


def case_run_root(run_root: str | Path, case: TractorCase) -> Path:
    return Path(run_root).resolve(strict=False) / "cases" / case.relative_name


def write_run_manifest(
    run_root: str | Path,
    corpus_root: str | Path,
    cases: Iterable[TractorCase],
    *,
    base_config: str | Path | None,
) -> Path:
    root = Path(run_root).resolve(strict=False)
    selected = list(cases)
    path = root / "run_manifest.json"
    selected_manifests = {
        case.relative_name: case.to_manifest() for case in selected
    }
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        existing = {}
    expected_corpus = str(Path(corpus_root).resolve(strict=False))
    expected_config = (
        str(Path(base_config).resolve(strict=False)) if base_config else ""
    )
    if (
        isinstance(existing, dict)
        and existing.get("schema_version") == 1
        and str(existing.get("corpus_root", "") or "") == expected_corpus
        and str(existing.get("base_config", "") or "") == expected_config
    ):
        for case in existing.get("cases") or []:
            if not isinstance(case, dict):
                continue
            relative_name = str(case.get("relative_name", "") or "")
            if relative_name and relative_name not in selected_manifests:
                selected_manifests[relative_name] = case
    case_manifests = [selected_manifests[name] for name in sorted(selected_manifests)]
    source_groups: dict[str, list[str]] = {}
    for case in case_manifests:
        source_groups.setdefault(str(case.get("source_identity", "") or ""), []).append(
            str(case.get("relative_name", "") or "")
        )
    manifest = {
        "schema_version": 1,
        "corpus_root": expected_corpus,
        "corpus_revision": corpus_revision(corpus_root),
        "base_config": expected_config,
        "case_count": len(case_manifests),
        "cases": case_manifests,
        "shared_source_groups": [
            values for values in source_groups.values() if len(values) > 1
        ],
        "shared_source_mode": "case_isolated",
        "comparability_note": (
            "shared source trees are translated once per official case so each case keeps its own "
            "CMake preset and compile-time environment"
            if any(len(values) > 1 for values in source_groups.values())
            else ""
        ),
    }
    _write_json(path, manifest)
    return path


def prepare_cases(
    cases: Iterable[TractorCase],
    *,
    run_root: str | Path,
    base_config: str | Path,
    reset: bool = True,
    progress_callback: ProgressCallback | None = None,
) -> list[PreparedCase]:
    selected = list(cases)
    write_run_manifest(run_root, selected[0].corpus_root if selected else ".", selected, base_config=base_config)
    prepared: list[PreparedCase] = []
    total = len(selected)
    for index, case in enumerate(selected, start=1):
        _emit_progress(
            progress_callback,
            phase="prepare",
            status="start",
            index=index,
            total=total,
            case=case.relative_name,
        )
        item = prepare_case(case, run_root=run_root, base_config=base_config, reset=reset)
        prepared.append(item)
        _emit_progress(
            progress_callback,
            phase="prepare",
            status="ready",
            index=index,
            total=total,
            case=case.relative_name,
        )
    return prepared


def _load_prepared_case(case: TractorCase, run_root: str | Path) -> PreparedCase:
    root = case_run_root(run_root, case)
    manifest_path = root / "prepared_case.json"
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"case has not been prepared: {case.relative_name}: {exc}") from exc
    if payload.get("schema_version") != PREPARED_CASE_SCHEMA_VERSION:
        raise RuntimeError(
            f"prepared case uses an old adapter schema for {case.relative_name}; "
            f"expected {PREPARED_CASE_SCHEMA_VERSION}"
        )
    prepared_case = payload.get("case") or {}
    if prepared_case.get("source_identity") != case.source_identity:
        raise RuntimeError(
            f"prepared case source changed for {case.relative_name}; regenerate it"
        )
    return PreparedCase(
        case=case,
        case_run_root=root,
        workspace_root=Path(payload["workspace_root"]),
        source_root=Path(payload["source_root"]),
        build_root=Path(payload["build_root"]),
        compile_commands_path=Path(payload["compile_commands_path"]),
        config_path=Path(payload["config_path"]),
        output_dir=Path(payload["output_dir"]),
    )


def translate_case(
    prepared: PreparedCase,
    *,
    timeout_seconds: int = 86400,
    resume: bool = True,
    heartbeat_callback: Callable[[float], None] | None = None,
    heartbeat_interval_seconds: float = 15,
) -> dict:
    state_path = prepared.case_run_root / "translation_state.json"
    if resume and state_path.is_file():
        try:
            existing = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            existing = {}
        if existing.get("status") == "pass" and (prepared.output_dir / "verify_project/Cargo.toml").is_file():
            return existing

    if not resume:
        for directory in (
            prepared.case_run_root / "func_result",
            prepared.case_run_root / "tmp",
            prepared.output_dir,
        ):
            resolved = directory.resolve(strict=False)
            try:
                resolved.relative_to(prepared.case_run_root.resolve(strict=False))
            except ValueError as exc:
                raise RuntimeError(f"refusing to reset path outside TRACTOR case root: {resolved}") from exc
            if directory.exists():
                shutil.rmtree(directory)
            directory.mkdir(parents=True)

    tool_root = Path(__file__).resolve().parents[4]
    run_script = tool_root / "run.sh"
    started = time.time()
    state = {
        "schema_version": 1,
        "case": prepared.case.relative_name,
        "status": "running",
        "config_path": str(prepared.config_path),
        "output_dir": str(prepared.output_dir),
        "started_at_unix": started,
        "last_heartbeat_unix": started,
        "owner_pid": os.getpid(),
    }
    _write_json(state_path, state)

    def persist_heartbeat(elapsed_seconds: float) -> None:
        state["last_heartbeat_unix"] = time.time()
        state["elapsed_seconds"] = round(float(elapsed_seconds), 3)
        _write_json(state_path, state)
        if heartbeat_callback is not None:
            heartbeat_callback(elapsed_seconds)

    result = run_managed_argv(
        [str(run_script), str(prepared.config_path)],
        cwd=tool_root,
        env=os.environ.copy(),
        timeout_seconds=timeout_seconds,
        memory_limit_bytes=0,
        heartbeat_callback=persist_heartbeat,
        heartbeat_interval_seconds=heartbeat_interval_seconds,
    )
    (prepared.case_run_root / "adapter.stdout.log").write_text(result.stdout, encoding="utf-8")
    (prepared.case_run_root / "adapter.stderr.log").write_text(result.stderr, encoding="utf-8")
    verify_project = prepared.output_dir / "verify_project"
    state.update(
        {
            "status": "pass" if result.returncode == 0 and (verify_project / "Cargo.toml").is_file() else "fail",
            "returncode": result.returncode,
            "elapsed_seconds": round(time.time() - started, 3),
            "timed_out": result.timed_out,
            "verify_project": str(verify_project),
            "last_heartbeat_unix": time.time(),
        }
    )
    _write_json(state_path, state)
    return state


def _has_resumable_translation(prepared: PreparedCase) -> bool:
    state_path = prepared.case_run_root / "translation_state.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return bool(
        state.get("status") == "pass"
        and (prepared.output_dir / "verify_project" / "Cargo.toml").is_file()
    )


def _load_existing_evaluation(case: TractorCase, run_root: str | Path) -> dict | None:
    path = case_run_root(run_root, case) / "evaluation/evaluation_report.json"
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return report if isinstance(report, dict) and report.get("status") in {"pass", "fail"} else None


def translate_cases(
    cases: Iterable[TractorCase],
    *,
    run_root: str | Path,
    base_config: str | Path,
    timeout_seconds: int = 86400,
    resume: bool = True,
    progress_callback: ProgressCallback | None = None,
    heartbeat_interval_seconds: float = 15,
    evaluate_after_pass: bool = False,
) -> list[dict]:
    selected = list(cases)
    write_run_manifest(
        run_root,
        selected[0].corpus_root if selected else ".",
        selected,
        base_config=base_config,
    )
    states = []
    total = len(selected)
    for index, case in enumerate(selected, start=1):
        try:
            prepared = _load_prepared_case(case, run_root)
        except RuntimeError:
            prepared = prepare_case(case, run_root=run_root, base_config=base_config)
        _emit_progress(
            progress_callback,
            phase="translate",
            status="start",
            index=index,
            total=total,
            case=case.relative_name,
        )

        previous_evaluation = (
            _load_existing_evaluation(case, run_root)
            if resume and evaluate_after_pass
            else None
        )
        retry_official_failure = bool(
            isinstance(previous_evaluation, dict)
            and previous_evaluation.get("status") == "fail"
        )
        effective_resume = bool(resume and not retry_official_failure)
        resumed = bool(
            effective_resume and _has_resumable_translation(prepared)
        )
        def heartbeat(elapsed_seconds: float) -> None:
            aggregate_run_reports(run_root)

        state = translate_case(
            prepared,
            timeout_seconds=timeout_seconds,
            resume=effective_resume,
            heartbeat_callback=heartbeat,
            heartbeat_interval_seconds=heartbeat_interval_seconds,
        )
        states.append(state)
        aggregate_run_reports(run_root)
        _emit_progress(
            progress_callback,
            phase="translate",
            status=(
                "resumed"
                if resumed and state.get("status") == "pass"
                else str(state.get("status", "fail") or "fail")
            ),
            index=index,
            total=total,
            case=case.relative_name,
            elapsed_seconds=float(state.get("elapsed_seconds", 0) or 0),
            detail=("previous passing output retained" if resumed else ""),
        )
        if evaluate_after_pass and state.get("status") == "pass":
            _emit_progress(
                progress_callback,
                phase="evaluate",
                status="start",
                index=index,
                total=total,
                case=case.relative_name,
            )
            try:
                report = previous_evaluation if resumed else None
                if report is None or report.get("status") != "pass":
                    report = evaluate_case(case, run_root=run_root)
            except (OSError, RuntimeError, ValueError) as exc:
                _emit_progress(
                    progress_callback,
                    phase="evaluate",
                    status="fail",
                    index=index,
                    total=total,
                    case=case.relative_name,
                    detail=str(exc),
                )
            else:
                vectors = report.get("vectors") or {}
                _emit_progress(
                    progress_callback,
                    phase="evaluate",
                    status=str(report.get("status", "fail") or "fail"),
                    index=index,
                    total=total,
                    case=case.relative_name,
                    detail=(
                        f"vectors={int(vectors.get('passed', 0) or 0)}/"
                        f"{int(vectors.get('tests', 0) or 0)}"
                    ),
                )
    return states


def evaluate_case(case: TractorCase, *, run_root: str | Path) -> dict:
    root = case_run_root(run_root, case)
    state_path = root / "translation_state.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"translation state unavailable for {case.relative_name}: {exc}") from exc
    if state.get("status") != "pass":
        raise RuntimeError(f"translation did not pass for {case.relative_name}")
    verify_project = Path(str(state.get("verify_project", "") or ""))
    overlay = Path(run_root).resolve(strict=False) / "evaluation-overlay"
    artifact = materialize_artifact(case, verify_project, overlay)
    report = evaluate_overlay(
        case.corpus_root,
        overlay,
        subset=artifact.case_root,
        report_root=root / "evaluation",
    )
    aggregate_run_reports(run_root)
    return report


def evaluate_project(
    case: TractorCase,
    verify_project: str | Path,
    *,
    report_root: str | Path,
) -> dict:
    """Evaluate one current Rust workspace without depending on adapter run state."""
    reports = Path(report_root).expanduser().resolve(strict=False)
    artifact = materialize_artifact(case, verify_project, reports / "overlay")
    return evaluate_overlay(
        case.corpus_root,
        artifact.overlay_root,
        subset=artifact.case_root,
        report_root=reports / "runner",
    )


def evaluate_cases(
    cases: Iterable[TractorCase],
    *,
    run_root: str | Path,
    progress_callback: ProgressCallback | None = None,
) -> list[dict]:
    selected = list(cases)
    reports = []
    total = len(selected)
    for index, case in enumerate(selected, start=1):
        _emit_progress(
            progress_callback,
            phase="evaluate",
            status="start",
            index=index,
            total=total,
            case=case.relative_name,
        )
        report = evaluate_case(case, run_root=run_root)
        reports.append(report)
        vectors = report.get("vectors") or {}
        _emit_progress(
            progress_callback,
            phase="evaluate",
            status=str(report.get("status", "fail") or "fail"),
            index=index,
            total=total,
            case=case.relative_name,
            detail=(
                f"vectors={int(vectors.get('passed', 0) or 0)}/"
                f"{int(vectors.get('tests', 0) or 0)}"
            ),
        )
    return reports
