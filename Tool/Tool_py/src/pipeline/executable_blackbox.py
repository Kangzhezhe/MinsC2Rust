"""Deterministic blackbox acceptance runner for executable translations."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .blackbox_schema import (
    blackbox_pass_rule_types,
    blackbox_schema_enum,
    blackbox_schema_property_enum,
    validate_blackbox_schema,
)
from .project_discovery import (
    _cleanup_new_workspace_processes,
    _evaluate_discovery_content_assertion,
    _workspace_process_ids,
)
from .managed_process import configured_process_memory_limit_bytes, run_managed_argv


ALLOWED_STRATEGIES = set(
    blackbox_schema_property_enum("acceptance_plan_candidate", "strategy")
)
STRATEGY_ALIASES = {
    "custom_command": "inline",
}
CASE_KIND_ALIASES = {
    "inline": "command",
}
ALLOWED_CASE_KINDS = set(
    blackbox_schema_property_enum("case_candidate", "kind")
)
ALLOWED_PASS_RULE_TYPES = frozenset(blackbox_pass_rule_types())
SEMANTIC_PASS_ORACLE_TRUST_LEVELS = {
    "T2_generated_c_validated",
    "T3_c_differential",
    "T4_upstream_trusted",
}
ALLOWED_PLACEHOLDERS = {
    "rust_binary",
    "rust_artifact",
    "oracle_binary",
    "work_dir",
    "project_root",
    "source_root",
    "rust_project_root",
    "blackbox_root",
}
FORBIDDEN_COMMAND_TOKENS = {
    "fuser",
    "halt",
    "killall",
    "pkill",
    "poweroff",
    "reboot",
    "shutdown",
    "sudo",
    "systemctl",
    "mount",
    "umount",
    "losetup",
    "curl",
    "wget",
    "nc",
}
SERVICE_MUTATING_ACTIONS = {
    "disable",
    "enable",
    "kill",
    "mask",
    "restart",
    "start",
    "stop",
}
SUPPORTED_CAPABILITY_PROFILES = set(
    blackbox_schema_property_enum("case_candidate", "capability_profile")
)
MAX_CAPTURE_CHARS = 20_000
SCRIPT_CONTENT_ASSERTION_TYPES = frozenset(
    blackbox_schema_enum("script_content_assertion_type")
)
SCRIPT_NON_CONTENT_ASSERTION_TYPES = frozenset(
    blackbox_schema_enum("script_non_content_assertion_type")
)
SCRIPT_ASSERTION_TYPES = (
    SCRIPT_CONTENT_ASSERTION_TYPES | SCRIPT_NON_CONTENT_ASSERTION_TYPES
)
SCRIPT_REPORT_STATUSES = frozenset(
    blackbox_schema_property_enum("script_assertion_report", "status")
)
DISCOVERY_COVERAGE_STATUSES = set(
    blackbox_schema_property_enum("test_point_coverage", "status")
)


@dataclass(frozen=True)
class PlanValidationResult:
    ok: bool
    message: str = ""
    issues: tuple[str, ...] = ()


def _generated_oracle_references(value: Any) -> set[str]:
    references: set[str] = set()
    if isinstance(value, dict):
        narrative_fields = {
            "analysis",
            "description",
            "message",
            "oracle_rationale",
            "rationale",
            "reason",
            "selected_strategy_reason",
            "target",
        }
        for key, inner in value.items():
            if str(key) in narrative_fields:
                continue
            references.update(_generated_oracle_references(inner))
    elif isinstance(value, list):
        for inner in value:
            references.update(_generated_oracle_references(inner))
    elif isinstance(value, str):
        for match in re.finditer(r"(?:\{blackbox_root\}/)?(generated_oracles/[A-Za-z0-9_./-]+)", value):
            references.add(Path(match.group(1)).as_posix())
    return references


def snapshot_generated_oracle_assets(
    blackbox_root: os.PathLike[str] | str,
    plan: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Snapshot immutable generated oracle assets for a locked plan.

    Leaf files remain individually listed for backwards compatibility. A
    referenced directory is additionally listed as one directory asset so a
    fixture that stages a directory can be locked without asking the planner
    to enumerate its implementation details.
    """
    root = Path(blackbox_root).resolve(strict=False)
    asset_root = root / "generated_oracles"
    if not asset_root.is_dir():
        return []
    referenced_directories: set[str] = set()
    if isinstance(plan, dict):
        for reference in _generated_oracle_references(plan):
            candidate = (root / reference).resolve(strict=False)
            try:
                candidate.relative_to(asset_root)
            except ValueError:
                continue
            if candidate.is_symlink():
                raise ValueError(f"generated oracle asset cannot be a symlink: {candidate}")
            if candidate.is_dir():
                referenced_directories.add(candidate.relative_to(root).as_posix())

    # Keep only the outermost referenced directory. Its tree fingerprint locks
    # the directory reference and contents; leaf entries below still preserve
    # the existing per-file mode checks.
    referenced_directories = {
        relative
        for relative in referenced_directories
        if not any(
            parent.as_posix() in referenced_directories
            for parent in Path(relative).parents
            if parent.as_posix() != "."
        )
    }

    manifest = []
    for path in sorted(asset_root.rglob("*")):
        if path.is_symlink():
            raise ValueError(f"generated oracle asset cannot be a symlink: {path}")
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        file_stat = path.stat()
        manifest.append(
            {
                "path": relative,
                "kind": "file",
                "sha256": "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest(),
                "mode": stat.S_IMODE(file_stat.st_mode),
                "size": int(file_stat.st_size),
            }
        )

    for relative in sorted(referenced_directories):
        candidate = root / relative
        fingerprint = _generated_oracle_asset_fingerprint(candidate)
        manifest.append(
            {
                "path": relative,
                "kind": "directory",
                "sha256": fingerprint["sha256"],
                "size": fingerprint["size"],
                "file_count": fingerprint["file_count"],
            }
        )
    manifest.sort(key=lambda entry: str(entry.get("path", "")))
    return manifest


def _path_content_fingerprint(path: Path) -> dict[str, Any]:
    """Return a deterministic byte-level fingerprint for one file or tree."""
    path = Path(path).resolve(strict=False)
    if path.is_symlink():
        raise ValueError(f"fixture provenance path cannot be a symlink: {path}")
    if path.is_file():
        data = path.read_bytes()
        return {
            "kind": "file",
            "sha256": "sha256:" + hashlib.sha256(data).hexdigest(),
            "size": len(data),
        }
    if not path.is_dir():
        raise FileNotFoundError(path)

    digest = hashlib.sha256()
    size = 0
    file_count = 0
    for child in sorted(path.rglob("*")):
        if child.is_symlink():
            raise ValueError(f"fixture provenance tree cannot contain symlinks: {child}")
        if not child.is_file():
            continue
        relative = child.relative_to(path).as_posix().encode("utf-8")
        data = child.read_bytes()
        digest.update(len(relative).to_bytes(8, "big"))
        digest.update(relative)
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
        size += len(data)
        file_count += 1
    return {
        "kind": "directory",
        "sha256": "sha256:" + digest.hexdigest(),
        "size": size,
        "file_count": file_count,
    }


def _generated_oracle_asset_fingerprint(path: Path) -> dict[str, Any]:
    """Fingerprint a locked asset, including empty directory structure."""
    path = Path(path).resolve(strict=False)
    if not path.is_dir():
        return _path_content_fingerprint(path)

    digest = hashlib.sha256()
    size = 0
    file_count = 0
    for child in sorted(path.rglob("*")):
        if child.is_symlink():
            raise ValueError(f"generated oracle tree cannot contain symlinks: {child}")
        relative = child.relative_to(path).as_posix().encode("utf-8")
        if child.is_dir():
            digest.update(b"D")
            digest.update(len(relative).to_bytes(8, "big"))
            digest.update(relative)
            continue
        if not child.is_file():
            continue
        data = child.read_bytes()
        digest.update(b"F")
        digest.update(len(relative).to_bytes(8, "big"))
        digest.update(relative)
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
        size += len(data)
        file_count += 1
    return {
        "kind": "directory",
        "sha256": "sha256:" + digest.hexdigest(),
        "size": size,
        "file_count": file_count,
    }


def validate_generated_oracle_assets(
    plan: dict[str, Any],
    *,
    blackbox_root: os.PathLike[str] | str,
    require_manifest: bool,
) -> PlanValidationResult:
    """Validate generated oracle paths, hashes, modes, and plan references."""
    references = _generated_oracle_references(plan)
    raw_manifest = plan.get("generated_oracle_assets")
    if raw_manifest is None:
        if require_manifest and references:
            return PlanValidationResult(False, "locked plan is missing generated_oracle_assets")
        return PlanValidationResult(True, "ok")
    if not isinstance(raw_manifest, list):
        return PlanValidationResult(False, "generated_oracle_assets must be a list")

    root = Path(blackbox_root).resolve(strict=False)
    asset_root = root / "generated_oracles"
    for reference in sorted(references):
        raw_reference = root / reference
        candidate = raw_reference.resolve(strict=False)
        try:
            candidate.relative_to(asset_root)
        except ValueError:
            return PlanValidationResult(
                False,
                f"generated oracle reference escapes root: {reference}",
            )
        if raw_reference.is_symlink() or not candidate.exists():
            return PlanValidationResult(
                False,
                f"referenced generated oracle asset is missing: {reference}",
            )
        if not candidate.is_file() and not candidate.is_dir():
            return PlanValidationResult(
                False,
                f"referenced generated oracle asset is not a file or directory: {reference}",
            )
    manifest_paths = set()
    for index, entry in enumerate(raw_manifest):
        if not isinstance(entry, dict):
            return PlanValidationResult(False, f"generated_oracle_assets[{index}] must be an object")
        relative_text = str(entry.get("path", "") or "").strip()
        relative = Path(relative_text)
        if relative.is_absolute() or not relative.parts or relative.parts[0] != "generated_oracles":
            return PlanValidationResult(
                False,
                f"generated_oracle_assets[{index}].path must stay under generated_oracles",
            )
        raw_candidate = root / relative
        candidate = raw_candidate.resolve(strict=False)
        try:
            candidate.relative_to(root / "generated_oracles")
        except ValueError:
            return PlanValidationResult(False, f"generated oracle asset path escapes root: {relative_text}")
        normalized = relative.as_posix()
        if normalized in manifest_paths:
            return PlanValidationResult(False, f"duplicate generated oracle asset: {normalized}")
        manifest_paths.add(normalized)
        if raw_candidate.is_symlink() or not candidate.exists():
            return PlanValidationResult(False, f"generated oracle asset is missing: {normalized}")
        declared_kind = str(entry.get("kind", "") or "").strip()
        actual_kind = "file" if candidate.is_file() else "directory" if candidate.is_dir() else ""
        if declared_kind and declared_kind not in {"file", "directory"}:
            return PlanValidationResult(False, f"generated oracle asset kind is invalid: {normalized}")
        if declared_kind and declared_kind != actual_kind:
            return PlanValidationResult(
                False,
                f"generated oracle asset kind changed: {normalized} (expected {declared_kind}, actual {actual_kind})",
            )
        if not actual_kind:
            return PlanValidationResult(False, f"generated oracle asset is not a file or directory: {normalized}")
        expected_digest = str(entry.get("sha256", "") or "")
        fingerprint = _generated_oracle_asset_fingerprint(candidate)
        actual_digest = fingerprint["sha256"]
        if expected_digest != actual_digest:
            return PlanValidationResult(False, f"generated oracle asset hash changed: {normalized}")
        if actual_kind == "file":
            try:
                expected_mode = int(entry.get("mode"))
            except (TypeError, ValueError):
                return PlanValidationResult(False, f"generated oracle asset mode is invalid: {normalized}")
            actual_mode = stat.S_IMODE(candidate.stat().st_mode)
            if expected_mode != actual_mode:
                return PlanValidationResult(False, f"generated oracle asset mode changed: {normalized}")
        try:
            expected_size = int(entry["size"])
        except (KeyError, TypeError, ValueError):
            return PlanValidationResult(False, f"generated oracle asset size is invalid: {normalized}")
        if expected_size != fingerprint["size"]:
            return PlanValidationResult(False, f"generated oracle asset size changed: {normalized}")
        if actual_kind == "directory":
            try:
                expected_file_count = int(entry["file_count"])
            except (KeyError, TypeError, ValueError):
                return PlanValidationResult(
                    False,
                    f"generated oracle directory file_count is invalid: {normalized}",
                )
            if expected_file_count != fingerprint["file_count"]:
                return PlanValidationResult(
                    False,
                    f"generated oracle directory file_count changed: {normalized}",
                )

    directory_manifest_paths = {
        path
        for path, entry in (
            (str(entry.get("path", "") or "").strip(), entry)
            for entry in raw_manifest
            if isinstance(entry, dict)
        )
        if path and str(entry.get("kind", "") or "").strip() == "directory"
    }
    missing_references = sorted(
        reference
        for reference in references
        if reference not in manifest_paths
        and not any(
            parent.as_posix() in directory_manifest_paths
            for parent in Path(reference).parents
            if parent.as_posix() != "."
        )
    )
    if missing_references:
        return PlanValidationResult(
            False,
            "generated oracle references are not locked: " + ", ".join(missing_references),
        )
    return PlanValidationResult(True, "ok")


def materialize_generated_oracle_assets(
    plan: dict[str, Any],
    *,
    source_blackbox_root: os.PathLike[str] | str,
    destination_blackbox_root: os.PathLike[str] | str,
) -> PlanValidationResult:
    """Copy locked oracle assets into another blackbox execution root."""
    source = Path(source_blackbox_root).resolve(strict=False)
    destination = Path(destination_blackbox_root).resolve(strict=False)
    validation = validate_generated_oracle_assets(
        plan,
        blackbox_root=source,
        require_manifest=True,
    )
    if not validation.ok:
        return validation
    destination_assets = destination / "generated_oracles"
    if destination_assets.exists():
        shutil.rmtree(destination_assets)
    for entry in plan.get("generated_oracle_assets") or []:
        relative = Path(str(entry.get("path", "") or ""))
        source_path = source / relative
        destination_path = destination / relative
        destination_path.parent.mkdir(parents=True, exist_ok=True)
        if str(entry.get("kind", "") or "").strip() == "directory" or source_path.is_dir():
            if destination_path.exists():
                shutil.rmtree(destination_path)
            shutil.copytree(source_path, destination_path, dirs_exist_ok=True)
        else:
            shutil.copy2(source_path, destination_path)
    return validate_generated_oracle_assets(
        plan,
        blackbox_root=destination,
        require_manifest=True,
    )


def normalize_acceptance_plan(plan: dict[str, Any]) -> dict[str, Any]:
    """Return a canonical copy of an executable blackbox plan."""
    normalized = copy.deepcopy(plan)
    strategy = str(normalized.get("strategy", "") or "").strip()
    normalized["strategy"] = STRATEGY_ALIASES.get(strategy, strategy)
    cases = normalized.get("cases")
    if isinstance(cases, list):
        for case in cases:
            if not isinstance(case, dict):
                continue
            kind = str(case.get("kind", "") or "").strip()
            if kind:
                case["kind"] = CASE_KIND_ALIASES.get(kind, kind)
    return normalized


