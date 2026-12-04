"""Acceptance plan generation helpers for executable translations."""

from __future__ import annotations

import ast
import copy
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
from pathlib import Path
from typing import Any, Iterable, List, Tuple

from .blackbox_schema import (
    blackbox_pass_rule_types,
    blackbox_schema_enum,
    blackbox_schema_property_enum,
    render_blackbox_model_schema_contract,
    render_blackbox_schema_contract,
    validate_blackbox_schema,
)
from .executable_blackbox import (
    _path_content_fingerprint,
    materialize_generated_oracle_assets,
    normalize_acceptance_plan,
    _shell_command_argvs,
    run_acceptance_plan,
    snapshot_generated_oracle_assets,
    validate_acceptance_plan,
)
from .executable_oracle import certify_generated_oracle
from .cargo_manifest_policy import CargoManifestPolicy
from .project_discovery import (
    DISCOVERY_CONTENT_ASSERTION_TYPES,
    HOST_DESTRUCTIVE_COMMANDS,
    compact_project_discovery,
    replay_discovery_commands,
    validate_required_point_executable_variants,
)


MAX_SCRIPT_PREVIEW_CHARS = 4000
MAX_CONTEXT_PREVIEW_CHARS = 6000
BLACKBOX_EXECUTION_CAPABILITY_PROFILES = set(
    blackbox_schema_property_enum("case_candidate", "capability_profile")
)
CONTEXT_FILE_NAMES = (
    "README",
    "README.md",
    "README.txt",
    "Makefile",
    "makefile",
    "CMakeLists.txt",
    "compile_commands.json",
)


def materialize_host_acceptance_plan(
    evidence: dict[str, Any],
    *,
    project_root: os.PathLike[str] | str,
    source_root: os.PathLike[str] | str,
    rust_project_root: os.PathLike[str] | str,
    project_discovery: dict[str, Any],
    crate_name: str = "verify_project",
    capability_profiles: Iterable[str] = (),
) -> tuple[dict[str, Any] | None, str]:
    """Build an executable plan directly from immutable host-owned cases."""
    if not isinstance(evidence, dict) or evidence.get("project_kind") != "executable":
        return None, "host acceptance evidence is not for an executable"
    if not isinstance(project_discovery, dict):
        return None, "project discovery is required for host executable evidence"
    effective_discovery = _filter_discovery_for_rust_acceptance(
        project_discovery,
        project_root=Path(project_root),
    )
    run_targets = [
        target
        for target in effective_discovery.get("run_targets") or []
        if isinstance(target, dict)
        and isinstance(target.get("argv"), list)
        and target.get("argv")
        and str(target.get("kind", "") or "") != "service"
        and str(target.get("lifecycle", "") or "") != "long_running"
    ]
    identities = {
        (
            os.path.normpath(str(target.get("cwd", ".") or ".")),
            os.path.normpath(str((target.get("argv") or [""])[0])),
        )
        for target in run_targets
    }
    if len(identities) != 1:
        return None, (
            "host executable evidence requires one unambiguous discovery run target; "
            f"found {len(identities)} executable identities"
        )
    run_target = sorted(
        run_targets,
        key=lambda target: str(target.get("id", "") or ""),
    )[0]
    target_id = str(run_target.get("id", "") or "").strip()
    if not target_id:
        return None, "host executable evidence run target has no id"

    target_cwd = os.path.normpath(str(run_target.get("cwd", ".") or ".")).replace(
        "\\", "/"
    )
    if target_cwd == ".":
        target_cwd = ""
    elif (
        target_cwd == ".."
        or target_cwd.startswith("../")
        or target_cwd.startswith("/")
    ):
        return None, "host acceptance evidence run target cwd escapes project_root"
    fixtures = []
    seen_assets = set()
    for raw_asset in run_target.get("required_assets") or []:
        asset = os.path.normpath(str(raw_asset or "")).replace("\\", "/")
        if (
            not asset
            or asset in {".", ".."}
            or asset.startswith("../")
            or asset.startswith("/")
        ):
            return None, f"host acceptance run target has invalid required asset: {raw_asset}"
        if asset in seen_assets:
            continue
        seen_assets.add(asset)
        source_path = os.path.normpath(os.path.join(target_cwd, asset)).replace(
            "\\", "/"
        )
        if (
            source_path == ".."
            or source_path.startswith("../")
            or source_path.startswith("/")
        ):
            return None, f"host acceptance required asset escapes project_root: {raw_asset}"
        fixtures.append(
            {
                "source": f"{{project_root}}/{source_path}",
                "destination": asset,
            }
        )

    cases = []
    for raw_case in evidence.get("cases") or []:
        if not isinstance(raw_case, dict) or raw_case.get("disposition") != "required":
            continue
        case_id = str(raw_case.get("id", "") or "").strip()
        case_input = raw_case.get("input") or {}
        expected = raw_case.get("expected") or {}
        argv = case_input.get("argv", [])
        stdout = expected.get("stdout")
        stderr = expected.get("stderr")
        if (
            not case_id
            or not isinstance(argv, list)
            or not all(isinstance(value, str) for value in argv)
            or not isinstance(case_input.get("stdin", ""), str)
            or not isinstance(expected.get("rc", 0), int)
            or not isinstance(stdout, dict)
            or not isinstance(stderr, dict)
        ):
            return None, f"host acceptance case {case_id or '<unnamed>'} is incomplete"
        for stream_name, matcher in (("stdout", stdout), ("stderr", stderr)):
            if not isinstance(matcher.get("pattern"), str) or not isinstance(
                matcher.get("is_regex", False), bool
            ):
                return None, (
                    f"host acceptance case {case_id}.{stream_name} has an invalid matcher"
                )
        case = {
            "name": f"host_{case_id}",
            "description": f"Host-provided acceptance case {case_id}",
            "kind": "command",
            "command": "{rust_binary}",
            "cwd": "{work_dir}",
            "timeout_seconds": 120,
            "run_target_id": target_id,
            "args": copy.deepcopy(argv),
            "stdin": str(case_input.get("stdin", "")),
            "covers": [f"host_acceptance:{case_id}"],
            "pass": {
                "type": "process_eq",
                "expected_returncode": int(expected.get("rc", 0)),
                "stdout": copy.deepcopy(stdout),
                "stderr": copy.deepcopy(stderr),
            },
            "oracle_rationale": "Expected process outcome supplied by upstream tests.",
        }
        if fixtures:
            case["fixtures"] = copy.deepcopy(fixtures)
        cases.append(case)
    if not cases:
        return None, "host executable evidence has no required cases"
    candidate = {
        "strategy": "existing_scripts",
        "plan_analysis": {
            "selected_strategy_reason": (
                "Use immutable host-provided upstream process outcomes directly."
            ),
            "oracle_suitability": [
                "Each case contains the complete argv/stdin/returncode/stdout/stderr contract."
            ],
        },
        "cases": cases,
    }
    try:
        return (
            materialize_generated_plan(
                candidate,
                project_root=project_root,
                source_root=source_root,
                rust_project_root=rust_project_root,
                crate_name=crate_name,
                project_discovery=effective_discovery,
                capability_profiles=capability_profiles,
            ),
            "",
        )
    except (TypeError, ValueError) as exc:
        return None, f"cannot materialize host acceptance plan: {exc}"


def _discovery_build_artifact_paths(discovery: dict[str, Any] | None) -> set[str]:
    """Return project-relative paths declared as discovery build artifacts."""
    if not isinstance(discovery, dict):
        return set()
    paths: set[str] = set()
    for target in discovery.get("build_targets") or []:
        if not isinstance(target, dict):
            continue
        cwd = str(target.get("cwd", ".") or ".")
        for artifact in target.get("artifacts") or []:
            text = str(artifact or "").strip()
            if not text:
                continue
            paths.add(
                os.path.normpath(os.path.join(cwd, text)).replace("\\", "/")
            )
    return paths


def _strip_discovery_build_artifact_assets(
    discovery: dict[str, Any],
) -> dict[str, Any]:
    """Drop C build outputs from run_target.required_assets for Rust acceptance."""
    normalized = copy.deepcopy(discovery)
    build_artifacts = _discovery_build_artifact_paths(normalized)
    if not build_artifacts:
        return normalized
    for target in normalized.get("run_targets") or []:
        if not isinstance(target, dict):
            continue
        cwd = str(target.get("cwd", ".") or ".")
        retained = []
        for asset in target.get("required_assets") or []:
            asset_text = str(asset or "").strip()
            project_relative = os.path.normpath(
                os.path.join(cwd, asset_text)
            ).replace("\\", "/")
            if project_relative in build_artifacts:
                continue
            retained.append(asset)
        target["required_assets"] = retained
    return normalized


def _retain_existing_project_root_assets(
    discovery: dict[str, Any],
    *,
    project_root: Path,
) -> dict[str, Any]:
    """Keep only required_assets that can be staged from the original project_root."""
    normalized = copy.deepcopy(discovery)
    root = project_root.resolve(strict=False)
    for target in normalized.get("run_targets") or []:
        if not isinstance(target, dict):
            continue
        cwd = str(target.get("cwd", ".") or ".")
        retained = []
        for asset in target.get("required_assets") or []:
            asset_text = str(asset or "").strip()
            project_relative = os.path.normpath(
                os.path.join(cwd, asset_text)
            ).replace("\\", "/")
            source = (root / project_relative).resolve(strict=False)
            if not source.exists():
                continue
            retained.append(asset)
        target["required_assets"] = retained
    return normalized


def _filter_discovery_for_rust_acceptance(
    discovery: dict[str, Any],
    *,
    project_root: Path,
) -> dict[str, Any]:
    """Sanitize discovery assets before they become Rust acceptance fixtures.

    Rust acceptance may stage original-tree inputs, but must never depend on C
    build_targets.artifacts. Missing project_root paths are also dropped so plan
    validation does not fail before the Rust binary runs.
    """
    return _retain_existing_project_root_assets(
        _strip_discovery_build_artifact_assets(discovery),
        project_root=project_root,
    )


def _scrub_project_root_acceptance_fixtures(
    cases: list[Any],
    *,
    project_root: Path,
    project_discovery: dict[str, Any] | None,
) -> None:
    """Drop invalid {project_root} fixtures from host or agent-authored plans."""
    build_artifacts = _discovery_build_artifact_paths(project_discovery)
    root = project_root.resolve(strict=False)
    prefix = "{project_root}/"
    for case in cases:
        if not isinstance(case, dict):
            continue
        fixtures = case.get("fixtures")
        if not isinstance(fixtures, list):
            continue
        retained: list[Any] = []
        for fixture in fixtures:
            if not isinstance(fixture, dict):
                continue
            source = str(fixture.get("source", "") or "").strip()
            if source.startswith(prefix):
                relative = os.path.normpath(source[len(prefix) :]).replace("\\", "/")
                if (
                    relative in {".", ".."}
                    or relative.startswith("../")
                    or relative.startswith("/")
                    or relative in build_artifacts
                    or not (root / relative).exists()
                ):
                    continue
            retained.append(fixture)
        if retained:
            case["fixtures"] = retained
        else:
            case.pop("fixtures", None)


def materialize_generated_plan(
    candidate: dict[str, Any],
    *,
    project_root: os.PathLike[str] | str,
    source_root: os.PathLike[str] | str,
    rust_project_root: os.PathLike[str] | str,
    crate_name: str = "verify_project",
    allow_weak_oracle_pass: bool = False,
    project_discovery: dict[str, Any] | None = None,
    capability_profiles: Iterable[str] = (),
    reject_pipeline_owned_conflicts: bool = True,
) -> dict[str, Any]:
    """Apply pipeline-owned execution fields to a generated semantic plan."""
    generated, normalization_warnings = _normalize_generated_plan_candidate(candidate or {})
    generated = _complete_generated_plan_analysis(
        generated,
        project_discovery=project_discovery,
        candidate_scripts_count=int(
            (
                (
                    generated.get("plan_analysis")
                    if isinstance(generated.get("plan_analysis"), dict)
                    else {}
                ).get("coverage_assessment")
                or {}
            ).get("candidate_scripts_count", 0)
            or 0
        ),
    )
    strategy = str(generated.get("strategy", "") or "").strip()
    cases = []
    for raw_case in generated.get("cases") or []:
        if not isinstance(raw_case, dict):
            cases.append(raw_case)
            continue
        case = {
            "name": str(raw_case.get("name", "") or ""),
            "kind": "differential" if strategy == "differential" else "command",
            "command": "{rust_binary}",
            "cwd": "{work_dir}",
            "timeout_seconds": 120,
        }
        case.update(copy.deepcopy(raw_case))
        case["name"] = str(case.get("name", "") or "").strip() or f"case_{len(cases) + 1}"
        if strategy == "differential":
            case["kind"] = "differential"
            rust_command = str(case.get("command", "") or "").strip() or "{rust_binary}"
            case["command"] = rust_command
            case["oracle_command"] = rust_command.replace("{rust_binary}", "{oracle_binary}", 1)
            if "args" in case and "oracle_args" not in case:
                case["oracle_args"] = copy.deepcopy(case["args"])
        cases.append(case)

    oracle = {
        "kind": "agent_inferred",
        "trust_level": "T1_agent_inferred",
        "build_command": "",
        "binary_path": "",
        "timeout_seconds": 120,
    }
    if isinstance(generated.get("oracle"), dict):
        oracle.update(copy.deepcopy(generated["oracle"]))
    if oracle.get("kind") == "generated_c_baseline":
        oracle["trust_level"] = "T1_agent_inferred"
        oracle["binary_path"] = ""
    elif strategy == "differential":
        oracle["kind"] = "c_differential"
        oracle["trust_level"] = "T3_c_differential"
    elif strategy == "existing_scripts":
        oracle["kind"] = "upstream_tests"
        oracle["trust_level"] = "T4_upstream_trusted"
    elif strategy == "smoke_only":
        oracle["kind"] = "smoke_only"
        oracle["trust_level"] = "T0_unverified"
    else:
        oracle["kind"] = "agent_inferred"
        oracle["trust_level"] = "T1_agent_inferred"

    plan_analysis = copy.deepcopy(generated.get("plan_analysis", {}))
    if normalization_warnings:
        existing_warnings = plan_analysis.get("normalization_warnings")
        warning_list = list(existing_warnings) if isinstance(existing_warnings, list) else []
        plan_analysis["normalization_warnings"] = warning_list + normalization_warnings

    compact_discovery = compact_project_discovery(project_discovery)
    if compact_discovery:
        discovery_conflicts = _collect_pipeline_owned_discovery_conflicts(
            {"cases": cases},
            compact_discovery,
        )
        if discovery_conflicts and reject_pipeline_owned_conflicts:
            raise ValueError("; ".join(message for _, message in discovery_conflicts))
        plan_analysis["discovery_fingerprint"] = str(
            compact_discovery.get("inventory_fingerprint", "") or ""
        )
        run_targets = {
            str(target.get("id", "") or ""): target
            for target in compact_discovery.get("run_targets") or []
            if isinstance(target, dict) and str(target.get("id", "") or "")
        }
        for case in cases:
            if not isinstance(case, dict):
                continue
            target = run_targets.get(str(case.get("run_target_id", "") or ""))
            if not isinstance(target, dict):
                continue
            is_service = (
                str(target.get("kind", "") or "") == "service"
                or str(target.get("lifecycle", "") or "") == "long_running"
            )
            if not is_service:
                continue
            expected_contract = target.get("interaction_contract")
            case["capability_profile"] = "network_namespace"
            case["interaction_contract"] = copy.deepcopy(expected_contract)

    _scrub_project_root_acceptance_fixtures(
        cases,
        project_root=Path(project_root),
        project_discovery=project_discovery,
    )

    execution_profiles = sorted(
        {
            str(value).strip()
            for value in capability_profiles
            if str(value).strip() in BLACKBOX_EXECUTION_CAPABILITY_PROFILES
        }
    )
    plan = {
        "schema_version": 1,
        "project_kind": "executable",
        "strategy": strategy,
        "status": "draft",
        "plan_analysis": plan_analysis,
        "project_root": str(Path(project_root).resolve(strict=False)),
        "source_root": str(Path(source_root).resolve(strict=False)),
        "rust_project_root": str(Path(rust_project_root).resolve(strict=False)),
        "rust_binary": {
            "build_command": "cargo build --quiet",
            "path": f"target/debug/{crate_name}",
            "timeout_seconds": 300,
        },
        "oracle": oracle,
        "acceptance_policy": {
            "allow_weak_oracle_pass": bool(allow_weak_oracle_pass),
        },
        "cases": cases,
        "constraints": {
            "may_modify_original_benchmark": False,
            "may_modify_original_tests": False,
            "repair_may_modify_plan": True,
            "capability_profiles": execution_profiles,
        },
    }
    if compact_discovery:
        plan["project_discovery"] = compact_discovery
    return plan


def _promote_original_c_replay_trust(plan: dict[str, Any]) -> dict[str, Any]:
    """Record trust established by the pipeline's successful original-C replay."""
    promoted = copy.deepcopy(plan)
    oracle = promoted.get("oracle")
    if not isinstance(oracle, dict) or oracle.get("kind") != "agent_inferred":
        return promoted
    oracle["kind"] = "discovery_c_replay"
    oracle["trust_level"] = "T2_generated_c_validated"
    oracle["build_command"] = ""
    oracle["binary_path"] = ""
    return promoted


def _collect_pipeline_owned_discovery_conflicts(
    candidate: dict[str, Any],
    compact_discovery: dict[str, Any],
) -> list[tuple[str, str]]:
    run_targets = {
        str(target.get("id", "") or ""): target
        for target in compact_discovery.get("run_targets") or []
        if isinstance(target, dict) and str(target.get("id", "") or "")
    }
    conflicts: list[tuple[str, str]] = []
    for index, case in enumerate(candidate.get("cases") or []):
        if not isinstance(case, dict):
            continue
        target_id = str(case.get("run_target_id", "") or "")
        target = run_targets.get(target_id)
        if not isinstance(target, dict):
            continue
        is_service = (
            str(target.get("kind", "") or "") == "service"
            or str(target.get("lifecycle", "") or "") == "long_running"
        )
        if not is_service:
            continue
        explicit_profile = str(case.get("capability_profile", "") or "")
        if explicit_profile and explicit_profile != "network_namespace":
            conflicts.append(
                (
                    f"$.cases[{index}].capability_profile",
                    f"case {case.get('name')} capability_profile conflicts with "
                    "the discovery service contract; expected network_namespace",
                )
            )
        if (
            "interaction_contract" in case
            and case.get("interaction_contract") != target.get("interaction_contract")
        ):
            conflicts.append(
                (
                    f"$.cases[{index}].interaction_contract",
                    f"case {case.get('name')} interaction_contract conflicts with "
                    f"discovery run target {target_id}",
                )
            )
    return conflicts


