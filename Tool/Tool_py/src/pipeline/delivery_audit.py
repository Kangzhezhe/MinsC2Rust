"""Structured implementation diagnostics for generated Rust deliveries."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from pipeline.function_identity import rust_identifiers_equal
from pipeline.function_retirement import (
    RETIREMENT_FINAL,
    retirement_metadata_from_code,
    validate_retired_placeholder,
)
from utils import build_rust_safety_inventory, split_rust_top_level_items_structural


CommandRunner = Callable[[list[str], Path, int], dict[str, Any]]


def audit_rust_delivery(
    project_root: os.PathLike[str] | str,
    *,
    delivery_contract: Mapping[str, Any] | None = None,
    retired_functions: Mapping[str, Mapping[str, Any]] | None = None,
    command_runner: CommandRunner | None = None,
    timeout_seconds: int = 300,
    inspect_native_links: bool = True,
    output_path: os.PathLike[str] | str | None = None,
) -> dict[str, Any]:
    """Report completeness issues and non-blocking implementation traits."""
    root = Path(project_root).resolve(strict=False)
    runner = command_runner or _run_command
    violations: list[dict[str, Any]] = []
    non_blocking_findings: list[dict[str, Any]] = []
    accepted_retirements: list[dict[str, Any]] = []
    accepted_delivery_exports: list[dict[str, Any]] = []
    accepted_retirement_locations: set[tuple[str, int, str]] = set()
    accepted_export_locations: set[tuple[str, int, str]] = set()
    required_export_functions = _required_delivery_export_functions(
        delivery_contract
    )
    rust_files = list(_iter_local_rust_files(root))

    for path in rust_files:
        relative = path.relative_to(root).as_posix()
        try:
            source = path.read_text(encoding="utf-8")
        except OSError as exc:
            violations.append(
                _violation("source_read_error", relative, 0, str(exc))
            )
            continue
        safety = build_rust_safety_inventory(source)
        if safety is None:
            violations.append(
                _violation(
                    "ast_parse_error",
                    relative,
                    0,
                    "syn could not parse the generated Rust source",
                )
            )
            continue
        for item in safety:
            finding = _violation(item.kind, relative, item.start_line, item.detail)
            if item.kind == "placeholder_macro":
                accepted_retirement = _accepted_finalized_retirement(
                    source,
                    line=item.start_line,
                    relative_path=relative,
                    retired_functions=retired_functions,
                )
                if accepted_retirement:
                    retired_name, declaration_line = accepted_retirement
                    location = (relative, declaration_line, retired_name)
                    if location not in accepted_retirement_locations:
                        accepted_retirement_locations.add(location)
                        accepted_retirements.append(
                            {
                                "path": relative,
                                "line": declaration_line,
                                "function": retired_name,
                            }
                        )
                    continue
                violations.append(finding)
                continue
            if (
                item.kind == "foreign_abi"
                and required_export_functions
            ):
                export_name = _delivery_export_at_line(
                    source,
                    line=item.start_line,
                    required_functions=required_export_functions,
                )
                if export_name:
                    location = (relative, item.start_line, export_name)
                    if location not in accepted_export_locations:
                        accepted_export_locations.add(location)
                        accepted_delivery_exports.append(
                            {
                                "path": relative,
                                "line": item.start_line,
                                "function": export_name,
                            }
                        )
                    non_blocking_findings.append(finding)
                    continue
            non_blocking_findings.append(finding)

    cargo_inspection = (
        _inspect_root_native_links(
            root,
            runner=runner,
            timeout_seconds=timeout_seconds,
        )
        if inspect_native_links
        else {
            "status": "not_run",
            "root_package_id": "",
            "linked_libs": [],
            "linked_paths": [],
            "violations": [],
        }
    )
    cargo_findings = cargo_inspection.pop("violations")
    cargo_errors = [
        finding
        for finding in cargo_findings
        if finding.get("kind") != "native_link"
    ]
    cargo_inspection["status"] = "fail" if cargo_errors else "pass"
    violations.extend(cargo_errors)
    for finding in cargo_findings:
        if finding.get("kind") != "native_link":
            continue
        non_blocking_findings.append(finding)

    finding_counts: dict[str, int] = {}
    for finding in [*violations, *non_blocking_findings]:
        kind = str(finding.get("kind", "unknown") or "unknown")
        finding_counts[kind] = finding_counts.get(kind, 0) + 1

    result = {
        "schema_version": 1,
        "status": "pass" if not violations else "fail",
        "role": "diagnostic",
        "affects_acceptance": False,
        "project_root": str(root),
        "rust_files_scanned": [path.relative_to(root).as_posix() for path in rust_files],
        "cargo_inspection": cargo_inspection,
        "violations": violations,
        "non_blocking_findings": non_blocking_findings,
        "accepted_retirements": accepted_retirements,
        "accepted_delivery_exports": accepted_delivery_exports,
        "implementation_profile": {
            "finding_counts": finding_counts,
            "native_dependencies": list(cargo_inspection.get("linked_libs") or []),
        },
        "message": (
            "delivery diagnostics complete"
            if not violations
            else f"delivery diagnostics found {len(violations)} completeness or inspection issue(s)"
        ),
    }
    if output_path is not None:
        destination = Path(output_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(destination, result)
    return result


def _required_delivery_export_functions(
    delivery_contract: Mapping[str, Any] | None,
) -> set[str]:
    if not isinstance(delivery_contract, Mapping):
        return set()
    if str(delivery_contract.get("artifact_kind", "") or "") != "cdylib":
        return set()
    functions: set[str] = set()
    for export in delivery_contract.get("required_exports") or []:
        if not isinstance(export, Mapping):
            continue
        if str(export.get("abi", "") or "") != "C":
            continue
        if export.get("preserve_c_signature") is not True:
            continue
        function = str(export.get("function", "") or "").strip()
        if function:
            functions.add(function)
    return functions


def _delivery_export_at_line(
    source: str,
    *,
    line: int,
    required_functions: set[str],
) -> str:
    items = split_rust_top_level_items_structural(source)
    if items is None:
        return ""
    function_item = next(
        (
            item
            for item in items
            if item.item_type == "Function"
            and item.start_line <= line <= item.end_line
        ),
        None,
    )
    if function_item is None:
        return ""
    return next(
        (
            required
            for required in required_functions
            if rust_identifiers_equal(required, function_item.name)
        ),
        "",
    )


def _accepted_finalized_retirement(
    source: str,
    *,
    line: int,
    relative_path: str,
    retired_functions: Mapping[str, Mapping[str, Any]] | None,
) -> tuple[str, int] | None:
    if not retired_functions:
        return None
    items = split_rust_top_level_items_structural(source)
    if items is None:
        return None
    function_item = next(
        (
            item
            for item in items
            if item.item_type == "Function"
            and item.start_line <= line <= item.end_line
        ),
        None,
    )
    if function_item is None:
        return None
    is_test = relative_path.startswith("tests/")
    if validate_retired_placeholder(function_item.code, is_test=is_test):
        return None
    source_metadata = retirement_metadata_from_code(
        relative_path,
        function_item.name,
        function_item.code,
    )
    if source_metadata is None:
        return None
    for registered in retired_functions.values():
        if not isinstance(registered, Mapping):
            continue
        if str(registered.get("status", "") or "") != RETIREMENT_FINAL:
            continue
        if not rust_identifiers_equal(
            registered.get("name", ""),
            function_item.name,
        ):
            continue
        if any(
            str(registered.get(field, "") or "").strip()
            != str(source_metadata.get(field, "") or "").strip()
            for field in ("signature", "reason", "caller_action")
        ):
            continue
        return function_item.name, function_item.start_line
    return None


def _iter_local_rust_files(root: Path) -> Iterable[Path]:
    if not root.is_dir():
        return []
    return sorted(
        path
        for path in root.rglob("*.rs")
        if path.is_file()
        and not any(part in {".git", "target"} for part in path.relative_to(root).parts)
    )


def _inspect_root_native_links(
    root: Path,
    *,
    runner: CommandRunner,
    timeout_seconds: int,
) -> dict[str, Any]:
    violations: list[dict[str, Any]] = []
    metadata_result = runner(
        ["cargo", "metadata", "--format-version", "1", "--no-deps"],
        root,
        timeout_seconds,
    )
    metadata, metadata_error = _decode_json_document(metadata_result)
    if metadata_error:
        violations.append(
            _violation("cargo_inspection_error", "Cargo.toml", 0, metadata_error)
        )
        return {
            "status": "fail",
            "root_package_id": "",
            "linked_libs": [],
            "linked_paths": [],
            "violations": violations,
        }

    manifest = (root / "Cargo.toml").resolve(strict=False)
    root_package_id = ""
    for package in metadata.get("packages") or []:
        if not isinstance(package, dict):
            continue
        candidate = Path(str(package.get("manifest_path", "") or "")).resolve(
            strict=False
        )
        if candidate == manifest:
            root_package_id = str(package.get("id", "") or "")
            break
    if not root_package_id:
        violations.append(
            _violation(
                "cargo_inspection_error",
                "Cargo.toml",
                0,
                "cargo metadata did not identify the generated root package",
            )
        )
        return {
            "status": "fail",
            "root_package_id": "",
            "linked_libs": [],
            "linked_paths": [],
            "violations": violations,
        }

    build_result = runner(
        ["cargo", "build", "--message-format=json-render-diagnostics"],
        root,
        timeout_seconds,
    )
    if int(build_result.get("returncode", 1) or 0) != 0:
        detail = str(build_result.get("stderr", "") or "").strip()
        violations.append(
            _violation(
                "cargo_inspection_error",
                "Cargo.toml",
                0,
                "cargo build failed during delivery audit"
                + (f": {detail[-1200:]}" if detail else ""),
            )
        )

    linked_libs: set[str] = set()
    linked_paths: set[str] = set()
    for line in str(build_result.get("stdout", "") or "").splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("reason") != "build-script-executed":
            continue
        if str(event.get("package_id", "") or "") != root_package_id:
            continue
        linked_libs.update(str(value) for value in event.get("linked_libs") or [])
        linked_paths.update(str(value) for value in event.get("linked_paths") or [])

    if linked_libs or linked_paths:
        detail_parts = []
        if linked_libs:
            detail_parts.append("linked_libs=" + ",".join(sorted(linked_libs)))
        if linked_paths:
            detail_parts.append("linked_paths=" + ",".join(sorted(linked_paths)))
        violations.append(
            _violation(
                "native_link",
                "Cargo.toml",
                0,
                "root package emits native link instructions: " + "; ".join(detail_parts),
            )
        )

    return {
        "status": "pass" if not violations else "fail",
        "root_package_id": root_package_id,
        "linked_libs": sorted(linked_libs),
        "linked_paths": sorted(linked_paths),
        "violations": violations,
    }


def _decode_json_document(result: dict[str, Any]) -> tuple[dict[str, Any], str]:
    if int(result.get("returncode", 1) or 0) != 0:
        detail = str(result.get("stderr", "") or "").strip()
        return {}, "cargo metadata failed" + (f": {detail[-1200:]}" if detail else "")
    try:
        payload = json.loads(str(result.get("stdout", "") or ""))
    except json.JSONDecodeError as exc:
        return {}, f"cargo metadata returned invalid JSON: {exc}"
    if not isinstance(payload, dict):
        return {}, "cargo metadata did not return a JSON object"
    return payload, ""


def _run_command(command: list[str], cwd: Path, timeout: int) -> dict[str, Any]:
    try:
        process = subprocess.run(
            command,
            cwd=cwd,
            check=False,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
        return {
            "returncode": process.returncode,
            "stdout": process.stdout,
            "stderr": process.stderr,
        }
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"returncode": 1, "stdout": "", "stderr": str(exc)}


def _violation(kind: str, path: str, line: int, detail: str) -> dict[str, Any]:
    return {
        "kind": kind,
        "path": path,
        "line": int(line or 0),
        "detail": str(detail or ""),
    }


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(temporary, path)