def _validate_acceptance_plan_first(
    plan: dict[str, Any],
    *,
    blackbox_root: os.PathLike[str] | str,
    require_locked_assets: bool = False,
) -> PlanValidationResult:
    """Validate the static shape and safety constraints of a blackbox plan."""
    if not isinstance(plan, dict):
        return PlanValidationResult(False, "plan is not a JSON object")
    plan = normalize_acceptance_plan(plan)
    if plan.get("project_kind") != "executable":
        return PlanValidationResult(False, "project_kind must be executable")
    strategy = str(plan.get("strategy", "") or "")
    if strategy not in ALLOWED_STRATEGIES:
        return PlanValidationResult(False, f"unsupported strategy: {strategy}")

    constraints = plan.get("constraints") or {}
    if not isinstance(constraints, dict):
        return PlanValidationResult(False, "constraints must be an object")
    raw_profiles = constraints.get("capability_profiles", [])
    if not isinstance(raw_profiles, list):
        return PlanValidationResult(False, "constraints.capability_profiles must be a list")
    capability_profiles = {str(value) for value in raw_profiles}
    unsupported_profiles = sorted(capability_profiles - SUPPORTED_CAPABILITY_PROFILES)
    if unsupported_profiles:
        return PlanValidationResult(
            False,
            "unsupported capability profiles: " + ", ".join(unsupported_profiles),
        )

    rust_project_root = _path_value(plan.get("rust_project_root"))
    if not rust_project_root:
        return PlanValidationResult(False, "rust_project_root is required")
    rust_binary = plan.get("rust_binary")
    if not isinstance(rust_binary, dict):
        return PlanValidationResult(False, "rust_binary is required")
    build_command = str(rust_binary.get("build_command", "") or "").strip()
    if not build_command:
        return PlanValidationResult(False, "rust_binary.build_command is required")
    forbidden = _first_forbidden_command_token(build_command)
    if forbidden:
        return PlanValidationResult(False, f"forbidden command token in rust build command: {forbidden}")
    placeholder = _first_unknown_placeholder(build_command)
    if placeholder:
        return PlanValidationResult(False, f"unknown placeholder in rust build command: {placeholder}")
    placeholder = _first_unknown_placeholder(str(rust_binary.get("path", "") or ""))
    if placeholder:
        return PlanValidationResult(False, f"unknown placeholder in rust binary path: {placeholder}")

    oracle = plan.get("oracle") or {}
    if oracle and not isinstance(oracle, dict):
        return PlanValidationResult(False, "oracle must be an object")
    if isinstance(oracle, dict):
        for field_name in ("build_command", "binary_path"):
            value = str(oracle.get(field_name, "") or "")
            forbidden = _first_forbidden_command_token(value)
            if forbidden:
                return PlanValidationResult(False, f"forbidden command token in oracle {field_name}: {forbidden}")
            placeholder = _first_unknown_placeholder(value)
            if placeholder:
                return PlanValidationResult(False, f"unknown placeholder in oracle {field_name}: {placeholder}")
        if oracle.get("kind") == "generated_c_baseline":
            oracle_build_command = str(oracle.get("build_command", "") or "")
            if "{oracle_binary}" not in oracle_build_command:
                return PlanValidationResult(
                    False,
                    "generated_c_baseline build_command must target {oracle_binary}",
                )

    cases = plan.get("cases")
    if not isinstance(cases, list) or not cases:
        return PlanValidationResult(False, "at least one acceptance case is required")

    case_names: set[str] = set()
    for index, case in enumerate(cases):
        if not isinstance(case, dict):
            return PlanValidationResult(False, f"case[{index}] is not an object")
        name = str(case.get("name", "") or "").strip()
        if not name:
            return PlanValidationResult(False, f"case[{index}].name is required")
        if name in case_names:
            return PlanValidationResult(False, f"duplicate case name: {name}")
        case_names.add(name)
        capability_profile = str(case.get("capability_profile", "") or "").strip()
        if capability_profile and capability_profile not in capability_profiles:
            return PlanValidationResult(
                False,
                f"case {name} requires disabled capability profile: {capability_profile}",
            )
        kind = str(case.get("kind", "") or "").strip() or "script"
        if kind not in ALLOWED_CASE_KINDS:
            return PlanValidationResult(False, f"case {name} has unsupported kind: {kind}")
        command = _case_command(case)
        if not command:
            return PlanValidationResult(False, f"case {name} command is required")
        if (kind == "differential" or strategy == "differential") and not str(case.get("oracle_command", "") or "").strip():
            return PlanValidationResult(False, f"case {name} oracle_command is required for differential")
        for field_name in ("command", "oracle_command", "cwd"):
            value = str(case.get(field_name, "") or "")
            forbidden = _first_forbidden_command_token(value)
            if forbidden:
                return PlanValidationResult(False, f"forbidden command token in case {name}: {forbidden}")
            placeholder = _first_unknown_placeholder(value)
            if placeholder:
                return PlanValidationResult(False, f"unknown placeholder in case {name}: {placeholder}")
        args_validation = _validate_case_args(case, name=name)
        if not args_validation.ok:
            return args_validation
        fixtures_validation = _validate_case_fixtures(
            case,
            name=name,
            plan=plan,
            blackbox_root=Path(blackbox_root),
        )
        if not fixtures_validation.ok:
            return fixtures_validation
        if "args" in case:
            command_validation = _validate_argv_command(command)
            if not command_validation.ok:
                return PlanValidationResult(
                    False,
                    f"case {name} command with args is invalid: {command_validation.message}",
                )
        else:
            syntax_error = _shell_syntax_error(command)
            if syntax_error:
                return PlanValidationResult(
                    False,
                    f"case {name} command has invalid shell syntax: {syntax_error}; "
                    "put executable arguments in case.args instead of relying on shell quoting",
                )
        oracle_command = str(case.get("oracle_command", "") or "").strip()
        if oracle_command:
            if "oracle_args" in case or "args" in case:
                oracle_validation = _validate_argv_command(oracle_command)
                if not oracle_validation.ok:
                    return PlanValidationResult(
                        False,
                        f"case {name} oracle_command with args is invalid: {oracle_validation.message}",
                    )
            else:
                syntax_error = _shell_syntax_error(oracle_command)
                if syntax_error:
                    return PlanValidationResult(
                        False,
                        f"case {name} oracle_command has invalid shell syntax: {syntax_error}; "
                        "put executable arguments in case.oracle_args instead of relying on shell quoting",
                    )
        try:
            timeout = int(case.get("timeout_seconds", 0) or 0)
        except (TypeError, ValueError):
            timeout = 0
        if timeout <= 0:
            return PlanValidationResult(False, f"case {name} timeout_seconds must be positive")
        is_differential = kind == "differential" or strategy == "differential"
        pass_validation = _validate_pass_rule(
            case.get("pass"),
            require_exact_expected=not is_differential,
        )
        if not pass_validation.ok:
            return PlanValidationResult(False, f"case {name} pass rule invalid: {pass_validation.message}")
        if _case_uses_artifact_pass_rule(case) and "{rust_binary}" not in command:
            return PlanValidationResult(
                False,
                f"case {name} artifact pass rule must run {{rust_binary}} and produce the artifact in the same case command",
            )
        semantic_validation = _validate_case_semantic_oracle(case)
        if not semantic_validation.ok:
            return PlanValidationResult(False, f"case {name} {semantic_validation.message}")

    discovery_validation = _validate_discovery_coverage_contract(
        plan,
        case_names=case_names,
        blackbox_root=Path(blackbox_root),
    )
    if not discovery_validation.ok:
        return discovery_validation

    blackbox_path = Path(blackbox_root)
    try:
        blackbox_path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return PlanValidationResult(False, f"blackbox root is not writable: {exc}")

    asset_validation = validate_generated_oracle_assets(
        plan,
        blackbox_root=blackbox_path,
        require_manifest=require_locked_assets,
    )
    if not asset_validation.ok:
        return asset_validation

    return PlanValidationResult(True, "ok")


def validate_acceptance_plan(
    plan: dict[str, Any],
    *,
    blackbox_root: os.PathLike[str] | str,
    require_locked_assets: bool = False,
) -> PlanValidationResult:
    """Validate a plan and retain every independently determinable issue.

    The original validator remains the fast, dependency-ordered check. On a
    rejected plan this wrapper also validates each case in isolation and
    re-runs the cross-case contracts, so one malformed case cannot hide
    failures in the other cases.
    """
    first = _validate_acceptance_plan_first(
        plan,
        blackbox_root=blackbox_root,
        require_locked_assets=require_locked_assets,
    )
    if first.ok:
        return first

    unique: list[str] = []

    def add(message: str) -> None:
        value = str(message or "").strip()
        if value and value not in unique:
            unique.append(value)

    if first.issues:
        for issue in first.issues:
            add(issue)
    else:
        add(first.message)
    normalized = normalize_acceptance_plan(plan) if isinstance(plan, dict) else plan
    root_is_case_valid = (
        isinstance(normalized, dict)
        and normalized.get("project_kind") == "executable"
        and str(normalized.get("strategy", "") or "") in ALLOWED_STRATEGIES
        and isinstance(normalized.get("cases"), list)
    )
    if root_is_case_valid and not first.issues:
        for index, case in enumerate(normalized.get("cases") or []):
            if not isinstance(case, dict):
                continue
            isolated = copy.deepcopy(normalized)
            isolated["cases"] = [copy.deepcopy(case)]
            isolated.pop("project_discovery", None)
            isolated_analysis = isolated.get("plan_analysis")
            if isinstance(isolated_analysis, dict):
                isolated_analysis.pop("test_point_coverage", None)
            isolated_result = _validate_acceptance_plan_first(
                isolated,
                blackbox_root=blackbox_root,
                require_locked_assets=require_locked_assets,
            )
            if not isolated_result.ok:
                name = str(case.get("name", "") or f"case[{index}]")
                add(f"case {name}: {isolated_result.message}")

        case_names = {
            str(case.get("name", "") or "").strip()
            for case in normalized.get("cases") or []
            if isinstance(case, dict) and str(case.get("name", "") or "").strip()
        }
        discovery_result = _validate_discovery_coverage_contract(
            normalized,
            case_names=case_names,
            blackbox_root=Path(blackbox_root),
        )
        if not discovery_result.ok:
            for issue in discovery_result.issues or (discovery_result.message,):
                add(issue)
        asset_result = validate_generated_oracle_assets(
            normalized,
            blackbox_root=Path(blackbox_root),
            require_manifest=require_locked_assets,
        )
        if not asset_result.ok:
            add(asset_result.message)

    return PlanValidationResult(False, "; ".join(unique), tuple(unique))


def run_acceptance_plan(
    plan: dict[str, Any],
    *,
    blackbox_root: os.PathLike[str] | str,
    case_names: list[str] | None = None,
) -> dict[str, Any]:
    """Run a validated acceptance plan and return a deterministic report."""
    started = time.time()
    if isinstance(plan, dict):
        plan = normalize_acceptance_plan(plan)
    blackbox_path = Path(blackbox_root)
    validation = validate_acceptance_plan(
        plan,
        blackbox_root=blackbox_path,
        require_locked_assets=True,
    )
    if not validation.ok:
        return _base_report(
            plan,
            status="incomplete",
            semantic_status="incomplete",
            started=started,
            message=validation.message,
            build_result=None,
            oracle_build_result=None,
            cases=[],
        )

    all_cases = {
        str(case.get("name", "") or ""): case
        for case in plan.get("cases", [])
        if isinstance(case, dict)
    }
    selected_cases = list(plan.get("cases", []))
    if case_names is not None:
        if not case_names:
            return _base_report(
                plan,
                status="incomplete",
                semantic_status="incomplete",
                started=started,
                message="case_names must contain at least one case",
                build_result=None,
                oracle_build_result=None,
                cases=[],
            )
        unknown_names = [name for name in case_names if name not in all_cases]
        if unknown_names:
            return _base_report(
                plan,
                status="incomplete",
                semantic_status="incomplete",
                started=started,
                message="unknown case name(s): " + ", ".join(unknown_names),
                build_result=None,
                oracle_build_result=None,
                cases=[],
            )
        selected_cases = [all_cases[name] for name in case_names]
    execution_plan = copy.deepcopy(plan)
    execution_plan["cases"] = copy.deepcopy(selected_cases)

    blackbox_path.mkdir(parents=True, exist_ok=True)
    work_root = blackbox_path / "work"
    work_root.mkdir(parents=True, exist_ok=True)

    rust_project_root = Path(str(plan.get("rust_project_root"))).resolve(strict=False)
    rust_binary_config = plan.get("rust_binary") or {}
    rust_binary = _resolve_binary_path(rust_binary_config.get("path"), rust_project_root)
    context = _base_context(plan, blackbox_path, rust_project_root, rust_binary)

    build_result = _run_shell_command(
        _render_template(str(rust_binary_config.get("build_command", "")), context),
        cwd=rust_project_root,
        timeout_seconds=int(rust_binary_config.get("timeout_seconds", 300) or 300),
    )
    if build_result["returncode"] != 0:
        return _base_report(
            plan,
            status="fail",
            semantic_status="not_run",
            started=started,
            message="rust build failed",
            build_result=build_result,
            oracle_build_result=None,
            cases=[],
        )

    capability_error = _execution_capability_error(plan)
    if capability_error:
        return _base_report(
            plan,
            status="incomplete",
            semantic_status="incomplete",
            started=started,
            message=capability_error,
            build_result=build_result,
            oracle_build_result=None,
            cases=[],
        )

    oracle_build_result = None
    if _plan_uses_differential(execution_plan):
        oracle_config = plan.get("oracle") or {}
        oracle_build_command = str(oracle_config.get("build_command", "") or "").strip()
        if oracle_build_command:
            oracle_build_cwd = Path(
                str(oracle_config.get("build_cwd", "") or context["source_root"])
            ).resolve(strict=False)
            oracle_build_result = _run_shell_command(
                _render_template(oracle_build_command, context),
                cwd=oracle_build_cwd,
                timeout_seconds=int(oracle_config.get("timeout_seconds", 120) or 120),
            )
            if oracle_build_result["returncode"] != 0:
                return _base_report(
                    plan,
                    status="incomplete",
                    semantic_status="incomplete",
                    started=started,
                    message="oracle build failed",
                    build_result=build_result,
                    oracle_build_result=oracle_build_result,
                    cases=[],
                )
        elif not context.get("oracle_binary"):
            return _base_report(
                plan,
                status="incomplete",
                semantic_status="incomplete",
                started=started,
                message="differential oracle is not configured",
                build_result=build_result,
                oracle_build_result=None,
                cases=[],
            )

    case_reports = []
    for raw_case in selected_cases:
        baseline_processes = _workspace_process_ids(blackbox_path) | _workspace_process_ids(
            rust_project_root
        )
        case_report: dict[str, Any] = {}
        try:
            case_report = _run_case(
                raw_case,
                plan=plan,
                blackbox_root=blackbox_path,
                base_context=context,
            )
        finally:
            leaked_processes = sorted(
                set(_cleanup_new_workspace_processes(blackbox_path, baseline_processes))
                | set(_cleanup_new_workspace_processes(rust_project_root, baseline_processes))
                | set(_managed_cleaned_process_ids(case_report))
            )
        case_report["leaked_processes_cleaned"] = leaked_processes
        if leaked_processes:
            case_report["status"] = "fail"
            evaluation = case_report.get("pass_evaluation")
            if isinstance(evaluation, dict):
                evaluation["ok"] = False
                mismatches = evaluation.setdefault("mismatches", [])
                if isinstance(mismatches, list):
                    mismatches.append("background_process_leak")
        case_reports.append(case_report)

    report_message = ""
    report_warnings = []
    effective_oracle_trust = _effective_oracle_trust(plan, case_reports)
    # A focused run is an iteration gate for the selected cases.  Full discovery
    # coverage is evaluated only by the full plan run; otherwise a valid module
    # or single-case check is incorrectly reported as infrastructure-incomplete.
    coverage_gap = "" if case_names is not None else _semantic_coverage_gap(plan)
    if str(plan.get("strategy")) == "smoke_only":
        status = "incomplete"
        semantic_status = "incomplete"
    elif all(case.get("status") == "pass" for case in case_reports):
        trust_level = effective_oracle_trust["level"]
        if coverage_gap:
            status = "incomplete"
            semantic_status = "incomplete"
            report_message = coverage_gap
        elif trust_level and trust_level not in SEMANTIC_PASS_ORACLE_TRUST_LEVELS:
            trust_warning = f"weak oracle accepted by warning policy: {trust_level}"
            if _allow_weak_oracle_pass(plan):
                status = "pass"
                semantic_status = "pass"
                report_warnings.append(trust_warning)
            else:
                status = "incomplete"
                semantic_status = "incomplete"
                report_message = f"oracle trust level does not permit semantic pass: {trust_level}"
        else:
            status = "pass"
            semantic_status = "pass"
    elif any(case.get("status") == "fail" for case in case_reports):
        status = "fail"
        semantic_status = "fail"
    else:
        status = "incomplete"
        semantic_status = "incomplete"
        incomplete_messages = [
            str(case.get("message", "") or "")
            for case in case_reports
            if case.get("status") == "incomplete" and str(case.get("message", "") or "")
        ]
        report_message = "; ".join(dict.fromkeys(incomplete_messages))

    return _base_report(
        plan,
        status=status,
        semantic_status=semantic_status,
        started=started,
        message=report_message,
        build_result=build_result,
        oracle_build_result=oracle_build_result,
        cases=case_reports,
        warnings=report_warnings,
        oracle_trust=effective_oracle_trust,
    )