def _normalize_generated_plan_candidate(candidate: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    generated = copy.deepcopy(candidate or {})
    warnings: list[str] = []
    cases = generated.get("cases")
    if not isinstance(cases, list):
        return generated, warnings

    for index, case in enumerate(cases):
        if not isinstance(case, dict):
            continue
        if "timeout_seconds" not in case and "timeout" in case:
            case["timeout_seconds"] = case.pop("timeout")
            warnings.append(f"cases[{index}].timeout normalized to timeout_seconds")
        pass_rule = case.get("pass")
        if not isinstance(pass_rule, dict):
            continue
        if "type" not in pass_rule and "rule" in pass_rule:
            pass_rule["type"] = pass_rule.pop("rule")
            warnings.append(f"cases[{index}].pass.rule normalized to pass.type")
        if (
            pass_rule.get("type") == "returncode"
            and "expected" not in pass_rule
            and "expected_returncode" in pass_rule
        ):
            pass_rule["expected"] = pass_rule.pop("expected_returncode")
            warnings.append(
                f"cases[{index}].pass.expected_returncode normalized to pass.expected for returncode"
            )
    return generated, warnings


def _complete_generated_plan_analysis(
    candidate: dict[str, Any],
    *,
    project_discovery: dict[str, Any] | None,
    candidate_scripts_count: int,
) -> dict[str, Any]:
    """Derive discovery-backed coverage from the authoritative case links."""
    completed = copy.deepcopy(candidate or {})
    if not isinstance(project_discovery, dict):
        return completed

    analysis = completed.get("plan_analysis")
    if not isinstance(analysis, dict):
        analysis = {}
        completed["plan_analysis"] = analysis
    analysis.setdefault("oracle_suitability", [])
    analysis.setdefault(
        "selected_strategy_reason",
        "Use deterministic cases backed by replayed project discovery evidence.",
    )

    case_map: dict[str, dict[str, Any]] = {
        str(case.get("name", "") or ""): case
        for case in completed.get("cases") or []
        if isinstance(case, dict) and str(case.get("name", "") or "")
    }
    replay_verified_ids = {
        str(point_id)
        for result in project_discovery.get("verification_results") or []
        if isinstance(result, dict) and result.get("ok") is True
        for point_id in result.get("verified_test_point_ids") or []
        if str(point_id)
    }
    point_coverage = []
    covered_descriptions = []
    missing_required_descriptions = []
    all_required_covered = True
    for point in project_discovery.get("test_points") or []:
        if not isinstance(point, dict):
            continue
        point_id = str(point.get("id", "") or "").strip()
        if not point_id:
            continue
        linked_cases = sorted(
            name
            for name, case in case_map.items()
            if point_id in [str(value) for value in case.get("covers") or []]
        )
        verified = (
            point.get("verified_on_c") is True
            or point_id in replay_verified_ids
        )
        covered = verified and bool(linked_cases)
        description = str(point.get("description", "") or point_id)
        if covered:
            covered_descriptions.append(description)
            status = "covered"
            rationale = "Derived from verified discovery evidence and case.covers."
        else:
            status = "unverified"
            linked_cases = []
            rationale = "No acceptance case declares this discovery test point."
            if str(point.get("priority", "") or "") == "required":
                all_required_covered = False
                missing_required_descriptions.append(description)
        point_coverage.append(
            {
                "test_point_id": point_id,
                "status": status,
                "case_names": linked_cases,
                "rationale": rationale,
            }
        )

    existing_assessment = analysis.get("coverage_assessment")
    supplemental_cases = (
        list(existing_assessment.get("supplemental_cases_added") or [])
        if isinstance(existing_assessment, dict)
        else []
    )
    analysis["coverage_assessment"] = {
        "candidate_scripts_count": max(0, int(candidate_scripts_count or 0)),
        "integration_coverage": (
            "sufficient" if all_required_covered else "partial"
        ),
        "covered_functional_areas": covered_descriptions,
        "missing_functional_areas": missing_required_descriptions,
        "supplemental_cases_added": supplemental_cases,
        "reason": (
            "Derived from required discovery test points and case.covers; "
            "only original-C-verified links count as covered."
        ),
    }
    analysis["test_point_coverage"] = point_coverage
    return completed


def discover_candidate_scripts(project_root: os.PathLike[str] | str) -> List[Path]:
    """Discover likely blackbox test scripts without executing them."""
    root = Path(project_root).resolve(strict=False)
    candidates: List[Path] = []
    patterns = [
        root / "tests",
        root / "scripts",
        root,
    ]
    for directory in patterns:
        if not directory.is_dir():
            continue
        for path in sorted(directory.iterdir()):
            if not path.is_file():
                continue
            if directory.name == "tests" and re.match(r"t\d*$", path.name):
                candidates.append(path.resolve(strict=False))
            elif path.name.startswith("test"):
                candidates.append(path.resolve(strict=False))
    seen = set()
    deduped = []
    for path in candidates:
        if path in seen:
            continue
        seen.add(path)
        deduped.append(path)
    return deduped


def build_existing_script_plan(
    *,
    project_root: os.PathLike[str] | str,
    source_root: os.PathLike[str] | str,
    rust_project_root: os.PathLike[str] | str,
    scripts: Iterable[os.PathLike[str] | str],
    crate_name: str = "verify_project",
) -> dict[str, Any]:
    """Build a deterministic existing-scripts plan from selected scripts."""
    project_path = Path(project_root).resolve(strict=False)
    source_path = Path(source_root).resolve(strict=False)
    rust_path = Path(rust_project_root).resolve(strict=False)
    script_paths = [Path(script).resolve(strict=False) for script in scripts]
    cases = []
    oracle_suitability = []
    for script_path in script_paths:
        oracle_suitability.append(
            {
                "script": str(script_path),
                "verdict": "unreviewed_fallback",
                "reason": "Fallback shape only; CC-MINI must decide whether this script is a suitable functional oracle.",
            }
        )
        cases.append(
            {
                "name": script_path.name,
                "kind": "script",
                "command": f"bash {script_path} {{rust_binary}}",
                "cwd": "{work_dir}",
                "timeout_seconds": 120,
                "pass": {"type": "returncode", "expected": 0},
                "oracle_rationale": "Existing script returncode is used only if its oracle is suitable for C-to-Rust functional semantics.",
            }
        )
    return {
        "schema_version": 1,
        "project_kind": "executable",
        "strategy": "existing_scripts",
        "status": "draft",
        "plan_analysis": {
            "oracle_suitability": oracle_suitability,
            "coverage_assessment": {
                "candidate_scripts_count": len(script_paths),
                "integration_coverage": "unreviewed_fallback",
                "covered_functional_areas": [],
                "missing_functional_areas": [
                    "CC-MINI must decide whether the discovered scripts cover command-line parsing, core execution, output semantics, and stable error paths."
                ],
                "supplemental_cases_added": [],
                "reason": "Fallback shape only; generated plans must assess coverage and add stable supplemental integration cases when existing scripts are insufficient.",
            },
            "selected_strategy_reason": "Fallback example; generated plans should analyze candidate scripts before reuse.",
        },
        "project_root": str(project_path),
        "source_root": str(source_path),
        "rust_project_root": str(rust_path),
        "rust_binary": {
            "build_command": "cargo build --quiet",
            "path": f"target/debug/{crate_name}",
            "timeout_seconds": 300,
        },
        "oracle": {
            "kind": "none",
            "build_command": "",
            "binary_path": "",
            "timeout_seconds": 120,
        },
        "cases": cases,
        "constraints": {
            "may_modify_original_benchmark": False,
            "may_modify_original_tests": False,
            "repair_may_modify_plan": True,
        },
    }


def extract_acceptance_plan_json(response: str) -> dict[str, Any] | None:
    """Extract a complete response JSON or a plan-shaped fenced/embedded object."""
    text = str(response or "").strip()
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL)
    candidates = [(fenced.group(1), False)] if fenced else []
    candidates.append((text, True))
    object_slice = _first_json_object_slice(text)
    if object_slice:
        candidates.append((object_slice, False))
    for candidate, explicit_json in candidates:
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and (
            explicit_json or _looks_like_acceptance_plan_candidate(parsed)
        ):
            return parsed
    return None


def _looks_like_acceptance_plan_candidate(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and isinstance(value.get("cases"), list)
        and ("strategy" in value or "plan_analysis" in value)
    )


class BlackboxPlanValidationTool:
    """Validate a candidate plan from inside the CC-MINI planning session.

    The tool deliberately does not run the Rust project. It validates the
    candidate shape, generated assets, and (when discovery is available)
    replays the candidate against the verified original C project. Rust
    acceptance remains an outer-pipeline responsibility.
    """

    name = "ValidateBlackboxPlan"
    description = (
        "Validate the current blackbox plan candidate. Use mode=cases while "
        "iterating on selected cases and mode=full before finishing. Returns "
        "structured failures with an actionable location and artifact path."
    )
    input_schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "plan_path": {
                "type": "string",
                "description": "Path to the complete candidate plan JSON.",
            },
            "mode": {
                "type": "string",
                "enum": ["cases", "full"],
                "description": "Use cases for focused C replay, full for final acceptance.",
            },
            "case_names": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Case names for mode=cases. Omit to validate all cases.",
            },
        },
        "required": ["plan_path", "mode"],
    }

    def is_read_only(self) -> bool:
        return False

    def to_api_schema(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
        }

    def __init__(
        self,
        *,
        validation_root: os.PathLike[str] | str,
        discovery_root: os.PathLike[str] | str | None = None,
        project_root: os.PathLike[str] | str,
        source_root: os.PathLike[str] | str,
        rust_project_root: os.PathLike[str] | str,
        candidate_scripts: Iterable[os.PathLike[str] | str],
        allow_weak_oracle_pass: bool,
        project_discovery: dict[str, Any] | None,
        capability_profiles: Iterable[str],
        max_calls: int = 5,
        promoted_discovery_manifest: dict[str, Any] | None = None,
    ):
        self.validation_root = Path(validation_root).resolve(strict=False)
        self.discovery_root = (
            Path(discovery_root).resolve(strict=False)
            if discovery_root is not None
            else self.validation_root / "discovery"
        )
        self.project_root = Path(project_root).resolve(strict=False)
        self.source_root = Path(source_root).resolve(strict=False)
        self.rust_project_root = Path(rust_project_root).resolve(strict=False)
        self.candidate_scripts = [
            Path(path).resolve(strict=False) for path in candidate_scripts
        ]
        self.allow_weak_oracle_pass = bool(allow_weak_oracle_pass)
        self.project_discovery = project_discovery
        self.capability_profiles = tuple(capability_profiles)
        self.max_calls = max(1, int(max_calls or 5))
        self.promoted_discovery_manifest = copy.deepcopy(
            promoted_discovery_manifest or {}
        )
        self.calls = 0
        self.last_result: dict[str, Any] | None = None
        self.last_plan: dict[str, Any] | None = None

    @staticmethod
    def _file_sha256(path: Path) -> str:
        return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()

    def _candidate_path(self, raw_path: Any) -> tuple[Path | None, str]:
        text = str(raw_path or "").strip()
        if not text:
            return None, "plan_path is required"
        candidate = Path(text)
        if not candidate.is_absolute():
            candidate = self.validation_root / candidate
        candidate = candidate.resolve(strict=False)
        try:
            candidate.relative_to(self.validation_root)
        except ValueError:
            return None, "plan_path must stay inside the blackbox planning workspace"
        return candidate, ""

    @staticmethod
    def _failure(
        *,
        stage: str,
        code: str,
        message: str,
        location: str = "",
        action: str = "",
        evidence: Any = None,
    ) -> dict[str, Any]:
        detail = {
            "stage": stage,
            "code": code,
            "location": location,
            "message": str(message or ""),
            "action": action or "Fix the candidate and call ValidateBlackboxPlan again.",
        }
        if evidence is not None:
            detail["evidence"] = evidence
        return detail

    @classmethod
    def _parse_replay_error(cls, message: str) -> tuple[list[dict[str, Any]], str]:
        prefix = "generated acceptance cases failed replay against verified original C: "
        if not str(message or "").startswith(prefix):
            return [], str(message or "")
        payload_text = str(message)[len(prefix) :]
        try:
            payload = json.loads(payload_text)
        except json.JSONDecodeError:
            return [], payload_text
        failed_cases = []
        for case in payload.get("cases") or []:
            if not isinstance(case, dict):
                continue
            result = (
                case.get("result")
                if isinstance(case.get("result"), dict)
                else {}
            )
            evaluation = (
                case.get("pass_evaluation")
                if isinstance(case.get("pass_evaluation"), dict)
                else {}
            )
            returncode = case.get("returncode", result.get("returncode"))
            stdout = case.get("stdout", result.get("stdout", ""))
            stderr = case.get("stderr", result.get("stderr", ""))
            mismatches = case.get("mismatches", evaluation.get("mismatches", []))
            schema_errors = case.get(
                "schema_errors", evaluation.get("schema_errors", [])
            )
            failing_assertions = case.get(
                "failing_assertions",
                evaluation.get("failing_assertions", []),
            )
            assertions = case.get("assertions", evaluation.get("assertions", []))
            failure_code = str(
                case.get("failure_code")
                or evaluation.get("failure_code")
                or "c_replay_mismatch"
            )
            direct_message = str(case.get("message", "") or "").strip()
            if not direct_message:
                direct_message = str(stderr or "").strip()
            failed_cases.append(
                {
                    "case": case.get("name", ""),
                    "code": failure_code,
                    "location": f"cases[{case.get('name', '')}]",
                    "message": direct_message,
                    "expected": case.get("expected", evaluation.get("expected")),
                    "actual": stdout,
                    "evidence": {
                        "status": case.get("status", ""),
                        "returncode": returncode,
                        "stdout": stdout,
                        "stderr": stderr,
                        "mismatches": mismatches,
                        "schema_errors": schema_errors,
                        "failing_assertions": failing_assertions,
                        "assertions": assertions,
                        "command": case.get("command", ""),
                        "argv": case.get("argv", []),
                        "result": result,
                        "pass_evaluation": evaluation,
                        "target_invocations": case.get("target_invocations", []),
                    },
                    "action": (
                        "Use the direct process result, pass evaluation, and target "
                        "invocation trace above to repair this case, then validate again."
                    ),
                }
            )
        return failed_cases, payload.get("message", "") or payload_text

    def _write_result(
        self,
        *,
        call_number: int,
        plan_path: Path | None,
        result: dict[str, Any],
        asset_plan: dict[str, Any] | None = None,
    ) -> "BlackboxPlanToolResult":
        self.validation_root.mkdir(parents=True, exist_ok=True)
        report_root = self.validation_root / "plan_validation"
        report_root.mkdir(parents=True, exist_ok=True)
        report_path = report_root / f"validation-{call_number:04d}.json"
        payload = copy.deepcopy(result)
        payload["call"] = call_number
        payload["max_calls"] = self.max_calls
        payload["report_path"] = str(report_path)
        if plan_path is not None and plan_path.is_file():
            payload["candidate_sha256"] = self._file_sha256(plan_path)
            attempt_root = self.validation_root / "plan_attempts"
            attempt_root.mkdir(parents=True, exist_ok=True)
            snapshot_path = attempt_root / f"attempt-{call_number:04d}.json"
            try:
                _atomic_write_text(
                    snapshot_path,
                    plan_path.read_text(encoding="utf-8"),
                )
                payload["candidate_snapshot_path"] = str(snapshot_path)
            except (OSError, UnicodeDecodeError):
                raw_snapshot_path = attempt_root / f"attempt-{call_number:04d}.raw"
                try:
                    _atomic_write_text(
                        raw_snapshot_path,
                        plan_path.read_bytes().decode("utf-8", errors="replace"),
                    )
                    payload["candidate_snapshot_path"] = str(raw_snapshot_path)
                except OSError:
                    pass
        try:
            oracle_manifest = snapshot_generated_oracle_assets(
                self.validation_root,
                plan=asset_plan,
            )
        except (OSError, ValueError) as exc:
            oracle_manifest = []
            payload["generated_oracle_snapshot_error"] = f"{type(exc).__name__}: {exc}"
        if oracle_manifest:
            attempt_asset_root = (
                self.validation_root / "plan_attempts" / f"attempt-{call_number:04d}"
            )
            try:
                attempt_asset_root.mkdir(parents=True, exist_ok=True)
                for entry in oracle_manifest:
                    relative = Path(str(entry.get("path", "") or ""))
                    source = self.validation_root / relative
                    destination = attempt_asset_root / relative
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    if str(entry.get("kind", "") or "").strip() == "directory" or source.is_dir():
                        shutil.copytree(source, destination, dirs_exist_ok=True)
                    else:
                        shutil.copy2(source, destination)
                _atomic_write_json(
                    attempt_asset_root / "manifest.json",
                    oracle_manifest,
                )
                payload["generated_oracle_assets"] = oracle_manifest
                payload["generated_oracle_snapshot_path"] = str(attempt_asset_root)
            except OSError as exc:
                payload["generated_oracle_snapshot_error"] = (
                    f"{type(exc).__name__}: {exc}"
                )
        _atomic_write_json(report_path, payload)
        latest_path = report_root / "latest.json"
        _atomic_write_json(latest_path, payload)
        failed_cases = payload.get("failed_cases") or []
        summary_errors = [
            str(item.get("message", "") or item)
            if isinstance(item, dict)
            else str(item)
            for item in failed_cases
        ]
        if not summary_errors and payload.get("status") != "accepted":
            message = str(payload.get("message", "") or "").strip()
            if message:
                summary_errors.append(message)
            else:
                summary_errors.append(
                    json.dumps(
                        {
                            key: payload.get(key)
                            for key in ("stage", "code", "location", "action")
                            if payload.get(key) not in (None, "")
                        },
                        ensure_ascii=False,
                    )
                )
        _write_attempt_validation(
            self.validation_root / "plan_attempts",
            call_number,
            status="accepted" if payload.get("status") == "accepted" else "rejected",
            errors=summary_errors,
        )
        self.last_result = payload
        return BlackboxPlanToolResult(payload)

    def execute(self, **kwargs: Any) -> "BlackboxPlanToolResult":
        mode = str(kwargs.get("mode", "") or "").strip()
        if (
            self.max_calls > 1
            and self.calls == self.max_calls - 1
            and mode != "full"
        ):
            return self._write_result(
                call_number=self.calls + 1,
                plan_path=None,
                result={
                    "status": "rejected",
                    "stage": "request",
                    "code": "final_validation_required",
                    "message": (
                        "the remaining validation slot is reserved for mode=full; "
                        "repair all previously reported issues before using it"
                    ),
                    "location": "mode",
                    "action": (
                        "Do not spend the final validation slot on a focused case check. "
                        "Update the complete candidate, then call mode=full without case_names."
                    ),
                    "remaining_validation_calls": 1,
                },
            )
        if self.calls >= self.max_calls:
            return self._write_result(
                call_number=self.calls + 1,
                plan_path=None,
                result={
                    "status": "rejected",
                    "stage": "budget",
                    "code": "validation_budget_exhausted",
                    "message": f"validation call budget exhausted ({self.max_calls})",
                    "action": "Do not call the validator again; repair the last reported issue and finish only after a prior full validation was accepted.",
                },
            )
        self.calls += 1
        call_number = self.calls
        plan_path, path_error = self._candidate_path(kwargs.get("plan_path"))
        if mode not in {"cases", "full"}:
            return self._write_result(
                call_number=call_number,
                plan_path=plan_path,
                result=self._failure(
                    stage="request",
                    code="invalid_mode",
                    message="mode must be cases or full",
                    location="mode",
                    action="Use mode=cases for focused iteration or mode=full for final acceptance.",
                )
                | {"status": "rejected"},
            )
        if path_error:
            return self._write_result(
                call_number=call_number,
                plan_path=plan_path,
                result=self._failure(
                    stage="request",
                    code="invalid_plan_path",
                    message=path_error,
                    location="plan_path",
                    action="Write the complete candidate JSON inside the planning workspace and pass its path.",
                )
                | {"status": "rejected"},
            )
        assert plan_path is not None
        candidate, file_error = _read_acceptance_plan_file(plan_path)
        if candidate is None:
            return self._write_result(
                call_number=call_number,
                plan_path=plan_path,
                result=self._failure(
                    stage="schema",
                    code="candidate_unreadable",
                    message=file_error or "candidate plan is missing",
                    location="plan_candidate.json",
                    action="Write one complete JSON object before calling the validator.",
                )
                | {"status": "rejected"},
            )
        candidate = _complete_generated_plan_analysis(
            candidate,
            project_discovery=self.project_discovery,
            candidate_scripts_count=len(self.candidate_scripts),
        )

        errors: list[dict[str, Any]] = []
        schema_errors = validate_blackbox_schema(
            candidate,
            "acceptance_plan_candidate",
        )
        for schema_error in schema_errors:
            location, _, message = schema_error.partition(": ")
            errors.append(
                self._failure(
                    stage="schema",
                    code="schema_invalid",
                    message=message or schema_error,
                    location=location or "plan_candidate.json",
                    action="Fix this JSON field and preserve all required fields.",
                )
            )
        for location, analysis_error in _collect_generated_plan_analysis_errors(candidate):
            errors.append(
                self._failure(
                    stage="analysis",
                    code="analysis_invalid",
                    message=analysis_error,
                    location=location,
                    action="Complete the required coverage and oracle analysis fields.",
                )
            )
        for location, asset_error in _collect_generated_plan_asset_errors(
            candidate,
            project_root=self.project_root,
            source_root=self.source_root,
            blackbox_root=self.validation_root,
            allowed_original_scripts=self.candidate_scripts,
        ):
            errors.append(
                self._failure(
                    stage="assets",
                    code="asset_invalid",
                    message=asset_error,
                    location=location,
                    action="Keep generated harness/oracle files under generated_oracles and reference existing files.",
                )
            )
        for location, promoted_error in _validate_promoted_discovery_assets(
            self.validation_root,
            manifest=self.promoted_discovery_manifest,
        ):
            errors.append(
                self._failure(
                    stage="assets",
                    code="promoted_discovery_asset_modified",
                    message=promoted_error,
                    location=location,
                    action=(
                        "Do not rewrite pipeline-promoted discovery assets; reference the "
                        "generated_oracles/discovery_verified path from the seed manifest."
                    ),
                )
            )
        for location, binding_error in _collect_promoted_harness_binding_errors(
            candidate,
            validation_root=self.validation_root,
            manifest=self.promoted_discovery_manifest,
        ):
            errors.append(
                self._failure(
                    stage="pipeline_contract",
                    code="promoted_harness_target_mismatch",
                    message=binding_error,
                    location=location,
                    action=(
                        "Preserve the promoted discovery harness run_target_id exactly; "
                        "a harness without a target binding must be rediscovered."
                    ),
                )
            )
        compact_discovery = compact_project_discovery(self.project_discovery)
        if compact_discovery:
            for location, conflict in _collect_pipeline_owned_discovery_conflicts(
                candidate,
                compact_discovery,
            ):
                errors.append(
                    self._failure(
                        stage="pipeline_contract",
                        code="pipeline_owned_field_conflict",
                        message=conflict,
                        location=location,
                        action="Remove the copied value and reference the discovery run target; pipeline will inject the immutable field.",
                    )
                )

        plan: dict[str, Any] | None = None
        try:
            materialized_candidate = _apply_promoted_harness_execution_contract(
                candidate,
                validation_root=self.validation_root,
                manifest=self.promoted_discovery_manifest,
            )
            plan = materialize_generated_plan(
                materialized_candidate,
                project_root=self.project_root,
                source_root=self.source_root,
                rust_project_root=self.rust_project_root,
                allow_weak_oracle_pass=self.allow_weak_oracle_pass,
                project_discovery=self.project_discovery,
                capability_profiles=self.capability_profiles,
                reject_pipeline_owned_conflicts=False,
            )
        except Exception as exc:
            detail = self._failure(
                stage="materialize",
                code="candidate_materialization_error",
                message=f"{type(exc).__name__}: {exc}",
                location="plan",
                action="Repair the candidate into a complete plan object and validate again.",
            )
            errors.append(detail)
        if plan is not None:
            validation = validate_acceptance_plan(
                plan,
                blackbox_root=self.validation_root,
            )
            if not validation.ok:
                static_issues = validation.issues or (validation.message,)
                for issue in static_issues:
                    errors.append(
                        self._failure(
                            stage="static_validation",
                            code="plan_rejected",
                            message=issue,
                            location="plan",
                            action="Repair the named plan field and validate again.",
                        )
                    )
        if errors:
            return self._write_result(
                call_number=call_number,
                plan_path=plan_path,
                result={
                    "status": "rejected",
                    "stage": errors[0]["stage"],
                    "code": errors[0]["code"],
                    "failed_cases": errors,
                    "action": errors[0]["action"],
                },
                asset_plan=plan,
            )

        selected_names = kwargs.get("case_names")
        if selected_names is None:
            selected_names = [
                str(case.get("name", "") or "")
                for case in plan.get("cases") or []
                if isinstance(case, dict)
            ]
        if not isinstance(selected_names, list) or any(
            not isinstance(name, str) for name in selected_names
        ):
            return self._write_result(
                call_number=call_number,
                plan_path=plan_path,
                result={
                    "status": "rejected",
                    "stage": "request",
                    "code": "invalid_case_names",
                    "message": "case_names must be an array of strings",
                    "location": "case_names",
                    "action": "Pass case_names as a string array or omit it.",
                },
            )
        all_cases = {
            str(case.get("name", "") or ""): case
            for case in plan.get("cases") or []
            if isinstance(case, dict)
        }
        unknown_names = sorted(set(selected_names) - set(all_cases))
        if unknown_names:
            return self._write_result(
                call_number=call_number,
                plan_path=plan_path,
                result={
                    "status": "rejected",
                    "stage": "request",
                    "code": "unknown_case",
                    "message": "unknown case name(s): " + ", ".join(unknown_names),
                    "location": "case_names",
                    "action": "Use exact names from the candidate plan.",
                },
            )
        if mode == "full" and set(selected_names) != set(all_cases):
            return self._write_result(
                call_number=call_number,
                plan_path=plan_path,
                result={
                    "status": "rejected",
                    "stage": "request",
                    "code": "full_requires_all_cases",
                    "message": "mode=full cannot select a subset of cases",
                    "location": "case_names",
                    "action": "Omit case_names when requesting final full validation.",
                },
            )

        replay_plan = plan
        if mode == "cases":
            replay_plan = copy.deepcopy(plan)
            replay_plan["cases"] = [
                copy.deepcopy(all_cases[name]) for name in selected_names
            ]
        try:
            replay_error = (
                _replay_generated_plan_against_discovered_c(
                    replay_plan,
                    project_discovery=self.project_discovery,
                    validation_root=self.validation_root,
                    discovery_root=self.discovery_root,
                )
                if self.project_discovery and selected_names
                else ""
            )
        except Exception as exc:
            replay_error = f"{type(exc).__name__}: {exc}"
        if replay_error:
            failed_cases, replay_message = self._parse_replay_error(replay_error)
            replay_codes = {
                str(item.get("code", "") or "")
                for item in failed_cases
                if str(item.get("code", "") or "")
            }
            replay_code = (
                next(iter(replay_codes))
                if len(replay_codes) == 1
                else "c_replay_failed"
            )
            detail = self._failure(
                stage="c_replay",
                code=replay_code,
                message=replay_message,
                location="cases",
                action="Repair the failing case(s) so they match verified original-C behavior.",
                evidence=failed_cases,
            )
            return self._write_result(
                call_number=call_number,
                plan_path=plan_path,
                result={
                    "status": "rejected",
                    "stage": detail["stage"],
                    "code": detail["code"],
                    "passed_cases": [
                        name for name in selected_names
                        if name not in {str(item.get("case", "")) for item in failed_cases}
                    ],
                    "failed_cases": failed_cases or [detail],
                    "action": detail["action"],
                },
                asset_plan=plan,
            )

        if mode == "full" and self.project_discovery:
            plan = _promote_original_c_replay_trust(plan)

        if mode == "full" and (plan.get("oracle") or {}).get("kind") == "generated_c_baseline":
            try:
                certified_plan, certification = certify_generated_oracle(
                    plan,
                    oracle_root=self.validation_root / "oracle",
                )
            except Exception as exc:
                certification = {
                    "status": "error",
                    "error": f"{type(exc).__name__}: {exc}",
                }
                certified_plan = plan
            if certification.get("status") != "validated":
                detail = self._failure(
                    stage="oracle_certification",
                    code="generated_c_oracle_invalid",
                    message="generated C oracle validation failed",
                    location="oracle",
                    action="Repair the oracle command or its expected behavior using original-C evidence.",
                    evidence=certification,
                )
                return self._write_result(
                    call_number=call_number,
                    plan_path=plan_path,
                    result={
                        "status": "rejected",
                        "stage": detail["stage"],
                        "code": detail["code"],
                        "failed_cases": [detail],
                        "action": detail["action"],
                    },
                    asset_plan=plan,
                )
            plan = certified_plan

        rust_preflight: dict[str, Any] | None = None
        if mode == "full" and self.project_discovery:
            try:
                rust_replay_plan = copy.deepcopy(plan)
                rust_replay_plan["generated_oracle_assets"] = (
                    snapshot_generated_oracle_assets(
                        self.validation_root,
                        plan=rust_replay_plan,
                    )
                )
                rust_report = run_acceptance_plan(
                    rust_replay_plan,
                    blackbox_root=self.validation_root,
                )
            except Exception as exc:
                rust_report = {
                    "status": "incomplete",
                    "semantic_status": "incomplete",
                    "message": f"{type(exc).__name__}: {exc}",
                    "cases": [],
                }
            rust_preflight = {
                "status": str(rust_report.get("status", "") or ""),
                "semantic_status": str(
                    rust_report.get("semantic_status", "") or ""
                ),
                "message": str(rust_report.get("message", "") or ""),
                "cases": [
                    {
                        "name": str(case.get("name", "") or ""),
                        "status": str(case.get("status", "") or ""),
                        "returncode": (case.get("result") or {}).get("returncode"),
                        "mismatches": (
                            case.get("pass_evaluation") or {}
                        ).get("mismatches", []),
                    }
                    for case in rust_report.get("cases") or []
                    if isinstance(case, dict)
                ],
            }
            if str(rust_report.get("status", "") or "") == "incomplete":
                failed_cases = []
                for case in rust_report.get("cases") or []:
                    if not isinstance(case, dict) or case.get("status") == "pass":
                        continue
                    evaluation = (
                        case.get("pass_evaluation")
                        if isinstance(case.get("pass_evaluation"), dict)
                        else {}
                    )
                    result = (
                        case.get("result")
                        if isinstance(case.get("result"), dict)
                        else {}
                    )
                    failure_code = str(
                        case.get("failure_code")
                        or evaluation.get("failure_code")
                        or "rust_case_failed"
                    )
                    direct_message = str(case.get("message", "") or "").strip()
                    if not direct_message:
                        direct_message = str(result.get("stderr", "") or "").strip()
                    if not direct_message:
                        direct_message = (
                            "Rust case failed: "
                            + ", ".join(
                                str(value)
                                for value in evaluation.get("mismatches") or []
                            )
                        )
                    failed_cases.append(
                        {
                            "case": str(case.get("name", "") or ""),
                            "stage": "rust_replay",
                            "code": failure_code,
                            "location": f"cases[{case.get('name', '')}]",
                            "message": direct_message,
                            "evidence": {
                                "status": case.get("status"),
                                "command": case.get("command", ""),
                                "argv": case.get("argv", []),
                                "cwd": case.get("cwd", ""),
                                "returncode": result.get("returncode"),
                                "stdout": result.get("stdout", ""),
                                "stderr": result.get("stderr", ""),
                                "result": copy.deepcopy(result),
                                "pass_evaluation": copy.deepcopy(evaluation),
                                "target_invocations": copy.deepcopy(
                                    case.get("target_invocations", [])
                                ),
                                "mismatches": evaluation.get("mismatches", []),
                                "failing_assertions": evaluation.get(
                                    "failing_assertions", []
                                ),
                                "schema_errors": evaluation.get("schema_errors", []),
                            },
                            "action": (
                                "Use the direct process result, pass evaluation, and target "
                                "invocation trace above to repair the Rust implementation or "
                                "execution mapping."
                            ),
                        }
                    )
                if not failed_cases:
                    failed_cases.append(
                        {
                            "case": "",
                            "stage": "rust_replay",
                            "code": "rust_replay_failed",
                            "location": "rust_project",
                            "message": str(
                                rust_report.get("message", "")
                                or "Rust replay did not produce semantic pass"
                            ),
                            "evidence": {
                                "status": rust_report.get("status"),
                                "semantic_status": rust_report.get("semantic_status"),
                                "build": rust_report.get("build"),
                            },
                            "action": (
                                "Repair the Rust build or execution infrastructure and run "
                                "mode=full again."
                            ),
                        }
                    )
                return self._write_result(
                    call_number=call_number,
                    plan_path=plan_path,
                    result={
                        "status": "rejected",
                        "stage": "rust_replay",
                        "code": "rust_replay_failed",
                        "passed_cases": [
                            str(case.get("name", "") or "")
                            for case in rust_report.get("cases") or []
                            if isinstance(case, dict) and case.get("status") == "pass"
                        ],
                        "failed_cases": failed_cases,
                        "action": failed_cases[0]["action"],
                    },
                    asset_plan=plan,
                )
        self.last_plan = copy.deepcopy(plan)

        candidate_hash = self._file_sha256(plan_path)
        try:
            assets = snapshot_generated_oracle_assets(
                self.validation_root,
                plan=plan,
            )
        except (OSError, ValueError) as exc:
            detail = self._failure(
                stage="assets",
                code="generated_asset_snapshot_error",
                message=f"{type(exc).__name__}: {exc}",
                location="generated_oracles",
                action="Remove symlinks or unreadable generated assets and validate again.",
            )
            return self._write_result(
                call_number=call_number,
                plan_path=plan_path,
                result={
                    "status": "rejected",
                    "stage": detail["stage"],
                    "code": detail["code"],
                    "failed_cases": [detail],
                    "action": detail["action"],
                },
                asset_plan=plan,
            )
        accepted = {
            "status": "accepted",
            "stage": "full_validation" if mode == "full" else "case_validation",
            "code": "ok",
            "passed_cases": selected_names,
            "failed_cases": [],
            "candidate_sha256": candidate_hash,
            "generated_oracle_assets": assets,
            **({"rust_preflight": rust_preflight} if rust_preflight is not None else {}),
            "action": (
                "Continue checking remaining cases."
                if mode == "cases"
                else "Finish with the accepted complete candidate."
            ),
        }
        return self._write_result(
            call_number=call_number,
            plan_path=plan_path,
            result=accepted,
            asset_plan=plan,
        )


