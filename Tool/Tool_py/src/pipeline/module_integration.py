"""Small, host-owned module integration stage.

Integration groups are derived from existing structured translation evidence. The
agent never creates the group metadata or the acceptance contract; it only edits
the Rust workspace and uses the host validation tool.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import shutil
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable, Mapping

from tree_sitter import Language, Node, Parser
import tree_sitter_rust

from .executable_blackbox import (
    materialize_generated_oracle_assets,
    run_acceptance_plan,
)
from .cargo_manifest_policy import CargoManifestPolicy
from .delivery_audit import audit_rust_delivery
from .function_identity import function_ref_name, function_ref_owner, make_function_ref
from .managed_process import run_managed_argv


ORACLE_TRUST_RANK = {
    "T0_unverified": 0,
    "T1_agent_inferred": 1,
    "T2_generated_c_validated": 2,
    "T3_c_differential": 3,
    "T4_upstream_trusted": 4,
}


def _attribute_is_test(source: bytes, node: Node) -> bool:
    attribute = next(
        (child for child in node.named_children if child.type == "attribute"),
        None,
    )
    if attribute is None:
        return False
    path = next(
        (
            child
            for child in attribute.named_children
            if child.type in {"identifier", "scoped_identifier"}
        ),
        None,
    )
    if path is None:
        return False
    return source[path.start_byte : path.end_byte].decode("utf-8") == "test"


def _count_rust_test_functions(source: bytes) -> int:
    tree = Parser(Language(tree_sitter_rust.language())).parse(source)
    if tree.root_node.has_error:
        return 0

    def visit(parent: Node) -> int:
        count = 0
        pending_test_attribute = False
        for child in parent.named_children:
            if child.type == "attribute_item":
                pending_test_attribute = pending_test_attribute or _attribute_is_test(
                    source,
                    child,
                )
                continue
            if child.type in {"line_comment", "block_comment"}:
                continue
            if child.type == "function_item" and pending_test_attribute:
                count += 1
            pending_test_attribute = False
            count += visit(child)
        return count

    return visit(tree.root_node)


class _ModuleIntegrationToolResult:
    def __init__(self, payload: Mapping[str, Any], *, is_error: bool = False) -> None:
        self.content = json.dumps(dict(payload), ensure_ascii=False)
        self.is_error = bool(is_error)


def _canonical_ref(value: Any, *, default_owner: str = "") -> str:
    owner = function_ref_owner(value) or default_owner
    name = function_ref_name(value)
    return make_function_ref(owner, name) if owner and name else ""


def verified_discovery_test_points(
    discovery: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    """Return semantic test-point descriptions backed by successful C replay."""
    if not isinstance(discovery, Mapping):
        return []
    verified_ids = {
        str(point_id)
        for result in discovery.get("verification_results") or []
        if isinstance(result, Mapping) and result.get("ok") is True
        for point_id in result.get("verified_test_point_ids") or []
        if str(point_id)
    }
    points: list[dict[str, Any]] = []
    for point in discovery.get("test_points") or []:
        if not isinstance(point, Mapping):
            continue
        point_id = str(point.get("id", "") or "").strip()
        if not point_id:
            continue
        if point_id not in verified_ids and point.get("verified_on_c") is not True:
            continue
        points.append(deepcopy(dict(point)))
    existing_ids = {str(point.get("id", "") or "") for point in points}
    evidence = discovery.get("acceptance_evidence")
    if isinstance(evidence, Mapping):
        for case in evidence.get("cases") or []:
            if not isinstance(case, Mapping) or case.get("disposition") != "required":
                continue
            point_id = f"host_acceptance:{case.get('id')}"
            if point_id in existing_ids:
                continue
            points.append(
                {
                    "id": point_id,
                    "category": "core",
                    "description": f"Host-provided acceptance case {case.get('id')}",
                    "priority": "required",
                    "evidence": [str(value) for value in case.get("evidence") or []],
                    "verified_on_c": True,
                }
            )
            existing_ids.add(point_id)
    return points


def verified_discovery_cases(
    discovery: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    """Return successful original-C observations once per verification command."""
    if not isinstance(discovery, Mapping):
        return []
    cases: list[dict[str, Any]] = []
    for result in discovery.get("verification_results") or []:
        if not isinstance(result, Mapping) or result.get("ok") is not True:
            continue
        if str(result.get("id", "") or "") == "host_acceptance_evidence":
            continue
        assertions: list[dict[str, Any]] = []
        report_files: list[str] = []
        command_id = str(result.get("id", "") or "command")
        for run_index, run in enumerate(result.get("runs") or [], start=1):
            if not isinstance(run, Mapping):
                continue
            assertion_report = run.get("assertion_report") or {}
            if not isinstance(assertion_report, Mapping):
                continue
            report_path = str(assertion_report.get("path", "") or "")
            if report_path:
                report_files.append(f"reports/{command_id}-{run_index}.json")
            report = assertion_report.get("report") or {}
            for assertion in report.get("assertions") or [] if isinstance(report, Mapping) else []:
                if not isinstance(assertion, Mapping):
                    continue
                assertions.append(
                    {
                        key: deepcopy(assertion[key])
                        for key in (
                            "name",
                            "type",
                            "test_point_ids",
                            "expected",
                            "actual",
                            "absolute_tolerance",
                            "relative_tolerance",
                        )
                        if key in assertion
                    }
                )
        cases.append(
            {
                "command_id": str(result.get("id", "") or ""),
                "test_point_ids": sorted(
                    {str(value) for value in result.get("verified_test_point_ids") or [] if str(value)}
                ),
                "argv": [str(value) for value in result.get("argv") or []],
                "assertions": assertions,
                "report_files": report_files,
            }
        )
    evidence = discovery.get("acceptance_evidence")
    if isinstance(evidence, Mapping):
        for case in evidence.get("cases") or []:
            if not isinstance(case, Mapping) or case.get("disposition") != "required":
                continue
            case_id = str(case.get("id", "") or "")
            cases.append(
                {
                    "command_id": f"host_acceptance:{case_id}",
                    "test_point_ids": [f"host_acceptance:{case_id}"],
                    "input": deepcopy(dict(case.get("input") or {})),
                    "expected": deepcopy(dict(case.get("expected") or {})),
                    "evidence": [str(value) for value in case.get("evidence") or []],
                    "assertions": [],
                    "report_files": [],
                }
            )
    return cases


def materialize_discovery_evidence(
    discovery: Mapping[str, Any] | None,
    workspace_root: os.PathLike[str] | str,
) -> list[str]:
    """Expose only C-verified discovery metadata and referenced harness sources."""
    if not isinstance(discovery, Mapping):
        return []
    destination = Path(workspace_root).resolve(strict=False) / "c_evidence/discovery"
    destination.mkdir(parents=True, exist_ok=True)
    (destination / "discovery.json").write_text(
        json.dumps(dict(discovery), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    verified_cases = verified_discovery_cases(discovery)
    (destination / "verified_cases.json").write_text(
        json.dumps(verified_cases, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    successful_results = [
        result
        for result in discovery.get("verification_results") or []
        if isinstance(result, Mapping) and result.get("ok") is True
    ]
    replay_roots = [
        Path(str(result.get("cwd", "") or "")).resolve(strict=False)
        for result in successful_results
        if str(result.get("cwd", "") or "")
    ]
    successful_command_ids = {
        str(result.get("id", "") or "")
        for result in discovery.get("verification_results") or []
        if isinstance(result, Mapping) and result.get("ok") is True
    }
    evidence_patterns = {
        str(value)
        for point in discovery.get("test_points") or []
        if isinstance(point, Mapping)
        for value in point.get("evidence") or []
        if not Path(str(value)).is_absolute()
        and ".." not in Path(str(value)).parts
    }
    evidence_patterns.update(
        str(value)
        for command in discovery.get("verification_commands") or []
        if isinstance(command, Mapping)
        and str(command.get("id", "") or "") in successful_command_ids
        for value in command.get("evidence") or []
        if not Path(str(value)).is_absolute()
        and ".." not in Path(str(value)).parts
    )
    source_files: dict[str, Path] = {}
    for pattern in sorted(evidence_patterns):
        for root in replay_roots:
            for source in root.glob(pattern):
                if source.is_file():
                    source_files.setdefault(source.relative_to(root).as_posix(), source)

    command_by_id = {
        str(command.get("id", "") or ""): command
        for command in discovery.get("verification_commands") or []
        if isinstance(command, Mapping)
    }
    for result in successful_results:
        root = Path(str(result.get("cwd", "") or "")).resolve(strict=False)
        command = command_by_id.get(str(result.get("id", "") or ""), {})
        argv = result.get("argv") or command.get("argv") or []
        for value in argv[1:]:
            candidate = Path(str(value))
            source = candidate if candidate.is_absolute() else root / candidate
            source = source.resolve(strict=False)
            try:
                relative = source.relative_to(root)
            except ValueError:
                continue
            if source.is_file():
                source_files.setdefault(relative.as_posix(), source)

    generated_binary_suffixes = {".a", ".dll", ".dylib", ".exe", ".o", ".so"}
    copied: list[str] = []
    for relative_text, source in sorted(source_files.items()):
        if source.suffix.lower() in generated_binary_suffixes:
            continue
        target = destination / relative_text
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        copied.append(relative_text)

    for result in successful_results:
        command_id = str(result.get("id", "") or "command")
        for run_index, run in enumerate(result.get("runs") or [], start=1):
            assertion_report = run.get("assertion_report") if isinstance(run, Mapping) else None
            source_text = str((assertion_report or {}).get("path", "") or "")
            source = Path(source_text) if source_text else None
            if source is None or not source.is_file():
                continue
            target = destination / "reports" / f"{command_id}-{run_index}.json"
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            copied.append(target.relative_to(destination).as_posix())
    return sorted(set(copied))


def _group_id(source: str, entry_points: list[str]) -> str:
    payload = (source + "\0" + "\0".join(entry_points)).encode("utf-8")
    return "group-" + hashlib.sha256(payload).hexdigest()[:12]


def build_integration_groups(
    function_inventory: Mapping[str, Any] | None,
    *,
    translation_context: Mapping[str, Any] | None,
    project_kind: str,
    entry_source: str = "",
) -> list[dict[str, Any]]:
    """Build deterministic semantic groups from the existing host evidence.

    A context module summary is a semantic seed, while the AST-derived source
    inventory supplies its stable function membership. Direct graph neighbours
    are recorded as dependencies or members; no project names or source-specific
    rules are used.
    """

    inventory = function_inventory if isinstance(function_inventory, Mapping) else {}
    source_functions: dict[str, list[str]] = {}
    for module in inventory.get("modules") or []:
        if not isinstance(module, Mapping):
            continue
        source = str(module.get("source", "") or "").strip()
        functions = sorted(
            {
                _canonical_ref(value, default_owner=source)
                for value in module.get("functions") or []
                if _canonical_ref(value, default_owner=source)
            }
        )
        if source:
            source_functions[source] = functions

    adjacency: dict[str, set[str]] = {ref: set() for values in source_functions.values() for ref in values}
    for edge in inventory.get("call_edges") or []:
        if not isinstance(edge, Mapping):
            continue
        caller = _canonical_ref(edge.get("caller"))
        callee = _canonical_ref(edge.get("callee"))
        if caller not in adjacency or callee not in adjacency or caller == callee:
            continue
        adjacency[caller].add(callee)
        adjacency[callee].add(caller)

    context = translation_context if isinstance(translation_context, Mapping) else {}
    key_by_source: dict[str, set[str]] = {}
    for item in context.get("key_functions") or []:
        if not isinstance(item, Mapping):
            continue
        source = str(item.get("source", "") or "").strip()
        name = str(item.get("function", "") or "").strip()
        ref = make_function_ref(source, name)
        if source and ref in set(source_functions.get(source, [])):
            key_by_source.setdefault(source, set()).add(ref)

    entry = str(entry_source or "").strip()
    if entry in source_functions:
        main_ref = make_function_ref(entry, "main")
        if main_ref in set(source_functions[entry]):
            key_by_source.setdefault(entry, set()).add(main_ref)

    summaries = {
        str(item.get("source", "") or "").strip(): item
        for item in context.get("module_summaries") or []
        if isinstance(item, Mapping) and str(item.get("source", "") or "").strip()
    }
    if str(project_kind or "library").strip().lower() == "library" and source_functions:
        members = sorted(ref for values in source_functions.values() for ref in values)
        entry_points = sorted(
            ref for values in key_by_source.values() for ref in values
        )
        invariants = sorted(
            {
                str(value)
                for item in summaries.values()
                for value in item.get("invariants") or []
                if str(value)
            }
        )
        evidence = sorted(
            {
                str(value)
                for item in summaries.values()
                for value in item.get("evidence") or []
                if str(value)
            }
        )
        return [
            {
                "schema_version": 1,
                "id": _group_id("project", members[:1]),
                "source": "project",
                "members": members,
                "entry_points": entry_points,
                "dependencies": [],
                "test_points": [],
                "case_names": [],
                "role": "project-level test integration",
                "invariants": invariants,
                "evidence": evidence,
            }
        ]

    # Module summaries are guidance, not an ownership filter. A partial
    # context may omit a summary while still identifying a reliable key
    # function in that source.
    sources = sorted(set(key_by_source) & set(source_functions))

    groups: list[dict[str, Any]] = []
    for source in sources:
        seeds = sorted(key_by_source.get(source, set()))
        if not seeds:
            # A source summary without a verified entry point is useful context,
            # but it has no deterministic behavior boundary to integrate yet.
            continue
        source_refs = set(source_functions.get(source, []))
        neighbors = {
            neighbor
            for seed in seeds
            for neighbor in adjacency.get(seed, set())
        }
        members = sorted(source_refs & (set(seeds) | neighbors))
        if not members:
            members = seeds
        dependencies = sorted(
            neighbor
            for member in members
            for neighbor in adjacency.get(member, set())
            if neighbor not in members
        )
        summary = summaries.get(source, {})
        groups.append(
            {
                "schema_version": 1,
                "id": _group_id(source, seeds),
                "source": source,
                "members": members,
                "entry_points": seeds,
                "dependencies": dependencies,
                "test_points": [],
                "case_names": [],
                "role": str(summary.get("role", "") or ""),
                "invariants": [str(value) for value in summary.get("invariants") or []],
                "evidence": [str(value) for value in summary.get("evidence") or []],
            }
        )

    return groups


def bind_integration_cases(
    groups: list[dict[str, Any]],
    plan: Mapping[str, Any] | None,
    *,
    entry_source: str = "",
) -> list[dict[str, Any]]:
    """Attach locked-plan cases to groups using explicit structured references.

    New discovery data may provide ``test_points[].function_refs``. Existing
    discovery remains compatible: cases for the selected executable entry target
    are assigned to the group owning ``entry_source``.
    """

    bound = deepcopy(groups)
    if not isinstance(plan, Mapping):
        return bound
    discovery = plan.get("project_discovery")
    discovery = discovery if isinstance(discovery, Mapping) else {}
    point_functions: dict[str, set[str]] = {}
    for point in discovery.get("test_points") or []:
        if not isinstance(point, Mapping):
            continue
        point_id = str(point.get("id", "") or "").strip()
        refs = point.get("function_refs") or point.get("functions") or []
        if point_id and isinstance(refs, list):
            point_functions[point_id] = {
                _canonical_ref(value)
                for value in refs
                if _canonical_ref(value)
            }
    target_sources = {
        str(target.get("id", "") or ""): str(target.get("entry_source", "") or "")
        for target in discovery.get("run_targets") or []
        if isinstance(target, Mapping) and str(target.get("id", "") or "")
    }
    for group in bound:
        group["case_names"] = []
        group["test_points"] = []
    for raw_case in plan.get("cases") or []:
        if not isinstance(raw_case, Mapping):
            continue
        case_name = str(raw_case.get("name", "") or "").strip()
        if not case_name:
            continue
        covers = [str(value) for value in raw_case.get("covers") or []]
        refs = {ref for point in covers for ref in point_functions.get(point, set())}
        candidates = [
            group
            for group in bound
            if refs.intersection(set(group.get("members") or []))
        ]
        if not candidates:
            target_source = target_sources.get(str(raw_case.get("run_target_id", "") or ""), "")
            candidates = [group for group in bound if group.get("source") == target_source]
        if not candidates and len(bound) == 1:
            candidates = list(bound)
        if not candidates and entry_source:
            candidates = [group for group in bound if group.get("source") == entry_source]
        if not candidates:
            continue
        for group in sorted(candidates, key=lambda value: str(value.get("id", ""))):
            group["case_names"].append(case_name)
            group["test_points"] = sorted(
                set(group.get("test_points") or []).union(covers)
            )
    for group in bound:
        group["case_names"] = sorted(set(group.get("case_names") or []))
    return bound


class ModuleIntegrationValidationTool:
    """Validate only the current group through a host-owned acceptance runner."""

    name = "ValidateModuleIntegration"
    description = (
        "Run the locked acceptance cases assigned to the current integration group. "
        "This is an iteration gate; it does not change the acceptance plan."
    )
    input_schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {},
    }

    def __init__(
        self,
        *,
        plan: Mapping[str, Any],
        group: Mapping[str, Any],
        blackbox_root: os.PathLike[str] | str,
        validation_root: os.PathLike[str] | str,
        project_kind: str,
        max_calls: int = 5,
        runner: Callable[..., dict[str, Any]] | None = None,
        require_integration_tests: bool = False,
        host_validation: Mapping[str, Any] | None = None,
        delivery_contract: Mapping[str, Any] | None = None,
        retired_functions: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        self.plan = deepcopy(dict(plan))
        self.group = deepcopy(dict(group))
        self.blackbox_root = Path(blackbox_root).resolve(strict=False)
        self.validation_root = Path(validation_root).resolve(strict=False)
        self.project_kind = str(project_kind or "library").strip().lower()
        self.max_calls = max(1, int(max_calls or 5))
        self.calls = 0
        self.last_result: dict[str, Any] | None = None
        self.runner = runner
        self.require_integration_tests = bool(require_integration_tests)
        self.host_validation = deepcopy(dict(host_validation or {}))
        self.delivery_contract = deepcopy(dict(delivery_contract or {}))
        self.retired_functions = deepcopy(dict(retired_functions or {}))
        project_root_text = str(self.plan.get("rust_project_root", "") or "").strip()
        self._initial_cargo_toml: str | None = None
        if project_root_text:
            try:
                self._initial_cargo_toml = (
                    Path(project_root_text).resolve(strict=False) / "Cargo.toml"
                ).read_text(encoding="utf-8")
            except OSError:
                pass

    def is_read_only(self) -> bool:
        return False

    def to_api_schema(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
        }

    def execute(self, **_kwargs: Any) -> _ModuleIntegrationToolResult:
        self.calls += 1
        if self.calls > self.max_calls:
            return self._remember(
                {
                    "status": "incomplete",
                    "semantic_status": "incomplete",
                    "code": "validation_budget_exhausted",
                    "message": f"module integration validation budget exhausted ({self.max_calls})",
                    "group_id": self.group.get("id", ""),
                },
            )
        project_root_text = str(self.plan.get("rust_project_root", "") or "").strip()
        if self._initial_cargo_toml is not None and project_root_text:
            cargo_path = Path(project_root_text).resolve(strict=False) / "Cargo.toml"
            try:
                current_cargo_toml = cargo_path.read_text(encoding="utf-8")
            except OSError as exc:
                return self._remember(
                    {
                        "status": "incomplete",
                        "semantic_status": "incomplete",
                        "code": "cargo_manifest_unavailable",
                        "message": f"cannot read Cargo.toml: {exc}",
                        "group_id": self.group.get("id", ""),
                    },
                )
            manifest_edit = CargoManifestPolicy.validate_edit(
                self._initial_cargo_toml,
                current_cargo_toml,
            )
            if not manifest_edit.ok:
                return self._remember(
                    {
                        "status": "fail",
                        "semantic_status": "incomplete",
                        "code": "protected_manifest_edit",
                        "message": manifest_edit.message,
                        "group_id": self.group.get("id", ""),
                    },
                )
        case_names = [str(value) for value in self.group.get("case_names") or [] if str(value)]
        validation_root = self.validation_root / f"call-{self.calls:04d}"
        validation_root.mkdir(parents=True, exist_ok=True)
        if self.runner is not None:
            report = dict(self.runner(self.plan, validation_root, case_names) or {})
        elif self.project_kind == "executable":
            asset_result = materialize_generated_oracle_assets(
                self.plan,
                source_blackbox_root=self.blackbox_root,
                destination_blackbox_root=validation_root,
            )
            if not asset_result.ok:
                return self._remember(
                    {
                        "status": "incomplete",
                        "semantic_status": "incomplete",
                        "code": "oracle_assets_unavailable",
                        "message": asset_result.message,
                        "group_id": self.group.get("id", ""),
                    }
                )
            if not case_names:
                return self._remember(
                    {
                        "status": "incomplete",
                        "semantic_status": "incomplete",
                        "code": "no_acceptance_cases",
                        "message": "integration group has no locked acceptance case",
                        "group_id": self.group.get("id", ""),
                    }
                )
            report = run_acceptance_plan(
                self.plan,
                blackbox_root=validation_root,
                case_names=case_names,
            )
        else:
            report = self._run_library_tests(validation_root)

        project_root_text = str(self.plan.get("rust_project_root", "") or "").strip()
        if str(report.get("status", "") or "") == "pass" and project_root_text:
            project_root = Path(project_root_text).resolve(strict=False)
            completeness = audit_rust_delivery(
                project_root,
                retired_functions=self.retired_functions,
                inspect_native_links=False,
            )
            report["delivery_completeness"] = completeness
            if completeness.get("status") != "pass":
                report.setdefault("warnings", []).append(
                    str(completeness.get("message") or "delivery diagnostics found issues")
                )

        trust_level = str((report.get("oracle_trust") or {}).get("level", "") or "")
        weak_oracle = self.project_kind == "executable" and ORACLE_TRUST_RANK.get(trust_level, 0) < 2
        allow_weak_oracle = bool(
            ((self.plan.get("acceptance_policy") or {}).get("allow_weak_oracle_pass"))
        )
        status = str(report.get("status", "incomplete") or "incomplete")
        semantic_status = str(report.get("semantic_status", status) or status)
        message = str(report.get("message", "") or "")
        if weak_oracle and status == "pass" and not allow_weak_oracle:
            status = "incomplete"
            semantic_status = "incomplete"
            message = (
                "module integration requires C-grounded or differential oracle; "
                f"received {trust_level or 'unknown'}"
            )
        result = {
            "status": status,
            "semantic_status": semantic_status,
            "group_id": self.group.get("id", ""),
            "case_names": case_names,
            "calls": self.calls,
            "message": message,
            "report": report,
            "validation_root": str(validation_root),
        }
        if report.get("code"):
            result["code"] = str(report.get("code"))
        if "missing_symbols" in report:
            result["missing_symbols"] = list(report.get("missing_symbols") or [])
        return self._remember(result)

    def execute_final(self) -> _ModuleIntegrationToolResult:
        """Run the host-owned final check without consuming the agent budget."""
        self.max_calls = max(self.max_calls, self.calls + 1)
        return self.execute()

    def _validate_library_delivery_contract(
        self,
        project_root: Path,
        validation_root: Path,
    ) -> dict[str, Any]:
        required_exports = [
            item
            for item in self.delivery_contract.get("required_exports") or []
            if isinstance(item, Mapping) and str(item.get("symbol", "") or "")
        ]
        if not required_exports:
            return {
                "status": "pass",
                "semantic_status": "pass",
                "exported_symbols": [],
            }
        build = run_managed_argv(
            [
                "cargo",
                "rustc",
                "--lib",
                "--release",
                "--crate-type",
                "cdylib",
                "--message-format=json",
            ],
            cwd=project_root,
            env=os.environ.copy(),
            timeout_seconds=300,
        )
        if build.timed_out:
            return {
                "status": "incomplete",
                "semantic_status": "incomplete",
                "code": "delivery_build_timeout",
                "message": "cdylib delivery build timed out",
                "stderr": build.stderr,
            }
        if build.returncode != 0:
            return {
                "status": "fail",
                "semantic_status": "fail",
                "code": "delivery_build_failed",
                "message": "cdylib delivery build failed",
                "returncode": build.returncode,
                "stdout": build.stdout,
                "stderr": build.stderr,
            }

        dynamic_libraries: list[Path] = []
        for line in build.stdout.splitlines():
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if message.get("reason") != "compiler-artifact":
                continue
            target = message.get("target") or {}
            if "cdylib" not in (target.get("crate_types") or []):
                continue
            for filename in message.get("filenames") or []:
                path = Path(str(filename)).resolve(strict=False)
                if path.suffix.lower() in {".so", ".dylib", ".dll"} and path.is_file():
                    dynamic_libraries.append(path)
        dynamic_libraries = sorted(set(dynamic_libraries), key=lambda path: str(path))
        if len(dynamic_libraries) != 1:
            return {
                "status": "incomplete",
                "semantic_status": "incomplete",
                "code": "delivery_artifact_missing",
                "message": (
                    "expected exactly one cdylib compiler artifact, found "
                    f"{len(dynamic_libraries)}"
                ),
                "stdout": build.stdout,
                "stderr": build.stderr,
            }
        artifact = dynamic_libraries[0]
        load_root = validation_root / "delivery_artifact"
        load_root.mkdir(parents=True, exist_ok=True)
        load_artifact = load_root / artifact.name
        try:
            shutil.copy2(artifact, load_artifact)
        except OSError as exc:
            return {
                "status": "incomplete",
                "semantic_status": "incomplete",
                "code": "delivery_artifact_copy_failed",
                "message": f"cannot isolate cdylib artifact for validation: {exc}",
                "artifact": str(artifact),
            }
        try:
            library = ctypes.CDLL(str(load_artifact))
        except OSError as exc:
            return {
                "status": "fail",
                "semantic_status": "fail",
                "code": "delivery_artifact_unloadable",
                "message": f"cannot dynamically load cdylib artifact: {exc}",
                "artifact": str(load_artifact),
            }
        symbols = sorted({str(item.get("symbol")) for item in required_exports})
        missing: list[str] = []
        for symbol in symbols:
            try:
                getattr(library, symbol)
            except AttributeError:
                missing.append(symbol)
        if missing:
            return {
                "status": "fail",
                "semantic_status": "fail",
                "code": "missing_delivery_symbols",
                "message": "cdylib does not export required symbols: " + ", ".join(missing),
                "artifact": str(load_artifact),
                "source_artifact": str(artifact),
                "missing_symbols": missing,
                "exported_symbols": sorted(set(symbols) - set(missing)),
            }
        return {
            "status": "pass",
            "semantic_status": "pass",
            "message": "",
            "artifact": str(load_artifact),
            "source_artifact": str(artifact),
            "exported_symbols": symbols,
        }

    def _run_library_tests(self, validation_root: Path) -> dict[str, Any]:
        project_root = Path(str(self.plan.get("rust_project_root", "") or "")).resolve(strict=False)
        if not project_root.is_dir():
            return {
                "status": "incomplete",
                "semantic_status": "incomplete",
                "message": "Rust project root is unavailable",
            }
        if self.require_integration_tests:
            test_files = sorted((project_root / "tests").glob("*.rs"))
            test_function_count = 0
            for path in test_files:
                try:
                    test_function_count += _count_rust_test_functions(path.read_bytes())
                except OSError:
                    continue
            if test_function_count == 0:
                return {
                    "status": "fail",
                    "semantic_status": "fail",
                    "code": "no_integration_tests",
                    "message": (
                        "library has original-C-verified discovery test points but no "
                        "nonempty Rust integration test under tests/"
                    ),
                }
        result = run_managed_argv(
            ["cargo", "test", "--tests", "--quiet"],
            cwd=project_root,
            env=os.environ.copy(),
            timeout_seconds=300,
        )
        if result.timed_out:
            return {
                "status": "incomplete",
                "semantic_status": "incomplete",
                "message": "library integration cargo test timed out",
                "returncode": 124,
                "stderr": result.stderr,
            }
        status = "pass" if result.returncode == 0 else "fail"
        report = {
            "status": status,
            "semantic_status": status,
            "message": "" if status == "pass" else "library integration cargo test failed",
            "returncode": result.returncode,
            "stdout": result.stdout,
            "stderr": result.stderr,
        }
        if status != "pass":
            return report
        delivery = self._validate_library_delivery_contract(
            project_root,
            validation_root,
        )
        if delivery.get("status") != "pass":
            return delivery
        report["delivery_contract"] = delivery
        if self.host_validation:
            host_acceptance = self._run_host_validation(
                project_root,
                validation_root,
            )
            if host_acceptance.get("status") != "pass":
                return host_acceptance
            report["host_acceptance"] = host_acceptance
        return report

    def _run_host_validation(
        self,
        project_root: Path,
        validation_root: Path,
    ) -> dict[str, Any]:
        substitutions = {
            "{rust_project_root}": str(project_root),
            "{validation_root}": str(validation_root),
        }

        def expand(value: str) -> str:
            expanded = value
            for marker, replacement in substitutions.items():
                expanded = expanded.replace(marker, replacement)
            return expanded

        argv = [expand(str(value)) for value in self.host_validation.get("argv") or []]
        if not argv:
            return {
                "status": "incomplete",
                "semantic_status": "incomplete",
                "code": "host_acceptance_invalid",
                "message": "host acceptance command has no argv",
            }
        cwd_text = expand(str(self.host_validation.get("cwd", "") or ""))
        cwd = Path(cwd_text).resolve(strict=False) if cwd_text else project_root
        if not cwd.is_dir():
            return {
                "status": "incomplete",
                "semantic_status": "incomplete",
                "code": "host_acceptance_invalid",
                "message": f"host acceptance cwd is unavailable: {cwd}",
            }
        timeout = min(
            1800,
            max(1, int(self.host_validation.get("timeout_seconds", 300) or 300)),
        )
        result = run_managed_argv(
            argv,
            cwd=cwd,
            env=os.environ.copy(),
            timeout_seconds=timeout,
        )
        if result.timed_out:
            return {
                "status": "incomplete",
                "semantic_status": "incomplete",
                "code": "host_acceptance_timeout",
                "message": "host acceptance command timed out",
                "argv": argv,
                "returncode": 124,
                "stdout": result.stdout,
                "stderr": result.stderr,
            }
        status = "pass" if result.returncode == 0 else "fail"
        return {
            "status": status,
            "semantic_status": status,
            "code": "" if status == "pass" else "host_acceptance_failed",
            "message": "" if status == "pass" else "host acceptance command failed",
            "argv": argv,
            "returncode": result.returncode,
            "stdout": result.stdout,
            "stderr": result.stderr,
        }

    def _remember(self, payload: dict[str, Any]) -> _ModuleIntegrationToolResult:
        self.last_result = deepcopy(payload)
        return _ModuleIntegrationToolResult(payload, is_error=payload.get("status") == "fail")


def write_integration_report(path: os.PathLike[str] | str, report: Mapping[str, Any]) -> None:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(destination.suffix + ".tmp")
    temporary.write_text(
        json.dumps(dict(report), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, destination)