def write_blackbox_report(report: dict[str, Any], *, blackbox_root: os.PathLike[str] | str) -> None:
    """Persist JSON and Markdown reports for manual debugging."""
    root = Path(blackbox_root)
    root.mkdir(parents=True, exist_ok=True)
    (root / "blackbox_report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    (root / "blackbox_report.md").write_text(render_blackbox_report_markdown(report), encoding="utf-8")


def render_blackbox_report_markdown(report: dict[str, Any]) -> str:
    oracle_trust = report.get("oracle_trust") or {}
    lines = [
        "# Executable Blackbox Report",
        "",
        f"- status: `{report.get('status')}`",
        f"- semantic_status: `{report.get('semantic_status')}`",
        f"- strategy: `{report.get('strategy')}`",
        f"- build_status: `{(report.get('build') or {}).get('status')}`",
        f"- oracle_kind: `{oracle_trust.get('kind', '')}`",
        f"- oracle_trust_level: `{oracle_trust.get('level', '')}`",
        "",
        "## Cases",
        "",
    ]
    warnings = report.get("warnings") or []
    if warnings:
        lines[-2:] = ["## Warnings", ""]
        lines.extend(f"- {warning}" for warning in warnings)
        lines.extend(["", "## Cases", ""])
    cases = report.get("cases") or []
    if not cases:
        lines.append("- none")
    for case in cases:
        lines.append(
            f"- `{case.get('name')}`: `{case.get('status')}` "
            f"returncode=`{(case.get('result') or {}).get('returncode')}`"
        )
    backfill = report.get("backfill")
    if isinstance(backfill, dict):
        lines.extend(
            [
                "",
                "## Backfill",
                "",
                f"- status: `{'pass' if backfill.get('ok') else 'fail'}`",
                f"- message: {str(backfill.get('message', '') or '')}",
            ]
        )
        removed_functions = backfill.get("removed_functions") or []
        if removed_functions:
            lines.append(
                "- accepted removed function identities: "
                + ", ".join(f"`{name}`" for name in removed_functions)
            )
        normalized_retirements = backfill.get("normalized_retirements") or []
        if normalized_retirements:
            lines.append(
                "- normalized stale retirement annotations: "
                + ", ".join(f"`{name}`" for name in normalized_retirements)
            )
    roundtrip = report.get("backfill_roundtrip")
    if isinstance(roundtrip, dict):
        roundtrip_report = roundtrip.get("report") or {}
        lines.extend(
            [
                "",
                "## Backfill Roundtrip",
                "",
                f"- status: `{'pass' if roundtrip.get('ok') else 'fail'}`",
                f"- report_status: `{roundtrip_report.get('status', '')}`",
                f"- build_status: `{(roundtrip_report.get('build') or {}).get('status', '')}`",
                f"- message: {str(roundtrip.get('message', '') or roundtrip_report.get('message', '') or '')}",
            ]
        )
    revision_commit = report.get("revision_commit")
    if isinstance(revision_commit, dict):
        lines.extend(
            [
                "",
                "## Revision Commit",
                "",
                f"- status: `{'pass' if revision_commit.get('ok') else 'fail'}`",
                f"- message: {str(revision_commit.get('message', '') or '')}",
            ]
        )
    message = str(report.get("message", "") or "")
    if message:
        lines.extend(["", "## Message", "", message])
    return "\n".join(lines) + "\n"


def _case_run_target(case: dict[str, Any], plan: dict[str, Any]) -> dict[str, Any] | None:
    target_id = str(case.get("run_target_id", "") or "").strip()
    if not target_id:
        return None
    discovery = plan.get("project_discovery") or {}
    for target in discovery.get("run_targets") or []:
        if isinstance(target, dict) and str(target.get("id", "") or "") == target_id:
            return target
    return None


def _write_rust_invocation_launcher(
    work_dir: Path,
    *,
    actual_binary: Path,
    allowed_arg_sets: list[list[str]],
) -> Path:
    """Create a case-local launcher that rejects invented Rust CLI arguments.

    Exact argv values remain exact. Paths below a per-run directory created
    directly under the platform temporary directory retain their relative
    suffix while the run-specific directory name may change.
    """
    launcher = work_dir / "rust-invocation-contract.py"
    trace_path = work_dir / "rust-invocations.jsonl"
    source = (
        "#!/usr/bin/env python3\n"
        "import json\n"
        "import os\n"
        "import pathlib\n"
        "import sys\n"
        "import tempfile\n"
        f"actual = {str(actual_binary.resolve(strict=False))!r}\n"
        f"allowed = {allowed_arg_sets!r}\n"
        f"trace = pathlib.Path({str(trace_path)!r})\n"
        "temporary_root = pathlib.Path(tempfile.gettempdir()).resolve()\n"
        "received = sys.argv[1:]\n"
        "\n"
        "def temporary_path_parts(value):\n"
        "    path = pathlib.Path(value)\n"
        "    if not path.is_absolute():\n"
        "        return None\n"
        "    try:\n"
        "        relative = path.resolve(strict=False).relative_to(temporary_root)\n"
        "    except (OSError, ValueError):\n"
        "        return None\n"
        "    if len(relative.parts) < 2:\n"
        "        return None\n"
        "    return relative.parts[0], relative.parts[1:]\n"
        "\n"
        "def match_argv(expected, actual_argv):\n"
        "    if len(expected) != len(actual_argv):\n"
        "        return None\n"
        "    bindings = {}\n"
        "    used_dynamic_path = False\n"
        "    for expected_value, actual_value in zip(expected, actual_argv):\n"
        "        if expected_value == actual_value:\n"
        "            continue\n"
        "        expected_path = temporary_path_parts(expected_value)\n"
        "        actual_path = temporary_path_parts(actual_value)\n"
        "        if expected_path is None or actual_path is None:\n"
        "            return None\n"
        "        expected_root, expected_suffix = expected_path\n"
        "        actual_root, actual_suffix = actual_path\n"
        "        if expected_suffix != actual_suffix:\n"
        "            return None\n"
        "        bound_root = bindings.setdefault(expected_root, actual_root)\n"
        "        if bound_root != actual_root:\n"
        "            return None\n"
        "        used_dynamic_path = True\n"
        "    return {\n"
        "        'mode': 'temporary_path' if used_dynamic_path else 'exact',\n"
        "        'temporary_root_bindings': bindings,\n"
        "    }\n"
        "\n"
        "matched_allowed = None\n"
        "match_detail = None\n"
        "for candidate in allowed:\n"
        "    detail = match_argv(candidate, received)\n"
        "    if detail is not None:\n"
        "        matched_allowed = candidate\n"
        "        match_detail = detail\n"
        "        break\n"
        "contract_ok = matched_allowed is not None\n"
        "record = {\n"
        "    'argv': received,\n"
        "    'allowed_argv': allowed,\n"
        "    'contract_ok': contract_ok,\n"
        "    'matched_allowed_argv': matched_allowed,\n"
        "    'match': match_detail,\n"
        "    'pid': os.getpid(),\n"
        "}\n"
        "with trace.open('a', encoding='utf-8') as stream:\n"
        "    stream.write(json.dumps(record) + '\\n')\n"
        "if not contract_ok:\n"
        "    print(json.dumps({\n"
        "        'error': 'invocation_contract_mismatch',\n"
        "        'received_argv': received,\n"
        "        'allowed_argv': allowed,\n"
        "    }), file=sys.stderr)\n"
        "    raise SystemExit(126)\n"
        "os.execv(actual, [actual, *received])\n"
    )
    launcher.write_text(source, encoding="utf-8")
    launcher.chmod(0o700)
    return launcher


def _read_rust_target_invocations(work_dir: Path) -> tuple[list[dict[str, Any]], str]:
    trace_path = work_dir / "rust-invocations.jsonl"
    if not trace_path.is_file():
        return [], ""
    invocations = []
    try:
        lines = trace_path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        return [], f"cannot read Rust target invocation trace: {type(exc).__name__}: {exc}"
    for index, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError as exc:
            return [], (
                f"Rust target invocation trace line {index + 1} is invalid JSON: {exc}"
            )
        if not isinstance(item, dict) or not isinstance(item.get("argv"), list):
            return [], (
                f"Rust target invocation trace line {index + 1} must contain an argv array"
            )
        invocations.append(item)
    return invocations, ""


def _case_expected_rust_args(case: dict[str, Any], run_target: dict[str, Any]) -> list[str]:
    if str(_case_command(case)).strip() == "{rust_binary}":
        return [str(value) for value in (case.get("args") or [])]
    if "rust_args" in case:
        return [str(value) for value in (case.get("rust_args") or [])]
    return [str(value) for value in (run_target.get("argv") or [])[1:]]


def _case_allowed_rust_arg_sets(
    case: dict[str, Any],
    run_target: dict[str, Any],
) -> list[list[str]]:
    if str(_case_command(case)).strip() == "{rust_binary}":
        return [[str(value) for value in (case.get("args") or [])]]
    if "rust_arg_sets" in case:
        return [
            [str(value) for value in values]
            for values in (case.get("rust_arg_sets") or [])
        ]
    return [_case_expected_rust_args(case, run_target)]


def _render_argv_templates(
    arg_sets: list[list[str]],
    context: dict[str, str],
) -> list[list[str]]:
    return [
        [_render_path_template(str(value), context) for value in values]
        for values in arg_sets
    ]


def _capability_argv_prefix(case: dict[str, Any]) -> list[str]:
    profile = str(case.get("capability_profile", "") or "").strip()
    if profile != "network_namespace":
        return []
    return [
        "/usr/bin/unshare",
        "--net",
        "--",
        "/bin/sh",
        "-c",
        "/usr/bin/ip link set lo up && exec \"$@\"",
        "blackbox-network",
    ]


def _is_direct_script_command(command: str) -> bool:
    try:
        argv = shlex.split(str(command or ""), posix=True)
    except ValueError:
        return False
    return len(argv) == 1 and Path(argv[0]).suffix.lower() in {".py", ".sh"}


def _case_infrastructure_error(
    result: dict[str, Any],
    pass_evaluation: dict[str, Any],
) -> str:
    if result.get("infrastructure_error") is True:
        return str(result.get("stderr", "") or "case command could not be executed")
    infrastructure_mismatches = {
        "assertions_invalid",
        "content_assertion",
        "report_invalid",
        "report_missing",
        "result_write_error",
        "script_missing",
        "script_write_error",
    }
    mismatches = {
        str(value)
        for value in pass_evaluation.get("mismatches") or []
    }
    matched = sorted(mismatches & infrastructure_mismatches)
    if matched:
        detail = "blackbox oracle infrastructure is incomplete: " + ", ".join(matched)
        schema_errors = [
            str(value)
            for value in pass_evaluation.get("schema_errors") or []
            if str(value)
        ]
        if schema_errors:
            detail += "; report schema errors: " + "; ".join(schema_errors)
        if "content_assertion" in matched:
            allowed = sorted(SCRIPT_CONTENT_ASSERTION_TYPES)
            detail += "; allowed content assertion types: " + ", ".join(allowed)
        return detail
    return ""


def _script_result_has_target_timeout(
    script_result: dict[str, Any],
    *,
    rust_binary: str = "",
) -> bool:
    detail = "\n".join(
        (
            str(script_result.get("stdout", "") or ""),
            str(script_result.get("stderr", "") or ""),
        )
    )
    if not (
        "subprocess.TimeoutExpired" in detail
        or ("TimeoutExpired:" in detail and "timed out after" in detail)
    ):
        return False
    target = str(rust_binary or "").strip()
    if target and target in detail:
        return True
    return "rust-invocation-contract.py" in detail


def case_has_target_timeout_evidence(case: dict[str, Any]) -> bool:
    """Return whether an incomplete case contains attributable Rust target timeout evidence."""
    if not isinstance(case, dict):
        return False
    evaluation = case.get("pass_evaluation") or {}
    if not isinstance(evaluation, dict):
        return False
    if evaluation.get("target_timeout") is True:
        return True
    mismatches = {
        str(value)
        for value in evaluation.get("mismatches") or []
    }
    if "target_timeout" in mismatches:
        return True
    if "report_missing" not in mismatches:
        return False
    script_result = evaluation.get("script_result") or {}
    return isinstance(script_result, dict) and _script_result_has_target_timeout(
        script_result
    )


def _execution_capability_error(plan: dict[str, Any]) -> str:
    profiles = {
        str(case.get("capability_profile", "") or "").strip()
        for case in plan.get("cases") or []
        if isinstance(case, dict)
    }
    if "network_namespace" not in profiles:
        return ""
    prefix = _capability_argv_prefix({"capability_profile": "network_namespace"})
    try:
        result = subprocess.run(
            prefix + ["/bin/true"],
            shell=False,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"required capability network_namespace is unavailable: {type(exc).__name__}: {exc}"
    if result.returncode != 0:
        detail = str(result.stderr or result.stdout or "").strip()
        return (
            "required capability network_namespace is unavailable: "
            + (detail or f"preflight exited {result.returncode}")
        )
    return ""


def _run_case(
    case: dict[str, Any],
    *,
    plan: dict[str, Any],
    blackbox_root: Path,
    base_context: dict[str, str],
) -> dict[str, Any]:
    name = _safe_name(str(case.get("name", "case") or "case"))
    work_dir = blackbox_root / "work" / name
    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    context = dict(base_context)
    context["work_dir"] = str(work_dir)
    context["rust_artifact"] = str(
        base_context.get("rust_artifact", base_context["rust_binary"])
    )

    fixture_error = _materialize_case_fixtures(case, context=context, work_dir=work_dir)
    if fixture_error:
        result = {
            "command": "",
            "returncode": 1,
            "stdout": "",
            "stderr": fixture_error,
            "elapsed_seconds": 0,
            "infrastructure_error": True,
        }
        return {
            "name": name,
            "kind": str(case.get("kind", "") or "script"),
            "status": "incomplete",
            "command": "",
            "cwd": str(work_dir),
            "result": result,
            "pass_evaluation": {
                "type": "fixture_setup",
                "ok": False,
                "mismatches": ["fixture_setup"],
            },
            "message": fixture_error,
        }

    run_target = _case_run_target(case, plan)
    if run_target is not None:
        base_args = [
            _render_path_template(str(value), context)
            for value in (run_target.get("argv") or [])[1:]
        ]
        allowed_arg_sets = _render_argv_templates(
            _case_allowed_rust_arg_sets(case, run_target),
            context,
        )
        context["rust_binary"] = str(
            _write_rust_invocation_launcher(
                work_dir,
                actual_binary=Path(base_context["rust_binary"]),
                allowed_arg_sets=allowed_arg_sets,
            )
        )
        context["target_argv_json"] = json.dumps(
            [context["rust_binary"], *base_args],
            ensure_ascii=False,
        )
        context["rust_arg_sets_json"] = json.dumps(
            allowed_arg_sets,
            ensure_ascii=False,
        )
        context["target_cwd"] = str(work_dir)
    elif plan.get("project_discovery"):
        # Auxiliary cases may inspect the artifact, but do not receive an executable capability.
        context["rust_binary"] = ""
        context["target_argv_json"] = "[]"
        context["target_cwd"] = str(work_dir)

    cwd = Path(_render_template(str(case.get("cwd", "{work_dir}") or "{work_dir}"), context))
    timeout_seconds = int(case.get("timeout_seconds", 120) or 120)
    kind = str(case.get("kind", "") or "script")

    if kind == "differential" or str(plan.get("strategy", "")) == "differential":
        return _run_differential_case(case, context=context, cwd=cwd, timeout_seconds=timeout_seconds)

    command = _render_template(_case_command(case), context)
    case_env = os.environ.copy()
    case_env.update(
        {
            "BLACKBOX_WORK_DIR": str(work_dir),
            "BLACKBOX_RUST_BINARY": context.get("rust_binary", ""),
            "BLACKBOX_TARGET_BINARY": context.get("rust_binary", ""),
            "BLACKBOX_TARGET_ARGV_JSON": context.get("target_argv_json", "[]"),
            "BLACKBOX_TARGET_CWD": context.get("target_cwd", str(work_dir)),
            "BLACKBOX_RUST_ARTIFACT": context.get("rust_artifact", ""),
            "BLACKBOX_PROJECT_ROOT": context.get("project_root", ""),
            "BLACKBOX_SOURCE_ROOT": context.get("source_root", ""),
            "BLACKBOX_RUST_PROJECT_ROOT": context.get("rust_project_root", ""),
            "BLACKBOX_RESULT_JSON": str(work_dir / "command_result.json"),
            "BLACKBOX_RUST_ARGS_JSON": json.dumps(
                (
                    _render_argv_templates(
                        [_case_expected_rust_args(case, run_target)],
                        context,
                    )[0]
                    if run_target is not None
                    else []
                ),
                ensure_ascii=False,
            ),
            "BLACKBOX_RUST_ARG_SETS_JSON": context.get(
                "rust_arg_sets_json",
                "[]",
            ),
        }
    )
    argv_prefix = _capability_argv_prefix(case)
    rule = case.get("pass") if isinstance(case.get("pass"), dict) else {}
    input_text = str(case.get("stdin", "")) if "stdin" in case else None
    if str(rule.get("type", "") or "") == "script":
        case_env["BLACKBOX_REPORT_JSON"] = str(
            _resolve_artifact_path(str(rule.get("report", "") or "oracle_report.json"), context)
        )
    if "args" in case:
        args = [
            _render_path_template(str(value), context)
            for value in case.get("args", [])
        ]
        result = _run_argv_command(
            command,
            args,
            cwd=cwd,
            timeout_seconds=timeout_seconds,
            env=case_env,
            argv_prefix=argv_prefix,
            input_text=input_text,
        )
        rendered_command = str(result.get("command", "") or "")
    else:
        if _is_direct_script_command(command):
            result = _run_argv_command(
                command,
                [],
                cwd=cwd,
                timeout_seconds=timeout_seconds,
                env=case_env,
                argv_prefix=argv_prefix,
                input_text=input_text,
            )
        else:
            result = _run_shell_command(
                command,
                cwd=cwd,
                timeout_seconds=timeout_seconds,
                env=case_env,
                argv_prefix=argv_prefix,
                input_text=input_text,
            )
        rendered_command = str(result.get("command", command) or command)
    pass_evaluation = _evaluate_case_pass(case, result, context)
    target_invocations = []
    target_invocation_error = ""
    if run_target is not None:
        target_invocations, target_invocation_error = (
            _read_rust_target_invocations(work_dir)
        )
        if target_invocation_error or not target_invocations:
            pass_evaluation["ok"] = False
            mismatches = pass_evaluation.setdefault("mismatches", [])
            if isinstance(mismatches, list):
                mismatches.append("target_not_invoked")
    contract_failures = [
        invocation
        for invocation in target_invocations
        if invocation.get("contract_ok") is False
    ]
    if contract_failures:
        pass_evaluation["ok"] = False
        mismatches = pass_evaluation.setdefault("mismatches", [])
        if (
            isinstance(mismatches, list)
            and "invocation_contract_mismatch" not in mismatches
        ):
            mismatches.append("invocation_contract_mismatch")
        pass_evaluation["failure_code"] = "invocation_contract_mismatch"
        pass_evaluation["invocation_contract_failures"] = contract_failures
    infrastructure_error = _case_infrastructure_error(result, pass_evaluation)
    if run_target is not None and (target_invocation_error or not target_invocations):
        infrastructure_error = (
            target_invocation_error
            or "blackbox harness did not invoke the pipeline-controlled Rust target"
        )
    if pass_evaluation["ok"]:
        status = "pass"
    elif infrastructure_error:
        status = "incomplete"
    else:
        status = "fail"
    report = {
        "name": name,
        "kind": kind,
        "status": status,
        "command": rendered_command,
        **({"argv": result.get("argv", [])} if "argv" in result else {}),
        "cwd": str(cwd),
        "result": result,
        "pass_evaluation": pass_evaluation,
    }
    if run_target is not None:
        report["target_invocations"] = target_invocations
    failure_code = str(pass_evaluation.get("failure_code", "") or "")
    if failure_code:
        report["failure_code"] = failure_code
    if infrastructure_error:
        report["message"] = infrastructure_error
    elif contract_failures:
        report["message"] = str(result.get("stderr", "") or "").strip()
    elif pass_evaluation.get("target_timeout") is True:
        report["message"] = "blackbox Rust target timed out: target_timeout"
    return report


def _run_differential_case(
    case: dict[str, Any],
    *,
    context: dict[str, str],
    cwd: Path,
    timeout_seconds: int,
) -> dict[str, Any]:
    name = _safe_name(str(case.get("name", "case") or "case"))
    rust_command = _render_template(_case_command(case), context)
    oracle_command = _render_template(str(case.get("oracle_command", "") or ""), context)
    if not oracle_command:
        return {
            "name": name,
            "kind": "differential",
            "status": "incomplete",
            "message": "differential case requires oracle_command",
        }

    if "args" in case:
        rust_args = [_render_template(str(value), context) for value in case.get("args", [])]
        oracle_args = [
            _render_template(str(value), context)
            for value in case.get("oracle_args", case.get("args", []))
        ]
        rust_result = _run_argv_command(
            rust_command,
            rust_args,
            cwd=cwd,
            timeout_seconds=timeout_seconds,
        )
        oracle_result = _run_argv_command(
            oracle_command,
            oracle_args,
            cwd=cwd,
            timeout_seconds=timeout_seconds,
        )
    else:
        rust_result = _run_shell_command(rust_command, cwd=cwd, timeout_seconds=timeout_seconds)
        oracle_result = _run_shell_command(oracle_command, cwd=cwd, timeout_seconds=timeout_seconds)
    comparison = _compare_results(rust_result, oracle_result)
    return {
        "name": name,
        "kind": "differential",
        "status": "pass" if comparison["ok"] else "fail",
        "command": str(rust_result.get("command", rust_command)),
        "oracle_command": str(oracle_result.get("command", oracle_command)),
        **({"argv": rust_result.get("argv", [])} if "argv" in rust_result else {}),
        **(
            {"oracle_argv": oracle_result.get("argv", [])}
            if "argv" in oracle_result
            else {}
        ),
        "cwd": str(cwd),
        "result": rust_result,
        "oracle_result": oracle_result,
        "comparison": comparison,
    }


def _run_shell_command(
    command: str,
    *,
    cwd: Path,
    timeout_seconds: int,
    env: dict[str, str] | None = None,
    argv_prefix: list[str] | None = None,
    input_text: str | None = None,
) -> dict[str, Any]:
    started = time.time()
    try:
        invocation = list(argv_prefix or []) + ["/bin/sh", "-c", command]
        proc = run_managed_argv(
            invocation,
            cwd=str(cwd),
            env=env,
            timeout_seconds=timeout_seconds,
            memory_limit_bytes=configured_process_memory_limit_bytes(env),
            input_text=input_text,
        )
        return {
            "command": command,
            "returncode": int(proc.returncode),
            "stdout": _clip(proc.stdout),
            "stderr": _clip(proc.stderr),
            "elapsed_seconds": proc.elapsed_seconds,
            **(
                {"background_processes_cleaned": list(proc.background_process_ids)}
                if proc.background_process_ids
                else {}
            ),
        }
    except OSError as exc:
        return {
            "command": command,
            "returncode": 1,
            "stdout": "",
            "stderr": f"{type(exc).__name__}: {exc}",
            "elapsed_seconds": round(time.time() - started, 3),
            "infrastructure_error": True,
        }


def _run_argv_command(
    command: str,
    args: list[str],
    *,
    cwd: Path,
    timeout_seconds: int,
    env: dict[str, str] | None = None,
    argv_prefix: list[str] | None = None,
    input_text: str | None = None,
) -> dict[str, Any]:
    started = time.time()
    try:
        command_argv = shlex.split(command, posix=True)
        if len(command_argv) == 1:
            suffix = Path(command_argv[0]).suffix.lower()
            if suffix == ".py":
                command_argv.insert(0, "python3")
            elif suffix == ".sh":
                command_argv.insert(0, "bash")
        argv = list(argv_prefix or []) + command_argv + list(args)
    except ValueError as exc:
        return {
            "command": command,
            "argv": [],
            "returncode": 2,
            "stdout": "",
            "stderr": f"invalid argv command: {exc}",
            "elapsed_seconds": round(time.time() - started, 3),
        }
    rendered = shlex.join(argv)
    try:
        proc = run_managed_argv(
            argv,
            cwd=str(cwd),
            env=env,
            timeout_seconds=timeout_seconds,
            memory_limit_bytes=configured_process_memory_limit_bytes(env),
            input_text=input_text,
        )
        return {
            "command": rendered,
            "argv": argv,
            "returncode": int(proc.returncode),
            "stdout": _clip(proc.stdout),
            "stderr": _clip(proc.stderr),
            "elapsed_seconds": proc.elapsed_seconds,
            **(
                {"background_processes_cleaned": list(proc.background_process_ids)}
                if proc.background_process_ids
                else {}
            ),
        }
    except OSError as exc:
        return {
            "command": rendered,
            "argv": argv,
            "returncode": 1,
            "stdout": "",
            "stderr": f"{type(exc).__name__}: {exc}",
            "elapsed_seconds": round(time.time() - started, 3),
            "infrastructure_error": True,
        }


def _managed_cleaned_process_ids(value: Any) -> set[int]:
    cleaned: set[int] = set()
    if isinstance(value, dict):
        for raw_pid in value.get("background_processes_cleaned") or []:
            try:
                cleaned.add(int(raw_pid))
            except (TypeError, ValueError):
                continue
        for nested in value.values():
            cleaned.update(_managed_cleaned_process_ids(nested))
    elif isinstance(value, list):
        for nested in value:
            cleaned.update(_managed_cleaned_process_ids(nested))
    return cleaned


def _base_report(
    plan: dict[str, Any],
    *,
    status: str,
    semantic_status: str,
    started: float,
    message: str,
    build_result: dict[str, Any] | None,
    oracle_build_result: dict[str, Any] | None,
    cases: list[dict[str, Any]],
    warnings: list[str] | None = None,
    oracle_trust: dict[str, str] | None = None,
) -> dict[str, Any]:
    build_status = "not_run"
    if build_result is not None:
        build_status = "pass" if int(build_result.get("returncode", 1)) == 0 else "fail"
    oracle_status = "not_run"
    if oracle_build_result is not None:
        oracle_status = "pass" if int(oracle_build_result.get("returncode", 1)) == 0 else "fail"
    return {
        "schema_version": 1,
        "status": status,
        "semantic_status": semantic_status,
        "strategy": plan.get("strategy", ""),
        "message": message,
        "elapsed_seconds": round(time.time() - started, 3),
        "build": {
            "status": build_status,
            "result": build_result,
        },
        "oracle_build": {
            "status": oracle_status,
            "result": oracle_build_result,
        },
        "oracle_trust": copy.deepcopy(oracle_trust or _oracle_trust(plan)),
        "coverage": {
            "assessment": copy.deepcopy(
                ((plan.get("plan_analysis") or {}).get("coverage_assessment") or {})
            ),
            "test_point_coverage": copy.deepcopy(
                ((plan.get("plan_analysis") or {}).get("test_point_coverage") or [])
            ),
            "project_discovery": copy.deepcopy(plan.get("project_discovery") or {}),
        },
        "warnings": list(warnings or []),
        "cases": cases,
    }


def _oracle_trust(plan: dict[str, Any]) -> dict[str, str]:
    oracle = plan.get("oracle") or {}
    if not isinstance(oracle, dict):
        return {"level": "", "kind": ""}
    return {
        "level": str(oracle.get("trust_level", "") or "").strip(),
        "kind": str(oracle.get("kind", "") or "").strip(),
    }


def _effective_oracle_trust(
    plan: dict[str, Any],
    case_reports: list[dict[str, Any]],
) -> dict[str, str]:
    """Upgrade trust only when locked C evidence covers every required point."""
    original = _oracle_trust(plan)
    if original.get("level") in {
        "T2_generated_c_validated",
        "T3_c_differential",
        "T4_upstream_trusted",
    }:
        return original
    discovery = plan.get("project_discovery")
    if not isinstance(discovery, dict):
        return original
    required_points = {
        str(point.get("id", "") or "")
        for point in discovery.get("test_points") or []
        if isinstance(point, dict)
        and point.get("priority") == "required"
        and point.get("verified_on_c") is True
        and str(point.get("id", "") or "")
    }
    if not required_points:
        return original
    cases_by_name = {
        str(case.get("name", "") or ""): case
        for case in plan.get("cases") or []
        if isinstance(case, dict)
    }
    covered: set[str] = set()
    for report in case_reports:
        if not isinstance(report, dict) or report.get("status") != "pass":
            continue
        evaluation = report.get("pass_evaluation")
        provenance = (
            evaluation.get("oracle_baseline_validation")
            if isinstance(evaluation, dict)
            else None
        )
        if not isinstance(provenance, dict) or provenance.get("status") != "pass":
            continue
        case = cases_by_name.get(str(report.get("name", "") or ""), {})
        declared = {
            str(value)
            for value in case.get("covers") or []
            if str(value)
        }
        observed = {
            str(value)
            for value in provenance.get("verified_test_point_ids") or []
            if str(value)
        }
        covered.update(observed & declared)
    if required_points.issubset(covered):
        return {
            "kind": "discovery_c_replay",
            "level": "T2_generated_c_validated",
        }
    return original


def _allow_weak_oracle_pass(plan: dict[str, Any]) -> bool:
    policy = plan.get("acceptance_policy") or {}
    return isinstance(policy, dict) and policy.get("allow_weak_oracle_pass") is True


def _validate_discovery_coverage_contract_first(
    plan: dict[str, Any],
    *,
    case_names: set[str],
    blackbox_root: Path,
) -> PlanValidationResult:
    discovery = plan.get("project_discovery")
    if not discovery:
        return PlanValidationResult(True, "ok")
    if not isinstance(discovery, dict):
        return PlanValidationResult(False, "project_discovery must be an object")
    if int(discovery.get("schema_version", 0) or 0) != 1:
        return PlanValidationResult(False, "project_discovery.schema_version must be 1")
    fingerprint = str(discovery.get("inventory_fingerprint", "") or "").strip()
    if not fingerprint:
        return PlanValidationResult(False, "project_discovery.inventory_fingerprint is required")

    points = discovery.get("test_points")
    if not isinstance(points, list):
        return PlanValidationResult(False, "project_discovery.test_points must be a list")
    point_map: dict[str, dict[str, Any]] = {}
    for index, point in enumerate(points):
        if not isinstance(point, dict):
            return PlanValidationResult(False, f"project_discovery.test_points[{index}] must be an object")
        point_id = str(point.get("id", "") or "").strip()
        if not point_id:
            return PlanValidationResult(False, f"project_discovery.test_points[{index}].id is required")
        if point_id in point_map:
            return PlanValidationResult(False, f"duplicate project discovery test point: {point_id}")
        point_map[point_id] = point

    run_targets = discovery.get("run_targets") or []
    if not isinstance(run_targets, list):
        return PlanValidationResult(False, "project_discovery.run_targets must be a list")
    run_target_map: dict[str, dict[str, Any]] = {}
    for index, target in enumerate(run_targets):
        if not isinstance(target, dict):
            return PlanValidationResult(False, f"project_discovery.run_targets[{index}] must be an object")
        target_id = str(target.get("id", "") or "").strip()
        argv = target.get("argv")
        if not target_id or not isinstance(argv, list) or not argv:
            return PlanValidationResult(
                False,
                f"project_discovery.run_targets[{index}] requires id and non-empty argv",
            )
        if target_id in run_target_map:
            return PlanValidationResult(False, f"duplicate project discovery run target: {target_id}")
        run_target_map[target_id] = target

    analysis = plan.get("plan_analysis")
    if not isinstance(analysis, dict):
        return PlanValidationResult(False, "discovery-backed plan requires plan_analysis")
    if str(analysis.get("discovery_fingerprint", "") or "") != fingerprint:
        return PlanValidationResult(False, "plan discovery fingerprint does not match locked project discovery")
    coverage = analysis.get("test_point_coverage")
    if not isinstance(coverage, list):
        return PlanValidationResult(False, "discovery-backed plan requires plan_analysis.test_point_coverage")

    case_map = {
        str(case.get("name", "") or ""): case
        for case in plan.get("cases") or []
        if isinstance(case, dict)
    }
    missing_run_targets = sorted(
        case_name
        for case_name, case in case_map.items()
        if not str(case.get("run_target_id", "") or "").strip()
        and _case_references_rust_binary(
            case,
            plan=plan,
            blackbox_root=blackbox_root,
        )
    )
    if missing_run_targets:
        return PlanValidationResult(
            False,
            "cases execute BLACKBOX_RUST_BINARY/{rust_binary} and must each reference a "
            "discovery run target: "
            + ", ".join(missing_run_targets),
        )
    for case_name, case in case_map.items():
        run_target_id = str(case.get("run_target_id", "") or "").strip()
        if run_target_id and run_target_id not in run_target_map:
            return PlanValidationResult(
                False,
                f"case {case_name}.run_target_id must reference a discovery run target",
            )
        if not run_target_id and (
            case.get("interaction_contract") is not None
            or str(case.get("capability_profile", "") or "").strip()
        ):
            return PlanValidationResult(
                False,
                f"auxiliary case {case_name} without run_target_id must not declare "
                "interaction_contract or capability_profile",
            )
    for case_name, case in case_map.items():
        if run_target_map:
            run_target_id = str(case.get("run_target_id", "") or "").strip()
            if not run_target_id:
                if case.get("interaction_contract") is not None or str(
                    case.get("capability_profile", "") or ""
                ).strip():
                    return PlanValidationResult(
                        False,
                        f"auxiliary case {case_name} without run_target_id must not declare "
                        "interaction_contract or capability_profile",
                    )
            elif run_target_id not in run_target_map:
                return PlanValidationResult(
                    False,
                    f"case {case_name}.run_target_id must reference a discovery run target",
                )
            else:
                run_target_errors: list[str] = []
                raw_rust_args = case.get("rust_args")
                raw_rust_arg_sets = case.get("rust_arg_sets")
                if raw_rust_args is not None and (
                    not isinstance(raw_rust_args, list)
                    or any(not isinstance(value, str) for value in raw_rust_args)
                ):
                    run_target_errors.append("rust_args must be a list of strings")
                if raw_rust_arg_sets is not None and (
                    not isinstance(raw_rust_arg_sets, list)
                    or not raw_rust_arg_sets
                    or any(
                        not isinstance(values, list)
                        or any(not isinstance(value, str) for value in values)
                        for values in raw_rust_arg_sets
                    )
                ):
                    run_target_errors.append(
                        "rust_arg_sets must be a non-empty list of string lists"
                    )
                if raw_rust_args is not None and raw_rust_arg_sets is not None:
                    run_target_errors.append(
                        "declare either rust_args or rust_arg_sets, not both"
                    )
                if (
                    str(case.get("command", "") or "").strip() == "{rust_binary}"
                    and raw_rust_args is not None
                    and [str(value) for value in raw_rust_args]
                    != [str(value) for value in (case.get("args") or [])]
                ):
                    run_target_errors.append(
                        "direct rust_binary case rust_args must equal case.args"
                    )
                if (
                    str(case.get("command", "") or "").strip() == "{rust_binary}"
                    and raw_rust_arg_sets is not None
                    and raw_rust_arg_sets
                    != [[str(value) for value in (case.get("args") or [])]]
                ):
                    run_target_errors.append(
                        "direct rust_binary case rust_arg_sets must contain only case.args"
                    )
                if (
                    str(case.get("command", "") or "").strip() != "{rust_binary}"
                    and _case_references_rust_binary(
                        case,
                        plan=plan,
                        blackbox_root=blackbox_root,
                    )
                    and raw_rust_args is None
                    and raw_rust_arg_sets is None
                ):
                    default_args = [
                        str(value) for value in run_target_map[run_target_id]["argv"][1:]
                    ]
                    if default_args:
                        run_target_errors.append(
                            "harness/wrapper must declare rust_args explicitly; omitted rust_args "
                            f"would use discovery defaults {default_args}"
                        )
                run_target = run_target_map[run_target_id]
                if (
                    str(run_target.get("kind", "") or "") == "service"
                    or str(run_target.get("lifecycle", "") or "") == "long_running"
                ):
                    if str(case.get("capability_profile", "") or "") != "network_namespace":
                        run_target_errors.append("service target requires capability_profile=network_namespace")
                    interaction_contract = run_target.get("interaction_contract")
                    if not isinstance(interaction_contract, dict):
                        run_target_errors.append(
                            f"service run target {run_target_id} requires a locked interaction_contract"
                        )
                    elif case.get("interaction_contract") != interaction_contract:
                        run_target_errors.append(
                            f"interaction_contract must exactly match discovery run target {run_target_id}"
                        )
                required_assets = [
                    str(value).strip()
                    for value in (run_target.get("required_assets") or [])
                    if str(value).strip()
                ]
                omitted_assets = case.get("omit_required_assets", [])
                if not isinstance(omitted_assets, list) or any(
                    not isinstance(value, str) for value in omitted_assets
                ):
                    run_target_errors.append(
                        "omit_required_assets must be a list of discovery asset paths"
                    )
                    omitted_asset_set: set[str] = set()
                else:
                    omitted_asset_set = {str(value).strip() for value in omitted_assets}
                    unknown_omissions = sorted(omitted_asset_set - set(required_assets))
                    if unknown_omissions:
                        run_target_errors.append(
                            "omit_required_assets contains unknown assets: "
                            + ", ".join(unknown_omissions)
                        )
                staged_assets = _case_staged_required_assets(
                    case,
                    plan=plan,
                    required_assets=required_assets,
                )
                ambiguous_assets = sorted(staged_assets & omitted_asset_set)
                if ambiguous_assets:
                    run_target_errors.append(
                        "both stages and omits required assets: " + ", ".join(ambiguous_assets)
                    )
                unaccounted_assets = sorted(
                    set(required_assets) - staged_assets - omitted_asset_set
                )
                if unaccounted_assets:
                    run_target_errors.append(
                        "required asset paths are relative to run_target.cwd and must match "
                        "fixture.destination; add those destinations or explicitly list "
                        "intentional negative-test omissions in omit_required_assets. Missing: "
                        + ", ".join(unaccounted_assets)
                    )
                if run_target_errors:
                    return PlanValidationResult(
                        False,
                        f"case {case_name} run target contract invalid: "
                        + "; ".join(run_target_errors),
                    )
        covers = case.get("covers")
        if not isinstance(covers, list):
            return PlanValidationResult(False, f"case {case_name}.covers must be a list")
        unknown = sorted({str(point_id) for point_id in covers if str(point_id) not in point_map})
        if unknown:
            return PlanValidationResult(
                False,
                f"case {case_name} covers unknown discovery test points: {', '.join(unknown)}",
            )
        unverified = sorted(
            {
                str(point_id)
                for point_id in covers
                if point_map[str(point_id)].get("verified_on_c") is not True
            }
        )
        if unverified:
            return PlanValidationResult(
                False,
                f"case {case_name} covers test points without original C replay evidence: "
                + ", ".join(unverified),
            )

    coverage_map: dict[str, dict[str, Any]] = {}
    for index, entry in enumerate(coverage):
        if not isinstance(entry, dict):
            return PlanValidationResult(False, f"test_point_coverage[{index}] must be an object")
        point_id = str(entry.get("test_point_id", "") or "").strip()
        if point_id not in point_map:
            return PlanValidationResult(False, f"test_point_coverage references unknown point: {point_id}")
        if point_id in coverage_map:
            return PlanValidationResult(False, f"duplicate test_point_coverage entry: {point_id}")
        status = str(entry.get("status", "") or "")
        if status not in DISCOVERY_COVERAGE_STATUSES:
            return PlanValidationResult(False, f"test point {point_id} has invalid coverage status: {status}")
        raw_linked_cases = entry.get("case_names")
        if not isinstance(raw_linked_cases, list):
            return PlanValidationResult(False, f"test point {point_id}.case_names must be a list")
        linked_cases = [str(name) for name in raw_linked_cases]
        if not str(entry.get("rationale", "") or "").strip():
            return PlanValidationResult(False, f"test point {point_id}.rationale is required")
        unknown_cases = sorted({name for name in linked_cases if name not in case_names})
        if unknown_cases:
            return PlanValidationResult(
                False,
                f"test point {point_id} references unknown cases: {', '.join(unknown_cases)}",
            )
        if status == "covered":
            if point_map[point_id].get("verified_on_c") is not True:
                return PlanValidationResult(False, f"test point {point_id} was not verified on the original C project")
            if not linked_cases:
                return PlanValidationResult(False, f"covered test point {point_id} requires case_names")
            missing_links = sorted(
                name for name in linked_cases if point_id not in (case_map[str(name)].get("covers") or [])
            )
            if missing_links:
                return PlanValidationResult(
                    False,
                    f"test point {point_id} is missing from case.covers: {', '.join(missing_links)}",
                )
        elif linked_cases:
            return PlanValidationResult(False, f"{status} test point {point_id} cannot reference cases")
        coverage_map[point_id] = entry

    required_ids = {
        point_id
        for point_id, point in point_map.items()
        if str(point.get("priority", "") or "") == "required"
    }
    missing_required = sorted(required_ids - set(coverage_map))
    if missing_required:
        return PlanValidationResult(
            False,
            "required discovery test points missing from plan coverage: " + ", ".join(missing_required),
        )
    contradictory_cases = sorted(
        case_name
        for case_name, case in case_map.items()
        if any(
            point_id in required_ids
            and str((coverage_map.get(point_id) or {}).get("status", "") or "") != "covered"
            for point_id in case.get("covers") or []
        )
    )
    if contradictory_cases:
        return PlanValidationResult(
            False,
            "cases claim uncovered required test points: " + ", ".join(contradictory_cases),
        )

    assessment = analysis.get("coverage_assessment")
    integration_coverage = (
        str(assessment.get("integration_coverage", "") or "")
        if isinstance(assessment, dict)
        else ""
    )
    noncovered_required = sorted(
        point_id
        for point_id in required_ids
        if str((coverage_map.get(point_id) or {}).get("status", "") or "") != "covered"
    )
    if integration_coverage == "sufficient" and noncovered_required:
        return PlanValidationResult(
            False,
            "integration_coverage cannot be sufficient with uncovered required test points: "
            + ", ".join(noncovered_required),
        )
    if not noncovered_required and integration_coverage != "sufficient":
        return PlanValidationResult(
            False,
            "integration_coverage must be sufficient when every required discovery test point is covered; "
            "uncovered recommended points do not lower required integration coverage",
        )

    return PlanValidationResult(True, "ok")


def _validate_discovery_coverage_contract(
    plan: dict[str, Any],
    *,
    case_names: set[str],
    blackbox_root: Path,
) -> PlanValidationResult:
    """Return every independently determinable discovery contract issue."""
    primary = _validate_discovery_coverage_contract_first(
        plan,
        case_names=case_names,
        blackbox_root=blackbox_root,
    )
    discovery = plan.get("project_discovery")
    if not isinstance(discovery, dict):
        if primary.ok:
            return primary
        return PlanValidationResult(False, primary.message, (primary.message,))

    points = discovery.get("test_points")
    run_targets = discovery.get("run_targets")
    analysis = plan.get("plan_analysis")
    coverage = analysis.get("test_point_coverage") if isinstance(analysis, dict) else None
    if not isinstance(points, list) or not isinstance(run_targets, list) or not isinstance(coverage, list):
        if primary.ok:
            return primary
        return PlanValidationResult(False, primary.message, (primary.message,))

    messages: list[str] = []
    point_map = {
        str(point.get("id", "") or "").strip(): point
        for point in points
        if isinstance(point, dict) and str(point.get("id", "") or "").strip()
    }
    run_target_map = {
        str(target.get("id", "") or "").strip(): target
        for target in run_targets
        if isinstance(target, dict)
        and str(target.get("id", "") or "").strip()
        and isinstance(target.get("argv"), list)
        and target.get("argv")
    }
    case_map = {
        str(case.get("name", "") or "").strip(): case
        for case in plan.get("cases") or []
        if isinstance(case, dict) and str(case.get("name", "") or "").strip()
    }

    for case_name, case in case_map.items():
        run_target_id = str(case.get("run_target_id", "") or "").strip()
        references_target = _case_references_rust_binary(
            case,
            plan=plan,
            blackbox_root=blackbox_root,
        )
        if references_target and not run_target_id:
            messages.append(
                f"case {case_name} executes the Rust target but has no run_target_id"
            )
        if run_target_id and run_target_id not in run_target_map:
            messages.append(
                f"case {case_name}.run_target_id references unknown target {run_target_id}"
            )
        if not run_target_id:
            if case.get("interaction_contract") is not None:
                messages.append(
                    f"case {case_name} has interaction_contract without run_target_id"
                )
            if str(case.get("capability_profile", "") or "").strip():
                messages.append(
                    f"case {case_name} has capability_profile without run_target_id"
                )
        elif run_target_id in run_target_map:
            target = run_target_map[run_target_id]
            target_is_service = (
                str(target.get("kind", "") or "") == "service"
                or str(target.get("lifecycle", "") or "") == "long_running"
            )
            if target_is_service:
                if str(case.get("capability_profile", "") or "") != "network_namespace":
                    messages.append(
                        f"case {case_name} service target requires capability_profile=network_namespace"
                    )
                if case.get("interaction_contract") != target.get("interaction_contract"):
                    messages.append(
                        f"case {case_name} interaction_contract must exactly match discovery run target {run_target_id}"
                    )

            required_assets = {
                str(value).strip()
                for value in target.get("required_assets") or []
                if str(value).strip()
            }
            omitted = case.get("omit_required_assets", [])
            if not isinstance(omitted, list) or any(
                not isinstance(value, str) for value in omitted
            ):
                messages.append(
                    f"case {case_name}.omit_required_assets must be a list of discovery asset paths"
                )
                omitted_assets: set[str] = set()
            else:
                omitted_assets = {
                    str(value).strip() for value in omitted if str(value).strip()
                }
                unknown_omissions = sorted(omitted_assets - required_assets)
                if unknown_omissions:
                    messages.append(
                        f"case {case_name}.omit_required_assets references unknown assets: "
                        + ", ".join(unknown_omissions)
                    )
            staged_assets = _case_staged_required_assets(
                case,
                plan=plan,
                required_assets=sorted(required_assets),
            )
            ambiguous_assets = sorted(staged_assets & omitted_assets)
            if ambiguous_assets:
                messages.append(
                    f"case {case_name} both stages and omits required assets: "
                    + ", ".join(ambiguous_assets)
                )
            unaccounted_assets = sorted(
                required_assets - staged_assets - omitted_assets
            )
            if unaccounted_assets:
                messages.append(
                    f"case {case_name} is missing fixture.destination entries for required "
                    "assets relative to run_target.cwd, and does not intentionally omit them: "
                    + ", ".join(unaccounted_assets)
                )

        covers = case.get("covers")
        if not isinstance(covers, list):
            messages.append(f"case {case_name}.covers must be a list")
            continue
        unknown_points = sorted(
            {
                str(point_id)
                for point_id in covers
                if str(point_id) not in point_map
            }
        )
        if unknown_points:
            messages.append(
                f"case {case_name} covers unknown discovery test points: "
                + ", ".join(unknown_points)
            )
        unverified_points = sorted(
            {
                str(point_id)
                for point_id in covers
                if str(point_id) in point_map
                and point_map[str(point_id)].get("verified_on_c") is not True
            }
        )
        if unverified_points:
            messages.append(
                f"case {case_name} covers test points without original C replay evidence: "
                + ", ".join(unverified_points)
            )

    coverage_map: dict[str, dict[str, Any]] = {}
    for index, entry in enumerate(coverage):
        if not isinstance(entry, dict):
            messages.append(f"test_point_coverage[{index}] must be an object")
            continue
        point_id = str(entry.get("test_point_id", "") or "").strip()
        if point_id not in point_map:
            messages.append(
                f"test_point_coverage[{index}] references unknown point: {point_id}"
            )
            continue
        if point_id in coverage_map:
            messages.append(f"duplicate test_point_coverage entry: {point_id}")
            continue
        coverage_map[point_id] = entry
        status = str(entry.get("status", "") or "")
        linked = entry.get("case_names")
        if status not in DISCOVERY_COVERAGE_STATUSES:
            messages.append(
                f"test point {point_id} has invalid coverage status: {status}"
            )
        if not isinstance(linked, list):
            messages.append(f"test point {point_id}.case_names must be a list")
            continue
        linked_cases = [str(name) for name in linked]
        if not str(entry.get("rationale", "") or "").strip():
            messages.append(f"test point {point_id}.rationale is required")
        unknown_cases = sorted(
            {name for name in linked_cases if name not in case_map}
        )
        if unknown_cases:
            messages.append(
                f"test point {point_id} references unknown cases: "
                + ", ".join(unknown_cases)
            )
        if status == "covered":
            if point_map[point_id].get("verified_on_c") is not True:
                messages.append(
                    f"test point {point_id} was not verified on the original C project"
                )
            if not linked_cases:
                messages.append(
                    f"covered test point {point_id} requires case_names"
                )
            missing_links = sorted(
                name
                for name in linked_cases
                if name in case_map
                and point_id not in (case_map[name].get("covers") or [])
            )
            if missing_links:
                messages.append(
                    f"test point {point_id} is missing from case.covers: "
                    + ", ".join(missing_links)
                )
        elif linked_cases:
            messages.append(
                f"{status} test point {point_id} cannot reference cases"
            )

    required_ids = {
        point_id
        for point_id, point in point_map.items()
        if str(point.get("priority", "") or "") == "required"
    }
    missing_required = sorted(required_ids - set(coverage_map))
    if missing_required:
        messages.append(
            "required discovery test points missing from plan coverage: "
            + ", ".join(missing_required)
        )
    noncovered_required = sorted(
        point_id
        for point_id in required_ids
        if str((coverage_map.get(point_id) or {}).get("status", "") or "")
        != "covered"
    )
    assessment = analysis.get("coverage_assessment") if isinstance(analysis, dict) else None
    integration_coverage = (
        str(assessment.get("integration_coverage", "") or "")
        if isinstance(assessment, dict)
        else ""
    )
    if integration_coverage == "sufficient" and noncovered_required:
        messages.append(
            "integration_coverage cannot be sufficient with uncovered required test points: "
            + ", ".join(noncovered_required)
        )
    if not noncovered_required and integration_coverage != "sufficient":
        messages.append(
            "integration_coverage must be sufficient when every required discovery test point is covered"
        )

    if not primary.ok and primary.message not in messages:
        messages.insert(0, primary.message)
    unique_messages = tuple(dict.fromkeys(message for message in messages if message))
    if unique_messages:
        return PlanValidationResult(
            False,
            "; ".join(unique_messages),
            unique_messages,
        )
    return primary


def _case_staged_required_assets(
    case: dict[str, Any],
    *,
    plan: dict[str, Any],
    required_assets: list[str],
) -> set[str]:
    """Return runtime assets staged at their case-visible destination paths.

    ``required_assets`` describes paths as observed by the program from its
    run target working directory. A fixture's source identifies where bytes
    come from; only its destination determines whether the runtime contract
    is satisfied.
    """
    del plan
    if not required_assets:
        return set()
    fixture_destinations: set[str] = set()
    for fixture in case.get("fixtures") or []:
        if not isinstance(fixture, dict):
            continue
        destination = _normalize_runtime_asset_path(fixture.get("destination"))
        if destination:
            fixture_destinations.add(destination)
    return {
        asset
        for asset in required_assets
        if _normalize_runtime_asset_path(asset) in fixture_destinations
    }


def _normalize_runtime_asset_path(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    normalized = os.path.normpath(text).replace("\\", "/")
    if normalized in {".", ".."} or normalized.startswith("../") or normalized.startswith("/"):
        return ""
    return normalized


def _case_references_rust_binary(
    case: dict[str, Any],
    *,
    plan: dict[str, Any],
    blackbox_root: Path,
) -> bool:
    rule = case.get("pass") if isinstance(case.get("pass"), dict) else {}
    values = [
        str(case.get("command", "") or ""),
        str(case.get("oracle_command", "") or ""),
        *[str(value) for value in (case.get("args") or [])],
        *[str(value) for value in (case.get("oracle_args") or [])],
        str(rule.get("script", "") or ""),
        str(rule.get("script_body", "") or ""),
        str(rule.get("script_content", "") or ""),
    ]
    markers = ("{rust_binary}", "BLACKBOX_RUST_BINARY")
    if any(marker in value for value in values for marker in markers):
        return True

    context = {
        "blackbox_root": str(blackbox_root.resolve(strict=False)),
        "project_root": str(Path(str(plan.get("project_root", "") or "")).resolve(strict=False)),
        "source_root": str(Path(str(plan.get("source_root", "") or "")).resolve(strict=False)),
        "rust_project_root": str(
            Path(str(plan.get("rust_project_root", "") or "")).resolve(strict=False)
        ),
        "rust_binary": "",
        "rust_artifact": "",
        "oracle_binary": "",
        "work_dir": str((blackbox_root / "work").resolve(strict=False)),
    }
    candidate_paths: set[Path] = set()
    for value in values:
        rendered = _render_path_template(value, context)
        try:
            tokens = shlex.split(rendered, posix=True)
        except ValueError:
            tokens = [rendered]
        for token in tokens:
            path = Path(token)
            if path.is_absolute():
                candidate_paths.add(path.resolve(strict=False))
            else:
                for root in (
                    blackbox_root,
                    Path(context["source_root"]),
                    Path(context["project_root"]),
                ):
                    candidate_paths.add((root / path).resolve(strict=False))
    for path in candidate_paths:
        try:
            if not path.is_file() or path.stat().st_size > 2_000_000:
                continue
            script = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if any(marker in script for marker in markers):
            return True
    return False


def _semantic_coverage_gap(plan: dict[str, Any]) -> str:
    analysis = plan.get("plan_analysis") or {}
    assessment = analysis.get("coverage_assessment") if isinstance(analysis, dict) else {}
    discovery = plan.get("project_discovery") or {}
    if not discovery and isinstance(assessment, dict) and "integration_coverage" in assessment:
        coverage = str(assessment.get("integration_coverage", "") or "")
        if coverage != "sufficient":
            return f"integration coverage does not permit semantic pass: {coverage or 'unknown'}"

    if not isinstance(discovery, dict) or not discovery:
        return ""
    required_ids = {
        str(point.get("id", "") or "")
        for point in discovery.get("test_points") or []
        if isinstance(point, dict) and point.get("priority") == "required"
    }
    unverified = sorted(
        str(point.get("id", "") or "")
        for point in discovery.get("test_points") or []
        if isinstance(point, dict)
        and point.get("priority") == "required"
        and point.get("verified_on_c") is not True
    )
    if unverified:
        return "required discovery test points lack original C evidence: " + ", ".join(unverified)
    coverage_map = {
        str(entry.get("test_point_id", "") or ""): str(entry.get("status", "") or "")
        for entry in (analysis.get("test_point_coverage") or [])
        if isinstance(entry, dict)
    }
    uncovered = sorted(point_id for point_id in required_ids if coverage_map.get(point_id) != "covered")
    if uncovered:
        return "required discovery test points are not covered: " + ", ".join(uncovered)
    return ""


def _base_context(plan: dict[str, Any], blackbox_root: Path, rust_project_root: Path, rust_binary: Path) -> dict[str, str]:
    oracle = plan.get("oracle") or {}
    project_root = Path(str(plan.get("project_root", ""))).resolve(strict=False)
    context = {
        "rust_binary": str(rust_binary),
        "rust_artifact": str(rust_binary),
        "oracle_binary": "",
        "project_root": str(project_root),
        "source_root": str(Path(str(plan.get("source_root", ""))).resolve(strict=False)),
        "rust_project_root": str(rust_project_root),
        "blackbox_root": str(blackbox_root),
    }
    raw_oracle_binary = str(oracle.get("binary_path", "") or "").strip() if isinstance(oracle, dict) else ""
    if raw_oracle_binary:
        oracle_binary = _resolve_binary_path(_render_path_template(raw_oracle_binary, context), project_root)
        context["oracle_binary"] = str(oracle_binary)
    return context


def _resolve_binary_path(raw_path: Any, root: Path) -> Path:
    value = str(raw_path or "").strip()
    if not value:
        return root / "target" / "debug" / root.name
    path = Path(value)
    if path.is_absolute():
        return path.resolve(strict=False)
    return (root / path).resolve(strict=False)


def _case_command(case: dict[str, Any]) -> str:
    return str(case.get("command", "") or case.get("rust_command", "") or "")


def _validate_case_args(case: dict[str, Any], *, name: str) -> PlanValidationResult:
    for field_name in ("args", "oracle_args", "rust_args"):
        if field_name not in case:
            continue
        values = case.get(field_name)
        if not isinstance(values, list):
            return PlanValidationResult(False, f"case {name}.{field_name} must be an array of strings")
        for index, value in enumerate(values):
            if not isinstance(value, str):
                return PlanValidationResult(
                    False,
                    f"case {name}.{field_name}[{index}] must be a string",
                )
            placeholder = _first_unknown_placeholder(value)
            if placeholder:
                return PlanValidationResult(
                    False,
                    f"unknown placeholder in case {name}.{field_name}[{index}]: {placeholder}",
                )
    if "oracle_args" in case and "args" not in case:
        return PlanValidationResult(
            False,
            f"case {name}.oracle_args requires case.args so both commands use argv execution",
        )
    return PlanValidationResult(True, "ok")


def _validate_case_fixtures(
    case: dict[str, Any],
    *,
    name: str,
    plan: dict[str, Any],
    blackbox_root: Path,
) -> PlanValidationResult:
    fixtures = case.get("fixtures", [])
    if not isinstance(fixtures, list):
        return PlanValidationResult(False, f"case {name}.fixtures must be a list")

    project_root = Path(str(plan.get("project_root", "") or "")).resolve(strict=False)
    source_root = Path(str(plan.get("source_root", "") or "")).resolve(strict=False)
    generated_root = (blackbox_root.resolve(strict=False) / "generated_oracles").resolve(strict=False)
    context = {
        "project_root": str(project_root),
        "source_root": str(source_root),
        "blackbox_root": str(blackbox_root.resolve(strict=False)),
        "rust_project_root": str(
            Path(str(plan.get("rust_project_root", "") or "")).resolve(strict=False)
        ),
        "rust_binary": "",
        "oracle_binary": "",
        "work_dir": str((blackbox_root / "work" / _safe_name(name)).resolve(strict=False)),
    }
    destinations: set[str] = set()
    for index, fixture in enumerate(fixtures):
        if not isinstance(fixture, dict):
            return PlanValidationResult(False, f"case {name}.fixtures[{index}] must be an object")
        source_template = str(fixture.get("source", "") or "").strip()
        destination_text = str(fixture.get("destination", "") or "").strip()
        if not source_template:
            return PlanValidationResult(False, f"case {name}.fixtures[{index}].source is required")
        placeholder = _first_unknown_placeholder(source_template)
        if placeholder:
            return PlanValidationResult(
                False,
                f"unknown placeholder in case {name} fixture source: {placeholder}",
            )
        destination = Path(destination_text)
        if (
            not destination_text
            or destination.is_absolute()
            or destination_text in {".", ".."}
            or ".." in destination.parts
            or _first_unknown_placeholder(destination_text)
        ):
            return PlanValidationResult(
                False,
                f"case {name}.fixtures[{index}].destination must be a relative path inside work_dir",
            )
        destination_key = destination.as_posix()
        if destination_key in destinations:
            return PlanValidationResult(False, f"case {name} has duplicate fixture destination: {destination_key}")
        destinations.add(destination_key)

        rendered = _render_path_template(source_template, context)
        source = Path(rendered)
        if not source.is_absolute():
            source = source_root / source
        source = source.resolve(strict=False)
        if not any(
            _path_is_within(source, allowed_root)
            for allowed_root in (source_root, project_root, generated_root)
        ):
            return PlanValidationResult(
                False,
                f"case {name}.fixtures[{index}].source must stay under source_root, project_root, or generated_oracles",
            )
        if not source.exists():
            return PlanValidationResult(
                False,
                f"case {name}.fixtures[{index}].source does not exist: {source_template}",
            )
    return PlanValidationResult(True, "ok")


def _materialize_case_fixtures(
    case: dict[str, Any],
    *,
    context: dict[str, str],
    work_dir: Path,
) -> str:
    for index, fixture in enumerate(case.get("fixtures") or []):
        source = Path(_render_path_template(str(fixture.get("source", "") or ""), context))
        if not source.is_absolute():
            source = Path(context["source_root"]) / source
        source = source.resolve(strict=False)
        destination = (work_dir / str(fixture.get("destination", "") or "")).resolve(strict=False)
        try:
            if source.is_dir():
                shutil.copytree(source, destination)
            else:
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination)
        except OSError as exc:
            return f"case fixture setup failed at fixtures[{index}]: {type(exc).__name__}: {exc}"
    return ""


def _path_is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _validate_argv_command(command: str) -> PlanValidationResult:
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars="|&;<>()")
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
        argv = shlex.split(command, posix=True)
    except ValueError as exc:
        return PlanValidationResult(False, f"cannot parse command: {exc}")
    if not argv:
        return PlanValidationResult(False, "command is empty")
    shell_tokens = [
        token
        for token in tokens
        if token and all(ch in "|&;<>()" for ch in token)
    ]
    if shell_tokens:
        return PlanValidationResult(
            False,
            "shell operators are not allowed when case.args is present: "
            + ", ".join(shell_tokens),
        )
    return PlanValidationResult(True, "ok")


def _shell_syntax_error(command: str) -> str:
    rendered = re.sub(
        r"\{([A-Za-z_][A-Za-z0-9_]*)\}",
        lambda match: f"/tmp/blackbox_{match.group(1)}",
        str(command or ""),
    )
    try:
        checked = subprocess.run(
            ["/bin/sh", "-n", "-c", rendered],
            shell=False,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"shell parser unavailable: {type(exc).__name__}: {exc}"
    if checked.returncode == 0:
        return ""
    detail = str(checked.stderr or checked.stdout or "").strip()
    return detail or f"/bin/sh -n returned {checked.returncode}"


def _validate_pass_rule(rule: Any, *, require_exact_expected: bool = False) -> PlanValidationResult:
    if rule is None or not isinstance(rule, dict):
        return PlanValidationResult(True, "ok")
    if "type" not in rule:
        return PlanValidationResult(False, "pass.type is required when pass is configured")
    rule_type = str(rule.get("type", "returncode") or "returncode")
    if rule_type not in ALLOWED_PASS_RULE_TYPES:
        return PlanValidationResult(False, f"unsupported pass rule type: {rule_type}")
    if require_exact_expected and rule_type in {"stdout_eq", "stderr_eq"} and "expected" not in rule:
        return PlanValidationResult(False, f"{rule_type}.expected is required")
    if rule_type in {"stdout_contains_all", "stderr_contains_all", "artifact_contains_all"}:
        return _validate_contains_all_rule(rule, requires_actual=rule_type == "artifact_contains_all")
    if rule_type == "script":
        return _validate_script_rule(rule)
    if rule_type == "artifact_properties":
        return _validate_artifact_properties_rule(rule)
    if rule_type != "artifact_bytes_tolerance":
        return PlanValidationResult(True, "ok")

    actual = str(rule.get("actual", "") or "").strip()
    expected = str(rule.get("expected", "") or "").strip()
    if not actual:
        return PlanValidationResult(False, "artifact_bytes_tolerance.actual is required")
    if not expected:
        return PlanValidationResult(False, "artifact_bytes_tolerance.expected is required")
    for field_name, value in (("actual", actual), ("expected", expected)):
        placeholder = _first_unknown_placeholder(value)
        if placeholder:
            return PlanValidationResult(False, f"unknown placeholder in {field_name}: {placeholder}")

    threshold_names = (
        "max_different_bytes",
        "max_different_bytes_ratio",
        "max_mean_abs_error",
        "max_abs_error",
    )
    threshold_alias_names = (*threshold_names, "threshold")
    if not any(name in rule for name in threshold_alias_names):
        return PlanValidationResult(False, "artifact_bytes_tolerance requires at least one explicit threshold")
    for name in threshold_alias_names:
        if name not in rule:
            continue
        try:
            value = float(rule.get(name))
        except (TypeError, ValueError):
            return PlanValidationResult(False, f"{name} must be numeric")
        if value < 0:
            return PlanValidationResult(False, f"{name} must be non-negative")
    if "expected_returncode" in rule:
        try:
            int(rule.get("expected_returncode"))
        except (TypeError, ValueError):
            return PlanValidationResult(False, "expected_returncode must be an integer")
    return PlanValidationResult(True, "ok")


def _case_uses_artifact_pass_rule(case: dict[str, Any]) -> bool:
    rule = case.get("pass")
    return isinstance(rule, dict) and str(rule.get("type", "") or "") in {
        "artifact_contains_all",
        "artifact_bytes_tolerance",
        "artifact_properties",
    }


def _validate_contains_all_rule(rule: dict[str, Any], *, requires_actual: bool) -> PlanValidationResult:
    values = rule.get("contains")
    if values is None:
        values = rule.get("contains_all")
    if not isinstance(values, list) or not values:
        return PlanValidationResult(False, "contains must be a non-empty list")
    for index, value in enumerate(values):
        if not isinstance(value, str) or value == "":
            return PlanValidationResult(False, f"contains[{index}] must be a non-empty string")
    if requires_actual:
        actual = str(rule.get("actual", "") or rule.get("path", "") or "").strip()
        if not actual:
            return PlanValidationResult(False, "artifact_contains_all.actual is required")
        placeholder = _first_unknown_placeholder(actual)
        if placeholder:
            return PlanValidationResult(False, f"unknown placeholder in actual: {placeholder}")
    if "expected_returncode" in rule:
        try:
            int(rule.get("expected_returncode"))
        except (TypeError, ValueError):
            return PlanValidationResult(False, "expected_returncode must be an integer")
    return PlanValidationResult(True, "ok")


def _validate_script_rule(rule: dict[str, Any]) -> PlanValidationResult:
    script = str(rule.get("script", "") or "").strip()
    if not script:
        return PlanValidationResult(False, "script oracle requires script")
    placeholder = _first_unknown_placeholder(script)
    if placeholder:
        return PlanValidationResult(False, f"unknown placeholder in script: {placeholder}")
    report = str(rule.get("report", "") or "").strip()
    if not report:
        return PlanValidationResult(False, "script oracle requires report")
    placeholder = _first_unknown_placeholder(report)
    if placeholder:
        return PlanValidationResult(False, f"unknown placeholder in report: {placeholder}")
    if "expected_returncode" in rule:
        try:
            int(rule.get("expected_returncode"))
        except (TypeError, ValueError):
            return PlanValidationResult(False, "expected_returncode must be an integer")
    if "timeout_seconds" in rule:
        try:
            timeout = int(rule.get("timeout_seconds"))
        except (TypeError, ValueError):
            return PlanValidationResult(False, "script timeout_seconds must be an integer")
        if timeout <= 0:
            return PlanValidationResult(False, "script timeout_seconds must be positive")
    interpreter = str(rule.get("interpreter", "") or "").strip()
    if interpreter and interpreter not in {"auto", "bash", "python3"}:
        return PlanValidationResult(False, "script interpreter must be auto, bash, or python3")
    return PlanValidationResult(True, "ok")


def _validate_artifact_properties_rule(rule: dict[str, Any]) -> PlanValidationResult:
    options = _artifact_properties_options(rule)
    actual = str(rule.get("actual", "") or rule.get("path", "") or "").strip()
    if not actual:
        return PlanValidationResult(False, "artifact_properties.actual is required")
    properties = rule.get("properties")
    if properties is not None and not isinstance(properties, dict):
        return PlanValidationResult(False, "artifact_properties.properties must be an object")
    placeholder = _first_unknown_placeholder(actual)
    if placeholder:
        return PlanValidationResult(False, f"unknown placeholder in actual: {placeholder}")
    numeric_fields = (
        "offset",
        "sample_length",
        "min_size",
        "max_size",
        "min_unique_bytes",
        "max_byte_frequency_ratio",
        "min_nonzero_bytes",
        "min_nonzero_ratio",
        "max_zero_byte_ratio",
    )
    for name in numeric_fields:
        if name not in options:
            continue
        try:
            value = float(options.get(name))
        except (TypeError, ValueError):
            return PlanValidationResult(False, f"{name} must be numeric")
        if value < 0:
            return PlanValidationResult(False, f"{name} must be non-negative")
        if name.endswith("_ratio") and value > 1:
            return PlanValidationResult(False, f"{name} must be <= 1")
    for name in ("offset", "sample_length", "min_size", "max_size", "min_unique_bytes", "min_nonzero_bytes"):
        if name not in options:
            continue
        try:
            int(options.get(name))
        except (TypeError, ValueError):
            return PlanValidationResult(False, f"{name} must be an integer")
    if "expected_returncode" in rule:
        try:
            int(rule.get("expected_returncode"))
        except (TypeError, ValueError):
            return PlanValidationResult(False, "expected_returncode must be an integer")
    if not _artifact_properties_has_content_check(options):
        return PlanValidationResult(
            False,
            "artifact_properties requires a non-vacuous content property such as min_unique_bytes, "
            "max_byte_frequency_ratio, min_nonzero_bytes, min_nonzero_ratio, or max_zero_byte_ratio",
        )
    return PlanValidationResult(True, "ok")


def _artifact_properties_options(rule: dict[str, Any]) -> dict[str, Any]:
    properties = rule.get("properties")
    merged = dict(properties) if isinstance(properties, dict) else {}
    for key, value in rule.items():
        if key != "properties":
            merged[key] = value
    return merged


def _artifact_properties_has_content_check(rule: dict[str, Any]) -> bool:
    try:
        if "min_unique_bytes" in rule and int(rule.get("min_unique_bytes")) > 1:
            return True
        if "max_byte_frequency_ratio" in rule and float(rule.get("max_byte_frequency_ratio")) < 1.0:
            return True
        if "min_nonzero_bytes" in rule and int(rule.get("min_nonzero_bytes")) > 0:
            return True
        if "min_nonzero_ratio" in rule and float(rule.get("min_nonzero_ratio")) > 0:
            return True
        if "max_zero_byte_ratio" in rule and float(rule.get("max_zero_byte_ratio")) < 1.0:
            return True
    except (TypeError, ValueError):
        return False
    return False


def _validate_case_semantic_oracle(case: dict[str, Any]) -> PlanValidationResult:
    rule = case.get("pass") or {"type": "returncode", "expected": 0}
    rule_type = str(rule.get("type", "returncode") or "returncode") if isinstance(rule, dict) else "returncode"
    semantic_subject = str(case.get("semantic_subject", "") or "").strip()
    if semantic_subject == "artifact":
        if rule_type in {
            "artifact_contains_all",
            "artifact_bytes_tolerance",
            "artifact_properties",
            "script",
        }:
            return PlanValidationResult(True, "ok")
        return PlanValidationResult(
            False,
            "uses weak artifact oracle: semantic_subject=artifact requires a content-level "
            "artifact_contains_all, artifact_bytes_tolerance, artifact_properties, or script",
        )
    if rule_type in {
        "stdout_contains_all",
        "stderr_contains_all",
        "artifact_contains_all",
        "artifact_bytes_tolerance",
        "artifact_properties",
        "script",
    }:
        return PlanValidationResult(True, "ok")
    return PlanValidationResult(True, "ok")


def _case_passed(case: dict[str, Any], result: dict[str, Any]) -> bool:
    return bool(_evaluate_case_pass(case, result, {})["ok"])


def _returncode_matches(actual: Any, expected: Any) -> bool:
    actual_code = int(actual)
    expected_code = int(expected)
    if actual_code == expected_code:
        return True
    if expected_code < 0 and actual_code >= 0:
        return actual_code in {
            expected_code & 0xFF,
            expected_code & 0xFFFFFFFF,
        }
    return False


def _evaluate_case_pass(case: dict[str, Any], result: dict[str, Any], context: dict[str, str]) -> dict[str, Any]:
    rule = case.get("pass") or {"type": "returncode", "expected": 0}
    if not isinstance(rule, dict):
        ok = _returncode_matches(result.get("returncode", 1), 0)
        return {"type": "returncode", "ok": ok, "mismatches": [] if ok else ["returncode"]}
    rule_type = str(rule.get("type", "returncode") or "returncode")
    if rule_type == "returncode":
        expected = int(rule.get("expected", 0) or 0)
        ok = _returncode_matches(result.get("returncode", 1), expected)
        return {
            "type": "returncode",
            "ok": ok,
            "expected": expected,
            "actual": int(result.get("returncode", 1)),
            "mismatches": [] if ok else ["returncode"],
        }
    if rule_type == "stdout_eq":
        actual = _normalize_output(result.get("stdout", ""))
        expected = _normalize_output(rule.get("expected", ""))
        return _evaluate_exact_output_rule(rule, result, actual=actual, expected=expected, target="stdout")
    if rule_type == "stderr_eq":
        actual = _normalize_output(result.get("stderr", ""))
        expected = _normalize_output(rule.get("expected", ""))
        return _evaluate_exact_output_rule(rule, result, actual=actual, expected=expected, target="stderr")
    if rule_type == "process_eq":
        return _evaluate_process_rule(rule, result)
    if rule_type == "stdout_contains_all":
        return _evaluate_contains_all_rule(
            rule,
            result,
            result.get("stdout", ""),
            target="stdout",
        )
    if rule_type == "stderr_contains_all":
        return _evaluate_contains_all_rule(
            rule,
            result,
            result.get("stderr", ""),
            target="stderr",
        )
    if rule_type == "artifact_contains_all":
        expected_returncode = int(rule.get("expected_returncode", 0) or 0)
        returncode_ok = _returncode_matches(result.get("returncode", 1), expected_returncode)
        actual_path = _resolve_artifact_path(str(rule.get("actual", "") or rule.get("path", "") or ""), context)
        if not actual_path.is_file():
            missing = list(_contains_values(rule))
            return {
                "type": "artifact_contains_all",
                "ok": False,
                "mismatches": (["returncode"] if not returncode_ok else []) + ["actual_missing"],
                "expected_returncode": expected_returncode,
                "actual_returncode": int(result.get("returncode", 1)),
                "actual_path": str(actual_path),
                "missing": missing,
            }
        try:
            text = actual_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return {
                "type": "artifact_contains_all",
                "ok": False,
                "mismatches": (["returncode"] if not returncode_ok else []) + ["read_error"],
                "expected_returncode": expected_returncode,
                "actual_returncode": int(result.get("returncode", 1)),
                "actual_path": str(actual_path),
                "error": f"{type(exc).__name__}: {exc}",
                "missing": list(_contains_values(rule)),
            }
        evaluation = _evaluate_contains_all_rule(rule, result, text, target=str(actual_path))
        evaluation["type"] = "artifact_contains_all"
        evaluation["actual_path"] = str(actual_path)
        return evaluation
    if rule_type == "artifact_bytes_tolerance":
        expected_returncode = int(rule.get("expected_returncode", 0) or 0)
        returncode_ok = _returncode_matches(result.get("returncode", 1), expected_returncode)
        actual_path = _resolve_artifact_path(str(rule.get("actual", "") or ""), context)
        expected_path = _resolve_artifact_path(str(rule.get("expected", "") or ""), context)
        comparison = _compare_artifact_bytes_tolerance(actual_path, expected_path, rule)
        mismatches = []
        if not returncode_ok:
            mismatches.append("returncode")
        mismatches.extend(comparison.get("mismatches", []))
        return {
            "type": "artifact_bytes_tolerance",
            "ok": returncode_ok and comparison["ok"],
            "mismatches": mismatches,
            "expected_returncode": expected_returncode,
            "actual_returncode": int(result.get("returncode", 1)),
            "actual_path": str(actual_path),
            "expected_path": str(expected_path),
            "comparison": comparison,
        }
    if rule_type == "artifact_properties":
        expected_returncode = int(rule.get("expected_returncode", 0) or 0)
        returncode_ok = _returncode_matches(result.get("returncode", 1), expected_returncode)
        actual_path = _resolve_artifact_path(str(rule.get("actual", "") or rule.get("path", "") or ""), context)
        properties = _check_artifact_properties(actual_path, rule)
        mismatches = []
        if not returncode_ok:
            mismatches.append("returncode")
        mismatches.extend(properties.get("mismatches", []))
        return {
            "type": "artifact_properties",
            "ok": returncode_ok and properties["ok"],
            "mismatches": mismatches,
            "expected_returncode": expected_returncode,
            "actual_returncode": int(result.get("returncode", 1)),
            "actual_path": str(actual_path),
            "properties": properties,
        }
    if rule_type == "script":
        return _evaluate_script_rule(rule, result, context)
    return {"type": rule_type, "ok": False, "mismatches": ["unsupported_pass_rule"]}


def _evaluate_exact_output_rule(
    rule: dict[str, Any],
    result: dict[str, Any],
    *,
    actual: str,
    expected: str,
    target: str,
) -> dict[str, Any]:
    expected_returncode = int(rule.get("expected_returncode", 0) or 0)
    actual_returncode = int(result.get("returncode", 1))
    mismatches = []
    if actual != expected:
        mismatches.append(target)
    if not _returncode_matches(actual_returncode, expected_returncode):
        mismatches.append("returncode")
    return {
        "type": f"{target}_eq",
        "ok": not mismatches,
        "mismatches": mismatches,
        "expected": expected,
        "actual": actual,
        "expected_returncode": expected_returncode,
        "actual_returncode": actual_returncode,
    }


def _evaluate_process_rule(
    rule: dict[str, Any],
    result: dict[str, Any],
) -> dict[str, Any]:
    expected_returncode = int(rule.get("expected_returncode", 0) or 0)
    actual_returncode = int(result.get("returncode", 1))
    mismatches = []
    errors: dict[str, str] = {}
    for stream_name in ("stdout", "stderr"):
        expectation = rule.get(stream_name) or {}
        pattern = str(expectation.get("pattern", "") or "")
        actual = str(result.get(stream_name, "") or "")
        if expectation.get("is_regex") is True:
            try:
                matched = re.fullmatch(pattern, actual, flags=re.MULTILINE) is not None
            except re.error as exc:
                matched = False
                errors[stream_name] = f"invalid regex: {exc}"
        else:
            matched = actual == pattern
        if not matched:
            mismatches.append(stream_name)
    if not _returncode_matches(actual_returncode, expected_returncode):
        mismatches.insert(0, "returncode")
    evaluation = {
        "type": "process_eq",
        "ok": not mismatches,
        "mismatches": mismatches,
        "expected_returncode": expected_returncode,
        "actual_returncode": actual_returncode,
        "expected_stdout": copy.deepcopy(rule.get("stdout") or {}),
        "actual_stdout": str(result.get("stdout", "") or ""),
        "expected_stderr": copy.deepcopy(rule.get("stderr") or {}),
        "actual_stderr": str(result.get("stderr", "") or ""),
    }
    if errors:
        evaluation["errors"] = errors
    return evaluation


def _contains_values(rule: dict[str, Any]) -> list[str]:
    values = rule.get("contains")
    if values is None:
        values = rule.get("contains_all")
    if not isinstance(values, list):
        return []
    return [str(value) for value in values]


def _evaluate_contains_all_rule(
    rule: dict[str, Any],
    result: dict[str, Any],
    text: Any,
    *,
    target: str,
) -> dict[str, Any]:
    expected_returncode = int(rule.get("expected_returncode", 0) or 0)
    returncode_ok = _returncode_matches(result.get("returncode", 1), expected_returncode)
    haystack = str(text or "")
    expected_values = _contains_values(rule)
    missing = [value for value in expected_values if value not in haystack]
    mismatches = []
    if not returncode_ok:
        mismatches.append("returncode")
    if missing:
        mismatches.append(target)
    return {
        "type": str(rule.get("type", "contains_all") or "contains_all"),
        "ok": returncode_ok and not missing,
        "mismatches": mismatches,
        "expected_returncode": expected_returncode,
        "actual_returncode": int(result.get("returncode", 1)),
        "target": target,
        "expected": expected_values,
        "missing": missing,
    }


def _evaluate_script_rule(rule: dict[str, Any], result: dict[str, Any], context: dict[str, str]) -> dict[str, Any]:
    expected_returncode = int(rule.get("expected_returncode", 0) or 0)
    command_returncode_ok = _returncode_matches(result.get("returncode", 1), expected_returncode)
    work_dir = Path(context.get("work_dir", "") or ".").resolve(strict=False)
    work_dir.mkdir(parents=True, exist_ok=True)
    result_path = work_dir / "command_result.json"
    try:
        result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as exc:
        return {
            "type": "script",
            "ok": False,
            "mismatches": ["result_write_error"],
            "error": f"{type(exc).__name__}: {exc}",
        }

    script_path = _resolve_script_path(str(rule.get("script", "") or ""), context)
    script_body = rule.get("script_body")
    if script_body is None:
        script_body = rule.get("script_content")
    if script_body is not None:
        try:
            script_path.parent.mkdir(parents=True, exist_ok=True)
            script_path.write_text(str(script_body), encoding="utf-8")
        except OSError as exc:
            return {
                "type": "script",
                "ok": False,
                "mismatches": ["script_write_error"],
                "script_path": str(script_path),
                "error": f"{type(exc).__name__}: {exc}",
            }
    if not script_path.is_file():
        return {
            "type": "script",
            "ok": False,
            "mismatches": ["script_missing"],
            "script_path": str(script_path),
        }

    report_path = _resolve_artifact_path(str(rule.get("report", "") or "oracle_report.json"), context)
    script_was_case_command = _result_executed_script(result, script_path)
    if not script_was_case_command:
        try:
            if report_path.exists():
                report_path.unlink()
        except OSError:
            pass

    env = {
        "BLACKBOX_RESULT_JSON": str(result_path),
        "BLACKBOX_REPORT_JSON": str(report_path),
        "BLACKBOX_WORK_DIR": str(work_dir),
        "BLACKBOX_RUST_BINARY": context.get("rust_binary", ""),
        "BLACKBOX_TARGET_BINARY": context.get("rust_binary", ""),
        "BLACKBOX_TARGET_ARGV_JSON": context.get("target_argv_json", "[]"),
        "BLACKBOX_TARGET_CWD": context.get("target_cwd", str(work_dir)),
        "BLACKBOX_RUST_ARTIFACT": context.get("rust_artifact", ""),
        "BLACKBOX_PROJECT_ROOT": context.get("project_root", ""),
        "BLACKBOX_SOURCE_ROOT": context.get("source_root", ""),
        "BLACKBOX_RUST_PROJECT_ROOT": context.get("rust_project_root", ""),
    }
    if script_was_case_command:
        script_result = {
            "command": str(result.get("command", "") or ""),
            "returncode": int(result.get("returncode", 1)),
            "stdout": str(result.get("stdout", "") or ""),
            "stderr": str(result.get("stderr", "") or ""),
            "elapsed_seconds": result.get("elapsed_seconds", 0),
            "reused_case_execution": True,
        }
    else:
        script_command = _script_oracle_command(script_path, rule)
        env_prefix = " ".join(f"{key}={shlex.quote(value)}" for key, value in env.items())
        script_result = _run_shell_command(
            f"{env_prefix} {script_command}",
            cwd=work_dir,
            timeout_seconds=int(rule.get("timeout_seconds", 30) or 30),
        )

    report_validation = _load_and_validate_script_report(report_path)
    oracle_baseline_validation = None
    oracle_baseline_template = str(rule.get("oracle_baseline", "") or "").strip()
    if oracle_baseline_template:
        oracle_baseline_path = _resolve_artifact_path(
            oracle_baseline_template,
            context,
        )
        oracle_baseline_validation = _validate_script_report_against_oracle_baseline(
            report_validation,
            oracle_baseline_path,
            work_dir=work_dir,
        )
    report_mismatches = list(report_validation.get("mismatches") or [])
    target_timeout = (
        "report_missing" in report_mismatches
        and _script_result_has_target_timeout(
            script_result,
            rust_binary=context.get("rust_binary", ""),
        )
    )
    if target_timeout:
        report_validation = {
            **report_validation,
            "report_status": "target_timeout",
            "target_timeout": True,
            "target_command": context.get("rust_binary", ""),
            "mismatches": [
                "target_timeout" if mismatch == "report_missing" else mismatch
                for mismatch in report_mismatches
            ],
        }
    mismatches = []
    if not command_returncode_ok:
        mismatches.append("returncode")
    if int(script_result.get("returncode", 1)) != 0:
        mismatches.append("script_returncode")
    mismatches.extend(report_validation.get("mismatches", []))
    if oracle_baseline_validation is not None:
        mismatches.extend(oracle_baseline_validation.get("mismatches", []))
    return {
        **report_validation,
        "type": "script",
        "ok": not mismatches,
        "mismatches": mismatches,
        "expected_returncode": expected_returncode,
        "actual_returncode": int(result.get("returncode", 1)),
        "script_path": str(script_path),
        "report_path": str(report_path),
        "script_result": script_result,
        **(
            {"oracle_baseline_validation": oracle_baseline_validation}
            if oracle_baseline_validation is not None
            else {}
        ),
    }


def _result_executed_script(result: dict[str, Any], script_path: Path) -> bool:
    target = script_path.resolve(strict=False)
    argv = result.get("argv")
    if isinstance(argv, list):
        for value in argv:
            try:
                if Path(str(value)).resolve(strict=False) == target:
                    return True
            except OSError:
                continue
        return False
    command = str(result.get("command", "") or "")
    try:
        values = shlex.split(command, posix=True)
    except ValueError:
        return False
    for value in values:
        try:
            if Path(value).resolve(strict=False) == target:
                return True
        except OSError:
            continue
    return False


def _resolve_script_path(template: str, context: dict[str, str]) -> Path:
    rendered = _render_path_template(template, context)
    path = Path(rendered)
    if path.is_absolute():
        return path.resolve(strict=False)
    work_dir = Path(context.get("work_dir", "") or ".").resolve(strict=False)
    blackbox_root = Path(context.get("blackbox_root", "") or work_dir).resolve(strict=False)
    blackbox_candidate = blackbox_root / path
    if blackbox_candidate.exists():
        return blackbox_candidate.resolve(strict=False)
    return (work_dir / path).resolve(strict=False)


def _script_oracle_command(script_path: Path, rule: dict[str, Any]) -> str:
    interpreter = str(rule.get("interpreter", "") or "auto").strip()
    quoted_script = shlex.quote(str(script_path))
    if interpreter == "python3" or (interpreter == "auto" and script_path.suffix == ".py"):
        return f"python3 {quoted_script}"
    if interpreter == "bash" or interpreter == "auto":
        return f"bash {quoted_script}"
    return quoted_script


def _load_and_validate_script_report(report_path: Path) -> dict[str, Any]:
    if not report_path.is_file():
        return {
            "report_status": "missing",
            "assertion_count": 0,
            "assertions": [],
            "mismatches": ["report_missing"],
        }
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {
            "report_status": "invalid",
            "assertion_count": 0,
            "assertions": [],
            "mismatches": ["report_invalid"],
            "error": f"{type(exc).__name__}: {exc}",
        }
    if not isinstance(report, dict):
        return {
            "report_status": "invalid",
            "assertion_count": 0,
            "assertions": [],
            "mismatches": ["report_invalid"],
        }
    assertions = report.get("assertions")
    if not isinstance(assertions, list) or not assertions:
        return {
            "report_status": str(report.get("status", "") or ""),
            "assertion_count": 0,
            "assertions": [],
            "mismatches": ["assertions_invalid"],
            "report": report,
        }

    # The schema intentionally makes diagnostic fields optional. Normalize only
    # mechanical defaults, then recompute content assertions on the host.
    for assertion in assertions:
        if not isinstance(assertion, dict):
            continue
        if (
            not str(assertion.get("type", "") or "").strip()
            and "expected" in assertion
            and "actual" in assertion
        ):
            assertion["type"] = "json_eq"
        assertion_type = str(assertion.get("type", "") or "")
        if (
            assertion_type in SCRIPT_CONTENT_ASSERTION_TYPES
            and "expected" in assertion
            and "actual" in assertion
            and not isinstance(assertion.get("ok"), bool)
        ):
            evaluated_ok, _ = _evaluate_discovery_content_assertion(assertion)
            assertion["ok"] = evaluated_ok
    if not str(report.get("status", "") or "").strip():
        report["status"] = (
            "pass"
            if assertions
            and all(
                isinstance(assertion, dict) and assertion.get("ok") is True
                for assertion in assertions
            )
            else "fail"
        )

    schema_errors = validate_blackbox_schema(
        report,
        "script_assertion_report",
    )
    failing = []
    invalid = []
    semantic_errors = []
    has_content_assertion = False
    for index, assertion in enumerate(assertions):
        if not isinstance(assertion, dict):
            invalid.append(index)
            continue
        assertion_type = str(assertion.get("type", "") or "").strip()
        assertion_name = str(assertion.get("name", "") or "").strip()
        if (
            not assertion_name
            or assertion_type not in SCRIPT_ASSERTION_TYPES
            or not isinstance(assertion.get("ok"), bool)
        ):
            invalid.append(assertion_name or index)
            continue
        if assertion_type in SCRIPT_CONTENT_ASSERTION_TYPES:
            has_content_assertion = True
            if assertion.get("ok") is True and (
                "expected" not in assertion or "actual" not in assertion
            ):
                invalid.append(assertion_name)
            elif "expected" in assertion and "actual" in assertion:
                evaluated_ok, evaluation_error = _evaluate_discovery_content_assertion(
                    assertion
                )
                if evaluated_ok is not (assertion.get("ok") is True):
                    semantic_errors.append(
                        {
                            "name": assertion_name,
                            "declared_ok": assertion.get("ok") is True,
                            "evaluated_ok": evaluated_ok,
                            "error": evaluation_error,
                        }
                    )
        if assertion["ok"] is not True:
            failing.append(assertion_name)

    mismatches = []
    report_status = str(report.get("status", "") or "").lower()
    if schema_errors or report_status not in SCRIPT_REPORT_STATUSES:
        mismatches.append("report_invalid")
    elif report_status != "pass":
        mismatches.append("report_status")
    if invalid:
        mismatches.append("assertions_invalid")
    if semantic_errors:
        mismatches.append("assertion_semantics")
    if failing:
        mismatches.append("assertion_failures")
    if not has_content_assertion:
        mismatches.append("content_assertion")
    validation = {
        "report_status": str(report.get("status", "") or ""),
        "assertion_count": len(assertions),
        "assertions": assertions,
        "invalid_assertions": invalid,
        "failing_assertions": failing,
        "assertion_semantic_errors": semantic_errors,
        "mismatches": mismatches,
        "schema_errors": schema_errors,
        "report": report,
    }
    if mismatches:
        validation["allowed_assertion_types"] = sorted(SCRIPT_ASSERTION_TYPES)
        validation["content_assertion_types"] = sorted(
            SCRIPT_CONTENT_ASSERTION_TYPES
        )
    return validation


def _script_assertion_identity(
    assertion: dict[str, Any],
) -> tuple[str, str, tuple[str, ...]]:
    return (
        str(assertion.get("name", "") or "").strip(),
        str(assertion.get("type", "") or "").strip(),
        tuple(
            sorted(
                str(value)
                for value in assertion.get("test_point_ids") or []
                if str(value)
            )
        ),
    )


def _validate_script_report_against_oracle_baseline(
    report_validation: dict[str, Any],
    baseline_path: Path,
    *,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Evaluate current target measurements against immutable original-C expected values."""
    if not baseline_path.is_file():
        return {
            "status": "incomplete",
            "baseline_path": str(baseline_path),
            "mismatches": ["oracle_baseline_missing"],
            "expected_drift": [],
            "failing_assertions": [],
            "verified_test_point_ids": [],
        }
    try:
        baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {
            "status": "incomplete",
            "baseline_path": str(baseline_path),
            "mismatches": ["oracle_baseline_invalid"],
            "error": f"{type(exc).__name__}: {exc}",
            "expected_drift": [],
            "failing_assertions": [],
            "verified_test_point_ids": [],
        }
    baseline_assertions = baseline.get("assertions") if isinstance(baseline, dict) else None
    current_report = report_validation.get("report")
    current_assertions = (
        current_report.get("assertions")
        if isinstance(current_report, dict)
        else None
    )
    if (
        not isinstance(baseline, dict)
        or baseline.get("provenance") != "original_c_replay"
        or not isinstance(baseline_assertions, list)
        or not baseline_assertions
        or not isinstance(current_assertions, list)
    ):
        return {
            "status": "incomplete",
            "baseline_path": str(baseline_path),
            "mismatches": ["oracle_baseline_invalid"],
            "expected_drift": [],
            "failing_assertions": [],
            "verified_test_point_ids": [],
        }

    fixture_drift = []
    raw_fixture_provenance = baseline.get("fixture_provenance", [])
    if not isinstance(raw_fixture_provenance, list):
        return {
            "status": "incomplete",
            "baseline_path": str(baseline_path),
            "mismatches": ["oracle_baseline_invalid"],
            "error": "oracle baseline fixture_provenance must be a list",
            "expected_drift": [],
            "fixture_drift": [],
            "failing_assertions": [],
            "verified_test_point_ids": [],
        }
    if raw_fixture_provenance and work_dir is None:
        return {
            "status": "incomplete",
            "baseline_path": str(baseline_path),
            "mismatches": ["oracle_baseline_invalid"],
            "error": "oracle baseline fixture provenance requires a case work_dir",
            "expected_drift": [],
            "fixture_drift": [],
            "failing_assertions": [],
            "verified_test_point_ids": [],
        }
    for index, provenance in enumerate(raw_fixture_provenance):
        if not isinstance(provenance, dict):
            fixture_drift.append(
                {"index": index, "error": "fixture provenance entry must be an object"}
            )
            continue
        destination_text = str(provenance.get("destination", "") or "").strip()
        destination = Path(destination_text)
        expected_digest = str(provenance.get("sha256", "") or "").strip()
        if (
            not destination_text
            or destination.is_absolute()
            or destination_text in {".", ".."}
            or ".." in destination.parts
            or not expected_digest.startswith("sha256:")
        ):
            fixture_drift.append(
                {
                    "index": index,
                    "destination": destination_text,
                    "error": "fixture provenance destination or sha256 is invalid",
                }
            )
            continue
        actual_path = (Path(work_dir) / destination).resolve(strict=False)
        try:
            actual_path.relative_to(Path(work_dir).resolve(strict=False))
            actual = _path_content_fingerprint(actual_path)
        except (OSError, ValueError) as exc:
            fixture_drift.append(
                {
                    "destination": destination_text,
                    "expected_sha256": expected_digest,
                    "actual_sha256": "",
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            continue
        if actual["sha256"] != expected_digest:
            fixture_drift.append(
                {
                    "destination": destination_text,
                    "expected_sha256": expected_digest,
                    "actual_sha256": actual["sha256"],
                    "expected_size": provenance.get("size"),
                    "actual_size": actual["size"],
                }
            )

    current_by_identity: dict[tuple[str, str, tuple[str, ...]], dict[str, Any]] = {}
    duplicate_assertions = []
    for assertion in current_assertions:
        if not isinstance(assertion, dict):
            continue
        identity = _script_assertion_identity(assertion)
        if identity in current_by_identity:
            duplicate_assertions.append(identity[0])
        current_by_identity[identity] = assertion

    expected_drift = []
    failing_assertions = []
    assertion_errors = []
    verified_test_point_ids: set[str] = set()
    seen_baselines: set[tuple[str, str, tuple[str, ...]]] = set()
    for baseline_assertion in baseline_assertions:
        if not isinstance(baseline_assertion, dict):
            failing_assertions.append("<invalid-baseline-assertion>")
            continue
        identity = _script_assertion_identity(baseline_assertion)
        name = identity[0] or "<unnamed>"
        if identity in seen_baselines:
            failing_assertions.append(name)
            assertion_errors.append(
                {"name": name, "error": "duplicate assertion in oracle baseline"}
            )
            continue
        seen_baselines.add(identity)
        current = current_by_identity.get(identity)
        if current is None:
            failing_assertions.append(name)
            assertion_errors.append(
                {"name": name, "error": "assertion is missing from current report"}
            )
            continue
        locked_expected = baseline_assertion.get("expected")
        if current.get("expected") != locked_expected:
            expected_drift.append(name)
        locked_assertion = copy.deepcopy(current)
        locked_assertion["expected"] = copy.deepcopy(locked_expected)
        evaluated_ok, evaluation_error = _evaluate_discovery_content_assertion(
            locked_assertion
        )
        if not evaluated_ok:
            failing_assertions.append(name)
            assertion_errors.append({"name": name, "error": evaluation_error})
            continue
        if name not in expected_drift:
            verified_test_point_ids.update(identity[2])

    mismatches = []
    if duplicate_assertions:
        mismatches.append("oracle_baseline_assertions")
    if expected_drift:
        mismatches.append("oracle_expected_drift")
    if fixture_drift:
        mismatches.append("oracle_fixture_drift")
    if failing_assertions:
        mismatches.append("oracle_baseline_assertions")
    return {
        "status": "pass" if not mismatches else "fail",
        "provenance": "original_c_replay",
        "baseline_path": str(baseline_path),
        "command_id": str(baseline.get("command_id", "") or ""),
        "replay_count": int(baseline.get("replay_count", 0) or 0),
        "mismatches": list(dict.fromkeys(mismatches)),
        "expected_drift": list(dict.fromkeys(expected_drift)),
        "fixture_drift": fixture_drift,
        "failing_assertions": list(dict.fromkeys(failing_assertions)),
        "duplicate_assertions": list(dict.fromkeys(duplicate_assertions)),
        "assertion_errors": assertion_errors,
        "verified_test_point_ids": (
            [] if fixture_drift else sorted(verified_test_point_ids)
        ),
    }


def _compare_artifact_bytes_tolerance(actual_path: Path, expected_path: Path, rule: dict[str, Any]) -> dict[str, Any]:
    if not actual_path.is_file():
        return {"ok": False, "mismatches": ["actual_missing"], "actual_path": str(actual_path)}
    if not expected_path.is_file():
        return {"ok": False, "mismatches": ["expected_missing"], "expected_path": str(expected_path)}
    try:
        actual = actual_path.read_bytes()
        expected = expected_path.read_bytes()
    except OSError as exc:
        return {"ok": False, "mismatches": ["read_error"], "error": f"{type(exc).__name__}: {exc}"}

    paired_len = min(len(actual), len(expected))
    total_len = max(len(actual), len(expected), 1)
    paired_different = 0
    abs_sum = 0
    max_abs = 0
    for left, right in zip(actual[:paired_len], expected[:paired_len]):
        delta = abs(left - right)
        if delta:
            paired_different += 1
            abs_sum += delta
            max_abs = max(max_abs, delta)
    length_delta = abs(len(actual) - len(expected))
    different_bytes = paired_different + length_delta
    if length_delta:
        abs_sum += 255 * length_delta
        max_abs = max(max_abs, 255)

    metrics = {
        "actual_size": len(actual),
        "expected_size": len(expected),
        "different_bytes": different_bytes,
        "different_bytes_ratio": different_bytes / total_len,
        "mean_abs_error": abs_sum / total_len,
        "max_abs_error": max_abs,
    }
    mismatches = []
    threshold_fields = {
        "max_different_bytes": metrics["different_bytes"],
        "max_different_bytes_ratio": metrics["different_bytes_ratio"],
        "max_mean_abs_error": metrics["mean_abs_error"],
        "max_abs_error": metrics["max_abs_error"],
    }
    for threshold_name, actual_value in threshold_fields.items():
        rule_threshold_name = threshold_name
        if threshold_name not in rule:
            if threshold_name == "max_different_bytes" and "threshold" in rule:
                rule_threshold_name = "threshold"
            else:
                continue
        threshold = float(rule.get(rule_threshold_name))
        if actual_value > threshold:
            mismatches.append(threshold_name.removeprefix("max_"))
    return {"ok": not mismatches, "mismatches": mismatches, **metrics}


def _check_artifact_properties(actual_path: Path, rule: dict[str, Any]) -> dict[str, Any]:
    if not actual_path.is_file():
        return {"ok": False, "mismatches": ["actual_missing"], "actual_path": str(actual_path)}
    try:
        data = actual_path.read_bytes()
    except OSError as exc:
        return {"ok": False, "mismatches": ["read_error"], "error": f"{type(exc).__name__}: {exc}"}

    options = _artifact_properties_options(rule)
    offset = int(options.get("offset", 0) or 0)
    sample_length = options.get("sample_length")
    if sample_length is None:
        sample = data[offset:]
    else:
        sample = data[offset : offset + int(sample_length)]
    counts = Counter(sample)
    most_common_count = counts.most_common(1)[0][1] if counts else 0
    checked_size = len(sample)
    byte_frequency_ratio = most_common_count / checked_size if checked_size else 1.0
    nonzero_bytes = sum(1 for byte in sample if byte != 0)
    zero_bytes = checked_size - nonzero_bytes
    metrics = {
        "actual_size": len(data),
        "offset": offset,
        "checked_size": checked_size,
        "unique_bytes": len(counts),
        "most_common_byte_count": most_common_count,
        "byte_frequency_ratio": byte_frequency_ratio,
        "nonzero_bytes": nonzero_bytes,
        "nonzero_ratio": nonzero_bytes / checked_size if checked_size else 0.0,
        "zero_byte_ratio": zero_bytes / checked_size if checked_size else 1.0,
    }
    mismatches = []
    magic = options.get("magic_bytes")
    if magic is not None:
        expected_magic = _parse_magic_bytes(str(magic))
        metrics["magic_bytes"] = expected_magic.decode("latin1", errors="replace")
        if not data.startswith(expected_magic):
            mismatches.append("magic_bytes")
    if "min_size" in options and len(data) < int(options.get("min_size")):
        mismatches.append("size")
    if "max_size" in options and len(data) > int(options.get("max_size")):
        mismatches.append("size")
    if "min_unique_bytes" in options and metrics["unique_bytes"] < int(options.get("min_unique_bytes")):
        mismatches.append("unique_bytes")
    if "max_byte_frequency_ratio" in options and metrics["byte_frequency_ratio"] > float(options.get("max_byte_frequency_ratio")):
        mismatches.append("byte_frequency_ratio")
    if "min_nonzero_bytes" in options and metrics["nonzero_bytes"] < int(options.get("min_nonzero_bytes")):
        mismatches.append("nonzero_bytes")
    if "min_nonzero_ratio" in options and metrics["nonzero_ratio"] < float(options.get("min_nonzero_ratio")):
        mismatches.append("nonzero_ratio")
    if "max_zero_byte_ratio" in options and metrics["zero_byte_ratio"] > float(options.get("max_zero_byte_ratio")):
        mismatches.append("zero_byte_ratio")
    return {"ok": not mismatches, "mismatches": mismatches, **metrics}


def _parse_magic_bytes(value: str) -> bytes:
    text = str(value or "")
    if text.startswith("hex:"):
        try:
            return bytes.fromhex(text[4:].strip())
        except ValueError:
            return b""
    return text.encode("utf-8")


def _compare_results(rust_result: dict[str, Any], oracle_result: dict[str, Any]) -> dict[str, Any]:
    mismatches = []
    if int(rust_result.get("returncode", 1)) != int(oracle_result.get("returncode", 1)):
        mismatches.append("returncode")
    if _normalize_output(rust_result.get("stdout", "")) != _normalize_output(oracle_result.get("stdout", "")):
        mismatches.append("stdout")
    if _normalize_output(rust_result.get("stderr", "")) != _normalize_output(oracle_result.get("stderr", "")):
        mismatches.append("stderr")
    return {"ok": not mismatches, "mismatches": mismatches}


def _normalize_output(value: Any) -> str:
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(line.rstrip() for line in text.splitlines()).strip()


def _render_template(template: str, context: dict[str, str]) -> str:
    rendered = str(template or "")
    for key, value in context.items():
        rendered = rendered.replace("{" + key + "}", shlex.quote(str(value)))
    return rendered


def _render_path_template(template: str, context: dict[str, str]) -> str:
    rendered = str(template or "")
    for key, value in context.items():
        rendered = rendered.replace("{" + key + "}", str(value))
    return rendered


def _resolve_artifact_path(template: str, context: dict[str, str]) -> Path:
    rendered = _render_path_template(template, context)
    path = Path(rendered)
    if path.is_absolute():
        return path
    work_dir = context.get("work_dir", "")
    if work_dir:
        return Path(work_dir) / path
    return path


def _plan_uses_differential(plan: dict[str, Any]) -> bool:
    if str(plan.get("strategy", "") or "") == "differential":
        return True
    for case in plan.get("cases") or []:
        if isinstance(case, dict) and str(case.get("kind", "") or "") == "differential":
            return True
    return False


def _first_unknown_placeholder(value: str) -> str:
    for match in re.finditer(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", str(value or "")):
        name = match.group(1)
        if name not in ALLOWED_PLACEHOLDERS:
            return name
    return ""


def _first_forbidden_command_token(command: str) -> str:
    for argv in _shell_command_argvs(command):
        if not argv:
            continue
        executable = Path(argv[0]).name
        if executable in FORBIDDEN_COMMAND_TOKENS:
            return executable
        if executable == "service" and any(
            value in SERVICE_MUTATING_ACTIONS for value in argv[1:]
        ):
            return executable
    return ""


def _shell_command_argvs(command: str) -> list[list[str]]:
    """Parse shell command positions, excluding data passed as arguments.

    This is intentionally a small command-position parser, not a text scan.
    Generated plans with shell expansion or command substitution are rejected
    by the normal shell-syntax/sandbox policy before execution; the parser
    only identifies executable argv vectors for the capability policy.
    """
    text = str(command or "").strip()
    if not text:
        return []
    try:
        lexer = shlex.shlex(text, posix=True, punctuation_chars="|&;<>()")
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError:
        return []

    separators = {"|", "||", "&", "&&", ";", "(", ")", "<", ">", ">>", "<<", "2>"}
    segments: list[list[str]] = []
    current: list[str] = []
    skip_redirection_target = False
    for token in tokens:
        if token in separators:
            if current:
                segments.append(current)
                current = []
            skip_redirection_target = token in {"<", ">", ">>", "<<", "2>"}
            continue
        if skip_redirection_target:
            skip_redirection_target = False
            continue
        current.append(token)
    if current:
        segments.append(current)

    invocations: list[list[str]] = []
    for segment in segments:
        argv = _shell_segment_command(segment)
        if not argv:
            continue
        invocations.append(argv)
        executable = Path(argv[0]).name
        if executable in {"sh", "bash", "dash", "zsh"}:
            for index, value in enumerate(argv[:-1]):
                if value == "-c":
                    invocations.extend(_shell_command_argvs(argv[index + 1]))
                    break
    return invocations


def _shell_segment_command(segment: list[str]) -> list[str]:
    """Return the executable argv of one shell segment."""
    values = list(segment)
    while values and _is_shell_assignment(values[0]):
        values.pop(0)
    if not values:
        return []

    wrappers = {"command", "exec", "nohup"}
    while values and Path(values[0]).name in wrappers:
        values.pop(0)
        while values and values[0].startswith("-"):
            values.pop(0)
    if not values:
        return []

    executable = Path(values[0]).name
    if executable == "env":
        values.pop(0)
        while values and (values[0].startswith("-") or _is_shell_assignment(values[0])):
            values.pop(0)
        if not values:
            return []
    elif executable == "timeout":
        values.pop(0)
        while values and values[0].startswith("-"):
            values.pop(0)
        if values:
            values.pop(0)
        if not values:
            return []
    elif executable == "nice":
        values.pop(0)
        if values and values[0].startswith("-"):
            values.pop(0)
        if not values:
            return []
    return values


def _is_shell_assignment(value: str) -> bool:
    if "=" not in value:
        return False
    name, _, _ = value.partition("=")
    return bool(name) and (
        name[0].isalpha() or name[0] == "_"
    ) and all(character.isalnum() or character == "_" for character in name)


def _path_value(value: Any) -> str:
    return str(value or "").strip()


def _safe_name(value: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", value.strip())
    return safe or "case"


def _clip(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        text = value.decode("utf-8", errors="replace")
    else:
        text = str(value)
    if len(text) <= MAX_CAPTURE_CHARS:
        return text
    return text[:MAX_CAPTURE_CHARS] + "\n[truncated]"