class BlackboxPlanToolResult(dict):
    """Dict-compatible CC-MINI ToolResult.

    CC-MINI consumes ``content`` and ``is_error`` attributes, while unit tests
    and pipeline code benefit from inspecting the structured mapping directly.
    """

    @property
    def content(self) -> str:
        return json.dumps(self, ensure_ascii=False, default=str)

    @property
    def is_error(self) -> bool:
        return str(self.get("status", "") or "") != "accepted"


class BlackboxRepairToolResult(dict):
    """Dict-compatible result for the real blackbox repair acceptance run."""

    @property
    def content(self) -> str:
        return json.dumps(self, ensure_ascii=False, default=str)

    @property
    def is_error(self) -> bool:
        return str(self.get("status", "") or "") != "pass"


_REPAIR_SNAPSHOT_IGNORED_PARTS = {".git", "target", "tmp"}
_REPAIR_SNAPSHOT_IGNORED_FILE_NAMES = {
    "cc-mini-llm.log",
    "cc-mini-llm-raw.txt",
}


def _repair_workspace_path_is_ignored(relative: Path) -> bool:
    """Identify tool-owned files that are not part of the Rust workspace state."""
    return any(part in _REPAIR_SNAPSHOT_IGNORED_PARTS for part in relative.parts) or (
        relative.name in _REPAIR_SNAPSHOT_IGNORED_FILE_NAMES
    )


def _repair_workspace_fingerprint(workspace_root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(workspace_root.rglob("*")):
        try:
            relative = path.relative_to(workspace_root)
        except ValueError:
            continue
        if _repair_workspace_path_is_ignored(relative):
            continue
        try:
            mode = stat.S_IMODE(path.lstat().st_mode)
        except OSError as exc:
            digest.update(
                f"<stat-error:{relative}:{type(exc).__name__}:{exc}>".encode()
            )
            continue
        if path.is_symlink():
            digest.update(b"L\0")
            digest.update(relative.as_posix().encode("utf-8", errors="surrogateescape"))
            digest.update(b"\0")
            digest.update(f"{mode:o}".encode())
            digest.update(b"\0")
            digest.update(os.readlink(path).encode("utf-8", errors="surrogateescape"))
            continue
        if path.is_dir():
            digest.update(b"D\0")
            digest.update(relative.as_posix().encode("utf-8", errors="surrogateescape"))
            digest.update(b"\0")
            digest.update(f"{mode:o}".encode())
            continue
        if not path.is_file():
            continue
        digest.update(b"F\0")
        digest.update(relative.as_posix().encode("utf-8", errors="surrogateescape"))
        digest.update(b"\0")
        digest.update(f"{mode:o}".encode())
        digest.update(b"\0")
        try:
            digest.update(path.read_bytes())
        except OSError as exc:
            digest.update(f"<read-error:{type(exc).__name__}:{exc}>".encode())
    return "sha256:" + digest.hexdigest()


def _remove_repair_workspace_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path)


def _copy_repair_workspace_path(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if source.is_symlink():
        destination.symlink_to(os.readlink(source), target_is_directory=source.is_dir())
    elif source.is_dir():
        shutil.copytree(source, destination, symlinks=True)
    else:
        shutil.copy2(source, destination, follow_symlinks=False)


def _refresh_repair_build_inputs(workspace: Path) -> None:
    """Make restored inputs newer than Cargo's cached dependency timestamps."""
    for directory, dirs, files in os.walk(workspace, followlinks=False):
        dirs[:] = [name for name in dirs if name not in _REPAIR_SNAPSHOT_IGNORED_PARTS]
        for name in files:
            path = Path(directory) / name
            if name not in _REPAIR_SNAPSHOT_IGNORED_FILE_NAMES and not path.is_symlink():
                os.utime(path, None)


class BlackboxRepairSnapshotStore:
    """Immutable source-workspace checkpoints for one blackbox repair attempt."""

    def __init__(
        self,
        *,
        workspace_root: os.PathLike[str] | str,
        snapshot_root: os.PathLike[str] | str,
    ):
        self.workspace_root = Path(workspace_root).resolve(strict=False)
        self.snapshot_root = Path(snapshot_root).resolve(strict=False)
        if self.snapshot_root.is_relative_to(self.workspace_root):
            raise ValueError("repair snapshot root must stay outside the Rust workspace")

    @staticmethod
    def _result(
        *,
        status: str,
        checkpoint: str,
        message: str = "",
        **extra: Any,
    ) -> BlackboxRepairToolResult:
        return BlackboxRepairToolResult(
            {
                "status": status,
                "stage": "repair_snapshot",
                "checkpoint": checkpoint,
                "message": message,
                **extra,
            }
        )

    @staticmethod
    def _valid_checkpoint_name(checkpoint: str) -> bool:
        value = str(checkpoint or "").strip()
        return bool(value) and value not in {".", ".."} and Path(value).name == value

    @staticmethod
    def _copy_ignore(_directory: str, names: list[str]) -> set[str]:
        return {
            name
            for name in names
            if (
                name in _REPAIR_SNAPSHOT_IGNORED_PARTS
                or name in _REPAIR_SNAPSHOT_IGNORED_FILE_NAMES
            )
        }

    def capture(self, checkpoint: str) -> BlackboxRepairToolResult:
        checkpoint = str(checkpoint or "").strip()
        if not self._valid_checkpoint_name(checkpoint):
            return self._result(
                status="fail",
                checkpoint=checkpoint,
                message="invalid repair checkpoint name",
            )
        if not self.workspace_root.is_dir():
            return self._result(
                status="fail",
                checkpoint=checkpoint,
                message=f"Rust workspace does not exist: {self.workspace_root}",
            )

        destination = self.snapshot_root / checkpoint
        if destination.exists() or destination.is_symlink():
            return self._result(
                status="fail",
                checkpoint=checkpoint,
                message=f"repair checkpoint already exists: {destination}",
            )

        self.snapshot_root.mkdir(parents=True, exist_ok=True)
        temporary = self.snapshot_root / f".{checkpoint}.tmp-{os.getpid()}"
        try:
            if temporary.exists() or temporary.is_symlink():
                _remove_repair_workspace_path(temporary)
            files_root = temporary / "workspace"
            shutil.copytree(
                self.workspace_root,
                files_root,
                symlinks=True,
                ignore=self._copy_ignore,
            )
            fingerprint = _repair_workspace_fingerprint(files_root)
            file_count = sum(
                1
                for path in files_root.rglob("*")
                if path.is_file() or path.is_symlink()
            )
            _atomic_write_json(
                temporary / "manifest.json",
                {
                    "schema_version": 1,
                    "checkpoint": checkpoint,
                    "workspace_root": str(self.workspace_root),
                    "workspace_fingerprint": fingerprint,
                    "file_count": file_count,
                    "ignored_parts": sorted(_REPAIR_SNAPSHOT_IGNORED_PARTS),
                    "ignored_file_names": sorted(_REPAIR_SNAPSHOT_IGNORED_FILE_NAMES),
                },
            )
            os.replace(temporary, destination)
        except OSError as exc:
            try:
                if temporary.exists() or temporary.is_symlink():
                    _remove_repair_workspace_path(temporary)
            except OSError:
                pass
            return self._result(
                status="fail",
                checkpoint=checkpoint,
                message=f"cannot save repair checkpoint: {type(exc).__name__}: {exc}",
            )
        return self._result(
            status="pass",
            checkpoint=checkpoint,
            snapshot_path=str(destination),
            workspace_fingerprint=fingerprint,
            file_count=file_count,
        )

    def _resolve_checkpoint(
        self,
        checkpoint: str,
    ) -> tuple[str, Path | None, str]:
        requested = str(checkpoint or "").strip() or "latest_validated"
        resolved = requested
        if requested == "latest_validated":
            candidates = sorted(
                path.name
                for path in self.snapshot_root.glob("validated-call-*")
                if path.is_dir()
            )
            if not candidates:
                return requested, None, "no validated repair checkpoint is available"
            resolved = candidates[-1]
        if not self._valid_checkpoint_name(resolved):
            return resolved, None, "invalid repair checkpoint name"
        path = self.snapshot_root / resolved
        if not path.is_dir():
            return resolved, None, f"repair checkpoint does not exist: {resolved}"
        return resolved, path, ""

    def _verify_checkpoint(self, checkpoint_path: Path) -> tuple[Path | None, str]:
        manifest_path = checkpoint_path / "manifest.json"
        files_root = checkpoint_path / "workspace"
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            return None, f"cannot read repair checkpoint manifest: {type(exc).__name__}: {exc}"
        if not isinstance(manifest, dict) or int(manifest.get("schema_version", 0) or 0) != 1:
            return None, "repair checkpoint manifest is invalid"
        if not files_root.is_dir():
            return None, "repair checkpoint workspace is missing"
        expected = str(manifest.get("workspace_fingerprint", "") or "")
        actual = _repair_workspace_fingerprint(files_root)
        if not expected or actual != expected:
            return None, "repair checkpoint content hash does not match its manifest"
        return files_root, ""

    def _workspace_relative_path(self, raw_path: str) -> tuple[Path | None, str]:
        value = str(raw_path or "").strip()
        candidate = Path(value)
        if not value or candidate.is_absolute():
            return None, f"restore path must stay inside the Rust workspace: {raw_path}"
        resolved = (self.workspace_root / candidate).resolve(strict=False)
        try:
            relative = resolved.relative_to(self.workspace_root)
        except ValueError:
            return None, f"restore path must stay inside the Rust workspace: {raw_path}"
        if any(part in _REPAIR_SNAPSHOT_IGNORED_PARTS for part in relative.parts):
            return None, f"restore path is excluded from repair snapshots: {raw_path}"
        return relative, ""

    def restore(
        self,
        checkpoint: str = "latest_validated",
        *,
        paths: Iterable[str] | None = None,
    ) -> BlackboxRepairToolResult:
        resolved_name, checkpoint_path, error = self._resolve_checkpoint(checkpoint)
        if checkpoint_path is None:
            return self._result(
                status="fail",
                checkpoint=resolved_name,
                message=error,
            )
        files_root, error = self._verify_checkpoint(checkpoint_path)
        if files_root is None:
            return self._result(
                status="fail",
                checkpoint=resolved_name,
                message=error,
            )

        if isinstance(paths, (str, bytes, bytearray)) or isinstance(paths, dict):
            return self._result(
                status="fail",
                checkpoint=resolved_name,
                message="restore paths must be a JSON array of workspace-relative strings",
            )
        try:
            path_values = list(paths or [])
        except TypeError:
            return self._result(
                status="fail",
                checkpoint=resolved_name,
                message="restore paths must be a JSON array of workspace-relative strings",
            )
        if any(not isinstance(value, str) for value in path_values):
            return self._result(
                status="fail",
                checkpoint=resolved_name,
                message="restore paths must be a JSON array of workspace-relative strings",
            )
        requested_paths = list(path_values)
        relative_paths: list[Path] = []
        for raw_path in requested_paths:
            relative, path_error = self._workspace_relative_path(raw_path)
            if relative is None:
                return self._result(
                    status="fail",
                    checkpoint=resolved_name,
                    message=path_error,
                )
            relative_paths.append(relative)

        try:
            if relative_paths:
                for relative in relative_paths:
                    destination = self.workspace_root / relative
                    source = files_root / relative
                    _remove_repair_workspace_path(destination)
                    if source.exists() or source.is_symlink():
                        _copy_repair_workspace_path(source, destination)
                restored_paths = [path.as_posix() for path in relative_paths]
            else:
                self.workspace_root.mkdir(parents=True, exist_ok=True)
                for current in self.workspace_root.iterdir():
                    if current.name in _REPAIR_SNAPSHOT_IGNORED_PARTS:
                        continue
                    _remove_repair_workspace_path(current)
                for source in files_root.iterdir():
                    _copy_repair_workspace_path(
                        source,
                        self.workspace_root / source.name,
                    )
                restored_paths = ["."]
            # Also refresh surviving module roots for partial deletions/restores.
            _refresh_repair_build_inputs(self.workspace_root)
        except OSError as exc:
            return self._result(
                status="fail",
                checkpoint=resolved_name,
                message=f"cannot restore repair checkpoint: {type(exc).__name__}: {exc}",
            )

        return self._result(
            status="pass",
            checkpoint=resolved_name,
            snapshot_path=str(checkpoint_path),
            restored_paths=restored_paths,
            workspace_fingerprint=_repair_workspace_fingerprint(self.workspace_root),
            message="snapshot restored; call ValidateBlackboxRepair again",
        )


class BlackboxRepairRestoreTool:
    """Restore one or more files, or the whole workspace, from a trusted checkpoint."""

    name = "RestoreBlackboxRepairSnapshot"
    description = (
        "Restore the Rust workspace from the immutable baseline or latest "
        "buildable ValidateBlackboxRepair checkpoint. Omit paths to restore "
        "the complete workspace. Always validate again after restoring."
    )
    input_schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "checkpoint": {
                "type": "string",
                "description": (
                    "baseline, latest_validated, or an exact validated-call-NNNN name."
                ),
                "default": "latest_validated",
            },
            "paths": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Workspace-relative files or directories. Omit or use [] "
                    "to restore the complete workspace."
                ),
                "default": [],
            },
        },
    }

    def __init__(
        self,
        snapshot_store: BlackboxRepairSnapshotStore,
        validator: "BlackboxRepairValidationTool",
    ):
        self.snapshot_store = snapshot_store
        self.validator = validator

    def is_read_only(self) -> bool:
        return False

    def to_api_schema(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
        }

    def execute(
        self,
        checkpoint: str = "latest_validated",
        paths: Iterable[str] | None = None,
        **kwargs: Any,
    ) -> BlackboxRepairToolResult:
        del kwargs
        result = self.snapshot_store.restore(checkpoint, paths=paths)
        if result.get("status") == "pass":
            self.validator.invalidate_after_restore()
        return result


class BlackboxRepairValidationTool:
    """Run the locked acceptance plan against the current Rust workspace.

    Every invocation gets a fresh blackbox root, while the locked generated
    oracle assets are copied into that root. Focused calls still validate the
    complete locked plan before running selected cases.
    """

    name = "ValidateBlackboxRepair"
    description = (
        "Run the current locked blackbox acceptance plan against the Rust "
        "workspace. Pass case_names for focused iteration, or omit case_names "
        "for complete final validation. Returns complete diagnostics for every "
        "executed non-pass case. Only a complete pass permits finish."
    )
    input_schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "case_names": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
                "uniqueItems": True,
                "description": (
                    "Optional locked-plan case names for focused validation. "
                    "Omit for complete validation required by finish."
                ),
            },
        },
    }

    def __init__(
        self,
        *,
        locked_plan_path: os.PathLike[str] | str,
        blackbox_root: os.PathLike[str] | str,
        validation_root: os.PathLike[str] | str,
        snapshot_store: BlackboxRepairSnapshotStore | None = None,
    ):
        self.locked_plan_path = Path(locked_plan_path).resolve(strict=False)
        self.blackbox_root = Path(blackbox_root).resolve(strict=False)
        self.validation_root = Path(validation_root).resolve(strict=False)
        self.calls = 0
        self.last_result: dict[str, Any] | None = None
        self.last_full_result: dict[str, Any] | None = None
        self.accepted_workspace_root: Path | None = None
        self.accepted_workspace_fingerprint = ""
        self.snapshot_store = snapshot_store
        self.baseline_snapshot: dict[str, Any] | None = None
        self.latest_snapshot: dict[str, Any] | None = None
        self._restore_requires_validation = False
        self.delivery_validator = None
        self._locked_plan_snapshot, self._locked_plan_error = (
            self._read_locked_plan_file()
        )
        root = (self._locked_plan_snapshot or {}).get("rust_project_root")
        self._initial_manifest = None
        if root and (Path(root) / "Cargo.toml").is_file():
            self._initial_manifest = (Path(root) / "Cargo.toml").read_text(encoding="utf-8")

    def is_read_only(self) -> bool:
        return False

    def to_api_schema(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
        }

    @staticmethod
    def _error(
        *,
        call: int,
        message: str,
        status: str = "incomplete",
        report_path: Path | None = None,
    ) -> "BlackboxRepairToolResult":
        result: dict[str, Any] = {
            "status": status,
            "semantic_status": "incomplete" if status == "incomplete" else "fail",
            "stage": "repair_validation",
            "call": call,
            "message": str(message or ""),
            "non_pass_cases": [],
            "passed_cases": [],
        }
        if report_path is not None:
            result["report_path"] = str(report_path)
        return BlackboxRepairToolResult(result)

    def _read_locked_plan_file(self) -> tuple[dict[str, Any] | None, str]:
        try:
            raw = json.loads(self.locked_plan_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            return None, f"cannot read locked acceptance plan: {type(exc).__name__}: {exc}"
        if not isinstance(raw, dict):
            return None, "locked acceptance plan must be a JSON object"
        return normalize_acceptance_plan(raw), ""

    def _load_locked_plan(self) -> tuple[dict[str, Any] | None, str]:
        if self._locked_plan_snapshot is None:
            return None, self._locked_plan_error
        return copy.deepcopy(self._locked_plan_snapshot), ""

    @staticmethod
    def _workspace_fingerprint(workspace_root: Path) -> str:
        return _repair_workspace_fingerprint(workspace_root)

    def invalidate_after_restore(self) -> None:
        self.accepted_workspace_root = None
        self.accepted_workspace_fingerprint = ""
        self._restore_requires_validation = True

    def _remember_result(
        self,
        result: "BlackboxRepairToolResult",
        *,
        scope: str,
    ) -> "BlackboxRepairToolResult":
        self.last_result = result
        if scope == "full":
            self.last_full_result = result
            if result.get("status") != "pass":
                self.accepted_workspace_root = None
                self.accepted_workspace_fingerprint = ""
        return result

    def finish_validation_error(self) -> str:
        if self._restore_requires_validation:
            return (
                "A repair snapshot was restored; validate the restored workspace "
                "again with a full ValidateBlackboxRepair call before finishing."
            )
        if not isinstance(self.last_result, dict):
            return "ValidateBlackboxRepair has not been called."
        result = self.last_full_result
        if not isinstance(result, dict):
            return (
                "focused ValidateBlackboxRepair calls cannot permit finish; "
                "run full validation without case_names."
            )
        status = str(result.get("status", "") or "")
        if status != "pass":
            return (
                "latest full ValidateBlackboxRepair result is "
                f"{status or 'unknown'}; continue repairing and validate again. "
                f"Report: {result.get('report_path', '')}"
            )
        if self.accepted_workspace_root is None or not self.accepted_workspace_fingerprint:
            return "accepted repair validation is missing its workspace fingerprint."
        current = self._workspace_fingerprint(self.accepted_workspace_root)
        if current != self.accepted_workspace_fingerprint:
            self.accepted_workspace_fingerprint = ""
            return (
                "Rust workspace changed after the last passing "
                "ValidateBlackboxRepair call; validate the final files again."
            )
        return ""

    @staticmethod
    def _report_payload(
        report: dict[str, Any],
        *,
        call: int,
        report_path: Path,
    ) -> "BlackboxRepairToolResult":
        cases = report.get("cases") if isinstance(report.get("cases"), list) else []
        non_pass = [
            copy.deepcopy(case)
            for case in cases
            if isinstance(case, dict) and str(case.get("status", "") or "") != "pass"
        ]
        passed = [
            str(case.get("name", "") or "")
            for case in cases
            if isinstance(case, dict) and str(case.get("status", "") or "") == "pass"
        ]
        result = {
            "status": str(report.get("status", "") or "incomplete"),
            "semantic_status": str(
                report.get("semantic_status", "") or "incomplete"
            ),
            "stage": "repair_validation",
            "call": call,
            "message": str(report.get("message", "") or ""),
            "report_path": str(report_path),
            "build": copy.deepcopy(report.get("build")),
            "oracle_build": copy.deepcopy(report.get("oracle_build")),
            "warnings": copy.deepcopy(report.get("warnings") or []),
            "non_pass_cases": non_pass,
            "passed_cases": passed,
        }
        if not non_pass and result["status"] != "pass":
            result["report_diagnostics"] = copy.deepcopy(report)
        return BlackboxRepairToolResult(result)

    def execute(self, **kwargs) -> "BlackboxRepairToolResult":
        self.calls += 1
        call = self.calls

        plan, plan_error = self._load_locked_plan()
        requested_case_names = kwargs.get("case_names")
        scope = "full" if requested_case_names is None else "cases"
        if plan is None:
            result = self._error(call=call, message=plan_error)
            result["scope"] = scope
            result["finish_eligible"] = False
            return self._remember_result(result, scope=scope)

        all_case_names = [
            str(case.get("name", "") or "")
            for case in plan.get("cases", [])
            if isinstance(case, dict)
        ]
        if requested_case_names is not None and (
            not isinstance(requested_case_names, list)
            or not requested_case_names
            or any(not isinstance(name, str) for name in requested_case_names)
        ):
            result = self._error(
                call=call,
                message="case_names must be a non-empty array of strings",
            )
            result["scope"] = scope
            result["finish_eligible"] = False
            return self._remember_result(result, scope=scope)
        selected_case_names = (
            list(all_case_names)
            if requested_case_names is None
            else list(requested_case_names)
        )
        if len(selected_case_names) != len(set(selected_case_names)):
            result = self._error(
                call=call,
                message="case_names must not contain duplicates",
            )
            result["scope"] = scope
            result["selected_case_names"] = selected_case_names
            result["finish_eligible"] = False
            return self._remember_result(result, scope=scope)
        unknown_names = [
            name for name in selected_case_names if name not in all_case_names
        ]
        if unknown_names:
            result = self._error(
                call=call,
                message="unknown case name(s): " + ", ".join(unknown_names),
            )
            result["scope"] = scope
            result["selected_case_names"] = selected_case_names
            result["finish_eligible"] = False
            return self._remember_result(result, scope=scope)

        call_root = self.validation_root / f"call-{call:04d}"
        try:
            call_root.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            result = self._error(
                call=call,
                message=f"repair validation directory already exists: {call_root}",
            )
            result["scope"] = scope
            result["selected_case_names"] = selected_case_names
            result["finish_eligible"] = False
            return self._remember_result(result, scope=scope)
        except OSError as exc:
            result = self._error(
                call=call,
                message=f"cannot create repair validation directory: {type(exc).__name__}: {exc}",
            )
            result["scope"] = scope
            result["selected_case_names"] = selected_case_names
            result["finish_eligible"] = False
            return self._remember_result(result, scope=scope)

        asset_result = materialize_generated_oracle_assets(
            plan,
            source_blackbox_root=self.blackbox_root,
            destination_blackbox_root=call_root,
        )
        if not asset_result.ok:
            result = self._error(
                call=call,
                message=f"locked generated oracle assets are invalid: {asset_result.message}",
            )
            result["validation_root"] = str(call_root)
            result["scope"] = scope
            result["selected_case_names"] = selected_case_names
            result["finish_eligible"] = False
            return self._remember_result(result, scope=scope)

        workspace = Path(str(plan.get("rust_project_root", "") or ""))
        if self._initial_manifest is not None:
            try:
                manifest = CargoManifestPolicy.validate_edit(
                    self._initial_manifest,
                    (workspace / "Cargo.toml").read_text(encoding="utf-8"),
                )
                if not manifest.ok:
                    raise ValueError(manifest.message)
            except (OSError, ValueError) as exc:
                result = self._error(call=call, message=str(exc))
                result.update(scope=scope, finish_eligible=False)
                return self._remember_result(result, scope=scope)
        if scope == "full" and workspace.is_dir() and plan.get("rust_project_root"):
            try:
                _refresh_repair_build_inputs(workspace)
            except OSError as exc:
                result = self._error(call=call, message=f"cannot refresh build inputs: {exc}")
                result.update(scope=scope, finish_eligible=False)
                return self._remember_result(result, scope=scope)
        report = run_acceptance_plan(
            plan,
            blackbox_root=call_root,
            case_names=selected_case_names if scope == "cases" else None,
        )
        if scope == "full" and report.get("status") == "pass" and self.delivery_validator:
            try:
                delivery = self.delivery_validator(plan, call_root)
            except Exception as exc:
                delivery = {"status": "incomplete", "semantic_status": "incomplete",
                            "message": f"delivery roundtrip failed: {type(exc).__name__}: {exc}"}
            report["delivery_roundtrip"] = delivery
            if delivery.get("status") != "pass":
                report["status"] = delivery.get("status", "incomplete")
                report["semantic_status"] = delivery.get("semantic_status", "incomplete")
                report["message"] = "delivery roundtrip: " + str(delivery.get("message", "failed"))
        report_path = call_root / "blackbox_report.json"
        try:
            _atomic_write_json(report_path, report)
        except OSError as exc:
            result = self._error(
                call=call,
                message=f"cannot write repair validation report: {type(exc).__name__}: {exc}",
                report_path=report_path,
            )
            result["scope"] = scope
            result["selected_case_names"] = selected_case_names
            result["finish_eligible"] = False
            return self._remember_result(result, scope=scope)
        result = self._report_payload(report, call=call, report_path=report_path)
        if "delivery_roundtrip" in report:
            result["delivery_roundtrip"] = copy.deepcopy(report["delivery_roundtrip"])
        result["validation_root"] = str(call_root)
        result["scope"] = scope
        result["selected_case_names"] = selected_case_names
        result["finish_eligible"] = (
            scope == "full" and result.get("status") == "pass"
        )
        if (
            self.snapshot_store is not None
            and str((report.get("build") or {}).get("status", "") or "") == "pass"
        ):
            snapshot = self.snapshot_store.capture(f"validated-call-{call:04d}")
            result["repair_snapshot"] = snapshot
            if snapshot.get("status") == "pass":
                self.latest_snapshot = copy.deepcopy(snapshot)
            else:
                result["warnings"].append(
                    "could not save buildable repair checkpoint: "
                    + str(snapshot.get("message", "") or "")
                )
        if scope == "full":
            self._restore_requires_validation = False
        self._remember_result(result, scope=scope)
        if scope == "full" and result.get("status") == "pass":
            if self.snapshot_store is not None:
                workspace_root = self.snapshot_store.workspace_root
            else:
                workspace_root = Path(
                    str(plan.get("rust_project_root", "") or "")
                ).resolve(strict=False)
            self.accepted_workspace_root = workspace_root
            self.accepted_workspace_fingerprint = self._workspace_fingerprint(
                workspace_root
            )
        elif result.get("status") != "pass":
            self.accepted_workspace_root = None
            self.accepted_workspace_fingerprint = ""
        return result


class BlackboxRepairFinishGate:
    """Decorate CC-MINI's finish tool with repair acceptance enforcement."""

    def __init__(
        self,
        delegate: Any | None,
        validator: BlackboxRepairValidationTool,
        *,
        plan_candidate_path: os.PathLike[str] | str | None = None,
    ):
        self._delegate = delegate
        self._validator = validator
        self._plan_candidate_path = (
            Path(plan_candidate_path).resolve(strict=False)
            if plan_candidate_path is not None
            else None
        )
        self.name = "finish"
        self.description = (
            str(getattr(delegate, "description", "") or "")
            + " A full ValidateBlackboxRepair call without case_names must pass "
            "on the final workspace first, unless a complete plan candidate is "
            "submitted for outer pipeline validation."
        )
        self.input_schema = getattr(
            delegate,
            "input_schema",
            {
                "type": "object",
                "properties": {
                    "final_answer": {
                        "type": "string",
                        "description": "Final repair result.",
                    }
                },
                "required": ["final_answer"],
            },
        )

    def is_read_only(self) -> bool:
        method = getattr(self._delegate, "is_read_only", None)
        return bool(method()) if callable(method) else False

    def to_api_schema(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
        }

    def execute(self, **kwargs):
        if self._delegate is None:
            return BlackboxRepairToolResult(
                {
                    "status": "pass",
                    "message": str(kwargs.get("final_answer", "") or ""),
                }
            )
        return self._delegate.execute(**kwargs)

    def validate_finish(self, final_answer: str):
        delegate_gate = getattr(self._delegate, "validate_finish", None)
        if callable(delegate_gate):
            delegate_result = delegate_gate(final_answer)
            if getattr(delegate_result, "is_error", False):
                return delegate_result
        if self._plan_candidate_path is not None and self._plan_candidate_path.exists():
            try:
                candidate = json.loads(
                    self._plan_candidate_path.read_text(encoding="utf-8")
                )
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                return BlackboxRepairToolResult(
                    {
                        "status": "fail",
                        "semantic_status": "incomplete",
                        "stage": "finish_gate",
                        "message": (
                            "plan candidate cannot be handed to the outer validator: "
                            f"{type(exc).__name__}: {exc}"
                        ),
                    }
                )
            if not isinstance(candidate, dict):
                return BlackboxRepairToolResult(
                    {
                        "status": "fail",
                        "semantic_status": "incomplete",
                        "stage": "finish_gate",
                        "message": "plan candidate must be a JSON object",
                    }
                )
            return None
        error = self._validator.finish_validation_error()
        if not error:
            return None
        return BlackboxRepairToolResult(
            {
                "status": "fail",
                "semantic_status": "incomplete",
                "stage": "finish_gate",
                "message": error,
                "last_validation": copy.deepcopy(self._validator.last_result),
            }
        )


def register_blackbox_repair_validation_tool(
    agent: Any,
    *,
    locked_plan_path: os.PathLike[str] | str,
    blackbox_root: os.PathLike[str] | str,
    validation_root: os.PathLike[str] | str,
    workspace_root: os.PathLike[str] | str,
    snapshot_root: os.PathLike[str] | str,
    plan_candidate_path: os.PathLike[str] | str | None = None,
) -> BlackboxRepairValidationTool:
    """Register the real runner and finish gate on one repair agent session."""
    register_tools = getattr(agent, "register_tools", None)
    if not callable(register_tools):
        raise TypeError("CC-MINI repair agent does not support tool registration")
    snapshot_store = BlackboxRepairSnapshotStore(
        workspace_root=workspace_root,
        snapshot_root=snapshot_root,
    )
    baseline_snapshot = snapshot_store.capture("baseline")
    validator = BlackboxRepairValidationTool(
        locked_plan_path=locked_plan_path,
        blackbox_root=blackbox_root,
        validation_root=validation_root,
        snapshot_store=snapshot_store,
    )
    validator.baseline_snapshot = baseline_snapshot
    restore = BlackboxRepairRestoreTool(snapshot_store, validator)
    tools = getattr(agent, "tools", {}) or {}
    finish = tools.get("finish") if isinstance(tools, dict) else None
    registrations: list[Any] = [validator, restore]
    registrations.append(
        BlackboxRepairFinishGate(
            finish,
            validator,
            plan_candidate_path=plan_candidate_path,
        )
    )
    register_tools(registrations)
    return validator


def _generate_plan_with_cc_mini_session(
    agent,
    *,
    project_root: os.PathLike[str] | str,
    source_root: os.PathLike[str] | str,
    rust_project_root: os.PathLike[str] | str,
    candidate_scripts: Iterable[os.PathLike[str] | str],
    output_plan_path: os.PathLike[str] | str | None = None,
    discovery_root: os.PathLike[str] | str | None = None,
    max_validation_calls: int = 5,
    allow_weak_oracle_pass: bool = False,
    project_discovery: dict[str, Any] | None = None,
    capability_profiles: Iterable[str] = (),
) -> Tuple[dict[str, Any] | None, str]:
    """Run one CC-MINI planning session with in-session plan validation."""
    candidate_scripts = [
        Path(path).resolve(strict=False) for path in candidate_scripts
    ]
    plan_file = Path(output_plan_path).resolve(strict=False) if output_plan_path else None
    validation_root = (
        plan_file.parent
        if plan_file is not None
        else Path(rust_project_root).resolve(strict=False).parent / "blackbox"
    )
    validation_root.mkdir(parents=True, exist_ok=True)
    promoted_discovery_manifest = _prepare_discovery_harness_seeds(
        project_discovery,
        validation_root=validation_root,
        discovery_root=discovery_root,
    )
    candidate_path = validation_root / "plan_candidate.json"
    try:
        candidate_path.unlink(missing_ok=True)
    except OSError:
        pass

    validator = BlackboxPlanValidationTool(
        validation_root=validation_root,
        discovery_root=discovery_root,
        project_root=project_root,
        source_root=source_root,
        rust_project_root=rust_project_root,
        candidate_scripts=candidate_scripts,
        allow_weak_oracle_pass=allow_weak_oracle_pass,
        project_discovery=project_discovery,
        capability_profiles=capability_profiles,
        max_calls=max_validation_calls,
        promoted_discovery_manifest=promoted_discovery_manifest,
    )
    register_tools = getattr(agent, "register_tools", None)
    if not callable(register_tools):
        return None, "CC-MINI agent does not support in-session validation tools"
    register_tools([validator])
    restrict_tools = getattr(agent, "restrict_to_workspace_for_planning", None)
    if callable(restrict_tools):
        restrict_tools(str(validation_root))

    attempt_root = validation_root / "plan_attempts"
    attempt_root.mkdir(parents=True, exist_ok=True)
    task = _build_plan_prompt(
        project_root=Path(project_root).resolve(strict=False),
        source_root=Path(source_root).resolve(strict=False),
        rust_project_root=Path(rust_project_root).resolve(strict=False),
        scripts=candidate_scripts,
        output_plan_path=candidate_path,
        project_discovery=project_discovery,
        generated_asset_root=validation_root / "generated_oracles",
        capability_profiles=capability_profiles,
    )
    task += (
        "\n\n会话内迭代要求：\n"
        f"1. 将完整候选 plan 写入 {candidate_path}，不要只返回片段或 patch。\n"
        "2. 写完后必须调用 ValidateBlackboxPlan(mode=cases, case_names=[...]) "
        "定位失败 case；根据工具返回的结构化 message、location、action 修改同一个候选文件或 agent 自建的 generated_oracles；"
        "不得修改 pipeline-owned generated_oracles/discovery_verified。\n"
        f"3. 本会话最多调用 ValidateBlackboxPlan {validator.max_calls} 次；不要调用第 "
        f"{validator.max_calls + 1} 次；最后一个有效验证槽位专用于 mode=full，"
        "不得用 mode=cases 消耗。\n"
        "4. 修复完成后必须调用一次 ValidateBlackboxPlan(mode=full)，且必须省略 case_names。"
        "只有 full 返回 status=accepted 才能结束会话。\n"
        "5. mode=cases 只做结构校验和原 C 重放；最终 mode=full 还会由 pipeline 构建并执行 Rust case。"
        "不要自行执行 Bash、Rust、cargo 或子 Agent，应根据 full 返回的 Rust 失败详情修改 plan；"
        "Rust 实现问题由后续 blackbox repair 阶段处理。"
        "最终回复只需说明候选路径和 full 验收结果。\n"
    )
    criteria = [
        "必须在同一个会话内写入完整 plan_candidate.json，并通过 ValidateBlackboxPlan 的 full 验收。",
        "每次失败都要优先根据 ValidateBlackboxPlan 返回的具体 case、location、code 和 action 修复，不要重新生成无关的完整 plan。",
        "文件产物 case 必须用 semantic_subject=artifact 和内容级 pass rule；验证器不读取 prose 来推断语义。",
        "不得删除已有功能 case、降低 pass rule 强度或把 Rust 输出当作 expected。",
        "最终 pass/fail 仍由外层 pipeline 的独立复验确定。",
    ]
    result = agent.run_task(task, acceptance_criteria=criteria)

    response = str((result or {}).get("final_response", "") or "")
    response_plan = extract_acceptance_plan_json(response)
    if not candidate_path.is_file() and response_plan is not None:
        _atomic_write_json(candidate_path, response_plan)
    full_result = validator.last_result
    agent_error = str((result or {}).get("error", "") or "")
    agent_interrupted = bool(agent_error) or not response.strip()
    full_accepted = (
        isinstance(full_result, dict)
        and full_result.get("status") == "accepted"
        and full_result.get("stage") == "full_validation"
    )
    if (
        agent_interrupted
        and candidate_path.is_file()
        and not full_accepted
        and validator.calls < validator.max_calls
    ):
        # The agent may have completed the durable artifact before its provider
        # failed to return a final response. Recover only through the same full
        # validator and within the original call budget.
        full_result = validator.execute(plan_path=str(candidate_path), mode="full")
    if not isinstance(full_result, dict) or full_result.get("status") != "accepted" or (
        full_result.get("stage") != "full_validation"
    ):
        message = "CC-MINI did not complete an accepted full plan validation"
        if isinstance(full_result, dict):
            message += ": " + json.dumps(full_result, ensure_ascii=False)
        elif (result or {}).get("error"):
            message += ": " + str((result or {}).get("error"))
        return None, message
    candidate, candidate_error = _read_acceptance_plan_file(candidate_path)
    if candidate is None:
        return None, candidate_error or "accepted candidate plan is missing"
    accepted_hash = str(full_result.get("candidate_sha256", "") or "")
    try:
        actual_hash = BlackboxPlanValidationTool._file_sha256(candidate_path)
    except OSError as exc:
        return None, f"cannot hash accepted candidate plan: {exc}"
    if not accepted_hash or accepted_hash != actual_hash:
        return None, "candidate plan changed after full validation; rerun validation on the final file"
    expected_assets = full_result.get("generated_oracle_assets")
    try:
        actual_assets = snapshot_generated_oracle_assets(
            validation_root,
            plan=validator.last_plan or candidate,
        )
    except (OSError, ValueError) as exc:
        return None, f"cannot snapshot generated oracle assets after validation: {exc}"
    if expected_assets != actual_assets:
        return None, "generated oracle assets changed after full validation; rerun validation on the final files"

    plan = copy.deepcopy(validator.last_plan)
    if not isinstance(plan, dict):
        plan = materialize_generated_plan(
            candidate,
            project_root=project_root,
            source_root=source_root,
            rust_project_root=rust_project_root,
            allow_weak_oracle_pass=allow_weak_oracle_pass,
            project_discovery=project_discovery,
            capability_profiles=capability_profiles,
        )
    return plan, ""


def generate_plan_with_cc_mini(
    agent,
    *,
    project_root: os.PathLike[str] | str,
    source_root: os.PathLike[str] | str,
    rust_project_root: os.PathLike[str] | str,
    candidate_scripts: Iterable[os.PathLike[str] | str],
    output_plan_path: os.PathLike[str] | str | None = None,
    discovery_root: os.PathLike[str] | str | None = None,
    max_validation_attempts: int = 3,
    max_oracle_repair_attempts: int = 3,
    max_validation_calls: int | None = None,
    allow_weak_oracle_pass: bool = False,
    project_discovery: dict[str, Any] | None = None,
    capability_profiles: Iterable[str] = (),
) -> Tuple[dict[str, Any] | None, str]:
    """Generate a plan, preferring one session with in-session validation.

    The compatibility path is retained for lightweight test doubles and
    external adapters that predate register_tools(). The production CC-MINI
    adapter implements register_tools(), so it uses the session path.
    """
    if isinstance(project_discovery, dict):
        # Agent planning must not treat C build outputs as Rust runtime inputs.
        project_discovery = _strip_discovery_build_artifact_assets(project_discovery)
        discovery_contract_error = validate_required_point_executable_variants(
            project_discovery
        )
        if discovery_contract_error:
            return (
                None,
                "project discovery acceptance contract is unsatisfiable: "
                + discovery_contract_error,
            )
    if callable(getattr(agent, "register_tools", None)):
        return _generate_plan_with_cc_mini_session(
            agent,
            project_root=project_root,
            source_root=source_root,
            rust_project_root=rust_project_root,
            candidate_scripts=candidate_scripts,
            output_plan_path=output_plan_path,
            discovery_root=discovery_root,
            max_validation_calls=(
                max(1, int(max_validation_calls))
                if max_validation_calls is not None
                else 5
            ),
            allow_weak_oracle_pass=allow_weak_oracle_pass,
            project_discovery=project_discovery,
            capability_profiles=capability_profiles,
        )
    return _generate_plan_with_cc_mini_legacy(
        agent,
        project_root=project_root,
        source_root=source_root,
        rust_project_root=rust_project_root,
        candidate_scripts=candidate_scripts,
        output_plan_path=output_plan_path,
        discovery_root=discovery_root,
        max_validation_attempts=max_validation_attempts,
        max_oracle_repair_attempts=max_oracle_repair_attempts,
        allow_weak_oracle_pass=allow_weak_oracle_pass,
        project_discovery=project_discovery,
        capability_profiles=capability_profiles,
    )


def _generate_plan_with_cc_mini_legacy(
    agent,
    *,
    project_root: os.PathLike[str] | str,
    source_root: os.PathLike[str] | str,
    rust_project_root: os.PathLike[str] | str,
    candidate_scripts: Iterable[os.PathLike[str] | str],
    output_plan_path: os.PathLike[str] | str | None = None,
    discovery_root: os.PathLike[str] | str | None = None,
    max_validation_attempts: int = 3,
    max_oracle_repair_attempts: int = 3,
    allow_weak_oracle_pass: bool = False,
    project_discovery: dict[str, Any] | None = None,
    capability_profiles: Iterable[str] = (),
) -> Tuple[dict[str, Any] | None, str]:
    """Ask CC-MINI to choose and emit a locked-plan-compatible JSON object."""
    scripts = [Path(path).resolve(strict=False) for path in candidate_scripts]
    if agent is None:
        return None, "CC-MINI agent is unavailable"
    plan_file = Path(output_plan_path).resolve(strict=False) if output_plan_path else None
    attempt_root = plan_file.parent / "plan_attempts" if plan_file is not None else None
    next_attempt_number = _next_plan_attempt_number(attempt_root)
    acceptance_criteria = [
        "必须只返回一个 JSON object，不要返回 Markdown 解释。",
        "JSON 必须可以被 Python json.loads 解析。",
        "JSON 必须符合提示中完整的 acceptance_plan_candidate JSON Schema；required 为必填，未列入 required 的 properties 为可选，禁止未声明字段。",
        "必须在 JSON 中包含 plan_analysis.oracle_suitability，说明候选脚本 oracle 是否适合 C->Rust 功能语义验收。",
        "必须在 JSON 中包含 plan_analysis.coverage_assessment，判断候选/复用用例是否完整覆盖系统集成测试功能；覆盖不足时必须补充稳定的 integration blackbox cases。",
        "artifact pass rule 必须在同一个 case 的 command 中运行 {rust_binary} 并产生待比较 artifact，不能依赖前一个 case 的产物。",
        "如果 case 的可观察结果是文件产物，必须显式填写 semantic_subject=artifact；验证器不会根据 name、command 或 oracle_rationale 猜测产物语义。",
        "普通程序参数必须放在 case.args 字符串数组中；尤其是括号、星号、空格、引号等 shell 敏感输入。runner 会使用 shell=False 原样传参。",
        "文本输出/文本产物的 grep + returncode 检查不是推荐表达；应改用 stdout_contains_all 或 artifact_contains_all，把必须包含的功能语义片段显式写入 pass rule。",
        "复杂验收逻辑可以使用标准化 script oracle，但脚本必须输出 assertion report JSON，且 report 中必须包含内容级 assertions，不能只依赖脚本 returncode。",
        "只有逐字节或有明确规范化规则的 expected 比较才能声称完整内容一致；仅检查 title、标签、magic、大小或非空不得命名为完整性/roundtrip 等价。",
        "产物文件的 returncode/header/magic/existence/size-only 检查不是充分功能 oracle；必须使用 artifact_contains_all、artifact_bytes_tolerance、artifact_properties 或标准化 script oracle 做 content-level 检查。",
        "如果使用工具写 plan 文件，必须写到指定 output_plan_path；finish/final_response 仍应返回同一个 JSON object。",
        "pass/fail 必须由 runner 后续执行命令和确定性 pass rule 判断，不允许写 LLM fuzzy equivalence。",
    ]
    if project_discovery:
        acceptance_criteria = [
            item
            for item in acceptance_criteria
            if "plan_analysis.oracle_suitability" not in item
            and "plan_analysis.coverage_assessment" not in item
        ]
        acceptance_criteria.extend(
            [
                "每个 case 必须使用 covers 列出其覆盖的 discovery test point id。",
                "pipeline 会从 verified discovery 和 case.covers 自动生成 coverage_assessment 与 test_point_coverage；候选不要重复填写。",
                "semantic_subject 是结构化可观察对象；不要在说明文字中暗示 artifact、header 或 magic 来代替字段。",
                "原 C 未重放验证的 test point（包括 recommended）只能作为信息，不得出现在 case.covers 中。",
                "直接执行 Rust 或通过 harness/wrapper 读取 BLACKBOX_RUST_BINARY 启动 Rust 的 case 必须填写 run_target_id；直接 case 的实际参数写 case.args，harness/wrapper 单次调用写 case.rust_args，多次调用写 case.rust_arg_sets。每组参数都会先对原 C 回放，启动器会拒绝未声明参数。仅静态检查产物且不启动程序的辅助 case 使用 BLACKBOX_RUST_ARTIFACT，并省略 run_target_id、capability_profile 和 interaction_contract。不得虚构 CLI 参数、环境变量、配置文件或测试钩子。",
                "service/long_running case 只需填写 run_target_id；pipeline 会从 discovery 注入 network_namespace 和 interaction_contract。生成 harness 时不得增加原 C 重放中不存在的输入事件。",
                "需要输入文件、目录或配置的 case 必须使用 case.fixtures 显式准备，格式为 [{\"source\":\"{project_root}/相对路径\",\"destination\":\"work_dir 内相对路径\"}]；required_asset 是相对 run_target.cwd 的运行时路径，必须与 fixture.destination 精确对应，source 只表示内容来源。验证缺失资源的负向用例则把 required_asset 显式列入 omit_required_assets。",
                "不得写入原 project/source；新生成的 harness/oracle 只能写入提示中指定的 generated_asset_root。",
                "plan 阶段禁止使用 Bash、run_command、run_rust_debug_script 或子 Agent；Read/Glob/Grep/Write/Edit 只能访问 blackbox planning workspace。",
            ]
        )
    validation_root = plan_file.parent if plan_file is not None else Path(rust_project_root).resolve(strict=False).parent / "blackbox"
    generated_asset_root = validation_root / "generated_oracles"
    generated_asset_root.mkdir(parents=True, exist_ok=True)
    promoted_discovery_manifest = _prepare_discovery_harness_seeds(
        project_discovery,
        validation_root=validation_root,
        discovery_root=discovery_root,
    )
    if project_discovery:
        restrict_tools = getattr(agent, "restrict_to_workspace_for_planning", None)
        if callable(restrict_tools):
            restrict_tools(str(validation_root))
    schema_attempt_limit = max(1, int(max_validation_attempts))
    oracle_attempt_limit = max(1, int(max_oracle_repair_attempts))
    schema_failures = 0
    oracle_failures = 0
    total_attempts = 0
    repair_error = ""
    previous_response = ""
    previous_candidate: dict[str, Any] | None = None

    while schema_failures < schema_attempt_limit and oracle_failures < oracle_attempt_limit:
        total_attempts += 1
        attempt_number = next_attempt_number + total_attempts - 1
        attempt_file = attempt_root / f"attempt-{attempt_number:04d}.json" if attempt_root is not None else None
        prompt = _build_plan_prompt(
            project_root=Path(project_root).resolve(strict=False),
            source_root=Path(source_root).resolve(strict=False),
            rust_project_root=Path(rust_project_root).resolve(strict=False),
            scripts=scripts,
            output_plan_path=attempt_file,
            project_discovery=project_discovery,
            generated_asset_root=generated_asset_root,
            capability_profiles=capability_profiles,
        )
        task = prompt
        if repair_error:
            previous_json = (
                json.dumps(previous_candidate, ensure_ascii=False, indent=2)
                if previous_candidate is not None
                else previous_response
            )
            task += (
                "\n\n上一份 plan/oracle 未通过确定性校验。修复 plan 或 agent 自建且尚未锁定的 generated_oracles；"
                "不得修改 pipeline-owned generated_oracles/discovery_verified，也不要读取或运行 Rust 输出。\n"
                f"校验错误：{repair_error}\n"
                f"上一份 JSON：\n{previous_json}\n"
            )
        result = agent.run_task(task, acceptance_criteria=acceptance_criteria)
        agent_error = str((result or {}).get("error", "") or "")
        purity_error = (
            _plan_agent_purity_error(
                result,
                rust_project_root=Path(rust_project_root),
                agent_workspace=validation_root,
            )
            if project_discovery
            else ""
        )
        response = str((result or {}).get("final_response", "") or "")
        previous_response = response
        response_plan = extract_acceptance_plan_json(response)
        file_plan, file_error = _read_acceptance_plan_file(attempt_file)
        if attempt_file is not None and response:
            _atomic_write_text(attempt_file.with_suffix(".response.txt"), response)
        if attempt_file is not None and file_plan is None and response_plan is not None:
            _atomic_write_json(attempt_file, response_plan)
            file_plan = copy.deepcopy(response_plan)
            file_error = ""
        if file_plan is not None:
            candidates = [file_plan]
        elif response_plan is not None:
            candidates = [response_plan]
        else:
            candidates = []

        errors = []
        oracle_validation_failed = False
        repair_candidate = candidates[0] if candidates else None
        if purity_error:
            errors.append(purity_error)
        for candidate in [] if purity_error else candidates:
            candidate = _complete_generated_plan_analysis(
                candidate,
                project_discovery=project_discovery,
                candidate_scripts_count=len(scripts),
            )
            pass_type_error = _unsupported_candidate_pass_type(candidate)
            if pass_type_error:
                errors.append(pass_type_error)
                continue
            schema_errors = validate_blackbox_schema(
                candidate,
                "acceptance_plan_candidate",
            )
            if schema_errors:
                errors.append(
                    "acceptance plan candidate schema validation failed: "
                    + "; ".join(schema_errors)
                )
                continue
            analysis_error = _validate_generated_plan_analysis(candidate)
            if analysis_error:
                errors.append(analysis_error)
                continue
            asset_error = (
                _validate_generated_plan_assets(
                    candidate,
                    project_root=Path(project_root),
                    source_root=Path(source_root),
                    blackbox_root=validation_root,
                    allowed_original_scripts=scripts,
                )
                if project_discovery
                else ""
            )
            if asset_error:
                errors.append(asset_error)
                continue
            promoted_errors = _validate_promoted_discovery_assets(
                validation_root,
                manifest=promoted_discovery_manifest,
            )
            if promoted_errors:
                errors.extend(message for _, message in promoted_errors)
                continue
            repair_candidate = candidate
            materialized_candidate = _apply_promoted_harness_execution_contract(
                candidate,
                validation_root=validation_root,
                manifest=promoted_discovery_manifest,
            )
            plan = materialize_generated_plan(
                materialized_candidate,
                project_root=project_root,
                source_root=source_root,
                rust_project_root=rust_project_root,
                allow_weak_oracle_pass=allow_weak_oracle_pass,
                project_discovery=project_discovery,
                capability_profiles=capability_profiles,
            )
            validation = validate_acceptance_plan(plan, blackbox_root=validation_root)
            if not validation.ok:
                errors.append(validation.message)
                continue
            repair_candidate = candidate
            c_replay_error = (
                _replay_generated_plan_against_discovered_c(
                    plan,
                    project_discovery=project_discovery,
                    validation_root=validation_root,
                    discovery_root=discovery_root,
                )
                if project_discovery
                else ""
            )
            if c_replay_error:
                oracle_validation_failed = True
                errors.append(c_replay_error)
                continue
            plan = _promote_original_c_replay_trust(plan)
            if (plan.get("oracle") or {}).get("kind") == "generated_c_baseline":
                certified_plan, certification = certify_generated_oracle(
                    plan,
                    oracle_root=validation_root / "oracle",
                )
                if certification.get("status") != "validated":
                    oracle_validation_failed = True
                    certification_detail = json.dumps(certification, ensure_ascii=False)
                    if len(certification_detail) > 6000:
                        certification_detail = certification_detail[:6000] + "...(truncated)"
                    errors.append(
                        "generated C oracle validation failed: "
                        f"status={certification.get('status')} stable={certification.get('stable')} "
                        f"details={certification_detail}"
                    )
                    continue
                _write_attempt_validation(attempt_root, attempt_number, status="accepted", errors=[])
                return certified_plan, ""
            _write_attempt_validation(attempt_root, attempt_number, status="accepted", errors=[])
            return plan, ""

        if not candidates:
            errors.append(agent_error or "CC-MINI did not return a parseable JSON plan")
            if file_error:
                errors.append(file_error)
        repair_error = "; ".join(dict.fromkeys(error for error in errors if error))
        previous_candidate = copy.deepcopy(repair_candidate) if repair_candidate is not None else None
        _write_attempt_validation(
            attempt_root,
            attempt_number,
            status="rejected",
            errors=list(dict.fromkeys(error for error in errors if error)),
        )
        if oracle_validation_failed:
            oracle_failures += 1
        else:
            schema_failures += 1

    return None, (
        f"acceptance plan validation failed after {total_attempts} attempts "
        f"(schema_failures={schema_failures}/{schema_attempt_limit}, "
        f"oracle_failures={oracle_failures}/{oracle_attempt_limit}): {repair_error}"
    )


def _discovery_replay_roots(
    validation_root: Path,
    discovery_root: os.PathLike[str] | str | None = None,
) -> list[Path]:
    discovery_root = (
        Path(discovery_root).resolve(strict=False)
        if discovery_root is not None
        else validation_root / "discovery"
    )
    roots = sorted(
        (path for path in discovery_root.glob("replay-*") if path.is_dir()),
        key=lambda path: path.name,
        reverse=True,
    )
    plan_replay = discovery_root / "plan-replay"
    workspace = discovery_root / "workspace"
    for path in (plan_replay, workspace):
        if path.is_dir() and path not in roots:
            roots.append(path)
    return roots


def _resolve_discovered_c_targets(
    target_ids: set[str],
    target_map: dict[str, dict[str, Any]],
    roots: Iterable[Path],
    project_discovery: dict[str, Any] | None = None,
) -> tuple[dict[str, tuple[Path, Path]], list[str]]:
    resolved: dict[str, tuple[Path, Path]] = {}
    unresolved = []
    replay_roots = list(roots)
    for target_id in sorted(target_ids):
        target = target_map.get(target_id) or {}
        argv = target.get("argv") or []
        if not argv:
            unresolved.append(target_id)
            continue
        raw_executable = Path(str(argv[0]))
        cwd = Path(str(target.get("cwd", ".") or "."))
        candidates: list[tuple[Path, Path]] = []
        if raw_executable.is_absolute():
            candidates.append((raw_executable, replay_roots[0] if replay_roots else raw_executable.parent))
        else:
            for root in replay_roots:
                candidates.extend(
                    (
                        (root / cwd / raw_executable, root),
                        (root / raw_executable, root),
                    )
                )
            declared_paths: set[Path] = set()
            executable_name = raw_executable.name
            discovery = project_discovery if isinstance(project_discovery, dict) else {}
            for build_target in discovery.get("build_targets") or []:
                if not isinstance(build_target, dict):
                    continue
                build_cwd = Path(str(build_target.get("cwd", ".") or "."))
                for artifact in build_target.get("artifacts") or []:
                    artifact_path = Path(str(artifact))
                    if artifact_path.name != executable_name:
                        continue
                    declared_paths.add(
                        artifact_path
                        if artifact_path.is_absolute()
                        else build_cwd / artifact_path
                    )
            for command in discovery.get("verification_commands") or []:
                if not isinstance(command, dict):
                    continue
                command_argv = command.get("argv") or []
                if not command_argv or command.get("assertion_kind") == "build_only":
                    continue
                command_executable = Path(str(command_argv[0]))
                command_target = str(command.get("run_target_id", "") or "")
                if command_target != target_id and command_executable.name != executable_name:
                    continue
                command_cwd = Path(str(command.get("cwd", ".") or "."))
                declared_paths.add(
                    command_executable
                    if command_executable.is_absolute()
                    else command_cwd / command_executable
                )
            # A basename alias is accepted only when discovery declares one
            # unambiguous artifact path. The model does not get to invent paths.
            normalized_declared = {
                Path(os.path.normpath(str(path))) for path in declared_paths
            }
            if len(normalized_declared) == 1:
                declared = next(iter(normalized_declared))
                if declared.is_absolute():
                    candidates.append(
                        (
                            declared,
                            replay_roots[0] if replay_roots else declared.parent,
                        )
                    )
                else:
                    candidates.extend((root / declared, root) for root in replay_roots)
        match = next(
            (
                (candidate.resolve(strict=False), root.resolve(strict=False))
                for candidate, root in candidates
                if candidate.is_file()
            ),
            None,
        )
        if match is None:
            unresolved.append(target_id)
        else:
            resolved[target_id] = match
    return resolved, unresolved


def _build_discovered_c_targets(
    plan: dict[str, Any],
    project_discovery: dict[str, Any],
    *,
    validation_root: Path,
    discovery_root: os.PathLike[str] | str | None = None,
) -> tuple[Path | None, str]:
    build_targets = [
        target
        for target in project_discovery.get("build_targets") or []
        if isinstance(target, dict) and isinstance(target.get("argv"), list) and target.get("argv")
    ]
    if not build_targets:
        return None, "discovery contains no replayable build_targets"

    resolved_discovery_root = (
        Path(discovery_root).resolve(strict=False)
        if discovery_root is not None
        else validation_root / "discovery"
    )
    discovery_workspace = (resolved_discovery_root / "workspace").resolve(strict=False)
    original_project = Path(str(plan.get("project_root", "") or "")).resolve(strict=False)
    original_source = Path(str(plan.get("source_root", "") or original_project)).resolve(strict=False)
    if discovery_workspace.is_dir():
        build_project = discovery_workspace
        try:
            build_source = discovery_workspace / original_source.relative_to(original_project)
        except ValueError:
            build_source = discovery_workspace
    else:
        build_project = original_project
        build_source = original_source
    if not build_project.is_dir():
        return None, f"discovery build workspace does not exist: {build_project}"

    commands = []
    for index, target in enumerate(build_targets):
        commands.append(
            {
                "id": f"plan-build-{str(target.get('id', '') or index + 1)}",
                "purpose": "build",
                "argv": [str(value) for value in target.get("argv") or []],
                "cwd": str(target.get("cwd", ".") or "."),
                "env": copy.deepcopy(target.get("env") or {}),
                "expected_returncodes": [0],
                "timeout_seconds": min(600, max(1, int(target.get("timeout_seconds", 300) or 300))),
                "repeat": 1,
                "test_point_ids": [],
            }
        )
    replay_root = (
        validation_root
        / ("c_replay" if discovery_root is not None else "discovery/plan-replay")
    ).resolve(strict=False)
    _, build_error = replay_discovery_commands(
        {"verification_commands": commands},
        project_root=build_project,
        source_root=build_source,
        agent_workspace=discovery_workspace,
        replay_root=replay_root,
    )
    if build_error:
        return None, build_error
    return replay_root / discovery_workspace.name, ""


def _replay_generated_plan_against_discovered_c(
    plan: dict[str, Any],
    *,
    project_discovery: dict[str, Any],
    validation_root: Path,
    discovery_root: os.PathLike[str] | str | None = None,
) -> str:
    if str(plan.get("strategy", "") or "") not in {"inline", "existing_scripts"}:
        return ""
    target_ids = {
        str(case.get("run_target_id", "") or "").strip()
        for case in plan.get("cases") or []
        if isinstance(case, dict) and str(case.get("run_target_id", "") or "").strip()
    }
    if not target_ids:
        return ""

    target_map = {
        str(target.get("id", "") or "").strip(): target
        for target in project_discovery.get("run_targets") or []
        if isinstance(target, dict) and str(target.get("id", "") or "").strip()
    }
    resolved, unresolved = _resolve_discovered_c_targets(
        target_ids,
        target_map,
        _discovery_replay_roots(validation_root, discovery_root),
        project_discovery,
    )
    build_error = ""
    if unresolved:
        rebuilt_root, build_error = _build_discovered_c_targets(
            plan,
            project_discovery,
            validation_root=validation_root,
            discovery_root=discovery_root,
        )
        if rebuilt_root is not None:
            resolved, unresolved = _resolve_discovered_c_targets(
                target_ids,
                target_map,
                [rebuilt_root],
                project_discovery,
            )
    if unresolved:
        message = (
            "generated acceptance cases could not be replayed against original C: "
            "cannot resolve executable for discovery run target(s): "
            + ", ".join(unresolved)
        )
        if build_error:
            message += "; discovery build replay failed: " + build_error
        return message
    binaries = {binary for binary, _ in resolved.values()}
    non_executable = sorted(str(path) for path in binaries if not os.access(path, os.X_OK))
    if non_executable:
        return (
            "generated acceptance cases could not be replayed against original C: "
            "resolved C artifact is not executable: "
            + ", ".join(non_executable)
        )
    if len(binaries) != 1:
        return (
            "generated acceptance cases could not be replayed against original C: "
            "cases reference multiple C executables, but one Rust executable is under acceptance: "
            + ", ".join(sorted(str(path) for path in binaries))
        )

    replay_workspace = next(iter(resolved.values()))[1]
    replay_plan = copy.deepcopy(plan)
    original_project = Path(str(plan.get("project_root", "") or "")).resolve(strict=False)
    original_source = Path(str(plan.get("source_root", "") or original_project)).resolve(strict=False)
    try:
        replay_source = replay_workspace / original_source.relative_to(original_project)
    except ValueError:
        replay_source = replay_workspace
    replay_plan["project_root"] = str(replay_workspace)
    replay_plan["source_root"] = str(replay_source)
    replay_plan["rust_project_root"] = str(replay_workspace)
    replay_plan["rust_binary"] = {
        "build_command": "true",
        "path": str(next(iter(binaries))),
        "timeout_seconds": 30,
    }
    replay_plan.setdefault("acceptance_policy", {})["allow_weak_oracle_pass"] = True
    try:
        replay_plan["generated_oracle_assets"] = snapshot_generated_oracle_assets(
            validation_root,
            plan=replay_plan,
        )
    except (OSError, ValueError) as exc:
        return f"generated oracle C replay setup failed: {type(exc).__name__}: {exc}"

    report = run_acceptance_plan(replay_plan, blackbox_root=validation_root)
    if report.get("status") == "pass":
        return ""
    case_details = []
    for case in report.get("cases") or []:
        if not isinstance(case, dict) or case.get("status") == "pass":
            continue
        evaluation = case.get("pass_evaluation") or {}
        result = case.get("result") if isinstance(case.get("result"), dict) else {}
        case_details.append(
            {
                "name": case.get("name"),
                "status": case.get("status"),
                "message": case.get("message", ""),
                "failure_code": str(
                    case.get("failure_code")
                    or evaluation.get("failure_code")
                    or ""
                ),
                "command": case.get("command", ""),
                "argv": case.get("argv", []),
                "cwd": case.get("cwd", ""),
                "returncode": result.get("returncode"),
                "stdout": result.get("stdout", ""),
                "stderr": result.get("stderr", ""),
                "result": copy.deepcopy(result),
                "pass_evaluation": copy.deepcopy(evaluation),
                "target_invocations": copy.deepcopy(
                    case.get("target_invocations", [])
                ),
                "mismatches": evaluation.get("mismatches", []),
                "schema_errors": evaluation.get("schema_errors", []),
                "failing_assertions": evaluation.get("failing_assertions", []),
                "allowed_assertion_types": evaluation.get(
                    "allowed_assertion_types",
                    [],
                ),
                "content_assertion_types": evaluation.get(
                    "content_assertion_types",
                    [],
                ),
                "assertions": [
                    assertion
                    for assertion in evaluation.get("assertions", [])
                    if isinstance(assertion, dict) and assertion.get("ok") is not True
                ],
            }
        )
    detail = json.dumps(
        {
            "status": report.get("status"),
            "semantic_status": report.get("semantic_status"),
            "message": report.get("message", ""),
            "cases": case_details,
        },
        ensure_ascii=False,
    )
    return "generated acceptance cases failed replay against verified original C: " + detail


def _next_plan_attempt_number(attempt_root: Path | None) -> int:
    if attempt_root is None:
        return 1
    attempt_root.mkdir(parents=True, exist_ok=True)
    highest = 0
    for path in attempt_root.glob("attempt-*.json"):
        match = re.fullmatch(r"attempt-(\d+)\.json", path.name)
        if match:
            highest = max(highest, int(match.group(1)))
    return highest + 1


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_name(f".{path.name}.tmp")
    temporary_path.write_text(content, encoding="utf-8")
    temporary_path.replace(path)


def _atomic_write_json(path: Path, payload: Any) -> None:
    _atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _write_attempt_validation(
    attempt_root: Path | None,
    attempt_number: int,
    *,
    status: str,
    errors: list[str],
) -> None:
    if attempt_root is None:
        return
    _atomic_write_json(
        attempt_root / f"validation-{attempt_number:04d}.json",
        {
            "attempt": attempt_number,
            "status": status,
            "errors": errors,
        },
    )


def _build_plan_prompt(
    *,
    project_root: Path,
    source_root: Path,
    rust_project_root: Path,
    scripts: List[Path],
    output_plan_path: Path | None = None,
    project_discovery: dict[str, Any] | None = None,
    generated_asset_root: Path | None = None,
    capability_profiles: Iterable[str] = (),
) -> str:
    script_blocks = []
    for script in scripts:
        if project_discovery:
            script_blocks.append(
                "\n".join(
                    [
                        f"### {_project_path_template(script, project_root=project_root, source_root=source_root)}",
                        _read_preview(script),
                    ]
                )
            )
        else:
            script_blocks.append(
                "\n".join(
                    [
                        f"### {script}",
                        _read_preview(script),
                    ]
                )
            )
    script_text = "\n\n".join(script_blocks) if script_blocks else "(none)"
    context_text = (
        "(project discovery below is authoritative; repeated source previews omitted)"
        if project_discovery
        else _collect_project_context(project_root=project_root, source_root=source_root)
    )
    plan_schema = render_blackbox_model_schema_contract(
        "acceptance_plan_candidate",
        derive_discovery_coverage=bool(project_discovery),
    )
    script_report_schema = render_blackbox_schema_contract("script_assertion_report")
    script_content_assertion_types = ", ".join(
        blackbox_schema_enum("script_content_assertion_type")
    )
    discovery_text = ""
    generated_asset_root = (
        generated_asset_root
        if generated_asset_root is not None
        else rust_project_root.parent / "blackbox" / "generated_oracles"
    ).resolve(strict=False)
    if project_discovery:
        discovery_seed_payload = _discovery_seed_prompt_payload(generated_asset_root)
        execution_profiles = sorted(
            {
                str(value).strip()
                for value in capability_profiles
                if str(value).strip() in BLACKBOX_EXECUTION_CAPABILITY_PROFILES
            }
        )
        compact_discovery = _discovery_prompt_payload(project_discovery)
        discovery_text = (
            "\n原 C 项目 discovery（已由 pipeline 在干净副本中重放验证）：\n"
            + json.dumps(compact_discovery, ensure_ascii=False, indent=2)
            + "\n"
            "每个 case 只需把 covers 写成 test point id 数组。pipeline 会根据 verified_on_c、priority 和 case.covers "
            "自动生成 plan_analysis.test_point_coverage 与 coverage_assessment；不要重复填写或猜测这些派生字段。"
            "未被原 C 重放验证的 point 即使出现在 covers 中也不会被接受。\n"
            "直接运行 Rust 或通过自包含 harness/wrapper 启动 Rust 时必须填写 run_target_id。"
            "直接运行时 case.command={rust_binary}，实际测试输入写入 case.args；harness/wrapper 必须通过 BLACKBOX_RUST_BINARY 启动 Rust，"
            "并用 case.rust_args 明确声明它传给程序的一次完整 argv。case.rust_args 是一维字符串数组；"
            "复用 discovery harness 时优先读取 BLACKBOX_TARGET_ARGV_JSON 和 BLACKBOX_TARGET_CWD；pipeline 会将其"
            "映射到受控 Rust launcher，因此不要重新实现目标定位或启动参数拼接。"
            "如果一个 harness 需要用多组不同 argv 多次启动目标，使用 case.rust_arg_sets 声明全部完整参数数组，"
            "例如 rust_arg_sets=[[],[\"--version\"],[\"--format\",\"json\"]]；rust_args 与 rust_arg_sets 不能同时出现。"
            "rust_args/rust_arg_sets 中的 {work_dir} 等模板会在 shell-free argv 层展开后验收；"
            "pipeline-owned discovery harness 使用 tempfile/mkdtemp 创建的单次运行临时根目录可以变化，"
            "但路径后缀及同一调用内的同根关系必须保持。"
            "每个 case 的参数都会先在原 C 上执行，runner 的受控启动器会拒绝未出现在 case.args、rust_args 或 rust_arg_sets 中的调用。"
            "只做文件格式、权限等静态检查且不启动程序的辅助 case 应使用 BLACKBOX_RUST_ARTIFACT，并省略 run_target_id、capability_profile 和 interaction_contract。"
            "不得假设 Rust 支持 discovery 中不存在的 CLI 参数、"
            "环境变量、配置文件、动态端口或测试 hook。\n"
            f"允许的 capability profiles: {execution_profiles}。"
            "service/long_running target 的 case 只需引用 run_target_id；pipeline 会注入 capability_profile=network_namespace 和 "
            "discovery interaction_contract。harness 必须严格遵循 observed_sequence，尤其不得在原 C "
            "首次输出前未接收客户端输入时自行增加 HTTP 请求、握手或其他输入。不得通过修改程序接口来绕过端口冲突。\n"
            "每个 case 都在执行前获得全新的 work_dir。若 run target 依赖 required_assets，正常路径 case 必须使用 case.fixtures "
            "逐项复制到程序实际读取的 work_dir 相对位置，例如 "
            "fixtures=[{\"source\":\"{project_root}/server/index.html\",\"destination\":\"index.html\"}]。"
            "required_asset 是相对 run_target.cwd 的运行时路径，验收按 fixture.destination 匹配；不要通过改写 source 路径来修复 destination 错误。"
            "不要让 harness 直接在原 source/project 中运行会写文件的程序；缺文件等负向 case 应不声明对应 fixture，"
            "并写 omit_required_assets=[\"index.html\"]。\n"
            f"generated_asset_root: {generated_asset_root}\n"
            + (
                "下列 discovery harness seed 已在原 C 干净副本中通过逐测试点结构化断言验收。"
                "pipeline 已按字节复制到 manifest.generated_path；plan 应直接引用该 generated_oracles/discovery_verified 路径，"
                "不得 Read/Write 重抄或修改文件，也不要重新独立设计另一套 harness。seed 使用 BLACKBOX_TARGET_ARGV_JSON、"
                "BLACKBOX_TARGET_CWD 和 BLACKBOX_REPORT_JSON 时可以原样用于 Rust。"
                "引用 manifest.generated_path 的 case 必须逐字保留相应 entrypoint.run_target_id。"
                "discovery_seeds 和对应 generated_path 都是 pipeline-owned 只读输入，最终仍需通过原 C replay：\n"
                + json.dumps(discovery_seed_payload, ensure_ascii=False, indent=2)
                + "\n"
                if discovery_seed_payload
                else ""
            )
            + "原 project/source 是只读输入且真实绝对路径不会提供。新建的 harness、oracle、fixture 只能写入 generated_asset_root，"
            "plan 中用 {blackbox_root}/generated_oracles/<name> 引用；脚本通过 BLACKBOX_PROJECT_ROOT、"
            "BLACKBOX_SOURCE_ROOT、BLACKBOX_WORK_DIR、BLACKBOX_RUST_BINARY、BLACKBOX_TARGET_ARGV_JSON、"
            "BLACKBOX_TARGET_CWD 和 BLACKBOX_RUST_ARTIFACT 访问运行时路径，不得从 __file__ 推导 source_root。\n"
            "本阶段禁止使用 Bash、run_command、run_rust_debug_script 或子 Agent；Read、Glob、Grep、Write、Edit "
            "只能访问 blackbox planning workspace。不要访问 workspace 外路径。\n"
        )
    return (
        "你正在为一个 C->Rust executable 转译结果生成黑盒语义验收计划。\n"
        "目标：选择可确定执行的验收方式，输出 JSON plan，后续 runner 会执行该 plan。\n"
        "生成 plan 前必须先分析候选脚本的 oracle_suitability：判断它验证的是功能语义，还是过度依赖 C 实现细节、字节级快照、日志、warning、路径、时间或非确定状态。\n"
        "不要盲目复用候选脚本。只有当脚本的 oracle 与 C->Rust 可观察功能语义一致时，才把整个脚本作为 returncode oracle 复用。\n"
        "如果候选脚本把输入准备和过严比较混在一起，可以只复用其输入/运行方式，并改用 runner 支持的确定性 pass rule。\n"
        "还必须判断当前发现并复用的用例能不能完整覆盖系统集成测试功能，而不只是单个 happy-path smoke。\n"
        + (
            "discovery-backed plan 的覆盖结论由 pipeline 从 case.covers 自动计算；你只需选择足够的 case 并准确填写 covers。\n"
            if project_discovery
            else
            "在 plan_analysis.coverage_assessment 中输出覆盖性判断：candidate_scripts_count、integration_coverage、"
            "covered_functional_areas、missing_functional_areas、supplemental_cases_added、reason。"
            "integration_coverage 可用 sufficient、partial、insufficient、unknown；覆盖不足时必须补充稳定用例。\n"
        )
        + "补充 case 应优先覆盖命令行参数/输入解析、核心执行路径、主要输出或 artifact 语义、稳定错误路径；只能使用确定性输入和 runner 支持的 pass rule，不要引入时间、网络、随机、环境相关或视觉主观判断。\n"
        "普通程序参数必须写入 case.args 字符串数组，例如 command=\"{rust_binary}\", args=[\"(1+2)*3\"]；runner 会使用 shell=False 原样传递。不要把括号、星号、空格或引号等输入直接拼接到 command。只有确实需要管道、重定向或脚本时才使用 shell command。\n"
        "不要用 LLM 在运行后判断输出等价；pass/fail 必须由 runner 的确定性规则判断。\n"
        "不要读取或运行 Rust 输出来生成 expected；预期必须来自原 C、上游测试或独立规范。\n"
        "如果提供了 project discovery，不要重新运行 C 或自行改写 discovery；只基于已重放证据设计 Rust 验收。\n"
        "project 路径、Rust build、case.kind/cwd/timeout、constraints 等运行骨架由 pipeline 注入；你只负责 strategy、plan_analysis、case 语义和 oracle 候选。\n"
        "没有独立验证的源码推导 oracle 固定为 T1_agent_inferred，不得自报 T2。\n"
        + (
            "原 C run target 的构建和定位由 pipeline 根据 discovery.build_targets 负责；"
            "不要为了解决 target executable 路径而添加 generated_c_baseline、修改 oracle 或使用工具读取 project/source。"
            "只需引用 discovery 中已有的 run_target_id。\n"
            if project_discovery
            else "若需要把推导预期升级为可验收的新 benchmark，设置 oracle.kind=generated_c_baseline，并提供针对原 C 的 build_command 和 timeout_seconds；build_command 使用 {oracle_binary} 作为输出路径，binary_path 由 pipeline 注入。inline 计划要求原 C 满足显式 expected 且重复输出稳定，升级为 T2_generated_c_validated；differential 计划不要求 stdout_eq.expected，只要求 C 构建、退出码和重复输出稳定，随后使用 C/Rust 直接比较并标记为 T3_c_differential。\n"
        )
        + "当前支持的 strategy 只有：existing_scripts、differential、smoke_only、inline。不要生成 custom_command；如果需要直接运行自定义命令，使用 inline strategy + command case。\n"
        "当前支持的 pass rule：returncode、process_eq、stdout_eq、stderr_eq、stdout_contains_all、stderr_contains_all、artifact_contains_all、artifact_bytes_tolerance、artifact_properties、script。\n"
        "pass 必须是单个 JSON object；规则类型字段名必须是 pass.type，禁止使用 pass.rule。\n"
        "stdout_contains_all/stderr_contains_all 用于文本 stdout/stderr 的结构语义检查，必须写 contains: [字符串...]，可写 expected_returncode。\n"
        "artifact_contains_all 用于文本产物文件的结构语义检查，必须写 actual 和 contains: [字符串...]，可写 expected_returncode；不要把 grep 隐藏在 returncode oracle 中。\n"
        "artifact_bytes_tolerance 用于生成文件/二进制 artifact 的确定性容差比较，必须显式给出 actual、expected 和阈值，不是图像特例。\n"
        "artifact_properties 用于没有稳定 reference artifact 时的确定性属性检查，必须包含 actual，并至少包含一个 content-level 属性，例如 min_unique_bytes、max_byte_frequency_ratio、min_nonzero_bytes、min_nonzero_ratio 或 max_zero_byte_ratio；只检查 magic/header/exists/size 不够。\n"
        "script 是标准化脚本 oracle：普通命令型 case 由 case.command 运行 {rust_binary}，pass.script 读取结果并断言；服务/交互型程序可让同一个自包含 harness 作为 case.command 执行并同时写 pass.report，runner 会识别它与 pass.script 是同一文件且不会重复执行。runner 会向绑定 run_target_id 的 case 提供可执行的 BLACKBOX_RUST_BINARY；无 run_target_id 的辅助 case 只获得用于静态读取的 BLACKBOX_RUST_ARTIFACT。其他环境变量包括 BLACKBOX_WORK_DIR、BLACKBOX_RESULT_JSON、BLACKBOX_REPORT_JSON、BLACKBOX_PROJECT_ROOT、BLACKBOX_SOURCE_ROOT。report.assertions 不能为空，且至少包含一个内容级 assertion；不要生成只 exit 0 或只检查 returncode 的脚本 oracle。\n"
        "runner 会依据 assertion.type 复算同时提供的 expected/actual，不信任脚本自报 ok。"
        "script 的 artifact_properties 断言必须包含 sha256/content_sha256、字节分布阈值或 reference-difference 阈值之一；"
        "尺寸、格式头、文件名、存在性和非零标志可以作为补充断言，但不能单独充当产物内容证据。\n"
        "script oracle 写入 BLACKBOX_REPORT_JSON 的完整 JSON Schema 如下：\n"
        + script_report_schema
        + "\n"
        "script assertion.type 必须使用 schema 中的精确枚举值；其中能满足内容级证据要求的值只有："
        + script_content_assertion_types
        + "。returncode 可以作为补充，但不能单独构成内容级 oracle。\n"
        "若 plan 声称内容完整性或完整 roundtrip，script 必须将实际内容与原 C 重放确认的 expected 文件逐字节比较，或实现并说明确定性的规范化比较；只检查少量标签、关键字、magic、大小或非空不构成完整性。\n"
        "对于会写出主要产物文件的程序，不要只用 returncode，也不要只用 head/file/stat/test -f/ls/wc 等 header、magic、存在性或大小检查；这些只能证明文件像某种格式，不能证明产物内容语义正确。\n"
        "重要 runner 语义：每个 case 都使用独立的 {work_dir}，case 之间不会共享 out.bmp/out.bin 等产物。\n"
        "case.fixtures 可在执行前把只读输入复制进全新的 work_dir；每项必须包含 source 和 destination，destination 必须是 work_dir 内相对路径。\n"
        "因此 artifact_bytes_tolerance/artifact_properties 的 command 必须在同一个 case 中运行 {rust_binary} 并产生 actual artifact；不要把 artifact 生成和 artifact 比较拆成两个 case，也不能用 command: true 作为 artifact 比较 case。\n"
        "注意：cmp/diff/hash/sha/md5sum 等精确比较不一定错。若程序语义本身就是哈希、校验和、压缩 bitstream 或协议字节，精确比较通常合适；若输出来自浮点、渲染、序列化顺序、时间戳、地址、日志/warning 等，字节级比较可能过严或不稳定。此时应使用原 C 重复重放测得的 artifact_bytes_tolerance/reference-difference 阈值，不能放弃 reference 后只检查结构属性。\n"
        "禁止 sudo/mount/umount/losetup 和外部网络。服务类用例允许使用有超时和清理逻辑的本机 loopback 自包含 harness；"
        "不要依赖公网、固定占用端口或运行后遗留后台进程。\n\n"
        + (f"project_root: {project_root}\nsource_root: {source_root}\nrust_project_root: {rust_project_root}\n" if not project_discovery else "")
        + (f"output_plan_path: {output_plan_path}\n" if output_plan_path else "")
        + discovery_text
        + "\n"
        "关键项目上下文如下：\n"
        f"{context_text}\n\n"
        "候选脚本如下：\n"
        f"{script_text}\n\n"
        "如果候选脚本经过 oracle_suitability 分析后可复用，优先生成 existing_scripts plan，命令格式为：\n"
        "bash <script_path> {rust_binary}\n\n"
        "必须返回严格符合下面 JSON Schema 的单个 JSON object，不得加入解释文本。"
        "required 数组中的字段必填；properties 中未列入 required 的字段可选；"
        "additionalProperties=false 时禁止额外字段。description 是字段含义，不是要复制进结果的值。"
        "标记 readOnly 的 pipeline-owned 字段应省略，若提供也会被覆盖。\n"
        "plan_analysis.oracle_suitability 中要逐个记录候选脚本的 verdict/reason；"
        + (
            "coverage_assessment 与 test_point_coverage 由 pipeline 生成；"
            if project_discovery
            else
            "plan_analysis.coverage_assessment 必须说明复用用例是否足够，不足时补了哪些 supplemental cases；"
        )
        + "每个 case 应给出 oracle_rationale。\n"
        + plan_schema
    )


def _unsupported_candidate_pass_type(plan: Any) -> str:
    if not isinstance(plan, dict):
        return ""
    allowed = set(blackbox_pass_rule_types())
    for index, case in enumerate(plan.get("cases") or []):
        if not isinstance(case, dict):
            continue
        rule = case.get("pass")
        if not isinstance(rule, dict) or "type" not in rule:
            continue
        rule_type = str(rule.get("type", "") or "")
        if rule_type not in allowed:
            name = str(case.get("name", "") or f"case[{index}]")
            return f"case {name} pass rule invalid: unsupported pass rule type: {rule_type}"
    return ""


def _validate_generated_plan_analysis(plan: dict[str, Any]) -> str:
    errors = _collect_generated_plan_analysis_errors(plan)
    return errors[0][1] if errors else ""


def _collect_generated_plan_analysis_errors(
    plan: dict[str, Any],
) -> list[tuple[str, str]]:
    """Collect all locally determinable analysis omissions with JSON paths."""
    analysis = plan.get("plan_analysis")
    if not isinstance(analysis, dict):
        return [("$.plan_analysis", "generated plan missing plan_analysis")]
    oracle_suitability = analysis.get("oracle_suitability")
    if not isinstance(oracle_suitability, list):
        return [
            (
                "$.plan_analysis.oracle_suitability",
                "generated plan missing plan_analysis.oracle_suitability",
            )
        ]
    coverage_assessment = analysis.get("coverage_assessment")
    if not isinstance(coverage_assessment, dict):
        return [
            (
                "$.plan_analysis.coverage_assessment",
                "generated plan missing plan_analysis.coverage_assessment",
            )
        ]
    required_fields = [
        "candidate_scripts_count",
        "integration_coverage",
        "covered_functional_areas",
        "missing_functional_areas",
        "supplemental_cases_added",
        "reason",
    ]
    return [
        (
            f"$.plan_analysis.coverage_assessment.{field}",
            f"generated plan missing plan_analysis.coverage_assessment.{field}",
        )
        for field in required_fields
        if field not in coverage_assessment
    ]


def _project_path_template(path: Path, *, project_root: Path, source_root: Path) -> str:
    resolved = path.resolve(strict=False)
    for placeholder, root in (("source_root", source_root), ("project_root", project_root)):
        try:
            relative = resolved.relative_to(root.resolve(strict=False))
            return "{" + placeholder + "}/" + relative.as_posix()
        except ValueError:
            continue
    return path.name


def _validate_generated_plan_assets(
    plan: dict[str, Any],
    *,
    project_root: Path,
    source_root: Path,
    blackbox_root: Path,
    allowed_original_scripts: Iterable[Path],
) -> str:
    """Keep generated oracle code out of the immutable original C project."""
    errors = _collect_generated_plan_asset_errors(
        plan,
        project_root=project_root,
        source_root=source_root,
        blackbox_root=blackbox_root,
        allowed_original_scripts=allowed_original_scripts,
    )
    return errors[0][1] if errors else ""


def _collect_generated_plan_asset_errors(
    plan: dict[str, Any],
    *,
    project_root: Path,
    source_root: Path,
    blackbox_root: Path,
    allowed_original_scripts: Iterable[Path],
) -> list[tuple[str, str]]:
    """Collect every generated-oracle path/operation error in one pass."""
    project = project_root.resolve(strict=False)
    source = source_root.resolve(strict=False)
    blackbox = blackbox_root.resolve(strict=False)
    allowed = {Path(path).resolve(strict=False) for path in allowed_original_scripts}
    errors: list[tuple[str, str]] = []

    for case_index, raw_case in enumerate(plan.get("cases") or []):
        if not isinstance(raw_case, dict):
            continue
        rule = raw_case.get("pass")
        if not isinstance(rule, dict) or str(rule.get("type", "") or "") != "script":
            continue
        template = str(rule.get("script", "") or "").strip()
        if not template:
            continue
        location = f"$.cases[{case_index}].pass.script"
        if "{work_dir}" in template:
            if rule.get("script_body") is None and rule.get("script_content") is None:
                errors.append(
                    (
                        location,
                        f"script oracle {template} is work_dir-relative but has no inline script body",
                    )
                )
            continue
        rendered = (
            template.replace("{project_root}", str(project))
            .replace("{source_root}", str(source))
            .replace("{blackbox_root}", str(blackbox))
        )
        if "{" in rendered or "}" in rendered:
            continue
        script_path = Path(rendered)
        if not script_path.is_absolute():
            script_path = blackbox / script_path
        resolved = script_path.resolve(strict=False)
        try:
            resolved.relative_to(blackbox)
            inside_blackbox = True
        except ValueError:
            inside_blackbox = False
        if not inside_blackbox and resolved not in allowed:
            errors.append(
                (
                    location,
                    f"generated script oracle must stay under {{blackbox_root}} or reuse a discovered script: {template}; "
                    "do not write harnesses into project_root/source_root",
                )
            )
        if (
            rule.get("script_body") is None
            and rule.get("script_content") is None
            and not resolved.is_file()
        ):
            errors.append((location, f"script oracle file does not exist: {template}"))
        if (
            inside_blackbox
            and resolved.is_file()
            and resolved.suffix.lower() == ".py"
            and resolved.stat().st_size <= 2_000_000
        ):
            operation_error = _validate_generated_python_oracle_operations(resolved)
            if operation_error:
                errors.append((location, operation_error))
    return errors


def _validate_generated_python_oracle_operations(script_path: Path) -> str:
    """Inspect executable Python operations without matching comments or prose."""
    try:
        source = script_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return f"cannot read generated script oracle {script_path}: {exc}"
    try:
        tree = ast.parse(source, filename=str(script_path))
    except SyntaxError as exc:
        return (
            f"generated Python oracle is not valid syntax: {script_path}:"
            f"{exc.lineno or 0}:{exc.offset or 0}: {exc.msg}"
        )

    assignments: dict[str, ast.AST] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assignments[target.id] = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.value is not None:
                assignments[node.target.id] = node.value

    process_apis = {
        "subprocess.call",
        "subprocess.check_call",
        "subprocess.check_output",
        "subprocess.Popen",
        "subprocess.run",
        "os.popen",
        "os.system",
    }
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        api_name = _ast_qualified_name(node.func)
        if api_name not in process_apis:
            continue
        shell_keyword = next(
            (keyword.value for keyword in node.keywords if keyword.arg == "shell"),
            None,
        )
        if isinstance(shell_keyword, ast.Constant) and shell_keyword.value is True:
            return (
                "generated Python oracle uses an opaque shell process operation at "
                f"{script_path}:{node.lineno}; use argv-based subprocess execution"
            )
        executable = _ast_process_executable(
            node.args[0] if node.args else None,
            assignments=assignments,
        )
        if executable and executable in HOST_DESTRUCTIVE_COMMANDS:
            return (
                "generated Python oracle contains an actual process operation that may "
                f"mutate shared host state: {executable} at {script_path}:{node.lineno}; "
                "use an isolated capability or a runner-owned target invocation"
            )
    return ""


def _ast_qualified_name(node: ast.AST) -> str:
    parts: list[str] = []
    current = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        parts.append(current.id)
    return ".".join(reversed(parts))


def _ast_process_executable(
    node: ast.AST | None,
    *,
    assignments: dict[str, ast.AST],
) -> str:
    if isinstance(node, ast.Name):
        assigned = assignments.get(node.id)
        if assigned is not None and assigned is not node:
            return _ast_process_executable(assigned, assignments=assignments)
        return ""
    if isinstance(node, (ast.List, ast.Tuple)):
        if not node.elts:
            return ""
        return _ast_process_executable(node.elts[0], assignments=assignments)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        try:
            argv = shlex.split(node.value, comments=False, posix=True)
        except ValueError:
            return ""
        return Path(argv[0]).name.lower() if argv else ""
    return ""


def _discovery_prompt_payload(discovery: dict[str, Any]) -> dict[str, Any]:
    """Bound discovery evidence so plan generation does not repeat project context."""
    payload = {
        key: copy.deepcopy(discovery.get(key))
        for key in (
            "schema_version",
            "status",
            "inventory_fingerprint",
            "project_kinds",
            "analysis",
            "build_targets",
            "run_targets",
            "existing_tests",
            "capabilities",
            "dependencies",
            "test_points",
            "verification_commands",
            "blockers",
        )
        if key in discovery
    }
    verification_results = []
    for result in discovery.get("verification_results") or []:
        if not isinstance(result, dict):
            continue
        runs = []
        for run in result.get("runs") or []:
            if not isinstance(run, dict):
                continue
            compact_run = {
                "returncode": run.get("returncode"),
                "stdout": str(run.get("stdout", "") or "")[:1000],
                "stderr": str(run.get("stderr", "") or "")[:1000],
                "elapsed_seconds": run.get("elapsed_seconds"),
            }
            assertion_report = run.get("assertion_report")
            if isinstance(assertion_report, dict):
                report = assertion_report.get("report")
                compact_run["assertion_report"] = {
                    "ok": assertion_report.get("ok") is True,
                    "report_status": str(
                        assertion_report.get("report_status", "") or ""
                    ),
                    "verified_test_point_ids": list(
                        assertion_report.get("verified_test_point_ids") or []
                    ),
                    "errors": [
                        str(value)[:1000]
                        for value in assertion_report.get("errors") or []
                    ],
                    "assertions": _bounded_prompt_json_value(
                        (report or {}).get("assertions")
                        if isinstance(report, dict)
                        else [],
                    ),
                }
            runs.append(compact_run)
        verification_results.append(
            {
                "id": str(result.get("id", "") or ""),
                "purpose": str(result.get("purpose", "") or ""),
                "test_point_ids": list(result.get("test_point_ids") or []),
                "verified_test_point_ids": list(
                    result.get("verified_test_point_ids") or []
                ),
                "expected_returncodes": list(result.get("expected_returncodes") or []),
                "ok": result.get("ok") is True,
                "runs": runs,
            }
        )
    payload["verification_results"] = verification_results
    return payload


def _bounded_prompt_json_value(value: Any, *, string_limit: int = 1000) -> Any:
    if isinstance(value, str):
        return value[:string_limit]
    if isinstance(value, list):
        return [
            _bounded_prompt_json_value(item, string_limit=string_limit)
            for item in value
        ]
    if isinstance(value, dict):
        return {
            str(key): _bounded_prompt_json_value(item, string_limit=string_limit)
            for key, item in value.items()
        }
    return copy.deepcopy(value)


def _prepare_discovery_harness_seeds(
    discovery: dict[str, Any] | None,
    *,
    validation_root: Path,
    discovery_root: os.PathLike[str] | str | None = None,
) -> dict[str, Any]:
    """Promote only assertion-verified discovery assets into planning inputs."""
    validation_root = Path(validation_root).resolve(strict=False)
    seed_root = validation_root / "discovery_seeds"
    promoted_root = validation_root / "generated_oracles" / "discovery_verified"
    if seed_root.exists():
        shutil.rmtree(seed_root)
    if promoted_root.exists():
        shutil.rmtree(promoted_root)
    manifest: dict[str, Any] = {
        "schema_version": 4,
        "entrypoints": [],
        "assets": [],
        "errors": [],
    }
    if not isinstance(discovery, dict):
        return manifest

    # C build outputs must not be promoted as Rust acceptance runtime inputs.
    discovery = _strip_discovery_build_artifact_assets(discovery)

    resolved_discovery_root = (
        Path(discovery_root).resolve(strict=False)
        if discovery_root is not None
        else validation_root / "discovery"
    )
    workspace = (resolved_discovery_root / "workspace").resolve(strict=False)
    generated_root = (workspace / "_discovery").resolve(strict=False)
    if not generated_root.is_dir():
        return manifest
    results = {
        str(result.get("id", "") or ""): result
        for result in discovery.get("verification_results") or []
        if isinstance(result, dict)
    }
    run_targets = {
        str(target.get("id", "") or "").strip(): target
        for target in discovery.get("run_targets") or []
        if isinstance(target, dict) and str(target.get("id", "") or "").strip()
    }
    copied: dict[str, dict[str, Any]] = {}
    for command in discovery.get("verification_commands") or []:
        if not isinstance(command, dict):
            continue
        if str(command.get("assertion_kind", "") or "") != "self_check":
            continue
        run_target_id = str(command.get("run_target_id", "") or "").strip()
        if not run_target_id:
            continue
        command_id = str(command.get("id", "") or "")
        result = results.get(command_id)
        verified_ids = (
            sorted(
                {
                    str(value)
                    for value in result.get("verified_test_point_ids") or []
                    if str(value)
                }
            )
            if isinstance(result, dict) and result.get("ok") is True
            else []
        )
        if not verified_ids:
            continue
        verified_arg_sets: list[list[str]] = []
        seen_arg_sets: set[tuple[str, ...]] = set()
        for run in result.get("runs") or []:
            if not isinstance(run, dict):
                continue
            for invocation in run.get("target_invocations") or []:
                if not isinstance(invocation, dict):
                    continue
                raw_argv = invocation.get("argv")
                if not isinstance(raw_argv, list) or not all(
                    isinstance(value, str) for value in raw_argv
                ):
                    continue
                key = tuple(raw_argv)
                if key in seen_arg_sets:
                    continue
                seen_arg_sets.add(key)
                verified_arg_sets.append(list(raw_argv))
        cwd_text = str(command.get("cwd", ".") or ".")
        cwd_rendered = (
            cwd_text.replace("{project_root}", str(workspace))
            .replace("{source_root}", str(workspace))
        )
        command_cwd = Path(cwd_rendered)
        if not command_cwd.is_absolute():
            command_cwd = workspace / command_cwd
        command_cwd = command_cwd.resolve(strict=False)
        command_assets = []
        for value in command.get("argv") or []:
            rendered = (
                str(value)
                .replace("{project_root}", str(workspace))
                .replace("{source_root}", str(workspace))
            )
            candidate = Path(rendered)
            if not candidate.is_absolute():
                candidate = command_cwd / candidate
            candidate = candidate.resolve(strict=False)
            try:
                relative = candidate.relative_to(generated_root)
            except ValueError:
                continue
            if not candidate.is_file():
                continue
            destination = seed_root / "_discovery" / relative
            promoted_destination = promoted_root / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            promoted_destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(candidate, destination)
            shutil.copy2(candidate, promoted_destination)
            seed_path = destination.relative_to(validation_root).as_posix()
            generated_path = promoted_destination.relative_to(
                validation_root
            ).as_posix()
            digest = "sha256:" + hashlib.sha256(candidate.read_bytes()).hexdigest()
            copied[seed_path] = {
                "seed_path": seed_path,
                "generated_path": generated_path,
                "source_path": f"_discovery/{relative.as_posix()}",
                "sha256": digest,
                "size": candidate.stat().st_size,
            }
            command_assets.append(
                {
                    "seed_path": seed_path,
                    "generated_path": generated_path,
                }
            )
        if command_assets:
            runtime_assets, runtime_errors = _promote_discovery_runtime_assets(
                workspace=workspace,
                run_target=run_targets.get(run_target_id),
                run_target_id=run_target_id,
                observed_arg_sets=verified_arg_sets,
                seed_root=seed_root,
                promoted_root=promoted_root,
                validation_root=validation_root,
                copied=copied,
            )
            if runtime_errors:
                manifest["errors"].extend(runtime_errors)
                continue
            assertion_baseline, baseline_error = _extract_discovery_assertion_baseline(
                result,
                command_id=command_id,
                run_target_id=run_target_id,
                verified_test_point_ids=verified_ids,
            )
            if baseline_error:
                manifest["errors"].append(baseline_error)
                continue
            if runtime_assets:
                assertion_baseline["fixture_provenance"] = [
                    {
                        key: copy.deepcopy(asset[key])
                        for key in (
                            "destination",
                            "kind",
                            "sha256",
                            "size",
                            "file_count",
                        )
                        if key in asset
                    }
                    for asset in runtime_assets
                ]
            baseline_seed_path = Path(
                command_assets[0]["seed_path"] + ".oracle-baseline.json"
            )
            baseline_generated_path = Path(
                command_assets[0]["generated_path"] + ".oracle-baseline.json"
            )
            baseline_seed = validation_root / baseline_seed_path
            baseline_generated = validation_root / baseline_generated_path
            _atomic_write_json(baseline_seed, assertion_baseline)
            _atomic_write_json(baseline_generated, assertion_baseline)
            baseline_digest = (
                "sha256:" + hashlib.sha256(baseline_generated.read_bytes()).hexdigest()
            )
            copied[baseline_seed_path.as_posix()] = {
                "seed_path": baseline_seed_path.as_posix(),
                "generated_path": baseline_generated_path.as_posix(),
                "source_path": "pipeline://original-c-assertion-baseline",
                "sha256": baseline_digest,
                "size": baseline_generated.stat().st_size,
            }
            manifest["entrypoints"].append(
                {
                    "command_id": command_id,
                    "run_target_id": run_target_id,
                    "verified_test_point_ids": verified_ids,
                    "rust_arg_sets": verified_arg_sets,
                    "seed_path": command_assets[0]["seed_path"],
                    "generated_path": command_assets[0]["generated_path"],
                    "oracle_baseline_path": baseline_generated_path.as_posix(),
                    "runtime_assets": runtime_assets,
                    "assets": [
                        *[item["generated_path"] for item in command_assets],
                        baseline_generated_path.as_posix(),
                    ],
                }
            )
    manifest["assets"] = [copied[path] for path in sorted(copied)]
    if manifest["entrypoints"] or manifest["errors"]:
        seed_root.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(seed_root / "manifest.json", manifest)
    return manifest


def _promote_discovery_runtime_assets(
    *,
    workspace: Path,
    run_target: dict[str, Any] | None,
    run_target_id: str,
    observed_arg_sets: Iterable[Iterable[str]] = (),
    seed_root: Path,
    promoted_root: Path,
    validation_root: Path,
    copied: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Copy C-verified runtime inputs into the pipeline-owned oracle tree."""
    if not isinstance(run_target, dict):
        return [], []
    cwd = Path(str(run_target.get("cwd", ".") or "."))
    target_key = hashlib.sha256(run_target_id.encode("utf-8")).hexdigest()[:16]
    promoted = []
    errors = []
    asset_candidates: list[tuple[str, bool]] = [
        (str(raw_asset or ""), True)
        for raw_asset in run_target.get("required_assets") or []
    ]
    seen_assets = {
        os.path.normpath(raw_asset).replace("\\", "/")
        for raw_asset, _ in asset_candidates
        if raw_asset.strip()
    }
    for arg_set in observed_arg_sets:
        for raw_value in arg_set:
            asset_text = str(raw_value or "").strip()
            normalized = os.path.normpath(asset_text).replace("\\", "/")
            relative = Path(normalized)
            if (
                not asset_text
                or relative.is_absolute()
                or normalized in {".", ".."}
                or normalized.startswith("../")
                or normalized in seen_assets
            ):
                continue
            observed_sources = (
                (workspace / cwd / relative).resolve(strict=False),
                (workspace / relative).resolve(strict=False),
            )
            if not any(source.exists() for source in observed_sources):
                continue
            seen_assets.add(normalized)
            asset_candidates.append((asset_text, False))

    for raw_asset, required in asset_candidates:
        asset_text = str(raw_asset or "").strip()
        normalized = os.path.normpath(asset_text).replace("\\", "/")
        relative = Path(normalized)
        if (
            not asset_text
            or relative.is_absolute()
            or normalized in {".", ".."}
            or normalized.startswith("../")
        ):
            if required:
                errors.append(
                    f"discovery run target {run_target_id} has unsafe required asset path: {asset_text}"
                )
            continue
        candidates = []
        for candidate in (workspace / cwd / relative, workspace / relative):
            resolved = candidate.resolve(strict=False)
            if resolved not in candidates:
                candidates.append(resolved)
        source = next((candidate for candidate in candidates if candidate.exists()), None)
        if source is None:
            if required:
                errors.append(
                    f"discovery run target {run_target_id} required asset was not found in the verified C workspace: {normalized}"
                )
            continue
        try:
            source.relative_to(workspace)
            fingerprint = _path_content_fingerprint(source)
        except (OSError, ValueError) as exc:
            errors.append(
                f"cannot fingerprint discovery runtime asset {run_target_id}:{normalized}: {type(exc).__name__}: {exc}"
            )
            continue

        seed_destination = seed_root / "runtime_assets" / target_key / relative
        generated_destination = promoted_root / "runtime_assets" / target_key / relative
        try:
            if source.is_dir():
                shutil.copytree(source, seed_destination)
                shutil.copytree(source, generated_destination)
            else:
                seed_destination.parent.mkdir(parents=True, exist_ok=True)
                generated_destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, seed_destination)
                shutil.copy2(source, generated_destination)
        except OSError as exc:
            errors.append(
                f"cannot promote discovery runtime asset {run_target_id}:{normalized}: {type(exc).__name__}: {exc}"
            )
            continue

        source_files = [source] if source.is_file() else sorted(
            path for path in source.rglob("*") if path.is_file()
        )
        for source_file in source_files:
            suffix = Path() if source.is_file() else source_file.relative_to(source)
            seed_file = seed_destination / suffix if suffix.parts else seed_destination
            generated_file = (
                generated_destination / suffix if suffix.parts else generated_destination
            )
            seed_path = seed_file.relative_to(validation_root).as_posix()
            generated_path = generated_file.relative_to(validation_root).as_posix()
            digest = "sha256:" + hashlib.sha256(source_file.read_bytes()).hexdigest()
            copied[seed_path] = {
                "seed_path": seed_path,
                "generated_path": generated_path,
                "source_path": (
                    "pipeline://original-c-runtime-asset/"
                    + run_target_id
                    + "/"
                    + normalized
                ),
                "sha256": digest,
                "size": source_file.stat().st_size,
            }
        promoted.append(
            {
                "run_target_id": run_target_id,
                "required_asset": normalized,
                "destination": normalized,
                "provenance": "declared" if required else "verified_invocation",
                "generated_path": generated_destination.relative_to(
                    validation_root
                ).as_posix(),
                **fingerprint,
            }
        )
    return promoted, errors


def _extract_discovery_assertion_baseline(
    result: dict[str, Any],
    *,
    command_id: str,
    run_target_id: str,
    verified_test_point_ids: list[str],
) -> tuple[dict[str, Any], str]:
    """Extract immutable expected values from verified original-C replay reports."""
    replay_assertions: list[dict[tuple[str, str, tuple[str, ...]], dict[str, Any]]] = []
    assertion_order: list[tuple[str, str, tuple[str, ...]]] = []
    for run_index, run in enumerate(result.get("runs") or []):
        report_validation = run.get("assertion_report") if isinstance(run, dict) else None
        report = (
            report_validation.get("report")
            if isinstance(report_validation, dict)
            else None
        )
        assertions = report.get("assertions") if isinstance(report, dict) else None
        if not isinstance(assertions, list):
            return {}, (
                f"verification command {command_id} replay {run_index + 1} has no "
                "validated assertion report for oracle promotion"
            )
        current: dict[tuple[str, str, tuple[str, ...]], dict[str, Any]] = {}
        for assertion in assertions:
            if not isinstance(assertion, dict):
                continue
            assertion_type = str(assertion.get("type", "") or "")
            if assertion_type not in DISCOVERY_CONTENT_ASSERTION_TYPES:
                continue
            name = str(assertion.get("name", "") or "").strip()
            linked = tuple(
                sorted(
                    str(value)
                    for value in assertion.get("test_point_ids") or []
                    if str(value)
                )
            )
            if not name or "expected" not in assertion or not linked:
                continue
            identity = (name, assertion_type, linked)
            if identity in current:
                return {}, (
                    f"verification command {command_id} replay {run_index + 1} "
                    f"contains duplicate content assertion {name}"
                )
            current[identity] = assertion
            if not replay_assertions:
                assertion_order.append(identity)
        replay_assertions.append(current)

    if not replay_assertions or not replay_assertions[0]:
        return {}, (
            f"verification command {command_id} has no C-verified content "
            "assertions to promote"
        )
    expected_identities = set(replay_assertions[0])
    for run_index, assertions in enumerate(replay_assertions[1:], start=2):
        if set(assertions) != expected_identities:
            return {}, (
                f"verification command {command_id} replay {run_index} changed "
                "the content assertion set"
            )

    baseline_assertions = []
    for identity in assertion_order:
        first = replay_assertions[0][identity]
        expected = copy.deepcopy(first["expected"])
        for run_index, assertions in enumerate(replay_assertions[1:], start=2):
            if assertions[identity].get("expected") != expected:
                return {}, (
                    f"verification command {command_id} assertion {identity[0]} "
                    f"has unstable expected values across C replay {run_index}"
                )
        baseline_assertions.append(
            {
                "name": identity[0],
                "type": identity[1],
                "test_point_ids": list(identity[2]),
                "expected": expected,
            }
        )

    return {
        "schema_version": 1,
        "provenance": "original_c_replay",
        "command_id": command_id,
        "run_target_id": run_target_id,
        "replay_count": len(replay_assertions),
        "verified_test_point_ids": sorted(set(verified_test_point_ids)),
        "assertions": baseline_assertions,
    }, ""


def _apply_promoted_harness_execution_contract(
    candidate: dict[str, Any],
    *,
    validation_root: Path,
    manifest: dict[str, Any] | None,
) -> dict[str, Any]:
    """Inject target argv sets observed when an immutable harness was verified."""
    materialized = copy.deepcopy(candidate)
    if not isinstance(manifest, dict):
        return materialized
    validation_root = Path(validation_root).resolve(strict=False)
    entrypoints: dict[Path, dict[str, Any]] = {}
    for entry in manifest.get("entrypoints") or []:
        if not isinstance(entry, dict):
            continue
        generated_path = str(entry.get("generated_path", "") or "").strip()
        if generated_path:
            entrypoints[
                (validation_root / generated_path).resolve(strict=False)
            ] = entry
    runtime_assets_by_target: dict[str, dict[str, dict[str, Any]]] = {}
    for entry in manifest.get("entrypoints") or []:
        if not isinstance(entry, dict):
            continue
        target_id = str(entry.get("run_target_id", "") or "").strip()
        if not target_id:
            continue
        assets = runtime_assets_by_target.setdefault(target_id, {})
        for asset in entry.get("runtime_assets") or []:
            if not isinstance(asset, dict):
                continue
            destination = str(asset.get("destination", "") or "").strip()
            if destination:
                assets.setdefault(destination, asset)
    if not entrypoints and not runtime_assets_by_target:
        return materialized

    for case in materialized.get("cases") or []:
        if not isinstance(case, dict):
            continue
        target_id = str(case.get("run_target_id", "") or "").strip()
        omitted = {
            str(value or "").strip()
            for value in case.get("omit_required_assets") or []
        }
        fixtures = case.get("fixtures")
        if not isinstance(fixtures, list):
            fixtures = []
            case["fixtures"] = fixtures
        fixtures_by_destination = {
            str(fixture.get("destination", "") or "").strip(): fixture
            for fixture in fixtures
            if isinstance(fixture, dict)
        }
        for destination, asset in runtime_assets_by_target.get(target_id, {}).items():
            if destination in omitted:
                continue
            source = "{blackbox_root}/" + str(asset.get("generated_path", "") or "")
            fixture = fixtures_by_destination.get(destination)
            if fixture is None:
                fixture = {"source": source, "destination": destination}
                fixtures.append(fixture)
                fixtures_by_destination[destination] = fixture
            else:
                fixture["source"] = source
        has_explicit_rust_args = "rust_args" in case or "rust_arg_sets" in case
        rule = case.get("pass") if isinstance(case.get("pass"), dict) else {}
        values = [
            str(case.get("command", "") or ""),
            *[str(value) for value in case.get("args") or []],
            str(rule.get("script", "") or ""),
        ]
        referenced_paths: set[Path] = set()
        for value in values:
            rendered = value.replace("{blackbox_root}", str(validation_root))
            try:
                tokens = shlex.split(rendered, posix=True)
            except ValueError:
                tokens = [rendered]
            for token in tokens:
                path = Path(token)
                if not path.is_absolute():
                    path = validation_root / path
                referenced_paths.add(path.resolve(strict=False))
        matches = sorted(referenced_paths & set(entrypoints), key=str)
        if not matches:
            continue
        entrypoint = entrypoints[matches[0]]
        if not has_explicit_rust_args:
            arg_sets = entrypoint.get("rust_arg_sets")
            if isinstance(arg_sets, list) and arg_sets and all(
                isinstance(values, list)
                and all(isinstance(value, str) for value in values)
                for values in arg_sets
            ):
                case["rust_arg_sets"] = copy.deepcopy(arg_sets)
        baseline_path = str(entrypoint.get("oracle_baseline_path", "") or "").strip()
        if baseline_path and rule.get("type") == "script":
            rule["oracle_baseline"] = "{blackbox_root}/" + baseline_path
    return materialized


def _collect_promoted_harness_binding_errors(
    candidate: dict[str, Any],
    *,
    validation_root: Path,
    manifest: dict[str, Any] | None,
) -> list[tuple[str, str]]:
    """Keep a verified harness attached to the run target used during C replay."""
    if not isinstance(manifest, dict):
        return []
    validation_root = Path(validation_root).resolve(strict=False)
    entrypoints: dict[Path, dict[str, Any]] = {}
    for entry in manifest.get("entrypoints") or []:
        if not isinstance(entry, dict):
            continue
        generated_path = str(entry.get("generated_path", "") or "").strip()
        if not generated_path:
            continue
        entrypoints[(validation_root / generated_path).resolve(strict=False)] = entry
    if not entrypoints:
        return []

    errors = []
    for index, case in enumerate(candidate.get("cases") or []):
        if not isinstance(case, dict):
            continue
        rule = case.get("pass") if isinstance(case.get("pass"), dict) else {}
        values = [
            str(case.get("command", "") or ""),
            *[str(value) for value in case.get("args") or []],
            str(rule.get("script", "") or ""),
        ]
        referenced_paths: set[Path] = set()
        for value in values:
            rendered = value.replace("{blackbox_root}", str(validation_root))
            try:
                tokens = shlex.split(rendered, posix=True)
            except ValueError:
                tokens = [rendered]
            for token in tokens:
                path = Path(token)
                if not path.is_absolute():
                    path = validation_root / path
                referenced_paths.add(path.resolve(strict=False))
        for path in sorted(referenced_paths & set(entrypoints), key=str):
            entry = entrypoints[path]
            expected_target = str(entry.get("run_target_id", "") or "").strip()
            actual_target = str(case.get("run_target_id", "") or "").strip()
            location = f"$.cases[{index}].run_target_id"
            if not expected_target:
                errors.append(
                    (
                        location,
                        f"promoted discovery harness {path.name} has no verified "
                        "run_target_id; rerun discovery under the current contract",
                    )
                )
            elif actual_target != expected_target:
                errors.append(
                    (
                        location,
                        f"case {case.get('name', index)} reuses promoted harness "
                        f"{path.name} and must use run_target_id={expected_target}, "
                        f"got {actual_target or '<missing>'}",
                    )
                )
            expected_arg_sets = entry.get("rust_arg_sets")
            if (
                isinstance(expected_arg_sets, list)
                and expected_arg_sets
                and ("rust_args" in case or "rust_arg_sets" in case)
            ):
                actual_arg_sets = (
                    case.get("rust_arg_sets")
                    if "rust_arg_sets" in case
                    else [case.get("rust_args")]
                )
                expected_keys = {
                    tuple(str(value) for value in values)
                    for values in expected_arg_sets
                    if isinstance(values, list)
                }
                actual_keys = {
                    tuple(str(value) for value in values)
                    for values in (actual_arg_sets or [])
                    if isinstance(values, list)
                }
                if actual_keys != expected_keys:
                    errors.append(
                        (
                            f"$.cases[{index}].rust_arg_sets",
                            f"case {case.get('name', index)} reuses promoted discovery "
                            f"harness {path.name}; its Rust argv sets are pipeline-owned "
                            f"and must match verified C invocations: "
                            f"{[list(values) for values in sorted(expected_keys)]}",
                        )
                    )
    return errors


def _validate_promoted_discovery_assets(
    validation_root: Path,
    *,
    manifest: dict[str, Any] | None = None,
) -> list[tuple[str, str]]:
    validation_root = Path(validation_root).resolve(strict=False)
    if not isinstance(manifest, dict):
        manifest_path = validation_root / "discovery_seeds" / "manifest.json"
        manifest, _ = _read_acceptance_plan_file(manifest_path)
    if not isinstance(manifest, dict):
        return []
    allowed_generated_root = (
        validation_root / "generated_oracles" / "discovery_verified"
    ).resolve(strict=False)
    allowed_seed_root = (validation_root / "discovery_seeds").resolve(
        strict=False
    )
    errors = []
    for index, asset in enumerate(manifest.get("assets") or []):
        if not isinstance(asset, dict):
            errors.append(
                (
                    f"discovery_seeds.assets[{index}]",
                    "promoted discovery asset manifest entry must be an object",
                )
            )
            continue
        expected_digest = str(asset.get("sha256", "") or "")
        for field_name, allowed_root in (
            ("seed_path", allowed_seed_root),
            ("generated_path", allowed_generated_root),
        ):
            relative = str(asset.get(field_name, "") or "")
            path = (validation_root / relative).resolve(strict=False)
            try:
                path.relative_to(allowed_root)
            except ValueError:
                errors.append(
                    (
                        f"discovery_seeds.assets[{index}].{field_name}",
                        f"{field_name} escapes its pipeline-owned root: {relative}",
                    )
                )
                continue
            if not path.is_file():
                errors.append(
                    (
                        f"discovery_seeds.assets[{index}].{field_name}",
                        f"pipeline-promoted discovery asset is missing: {relative}",
                    )
                )
                continue
            actual_digest = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
            if actual_digest != expected_digest:
                errors.append(
                    (
                        f"discovery_seeds.assets[{index}].{field_name}",
                        "pipeline-promoted discovery asset sha256 changed: "
                        f"expected {expected_digest}, actual {actual_digest}",
                    )
                )
    return errors


def _discovery_seed_prompt_payload(generated_asset_root: Path) -> dict[str, Any]:
    manifest_path = generated_asset_root.resolve(strict=False).parent / "discovery_seeds" / "manifest.json"
    manifest, _ = _read_acceptance_plan_file(manifest_path)
    return manifest if isinstance(manifest, dict) else {}


def _plan_agent_purity_error(
    result: Any,
    *,
    rust_project_root: Path,
    agent_workspace: Path,
) -> str:
    """Reject plan generation that inspected implementation-under-test output."""
    if not isinstance(result, dict):
        return ""
    rust_root = rust_project_root.resolve(strict=False)
    workspace = agent_workspace.resolve(strict=False)
    violations = []
    for call in result.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        name = str(call.get("name", "") or "")
        args = call.get("args") if isinstance(call.get("args"), dict) else {}
        if name in {"Bash", "run_command", "run_rust_debug_script", "Agent"}:
            violations.append(name or "tool")
            continue
        serialized = json.dumps(args, ensure_ascii=False, default=str)
        if str(rust_root) in serialized:
            violations.append(name or "tool")
            continue
        for key in ("file_path", "path", "cwd"):
            raw_path = args.get(key)
            if not isinstance(raw_path, str) or not raw_path.strip():
                continue
            candidate = Path(raw_path)
            if not candidate.is_absolute():
                candidate = workspace / candidate
            resolved_candidate = candidate.resolve(strict=False)
            try:
                resolved_candidate.relative_to(workspace)
            except ValueError:
                violations.append(name or "tool")
                break
            try:
                resolved_candidate.relative_to(rust_root)
                violations.append(name or "tool")
                break
            except ValueError:
                pass
        command = str(args.get("command", "") or "")
        if command and any(
            Path(argv[0]).name in {"cargo", "rustc"}
            for argv in _shell_command_argvs(command)
            if argv
        ):
            violations.append(name or "command")
    if not violations:
        return ""
    return (
        "plan generation purity violation: CC-MINI used shell/subagents or accessed a path outside the blackbox planning workspace via "
        + ", ".join(dict.fromkeys(violations))
        + "; derive the plan only from embedded original-C discovery evidence and write generated assets under generated_oracles"
    )


def _read_acceptance_plan_file(path: Path | None) -> Tuple[dict[str, Any] | None, str]:
    if path is None:
        return None, ""
    if not path.is_file():
        return None, f"plan file not found: {path}"
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"plan file is not valid JSON: {path}: {exc}"
    if not isinstance(parsed, dict):
        return None, f"plan file is not a JSON object: {path}"
    return parsed, ""


def _collect_project_context(*, project_root: Path, source_root: Path) -> str:
    blocks = []
    seen: set[Path] = set()

    for base in (project_root, source_root):
        for name in CONTEXT_FILE_NAMES:
            path = (base / name).resolve(strict=False)
            if path in seen or not path.is_file():
                continue
            seen.add(path)
            blocks.append(_context_block(path))

    for path in _find_main_source_files(source_root):
        resolved = path.resolve(strict=False)
        if resolved in seen:
            continue
        seen.add(resolved)
        blocks.append(_context_block(resolved))

    return "\n\n".join(blocks) if blocks else "(none)"


def _find_main_source_files(source_root: Path) -> List[Path]:
    if not source_root.is_dir():
        return []
    candidates = []
    for path in sorted(source_root.rglob("*.c")):
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if re.search(r"\b(?:int|void)\s+main\s*\(", text):
            candidates.append(path)
    return candidates[:5]


def _context_block(path: Path) -> str:
    return "\n".join([f"### {path}", _read_context_preview(path)])


def _read_context_preview(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError as exc:
        return f"[unreadable: {exc}]"
    if len(text) <= MAX_CONTEXT_PREVIEW_CHARS:
        return text
    return text[:MAX_CONTEXT_PREVIEW_CHARS] + "\n[truncated]"


def _read_preview(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError as exc:
        return f"[unreadable: {exc}]"
    if len(text) <= MAX_SCRIPT_PREVIEW_CHARS:
        return text
    return text[:MAX_SCRIPT_PREVIEW_CHARS] + "\n[truncated]"


def _first_json_object_slice(text: str) -> str:
    start = text.find("{")
    if start < 0:
        return ""
    depth = 0
    in_string = False
    escape = False
    for index in range(start, len(text)):
        ch = text[index]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    return ""
