"""Agent-assisted, evidence-backed discovery for C project execution and tests."""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path
from typing import Any, Iterable, Mapping, Tuple

from .blackbox_schema import (
    blackbox_schema_enum,
    blackbox_schema_property_const,
    blackbox_schema_property_enum,
    render_blackbox_model_schema_contract,
    validate_blackbox_schema,
)
from .acceptance_evidence import acceptance_evidence_fingerprint
from .discovery_sandbox import (
    DiscoverySandboxUnavailable,
    build_discovery_sandbox_argv,
)
from .managed_process import materialize_managed_process_helper, run_managed_argv


DISCOVERY_SCHEMA_VERSION = int(
    blackbox_schema_property_const("project_discovery_candidate", "schema_version")
)
DISCOVERY_PIPELINE_CONTRACT_VERSION = 14
PROJECT_KINDS = set(
    blackbox_schema_enum(
        "project_discovery_candidate",
        "properties",
        "project_kinds",
        "items",
    )
)
DISCOVERY_STATUSES = set(
    blackbox_schema_property_enum("project_discovery_candidate", "status")
)
TEST_POINT_PRIORITIES = set(
    blackbox_schema_property_enum("discovery_test_point", "priority")
)
ASSERTION_KINDS = set(
    blackbox_schema_property_enum("discovery_verification_command", "assertion_kind")
)
DISCOVERY_CONTENT_ASSERTION_TYPES = set(
    blackbox_schema_enum("script_content_assertion_type")
)
ARTIFACT_CONTENT_THRESHOLD_METRICS = {
    "min_unique_bytes": ("unique_bytes", "min"),
    "max_byte_frequency_ratio": ("byte_frequency_ratio", "max"),
    "min_nonzero_bytes": ("nonzero_bytes", "min"),
    "min_nonzero_ratio": ("nonzero_ratio", "min"),
    "max_zero_byte_ratio": ("zero_byte_ratio", "max"),
    "max_different_bytes": ("different_bytes", "max"),
    "max_different_bytes_ratio": ("different_bytes_ratio", "max"),
    "max_mean_abs_error": ("mean_abs_error", "max"),
    "max_abs_error": ("max_abs_error", "max"),
}
ARTIFACT_CONTENT_EXACT_METRICS = {
    "sha256",
    "content_sha256",
}
IGNORED_DIRECTORY_NAMES = {
    ".git",
    ".hg",
    ".svn",
    "__pycache__",
    "node_modules",
    "target",
}
BUILD_FILE_NAMES = {
    "Makefile",
    "makefile",
    "GNUmakefile",
    "CMakeLists.txt",
    "meson.build",
    "configure",
    "compile_commands.json",
}
DOCUMENTATION_NAMES = {
    "README",
    "README.md",
    "README.txt",
    "INSTALL",
    "INSTALL.md",
    "USAGE",
    "USAGE.md",
}
SCRIPT_SUFFIXES = {".sh", ".py", ".pl", ".rb", ".t", ".bash"}
SOURCE_SUFFIXES = {".c", ".cc", ".cpp", ".cxx"}
HEADER_SUFFIXES = {".h", ".hh", ".hpp", ".hxx"}
REFERENCE_WORDS = {"expected", "reference", "golden", "baseline", "snapshot"}
TEST_WORDS = {"test", "tests", "testing", "test_vectors", "spec", "specs"}
EXAMPLE_WORDS = {"example", "examples", "sample", "samples", "demo", "demos"}
FIXTURE_WORDS = {"fixture", "fixtures", "input", "inputs", "data", "corpus", "seeds"}
MAX_DISCOVERY_FILES = 5000
MAX_PROMPT_ASSETS = 800
MAX_DISCOVERY_RESPONSE_CHARS = 80_000
DEPENDENCY_INSTALL_COMMANDS = {
    "apk",
    "apt",
    "apt-get",
    "brew",
    "dnf",
    "gem",
    "npm",
    "pacman",
    "pip",
    "pip3",
    "pnpm",
    "yum",
    "yarn",
    "zypper",
}
PRIVILEGED_COMMAND_PROFILES = {
    "losetup": "loop_device",
    "mount": "mount",
    "sudo": "root",
    "umount": "mount",
}
HOST_DESTRUCTIVE_COMMANDS = {
    "fuser",
    "halt",
    "killall",
    "pkill",
    "poweroff",
    "reboot",
    "service",
    "shutdown",
    "systemctl",
}


class _ProjectDiscoveryToolResult:
    def __init__(self, payload: Mapping[str, Any], *, is_error: bool = False) -> None:
        self.content = json.dumps(dict(payload), ensure_ascii=False)
        self.is_error = bool(is_error)


def _project_discovery_candidate_digest(discovery: Mapping[str, Any]) -> str:
    canonical = json.dumps(
        dict(discovery),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class _ProjectDiscoveryValidationState:
    """Bind submission to the last candidate accepted in this agent session."""

    def __init__(self) -> None:
        self.validated_digest = ""
        self.last_candidate: dict[str, Any] | None = None
        self.last_errors: list[str] = []

    def clear(self) -> None:
        self.validated_digest = ""
        self.last_candidate = None
        self.last_errors = []

    def observe(
        self,
        discovery: Mapping[str, Any],
        *,
        errors: Iterable[str] = (),
    ) -> None:
        self.last_candidate = copy.deepcopy(dict(discovery))
        self.last_errors = [str(error) for error in errors if str(error)]

    def accept(self, discovery: Mapping[str, Any]) -> None:
        self.observe(discovery)
        self.validated_digest = _project_discovery_candidate_digest(discovery)

    def accepts(self, discovery: Mapping[str, Any]) -> bool:
        return bool(self.validated_digest) and self.validated_digest == (
            _project_discovery_candidate_digest(discovery)
        )


class ProjectDiscoverySubmissionTool:
    """Atomically persist one project-discovery candidate."""

    name = "SubmitProjectDiscovery"
    description = (
        "Submit the complete project discovery as a JSON object. The pipeline "
        "writes it atomically to the fixed candidate path."
    )
    input_schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "discovery": {
                "type": "object",
                "description": "Complete project-discovery JSON object required by the task schema.",
            }
        },
        "required": ["discovery"],
    }

    def __init__(
        self,
        candidate_path: os.PathLike[str] | str,
        *,
        validation_state: _ProjectDiscoveryValidationState | None = None,
    ) -> None:
        self.candidate_path = Path(candidate_path).resolve(strict=False)
        self.validation_state = validation_state

    def is_read_only(self) -> bool:
        return False

    def to_api_schema(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
        }

    def execute(self, *, discovery: Any) -> _ProjectDiscoveryToolResult:
        if not isinstance(discovery, Mapping):
            return _ProjectDiscoveryToolResult(
                {"status": "fail", "errors": ["discovery must be a JSON object"]},
                is_error=True,
            )
        if self.validation_state is not None and not self.validation_state.accepts(
            discovery
        ):
            message = (
                "discovery must pass ValidateProjectDiscovery in this session before "
                "submission"
                if not self.validation_state.validated_digest
                else "discovery changed after ValidateProjectDiscovery passed; validate "
                "this exact JSON object again before submission"
            )
            return _ProjectDiscoveryToolResult(
                {"status": "fail", "errors": [message]},
                is_error=True,
            )
        try:
            _atomic_write_json(self.candidate_path, discovery)
        except (OSError, TypeError, ValueError) as exc:
            return _ProjectDiscoveryToolResult(
                {
                    "status": "fail",
                    "errors": [f"cannot write discovery: {type(exc).__name__}: {exc}"],
                },
                is_error=True,
            )
        return _ProjectDiscoveryToolResult(
            {
                "status": "pass",
                "path": str(self.candidate_path),
                "top_level_keys": sorted(str(key) for key in discovery.keys()),
            }
        )


class ProjectDiscoveryValidationTool:
    """Run the production schema and clean-replay gates inside one agent session."""

    name = "ValidateProjectDiscovery"
    description = (
        "Validate a complete project-discovery JSON object and clean-replay all "
        "verification commands. Returns pipeline errors without modifying the candidate file."
    )
    input_schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "discovery": {
                "type": "object",
                "description": "Complete project-discovery JSON object to validate and replay.",
            }
        },
        "required": ["discovery"],
    }

    def __init__(
        self,
        *,
        project_root: os.PathLike[str] | str,
        source_root: os.PathLike[str] | str,
        workspace_root: os.PathLike[str] | str,
        validation_root: os.PathLike[str] | str,
        allowed_capability_profiles: Iterable[str],
        acceptance_entry_source: str,
        configured_project_kind: str = "",
        host_acceptance_evidence: Mapping[str, Any] | None = None,
        validation_state: _ProjectDiscoveryValidationState | None = None,
    ) -> None:
        self.project_root = Path(project_root).resolve(strict=False)
        self.source_root = Path(source_root).resolve(strict=False)
        self.workspace_root = Path(workspace_root).resolve(strict=False)
        self.validation_root = Path(validation_root).resolve(strict=False)
        self.allowed_capability_profiles = {
            str(value).strip()
            for value in allowed_capability_profiles
            if str(value).strip()
        }
        self.acceptance_entry_source = str(acceptance_entry_source or "")
        self.configured_project_kind = str(configured_project_kind or "").strip().lower()
        self.host_acceptance_evidence = (
            copy.deepcopy(dict(host_acceptance_evidence))
            if isinstance(host_acceptance_evidence, Mapping)
            else None
        )
        self.validation_state = validation_state
        self.call_count = 0

    def is_read_only(self) -> bool:
        return False

    def to_api_schema(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
        }

    def execute(self, *, discovery: Any) -> _ProjectDiscoveryToolResult:
        if self.validation_state is not None:
            self.validation_state.clear()
        if not isinstance(discovery, Mapping):
            return _ProjectDiscoveryToolResult(
                {"status": "fail", "errors": ["discovery must be a JSON object"]},
                is_error=True,
            )
        submitted_candidate = dict(discovery)
        candidate = normalize_project_discovery_runtime_assets(submitted_candidate)
        validation_error = validate_project_discovery(
            candidate,
            allowed_capability_profiles=self.allowed_capability_profiles,
            acceptance_entry_source=self.acceptance_entry_source,
            configured_project_kind=self.configured_project_kind,
            host_acceptance_evidence=self.host_acceptance_evidence,
        )
        if validation_error:
            if self.validation_state is not None:
                self.validation_state.observe(
                    submitted_candidate,
                    errors=[validation_error],
                )
            return _ProjectDiscoveryToolResult(
                {"status": "fail", "errors": [validation_error]},
                is_error=True,
            )
        self.call_count += 1
        replayed, replay_error = replay_discovery_commands(
            candidate,
            project_root=self.project_root,
            source_root=self.source_root,
            agent_workspace=self.workspace_root,
            replay_root=(
                self.validation_root.parent
                / f"{self.validation_root.name}-call-{self.call_count:04d}"
            ),
            allowed_capability_profiles=self.allowed_capability_profiles,
        )
        summaries = [
            {
                "id": str(result.get("id", "") or ""),
                "ok": result.get("ok") is True,
                "returncode": result.get("returncode"),
                "detail": str(result.get("detail", "") or "")[:2000],
                "failure_details": list(result.get("failure_details") or []),
                "repair_hints": list(result.get("repair_hints") or []),
                "verified_test_point_ids": list(
                    result.get("verified_test_point_ids") or []
                ),
            }
            for result in replayed
            if isinstance(result, Mapping)
        ]
        if replay_error:
            if self.validation_state is not None:
                self.validation_state.observe(
                    submitted_candidate,
                    errors=[replay_error],
                )
            return _ProjectDiscoveryToolResult(
                {
                    "status": "fail",
                    "errors": [replay_error],
                    "verification_results": summaries,
                },
                is_error=True,
            )
        if self.validation_state is not None:
            self.validation_state.accept(submitted_candidate)
        return _ProjectDiscoveryToolResult(
            {
                "status": "pass",
                "message": "schema and clean replay passed",
                "verification_results": summaries,
            }
        )


def infer_project_root(
    source_root: os.PathLike[str] | str,
    *,
    compile_commands_path: os.PathLike[str] | str | None = None,
) -> Path:
    """Infer the owning project without assuming that every source root is named src."""
    source = Path(source_root).resolve(strict=False)
    if not source.is_dir():
        compile_path = Path(compile_commands_path).resolve(strict=False) if compile_commands_path else None
        return compile_path.parent if compile_path is not None else source

    parent = source.parent
    source_score = _project_root_score(source)
    parent_score = _project_root_score(parent)
    source_is_conventional_subdir = source.name.lower() in {"src", "source", "sources", "lib", "app"}
    if source_is_conventional_subdir and parent.is_dir():
        return parent
    if parent_score > source_score + 2:
        return parent
    return source


def discover_project_assets(
    project_root: os.PathLike[str] | str,
    *,
    source_root: os.PathLike[str] | str | None = None,
    max_files: int = MAX_DISCOVERY_FILES,
    target_manifest: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a bounded project inventory; names rank assets but never gate discovery."""
    project = Path(project_root).resolve(strict=False)
    source = Path(source_root).resolve(strict=False) if source_root else project
    roots = []
    for candidate in (project, source):
        if candidate.is_dir() and candidate not in roots:
            roots.append(candidate)

    assets: list[dict[str, Any]] = []
    seen: set[Path] = set()
    truncated = False
    for root in roots:
        for path in _iter_project_files(root):
            resolved = path.resolve(strict=False)
            if resolved in seen:
                continue
            seen.add(resolved)
            if len(assets) >= max(1, int(max_files)):
                truncated = True
                break
            try:
                stat_result = path.stat()
            except OSError:
                continue
            relative = _display_relative_path(path, project=project, source=source)
            assets.append(
                {
                    "path": relative,
                    "role": _classify_asset(path, relative),
                    "size": int(stat_result.st_size),
                    "executable": bool(stat_result.st_mode & 0o111),
                }
            )
        if truncated:
            break

    assets.sort(key=lambda item: (_asset_rank(str(item.get("role", ""))), str(item.get("path", ""))))
    role_counts: dict[str, int] = {}
    for item in assets:
        role = str(item.get("role", "other"))
        role_counts[role] = role_counts.get(role, 0) + 1

    selected_target = _compact_compile_target_manifest(target_manifest)
    return {
        "schema_version": DISCOVERY_SCHEMA_VERSION,
        "project_root": str(project),
        "source_root": str(source),
        "target_manifest": selected_target,
        "fingerprint": _inventory_fingerprint(
            project,
            source,
            assets,
            target_manifest=selected_target,
        ),
        "file_count": len(assets),
        "truncated": truncated,
        "role_counts": role_counts,
        "assets": assets,
    }


def discover_candidate_test_assets(inventory: dict[str, Any]) -> list[Path]:
    """Return reusable test-like assets while retaining broad inventory for the agent."""
    project = Path(str(inventory.get("project_root", "") or ".")).resolve(strict=False)
    source = Path(str(inventory.get("source_root", "") or project)).resolve(strict=False)
    selected = []
    for item in inventory.get("assets") or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("role", "")) not in {"test", "script", "example"}:
            continue
        path_text = str(item.get("path", "") or "")
        path = _resolve_inventory_path(path_text, project=project, source=source)
        if path is not None and path.is_file():
            selected.append(path)
    return sorted(set(selected))


def prepare_discovery_workspace(
    project_root: os.PathLike[str] | str,
    discovery_root: os.PathLike[str] | str,
) -> Path:
    """Create a disposable project copy for agent exploration."""
    source = Path(project_root).resolve(strict=False)
    root = Path(discovery_root).resolve(strict=False)
    workspace = root / "workspace"
    for stale in list(root.glob("replay-*")) if root.is_dir() else []:
        if stale.is_dir():
            shutil.rmtree(stale)
    for stale in (
        root / "attempts",
        root / "tool-validation",
        root / "discovery.json",
    ):
        if stale.is_dir():
            shutil.rmtree(stale)
        elif stale.exists() or stale.is_symlink():
            stale.unlink()
    if workspace.exists():
        shutil.rmtree(workspace)
    root.mkdir(parents=True, exist_ok=True)
    _copy_clean_project_tree(source, workspace)
    generated = workspace / "_discovery"
    generated.mkdir(parents=True, exist_ok=True)
    materialize_managed_process_helper(generated)
    return workspace


def load_cached_project_discovery(
    discovery_root: os.PathLike[str] | str,
    *,
    inventory_fingerprint: str,
    allowed_capability_profiles: Iterable[str] = ("loopback",),
    acceptance_entry_source: str = "",
    configured_project_kind: str = "",
    host_acceptance_evidence: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Reuse accepted discovery only when source inventory and replay evidence match."""
    candidate, read_error = _read_json_object(Path(discovery_root) / "discovery.json")
    if candidate is None:
        return None, read_error
    if (
        int(candidate.get("pipeline_contract_version", 0) or 0)
        != DISCOVERY_PIPELINE_CONTRACT_VERSION
    ):
        return None, "cached discovery pipeline contract version changed"
    normalized = normalize_project_discovery_runtime_assets(candidate)
    normalized_changed = normalized != candidate
    candidate = normalized
    validation_error = validate_project_discovery(
        candidate,
        allowed_capability_profiles=allowed_capability_profiles,
        acceptance_entry_source=acceptance_entry_source,
        configured_project_kind=configured_project_kind,
        host_acceptance_evidence=host_acceptance_evidence,
    )
    if validation_error:
        return None, validation_error
    if str(candidate.get("inventory_fingerprint", "") or "") != str(inventory_fingerprint or ""):
        return None, "cached discovery inventory fingerprint changed"
    if str(candidate.get("acceptance_entry_source", "") or "") != str(
        acceptance_entry_source or ""
    ):
        return None, "cached discovery acceptance entry source changed"
    cached_evidence = candidate.get("acceptance_evidence")
    expected_evidence = host_acceptance_evidence
    if isinstance(expected_evidence, Mapping):
        if not isinstance(cached_evidence, Mapping) or (
            acceptance_evidence_fingerprint(cached_evidence)
            != acceptance_evidence_fingerprint(expected_evidence)
        ):
            return None, "cached discovery host acceptance evidence changed"
    elif isinstance(cached_evidence, Mapping):
        return None, "cached discovery has host acceptance evidence that is no longer configured"
    results = candidate.get("verification_results")
    if not isinstance(results, list):
        return None, "cached discovery has no replay results"
    replay_command_ids = {
        str(command.get("id", "") or "")
        for command in candidate.get("verification_commands") or []
        if isinstance(command, dict) and command.get("replay") is not False
    }
    successful_ids = {
        str(result.get("id", "") or "")
        for result in results
        if isinstance(result, dict) and result.get("ok") is True
    }
    missing = sorted(replay_command_ids - successful_ids)
    if missing:
        return None, "cached discovery is missing successful replay evidence: " + ", ".join(missing)
    verified_point_ids = {
        str(point_id)
        for result in results
        if isinstance(result, dict) and result.get("ok") is True
        for point_id in result.get("verified_test_point_ids") or []
    }
    missing_required_points = sorted(
        required_discovery_test_point_ids(candidate) - verified_point_ids
    )
    if missing_required_points:
        return (
            None,
            "cached discovery is missing assertion-backed replay evidence for required test "
            "points: " + ", ".join(missing_required_points),
        )
    if normalized_changed:
        _atomic_write_json(Path(discovery_root) / "discovery.json", candidate)
    return candidate, ""


def discover_project_with_cc_mini(
    agent,
    *,
    project_root: os.PathLike[str] | str,
    source_root: os.PathLike[str] | str,
    workspace_root: os.PathLike[str] | str,
    discovery_root: os.PathLike[str] | str,
    inventory: dict[str, Any],
    max_repair_attempts: int = 5,
    allow_dependency_install: bool = True,
    allowed_capability_profiles: Iterable[str] = ("loopback",),
    acceptance_entry_source: str = "",
    configured_project_kind: str = "",
    host_acceptance_evidence: Mapping[str, Any] | None = None,
) -> Tuple[dict[str, Any] | None, str]:
    """Run discovery, feed replay failures back to the same agent, and persist evidence."""
    if agent is None:
        return None, "CC-MINI discovery agent is unavailable"
    project = Path(project_root).resolve(strict=False)
    source = Path(source_root).resolve(strict=False)
    workspace = Path(workspace_root).resolve(strict=False)
    root = Path(discovery_root).resolve(strict=False)
    attempts_root = root / "attempts"
    attempts_root.mkdir(parents=True, exist_ok=True)
    candidate_path = workspace / "_discovery" / "discovery.json"
    workspace_source = _map_source_root(project, source, workspace)
    repair_error = ""
    previous_candidate: dict[str, Any] | None = None
    max_repairs = max(0, int(max_repair_attempts if max_repair_attempts is not None else 5))
    max_attempts = 1 + max_repairs
    capability_profiles = {
        str(profile).strip() for profile in allowed_capability_profiles if str(profile).strip()
    }
    restrict_tools = getattr(agent, "restrict_to_workspace_for_discovery", None)
    if not callable(restrict_tools):
        return None, "CC-MINI discovery agent does not provide workspace isolation"
    validation_state: _ProjectDiscoveryValidationState | None = None
    register_tools = getattr(agent, "register_tools", None)
    if callable(register_tools):
        validation_state = _ProjectDiscoveryValidationState()
        register_tools(
            [
                ProjectDiscoverySubmissionTool(
                    candidate_path,
                    validation_state=validation_state,
                ),
                ProjectDiscoveryValidationTool(
                    project_root=project,
                    source_root=source,
                    workspace_root=workspace,
                    validation_root=root / "tool-validation",
                    allowed_capability_profiles=capability_profiles,
                    acceptance_entry_source=acceptance_entry_source,
                    configured_project_kind=configured_project_kind,
                    host_acceptance_evidence=host_acceptance_evidence,
                    validation_state=validation_state,
                ),
            ]
        )
    restrict_tools(
        str(workspace),
        allow_dependency_install=allow_dependency_install,
    )
    prompt_inventory = _workspace_bound_project_inventory(
        inventory,
        project=project,
        source=source,
        workspace=workspace,
        workspace_source=workspace_source,
    )
    _atomic_write_json(
        workspace / "_discovery" / "project_inventory.json",
        prompt_inventory,
    )
    if isinstance(host_acceptance_evidence, Mapping):
        _atomic_write_json(
            workspace / "_discovery" / "acceptance_evidence.json",
            host_acceptance_evidence,
        )

    for attempt in range(1, max_attempts + 1):
        if validation_state is not None:
            validation_state.clear()
        try:
            candidate_path.unlink()
        except FileNotFoundError:
            pass
        task = _build_discovery_prompt(
            workspace_root=workspace,
            workspace_source_root=workspace_source,
            candidate_path=candidate_path,
            inventory=prompt_inventory,
            allow_dependency_install=allow_dependency_install,
            allowed_capability_profiles=capability_profiles,
            acceptance_entry_source=acceptance_entry_source,
            configured_project_kind=configured_project_kind,
            host_acceptance_evidence=host_acceptance_evidence,
        )
        if repair_error:
            previous_text = json.dumps(previous_candidate, ensure_ascii=False, indent=2) if previous_candidate else "(none)"
            if len(previous_text) > 20_000:
                previous_text = previous_text[:20_000] + "\n...(truncated)"
            task += (
                "\n\n上一轮 discovery 未通过 pipeline 校验。请在保留正确发现的基础上修复，"
                "重新执行必要命令并覆盖 discovery.json。\n"
                f"校验错误：{repair_error}\n"
                f"上一轮候选：\n{previous_text}\n"
            )

        baseline_processes = _workspace_process_ids(workspace)
        try:
            result = agent.run_task(
                task,
                acceptance_criteria=[
                    "必须先通过 ValidateProjectDiscovery，再用 SubmitProjectDiscovery 提交同一个 JSON object。",
                    "JSON 必须符合提示中的 project_discovery_candidate JSON Schema；required 为必填，未列入 required 的 properties 为可选，禁止未声明字段。",
                    "必须实际检查原 C 项目的构建、运行或测试方式，并提供可由 pipeline 重放的 argv 命令。",
                    "不得修改原 benchmark；生成的 probe、mock、fixture 和 harness 只能放在 _discovery 目录。",
                    "环境阻塞必须标记 blocked_by_environment，不能伪装成功。",
                    "assertion_kind=self_check 的 harness 必须向 BLACKBOX_REPORT_JSON 写入逐测试点的结构化内容断言报告；pipeline 会依据 type、expected、actual 重新计算结果，不信任自报 ok。",
                    "所有启动的服务和子进程必须在结束前清理，不得遗留后台进程。",
                ],
            )
        finally:
            cleaned_agent_processes = _cleanup_new_workspace_processes(
                workspace,
                baseline_processes,
            )
        response = str((result or {}).get("final_response", "") or "")
        response_candidate = _extract_json_object(response)
        file_candidate, file_error = _read_json_object(candidate_path)
        candidates = []
        if response_candidate is not None:
            candidates.append(response_candidate)
        if file_candidate is not None and file_candidate not in candidates:
            candidates.append(file_candidate)
        state_candidate = (
            copy.deepcopy(validation_state.last_candidate)
            if validation_state is not None
            else None
        )
        if state_candidate is not None and state_candidate not in candidates:
            candidates.append(state_candidate)

        errors = []
        accepted = None
        for raw_candidate in candidates:
            candidate = normalize_project_discovery_runtime_assets(raw_candidate)
            validation_error = validate_project_discovery(
                candidate,
                allowed_capability_profiles=capability_profiles,
                acceptance_entry_source=acceptance_entry_source,
                configured_project_kind=configured_project_kind,
                host_acceptance_evidence=host_acceptance_evidence,
            )
            if validation_error:
                errors.append(validation_error)
                continue
            replayed, replay_error = replay_discovery_commands(
                candidate,
                project_root=project,
                source_root=source,
                agent_workspace=workspace,
                replay_root=root / f"replay-{attempt:04d}",
                allowed_capability_profiles=capability_profiles,
            )
            candidate_with_evidence = copy.deepcopy(candidate)
            candidate_with_evidence["inventory_fingerprint"] = str(inventory.get("fingerprint", "") or "")
            candidate_with_evidence["verification_results"] = replayed
            if isinstance(host_acceptance_evidence, Mapping):
                candidate_with_evidence = attach_host_acceptance_evidence(
                    candidate_with_evidence,
                    host_acceptance_evidence,
                )
            candidate_with_evidence["pipeline_contract_version"] = (
                DISCOVERY_PIPELINE_CONTRACT_VERSION
            )
            selected_target = inventory.get("target_manifest")
            if isinstance(selected_target, dict) and selected_target:
                candidate_with_evidence["target_manifest"] = copy.deepcopy(selected_target)
            if acceptance_entry_source:
                candidate_with_evidence["acceptance_entry_source"] = str(
                    acceptance_entry_source
                )
            if replay_error:
                errors.append(replay_error)
                previous_candidate = candidate_with_evidence
                continue
            accepted = candidate_with_evidence
            break

        if not candidates:
            errors.append(str((result or {}).get("error", "") or "CC-MINI did not return discovery JSON"))
            if file_error:
                errors.append(file_error)

        attempt_payload = accepted or previous_candidate or (candidates[0] if candidates else {})
        _atomic_write_json(attempts_root / f"attempt-{attempt:04d}.json", attempt_payload)
        _atomic_write_json(
            attempts_root / f"validation-{attempt:04d}.json",
            {
                "attempt": attempt,
                "status": "accepted" if accepted is not None else "rejected",
                "errors": errors,
                "cleaned_agent_processes": cleaned_agent_processes,
            },
        )
        if response:
            (attempts_root / f"attempt-{attempt:04d}.response.txt").write_text(response, encoding="utf-8")
        if accepted is not None:
            _atomic_write_json(root / "discovery.json", accepted)
            return accepted, ""

        if candidates and previous_candidate is None:
            previous_candidate = copy.deepcopy(candidates[0])
        repair_error = "; ".join(dict.fromkeys(error for error in errors if error)) or "discovery validation failed"

    return None, f"project discovery failed after {max_attempts} attempts: {repair_error}"


def validate_project_discovery(
    candidate: Any,
    *,
    allowed_capability_profiles: Iterable[str] = ("loopback",),
    acceptance_entry_source: str = "",
    configured_project_kind: str = "",
    host_acceptance_evidence: Mapping[str, Any] | None = None,
) -> str:
    candidate = normalize_project_discovery_candidate(candidate)
    effective_host_evidence = (
        host_acceptance_evidence
        if isinstance(host_acceptance_evidence, Mapping)
        else candidate.get("acceptance_evidence")
    )
    has_required_host_evidence = _has_required_host_acceptance_evidence(
        effective_host_evidence
    )
    schema_errors = validate_blackbox_schema(
        candidate,
        "project_discovery_candidate",
    )
    if schema_errors:
        return "project discovery schema validation failed: " + "; ".join(schema_errors)
    if int(candidate.get("schema_version", 0) or 0) != DISCOVERY_SCHEMA_VERSION:
        return f"discovery.schema_version must be {DISCOVERY_SCHEMA_VERSION}"
    status = str(candidate.get("status", "") or "")
    if status not in DISCOVERY_STATUSES:
        return f"discovery.status must be one of {sorted(DISCOVERY_STATUSES)}"
    kinds = candidate.get("project_kinds")
    if not isinstance(kinds, list) or not kinds:
        return "discovery.project_kinds must be a non-empty list"
    invalid_kinds = sorted({str(kind) for kind in kinds if str(kind) not in PROJECT_KINDS})
    if invalid_kinds:
        return f"unsupported discovery project kind(s): {', '.join(invalid_kinds)}"
    normalized_delivery_kind = str(configured_project_kind or "").strip().lower()
    library_api_self_check = normalized_delivery_kind == "library" or (
        not normalized_delivery_kind and {str(kind) for kind in kinds} == {"library"}
    )

    for field in (
        "build_targets",
        "run_targets",
        "existing_tests",
        "capabilities",
        "dependencies",
        "test_points",
        "verification_commands",
        "blockers",
    ):
        if not isinstance(candidate.get(field), list):
            return f"discovery.{field} must be a list"
    if not str(candidate.get("analysis", "") or "").strip():
        return "discovery.analysis is required"

    point_ids = set()
    for index, point in enumerate(candidate.get("test_points") or []):
        if not isinstance(point, dict):
            return f"discovery.test_points[{index}] must be an object"
        point_id = str(point.get("id", "") or "").strip()
        if not point_id:
            return f"discovery.test_points[{index}].id is required"
        if point_id in point_ids:
            return f"duplicate discovery test point id: {point_id}"
        point_ids.add(point_id)
        if not str(point.get("description", "") or "").strip():
            return f"discovery test point {point_id} requires description"
        priority = str(point.get("priority", "") or "")
        if priority not in TEST_POINT_PRIORITIES:
            return f"discovery test point {point_id} has invalid priority: {priority}"
        evidence = point.get("evidence")
        if not isinstance(evidence, list) or not evidence:
            return f"discovery test point {point_id} requires source/test evidence"

    target_ids = set()
    scoped_entry_source = str(acceptance_entry_source or "").strip()
    for index, target in enumerate(candidate.get("run_targets") or []):
        if not isinstance(target, dict):
            return f"discovery.run_targets[{index}] must be an object"
        target_id = str(target.get("id", "") or "").strip()
        argv = target.get("argv")
        if not target_id or not isinstance(argv, list) or not argv:
            return f"discovery.run_targets[{index}] requires id and non-empty argv"
        if target_id in target_ids:
            return f"duplicate discovery run target id: {target_id}"
        target_ids.add(target_id)
        expected_returncodes = target.get("expected_returncodes", [0])
        if not isinstance(expected_returncodes, list) or not expected_returncodes:
            return (
                f"discovery run target {target_id} expected_returncodes must be a non-empty list"
            )
        try:
            [int(value) for value in expected_returncodes]
        except (TypeError, ValueError):
            return (
                f"discovery run target {target_id} expected_returncodes must contain integers"
            )
        if scoped_entry_source:
            target_entry_source = str(
                target.get("entry_source", "") or ""
            ).strip()
            if target_entry_source != scoped_entry_source:
                return (
                    f"discovery is scoped to acceptance entry source "
                    f"{scoped_entry_source}; run target {target_id} must declare "
                    f"entry_source={scoped_entry_source}, got "
                    f"{target_entry_source or '<missing>'}"
                )
        if str(target.get("kind", "") or "") == "service" or str(
            target.get("lifecycle", "") or ""
        ) == "long_running":
            interaction = target.get("interaction_contract")
            if not isinstance(interaction, dict):
                return f"service run target {target_id} requires interaction_contract"
            sequence = interaction.get("observed_sequence")
            if not isinstance(sequence, list) or not sequence or not all(
                isinstance(value, str) and value.strip() for value in sequence
            ):
                return f"service run target {target_id} interaction_contract requires observed_sequence"
            if not isinstance(interaction.get("client_input_before_first_output"), bool):
                return (
                    f"service run target {target_id} interaction_contract requires boolean "
                    "client_input_before_first_output"
                )
            if not str(interaction.get("transport", "") or "").strip():
                return f"service run target {target_id} interaction_contract requires transport"
            evidence = interaction.get("evidence")
            if not isinstance(evidence, list) or not evidence:
                return f"service run target {target_id} interaction_contract requires evidence"

    capability_profiles = {
        str(profile).strip() for profile in allowed_capability_profiles if str(profile).strip()
    }
    commands = candidate.get("verification_commands") or []
    if status == "complete" and not commands and not has_required_host_evidence:
        return "complete discovery requires at least one verification command"
    command_ids = set()
    for index, command in enumerate(commands):
        error = _validate_verification_command(
            command,
            index=index,
            point_ids=point_ids,
            target_ids=target_ids,
            allowed_capability_profiles=capability_profiles,
            allow_unbound_library_self_check=library_api_self_check,
        )
        if error:
            return error
        command_id = str(command.get("id", "") or "")
        if command_id in command_ids:
            return f"duplicate discovery verification command id: {command_id}"
        command_ids.add(command_id)
    if status == "complete":
        linked_point_ids = {
            str(point_id)
            for command in commands
            if isinstance(command, dict) and command.get("replay") is not False
            for point_id in command.get("test_point_ids") or []
        }
        missing_required = sorted(required_discovery_test_point_ids(candidate) - linked_point_ids)
        if has_required_host_evidence:
            missing_required = []
        if missing_required:
            return (
                "complete discovery has required test points without replay evidence: "
                + ", ".join(missing_required)
            )
        if scoped_entry_source:
            variant_error = validate_required_point_executable_variants(candidate)
            if variant_error:
                return variant_error
    if status == "blocked" and not candidate.get("blockers"):
        return "blocked discovery requires at least one blocker"
    if (
        status != "blocked"
        and not candidate.get("test_points")
        and not has_required_host_evidence
    ):
        return "non-blocked discovery requires at least one test point"
    if (
        status != "blocked"
        and not required_discovery_test_point_ids(candidate)
        and not has_required_host_evidence
    ):
        return "non-blocked discovery requires at least one required test point"
    return ""


def _has_required_host_acceptance_evidence(evidence: Any) -> bool:
    return bool(
        isinstance(evidence, Mapping)
        and any(
            isinstance(case, Mapping)
            and case.get("disposition") == "required"
            for case in evidence.get("cases") or []
        )
    )


def attach_host_acceptance_evidence(
    discovery: Mapping[str, Any],
    evidence: Mapping[str, Any],
) -> dict[str, Any]:
    """Attach immutable host cases as the authoritative acceptance basis."""
    attached = copy.deepcopy(dict(discovery))
    normalized_evidence = copy.deepcopy(dict(evidence))
    normalized_evidence["fingerprint"] = acceptance_evidence_fingerprint(
        normalized_evidence
    )
    attached["acceptance_evidence"] = normalized_evidence
    host_ids = {
        f"host_acceptance:{case.get('id')}"
        for case in normalized_evidence.get("cases") or []
        if isinstance(case, Mapping)
        and case.get("disposition") == "required"
        and str(case.get("id", "") or "")
    }
    evidence_paths = {
        os.path.normpath(str(path)).replace("\\", "/")
        for case in normalized_evidence.get("cases") or []
        if isinstance(case, Mapping)
        for path in case.get("evidence") or []
        if str(path or "").strip()
    }
    points = []
    existing_ids: set[str] = set()
    for raw_point in attached.get("test_points") or []:
        if not isinstance(raw_point, Mapping):
            continue
        point = copy.deepcopy(dict(raw_point))
        point_id = str(point.get("id", "") or "")
        if point_id in host_ids:
            point["priority"] = "required"
            point["verified_on_c"] = True
        elif point.get("priority") == "required":
            point["priority"] = "recommended"
        points.append(point)
        existing_ids.add(point_id)

    ordered_host_ids = []
    for case in normalized_evidence.get("cases") or []:
        if not isinstance(case, Mapping) or case.get("disposition") != "required":
            continue
        point_id = f"host_acceptance:{case.get('id')}"
        ordered_host_ids.append(point_id)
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
    attached["test_points"] = points
    for target in attached.get("run_targets") or []:
        if not isinstance(target, dict):
            continue
        target["required_assets"] = [
            str(path)
            for path in target.get("required_assets") or []
            if os.path.normpath(str(path)).replace("\\", "/") not in evidence_paths
        ]
    if ordered_host_ids:
        attached.setdefault("verification_results", []).append(
            {
                "id": "host_acceptance_evidence",
                "ok": True,
                "source": str(normalized_evidence.get("source", "") or ""),
                "verified_test_point_ids": ordered_host_ids,
            }
        )
    return attached


def _run_target_executable_identity(target: dict[str, Any]) -> str:
    argv = target.get("argv") or []
    if not argv:
        return ""
    executable = str(argv[0] or "").strip()
    if not executable:
        return ""
    if os.path.isabs(executable):
        return os.path.normpath(executable)
    cwd = str(target.get("cwd", ".") or ".")
    return os.path.normpath(os.path.join(cwd, executable))


def validate_required_point_executable_variants(candidate: dict[str, Any]) -> str:
    """Reject a required-point set that no single executable can exercise."""
    required_ids = required_discovery_test_point_ids(candidate)
    if len(required_ids) < 2:
        return ""
    target_identities = {
        str(target.get("id", "") or ""): _run_target_executable_identity(target)
        for target in candidate.get("run_targets") or []
        if isinstance(target, dict)
    }
    point_identities: dict[str, set[str]] = {
        point_id: set() for point_id in required_ids
    }
    for command in candidate.get("verification_commands") or []:
        if not isinstance(command, dict) or command.get("replay") is False:
            continue
        identity = target_identities.get(
            str(command.get("run_target_id", "") or ""),
            "",
        )
        if not identity:
            continue
        for point_id in command.get("test_point_ids") or []:
            normalized_id = str(point_id)
            if normalized_id in point_identities:
                point_identities[normalized_id].add(identity)

    constrained = {
        point_id: identities
        for point_id, identities in point_identities.items()
        if identities
    }
    if len(constrained) < 2:
        return ""
    common_identities = set.intersection(*(set(values) for values in constrained.values()))
    if common_identities:
        return ""

    assignments = "; ".join(
        f"{point_id} -> {', '.join(sorted(identities))}"
        for point_id, identities in sorted(constrained.items())
    )
    return (
        "required discovery test points cannot be covered by one executable variant "
        f"for this acceptance entry: {assignments}. A single translated Rust executable "
        "cannot be validated against multiple compile-time C executable variants. Keep "
        "default-deliverable behavior required and mark alternate compile-time variant "
        "points recommended, or expose the required points through run targets that invoke "
        "the same executable artifact."
    )


def normalize_project_discovery_candidate(candidate: Any) -> Any:
    """Fill mechanical discovery defaults without inventing semantic evidence."""
    if not isinstance(candidate, dict):
        return candidate
    normalized = copy.deepcopy(candidate)
    normalized.setdefault("schema_version", DISCOVERY_SCHEMA_VERSION)
    for field_name in (
        "build_targets",
        "run_targets",
        "existing_tests",
        "capabilities",
        "dependencies",
        "test_points",
        "verification_commands",
        "blockers",
    ):
        normalized.setdefault(field_name, [])

    for target in normalized.get("build_targets") or []:
        if not isinstance(target, dict):
            continue
        target.setdefault("cwd", ".")
        target.setdefault("artifacts", [])
        target.setdefault("env", {})
        target.setdefault("timeout_seconds", 300)
    for target in normalized.get("run_targets") or []:
        if not isinstance(target, dict):
            continue
        target.setdefault("cwd", ".")
        target.setdefault("required_assets", [])
        target.setdefault("expected_returncodes", [0])
    run_target_map = {
        str(target.get("id", "") or ""): target
        for target in normalized.get("run_targets") or []
        if isinstance(target, dict) and str(target.get("id", "") or "")
    }
    library_only = {
        str(kind) for kind in normalized.get("project_kinds") or []
    } == {"library"}
    for command in normalized.get("verification_commands") or []:
        if not isinstance(command, dict):
            continue
        command_id = str(command.get("id", "") or "").strip()
        command.setdefault("purpose", command_id or "verification")
        command.setdefault("cwd", ".")
        command.setdefault("env", {})
        command.setdefault("timeout_seconds", 120)
        command.setdefault("repeat", 1)
        command.setdefault("expected_returncodes", [0])
        command.setdefault("replay", True)
        run_target_id = str(command.get("run_target_id", "") or "").strip()
        run_target = run_target_map.get(run_target_id)
        target_is_library_api = bool(
            isinstance(run_target, dict)
            and (
                str(run_target.get("kind", "") or "") == "library"
                or str(run_target.get("lifecycle", "") or "") == "api"
            )
        )
        if (
            not run_target_id
            or str(command.get("assertion_kind", "") or "") == "build_only"
            or (library_only and target_is_library_api)
        ):
            command.pop("run_target_id", None)
    return normalized


def replay_discovery_commands(
    discovery: dict[str, Any],
    *,
    project_root: Path,
    source_root: Path,
    agent_workspace: Path,
    replay_root: Path,
    allowed_capability_profiles: Iterable[str] = ("loopback",),
) -> tuple[list[dict[str, Any]], str]:
    """Replay accepted evidence with shell disabled in a clean project copy."""
    replay_container = Path(replay_root)
    if replay_container.exists():
        shutil.rmtree(replay_container)
    replay_container.mkdir(parents=True, exist_ok=True)

    # Keep the copied project root's basename identical to the agent workspace.
    # Some build systems derive target names from the source directory, so copying
    # directly to replay-XXXX would validate a different project than the agent saw.
    replay_root = replay_container / Path(agent_workspace).name
    _copy_clean_project_tree(project_root, replay_root)
    generated = agent_workspace / "_discovery"
    if generated.is_dir():
        destination = replay_root / "_discovery"
        if destination.exists():
            shutil.rmtree(destination)
        shutil.copytree(generated, destination)

    replay_source = _map_source_root(project_root, source_root, replay_root)
    results = []
    errors = []
    capability_profiles = {
        str(profile).strip() for profile in allowed_capability_profiles if str(profile).strip()
    }
    run_target_map = {
        str(target.get("id", "") or ""): target
        for target in discovery.get("run_targets") or []
        if isinstance(target, dict) and str(target.get("id", "") or "")
    }
    build_execution_errors = []
    for index, target in enumerate(discovery.get("build_targets") or []):
        if not isinstance(target, dict):
            build_execution_errors.append(
                f"build target at index {index} must be an object"
            )
            continue
        target_id = str(target.get("id", "") or f"build_{index + 1}")
        cwd = _resolve_replay_cwd(
            str(target.get("cwd", ".") or "."),
            replay_root,
            replay_source,
        )
        if cwd is None:
            build_execution_errors.append(
                f"build target {target_id} cwd escapes replay workspace"
            )
            continue
        argv = [
            _render_discovery_template(
                str(value),
                project_root=replay_root,
                source_root=replay_source,
            )
            for value in target.get("argv") or []
        ]
        if not argv:
            build_execution_errors.append(f"build target {target_id} has no argv")
            continue
        env = os.environ.copy()
        for key, value in (target.get("env") or {}).items():
            env[str(key)] = _render_discovery_template(
                str(value),
                project_root=replay_root,
                source_root=replay_source,
            )
        timeout_seconds = min(
            600,
            max(1, int(target.get("timeout_seconds", 300) or 300)),
        )
        baseline_processes = _workspace_process_ids(replay_root)
        build_result = _run_argv(
            argv,
            cwd=cwd,
            env=env,
            timeout_seconds=timeout_seconds,
            sandbox_root=replay_root,
        )
        leaked_processes = _cleanup_new_workspace_processes(
            replay_root,
            baseline_processes,
        )
        if (
            int(build_result.get("returncode", 1)) != 0
            or leaked_processes
            or build_result.get("process_group_cleanup") is True
        ):
            detail = str(
                build_result.get("stderr", "")
                or build_result.get("stdout", "")
                or ""
            ).strip()
            if leaked_processes or build_result.get("process_group_cleanup") is True:
                detail = (
                    "build leaked background processes; pipeline cleaned them: "
                    f"{leaked_processes or 'process-group'}; {detail}"
                ).strip("; ")
            build_execution_errors.append(
                f"build target {target_id} failed: "
                f"returncode={build_result.get('returncode')} detail={detail}"
            )
            continue
    if build_execution_errors:
        return [], "; ".join(build_execution_errors)

    for index, command in enumerate(discovery.get("verification_commands") or []):
        if command.get("replay") is False:
            continue
        command_id = str(command.get("id", "") or f"command_{index + 1}")
        cwd = _resolve_replay_cwd(str(command.get("cwd", ".") or "."), replay_root, replay_source)
        if cwd is None:
            errors.append(f"verification command {command_id} cwd escapes replay workspace")
            continue
        argv = [
            _render_discovery_template(str(value), project_root=replay_root, source_root=replay_source)
            for value in command.get("argv") or []
        ]
        executable = Path(argv[0]).name.lower() if argv else ""
        required_profile = PRIVILEGED_COMMAND_PROFILES.get(executable)
        if required_profile and required_profile not in capability_profiles:
            errors.append(
                f"verification command {command_id} requires disabled capability profile: {required_profile}"
            )
            continue
        env = os.environ.copy()
        for key, value in (command.get("env") or {}).items():
            env[str(key)] = _render_discovery_template(
                str(value), project_root=replay_root, source_root=replay_source
            )
        run_target_id = str(command.get("run_target_id", "") or "").strip()
        run_target = None
        requires_target_launcher = False
        effective_argv = list(argv)
        direct_target_invocation = False
        if run_target_id:
            run_target = run_target_map.get(run_target_id)
            target_is_library_api = bool(
                isinstance(run_target, dict)
                and (
                    str(run_target.get("kind", "") or "") == "library"
                    or str(run_target.get("lifecycle", "") or "") == "api"
                )
            )
            requires_target_launcher = (
                str(command.get("assertion_kind", "") or "") != "build_only"
                and not target_is_library_api
            )
            target_trace_path = (
                replay_root
                / "_discovery"
                / "target-invocations"
                / (
                    hashlib.sha256(command_id.encode("utf-8")).hexdigest()[:16]
                    + ".jsonl"
                )
            )
            target_environment, target_error = _discovery_run_target_environment(
                run_target,
                replay_root=replay_root,
                replay_source=replay_source,
                trace_path=target_trace_path,
            )
            if target_error:
                errors.append(
                    f"verification command {command_id} cannot resolve run target "
                    f"{run_target_id}: {target_error}"
                )
                continue
            env.update(target_environment)
            effective_argv, direct_target_invocation = (
                _bind_direct_discovery_target_invocation(
                    argv,
                    command_cwd=cwd,
                    target_environment=target_environment,
                )
            )
        timeout_seconds = min(600, max(1, int(command.get("timeout_seconds", 120) or 120)))
        repeat = min(3, max(1, int(command.get("repeat", 1) or 1)))
        expected_codes = [int(value) for value in command.get("expected_returncodes", [0])]
        assertion_kind = str(command.get("assertion_kind", "") or "")
        declared_test_point_ids = {
            str(value) for value in command.get("test_point_ids") or []
        }
        command_runs = []
        command_ok = True
        verified_per_run: list[set[str]] = []
        command_failure_details = []
        for repeat_index in range(repeat):
            run_env = dict(env)
            if run_target_id:
                target_trace_path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    target_trace_path.unlink()
                except FileNotFoundError:
                    pass
            report_path = None
            if assertion_kind == "self_check":
                report_name = (
                    hashlib.sha256(command_id.encode("utf-8")).hexdigest()[:16]
                    + f"-{repeat_index + 1}.json"
                )
                report_path = replay_root / "_discovery" / "reports" / report_name
                report_path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    report_path.unlink()
                except FileNotFoundError:
                    pass
                run_env["BLACKBOX_REPORT_JSON"] = str(report_path)
            baseline_processes = _workspace_process_ids(replay_root)
            run_result = _run_argv(
                effective_argv,
                cwd=cwd,
                env=run_env,
                timeout_seconds=timeout_seconds,
                sandbox_root=replay_root,
            )
            run_result["direct_target_invocation"] = direct_target_invocation
            leaked_processes = _cleanup_new_workspace_processes(
                replay_root,
                baseline_processes,
            )
            run_result["leaked_processes_cleaned"] = leaked_processes
            if run_target_id:
                target_invocations, target_trace_error = (
                    _read_discovery_target_invocations(target_trace_path)
                )
                run_result["target_invocations"] = target_invocations
                if target_trace_error and requires_target_launcher:
                    command_ok = False
                    command_failure_details.append(target_trace_error)
                elif not target_invocations and requires_target_launcher:
                    command_ok = False
                    command_failure_details.append(
                        "verification harness did not invoke the pipeline target launcher"
                    )
                elif target_invocations:
                    target_expected_codes = [
                        int(value)
                        for value in run_target.get("expected_returncodes", [0])
                    ]
                    for invocation in target_invocations:
                        if "exec_error" in invocation:
                            command_ok = False
                            command_failure_details.append(
                                f"run target {run_target_id} exec failed: "
                                f"{invocation.get('exec_error', '')}"
                            )
                            continue
                        target_returncode = invocation.get("returncode")
                        if target_returncode not in target_expected_codes:
                            command_ok = False
                            command_failure_details.append(
                                f"run target {run_target_id} returned "
                                f"{target_returncode}, expected {target_expected_codes}"
                            )
            if report_path is not None:
                report_validation = _validate_discovery_self_check_report(
                    report_path,
                    declared_test_point_ids=declared_test_point_ids,
                )
                run_result["assertion_report"] = report_validation
                verified_per_run.append(
                    set(report_validation["verified_test_point_ids"])
                )
                if report_validation["ok"] is not True:
                    command_ok = False
                    command_failure_details.extend(report_validation["errors"])
            command_runs.append(run_result)
            if (
                int(run_result.get("returncode", 1)) not in expected_codes
                or leaked_processes
                or run_result.get("process_group_cleanup") is True
            ):
                command_ok = False
        if assertion_kind == "self_check":
            verified_test_point_ids = (
                sorted(set.intersection(*verified_per_run))
                if verified_per_run
                else []
            )
        else:
            verified_test_point_ids = (
                sorted(declared_test_point_ids) if command_ok else []
            )
        result = {
            "id": command_id,
            "purpose": str(command.get("purpose", "") or ""),
            "test_point_ids": list(command.get("test_point_ids") or []),
            "verified_test_point_ids": verified_test_point_ids,
            "argv": argv,
            "cwd": str(cwd),
            "expected_returncodes": expected_codes,
            "ok": command_ok,
            "runs": command_runs,
        }
        last_run = command_runs[-1] if command_runs else {}
        result["returncode"] = last_run.get("returncode")
        result["detail"] = str(
            last_run.get("stderr", "") or last_run.get("stdout", "") or ""
        ).strip()
        if command_failure_details:
            result["failure_details"] = list(
                dict.fromkeys(value for value in command_failure_details if value)
            )
        if (
            requires_target_launcher
            and "verification harness did not invoke the pipeline target launcher"
            in command_failure_details
        ):
            result["repair_hints"] = [
                "This command is bound to a process target. Invoke the injected "
                "BLACKBOX_TARGET_ARGV_JSON with BLACKBOX_TARGET_CWD, or remove "
                "run_target_id when the command does not execute that target."
            ]
        results.append(result)
        if not command_ok:
            last = command_runs[-1] if command_runs else {}
            detail = str(last.get("stderr", "") or last.get("stdout", "") or "").strip()
            if last.get("process_group_cleanup") is True or last.get("leaked_processes_cleaned"):
                detail = (
                    "verification command leaked background processes; pipeline cleaned them: "
                    f"{last.get('leaked_processes_cleaned') or 'process-group'}; {detail}"
                ).strip("; ")
            if command_failure_details:
                assertion_detail = "; ".join(
                    dict.fromkeys(value for value in command_failure_details if value)
                )
                detail = f"{detail}; {assertion_detail}".strip("; ")
            errors.append(
                f"verification command {command_id} failed: returncode={last.get('returncode')} "
                f"expected={expected_codes} detail={detail}"
            )
    return results, "; ".join(errors)


def _validate_discovery_self_check_report(
    report_path: Path,
    *,
    declared_test_point_ids: set[str],
) -> dict[str, Any]:
    """Validate semantic evidence emitted by a generated discovery harness."""
    errors = []
    schema_errors = []
    report: dict[str, Any] | None = None
    if not report_path.is_file():
        errors.append(f"self_check assertion report is missing: {report_path}")
    else:
        try:
            loaded = json.loads(report_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            errors.append(
                "self_check assertion report is not valid JSON: "
                f"{type(exc).__name__}: {exc}"
            )
        else:
            if not isinstance(loaded, dict):
                errors.append("self_check assertion report must be a JSON object")
            else:
                report = loaded
                schema_errors = validate_blackbox_schema(
                    report,
                    "script_assertion_report",
                )
                errors.extend(
                    f"self_check assertion report schema error: {error}"
                    for error in schema_errors
                )

    verified_test_point_ids = set()
    passing_assertions: list[dict[str, Any]] = []
    if report is not None:
        assertions = report.get("assertions")
        if isinstance(assertions, list):
            for index, assertion in enumerate(assertions):
                if not isinstance(assertion, dict):
                    continue
                name = str(assertion.get("name", "") or f"assertion[{index}]")
                assertion_type = str(assertion.get("type", "json_eq") or "json_eq")
                if assertion_type not in DISCOVERY_CONTENT_ASSERTION_TYPES:
                    continue
                evaluated_ok, evaluation_error = _evaluate_discovery_content_assertion(
                    assertion,
                    require_artifact_content_metric=False,
                )
                if not evaluated_ok:
                    errors.append(
                        f"self_check content assertion {name} failed: {evaluation_error}"
                    )
                    continue
                passing_assertions.append(assertion)

    has_explicit_links = any(
        "test_point_ids" in assertion for assertion in passing_assertions
    )
    if not has_explicit_links and passing_assertions:
        # A command is the acceptance unit. Per-assertion links are optional
        # metadata; names never acquire protocol meaning by coincidence.
        verified_test_point_ids.update(declared_test_point_ids)
    else:
        for assertion in passing_assertions:
            if "test_point_ids" not in assertion:
                continue
            name = str(assertion.get("name", "") or "assertion")
            linked = assertion.get("test_point_ids")
            if not isinstance(linked, list) or not all(
                isinstance(value, str) and value for value in linked
            ):
                continue
            unknown = sorted(set(linked) - declared_test_point_ids)
            if unknown:
                errors.append(
                    f"self_check content assertion {name} references undeclared test "
                    f"points: {', '.join(unknown)}"
                )
            verified_test_point_ids.update(
                point_id
                for point_id in linked
                if point_id in declared_test_point_ids
            )

    missing = sorted(declared_test_point_ids - verified_test_point_ids)
    if missing:
        errors.append(
            "self_check test points have no passing content assertion: "
            + ", ".join(missing)
        )
    return {
        "path": str(report_path),
        "ok": not errors,
        "report_status": "pass" if not errors else "fail",
        "verified_test_point_ids": sorted(verified_test_point_ids),
        "schema_errors": schema_errors,
        "errors": list(dict.fromkeys(errors)),
        "report": report,
    }


def _evaluate_discovery_content_assertion(
    assertion: Mapping[str, Any],
    *,
    require_artifact_content_metric: bool = True,
) -> tuple[bool, str]:
    assertion_type = str(assertion.get("type", "json_eq") or "json_eq")
    if "expected" not in assertion or "actual" not in assertion:
        return False, "expected and actual are required for deterministic evaluation"
    expected = assertion.get("expected")
    actual = assertion.get("actual")

    if assertion_type in {
        "contains",
        "stdout_contains",
        "stderr_contains",
        "artifact_contains",
    }:
        if isinstance(actual, str) and isinstance(expected, str):
            return (
                (True, "")
                if expected in actual
                else (False, "expected value is not contained in actual")
            )
        if isinstance(actual, (list, tuple, set, dict)):
            try:
                contained = expected in actual
            except TypeError:
                return False, "contains values are not membership-compatible"
            return (
                (True, "")
                if contained
                else (False, "expected value is not contained in actual")
            )
        return False, "contains requires compatible string or collection values"

    if assertion_type in {
        "contains_all",
        "stdout_contains_all",
        "stderr_contains_all",
        "artifact_contains_all",
    }:
        if not isinstance(expected, list) or not expected:
            return False, "contains_all expected must be a non-empty array"
        if isinstance(actual, str):
            missing = [value for value in expected if not isinstance(value, str) or value not in actual]
        elif isinstance(actual, (list, tuple, set, dict)):
            try:
                missing = [value for value in expected if value not in actual]
            except TypeError:
                return False, "contains_all values are not membership-compatible"
        else:
            return False, "contains_all requires a string or collection actual value"
        return (
            (True, "")
            if not missing
            else (False, f"actual is missing expected values: {missing!r}")
        )

    if assertion_type in {"regex", "regex_match"}:
        if not isinstance(expected, str) or not isinstance(actual, str):
            return False, "regex assertions require string expected and actual values"
        try:
            matched = (
                re.fullmatch(expected, actual) is not None
                if assertion_type == "regex_match"
                else re.search(expected, actual) is not None
            )
        except re.error as exc:
            return False, f"invalid regular expression: {exc}"
        return (True, "") if matched else (False, "regular expression did not match actual")

    if assertion_type in {"json_eq", "json_contains"}:
        try:
            expected_json = _coerce_discovery_json_value(expected)
            actual_json = _coerce_discovery_json_value(actual)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            return False, f"invalid JSON value: {exc}"
        matched = (
            expected_json == actual_json
            if assertion_type == "json_eq"
            else _discovery_json_contains(actual_json, expected_json)
        )
        return (True, "") if matched else (False, f"{assertion_type} comparison failed")

    if assertion_type == "json_tolerance":
        absolute_tolerance = assertion.get("absolute_tolerance", 0)
        relative_tolerance = assertion.get("relative_tolerance", 0)
        if any(
            not _is_json_number(value) or float(value) < 0
            for value in (absolute_tolerance, relative_tolerance)
        ):
            return False, "json_tolerance requires non-negative numeric tolerances"
        mismatch = _json_tolerance_mismatch(
            expected,
            actual,
            absolute_tolerance=float(absolute_tolerance),
            relative_tolerance=float(relative_tolerance),
        )
        return (True, "") if not mismatch else (False, mismatch)

    if assertion_type == "artifact_properties":
        if not isinstance(expected, Mapping) or not isinstance(actual, Mapping):
            return False, "artifact_properties requires object expected and actual values"
        return _evaluate_artifact_properties_assertion(
            expected,
            actual,
            require_content_metric=require_artifact_content_metric,
        )

    if assertion_type == "artifact_bytes_tolerance":
        if not isinstance(expected, list) or not isinstance(actual, list):
            return False, "artifact_bytes_tolerance requires array expected and actual values"
        if len(expected) != len(actual):
            return False, "artifact byte arrays have different lengths"
        tolerance = assertion.get(
            "absolute_tolerance",
            assertion.get("tolerance", 0),
        )
        if not isinstance(tolerance, (int, float)) or isinstance(tolerance, bool) or tolerance < 0:
            return False, "artifact byte tolerance must be a non-negative number"
        for index, (expected_value, actual_value) in enumerate(zip(expected, actual)):
            if (
                not isinstance(expected_value, (int, float))
                or isinstance(expected_value, bool)
                or not isinstance(actual_value, (int, float))
                or isinstance(actual_value, bool)
            ):
                return False, f"artifact byte value at index {index} is not numeric"
            if abs(float(expected_value) - float(actual_value)) > float(tolerance):
                return False, f"artifact byte value at index {index} exceeds tolerance"
        return True, ""

    return False, f"unsupported content assertion type: {assertion_type}"


def _evaluate_artifact_properties_assertion(
    expected: Mapping[str, Any],
    actual: Mapping[str, Any],
    *,
    require_content_metric: bool,
) -> tuple[bool, str]:
    has_content_metric = False
    errors = []
    for key, expected_value in expected.items():
        threshold = ARTIFACT_CONTENT_THRESHOLD_METRICS.get(str(key))
        if threshold is not None:
            has_content_metric = True
            actual_key, direction = threshold
            actual_value = actual.get(actual_key)
            if not _is_json_number(expected_value) or not _is_json_number(actual_value):
                errors.append(
                    f"{key} requires numeric expected and actual.{actual_key} values"
                )
                continue
            if direction == "min" and float(actual_value) < float(expected_value):
                errors.append(
                    f"actual.{actual_key}={actual_value} is below {key}={expected_value}"
                )
            if direction == "max" and float(actual_value) > float(expected_value):
                errors.append(
                    f"actual.{actual_key}={actual_value} exceeds {key}={expected_value}"
                )
            continue

        if str(key) in ARTIFACT_CONTENT_EXACT_METRICS:
            has_content_metric = True
        if key not in actual or not _discovery_json_contains(actual[key], expected_value):
            errors.append(f"actual.{key} does not match expected value")
    if require_content_metric and not has_content_metric:
        return (
            False,
            "artifact_properties requires a non-vacuous content metric such as "
            "sha256, min_unique_bytes, max_byte_frequency_ratio, or a reference-difference threshold",
        )
    return (True, "") if not errors else (False, "; ".join(errors))


def _is_json_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _coerce_discovery_json_value(value: Any) -> Any:
    if isinstance(value, (dict, list, str, int, float, bool)) or value is None:
        return value
    raise TypeError(f"unsupported JSON value type: {type(value).__name__}")


def _discovery_json_contains(actual: Any, expected: Any) -> bool:
    if isinstance(expected, Mapping):
        return isinstance(actual, Mapping) and all(
            key in actual and _discovery_json_contains(actual[key], value)
            for key, value in expected.items()
        )
    if isinstance(expected, list):
        return isinstance(actual, list) and all(
            any(_discovery_json_contains(candidate, value) for candidate in actual)
            for value in expected
        )
    return actual == expected


def _json_tolerance_mismatch(
    expected: Any,
    actual: Any,
    *,
    absolute_tolerance: float,
    relative_tolerance: float,
    path: str = "$",
) -> str:
    if _is_json_number(expected) and _is_json_number(actual):
        if math.isclose(
            float(expected),
            float(actual),
            rel_tol=relative_tolerance,
            abs_tol=absolute_tolerance,
        ):
            return ""
        return f"json_tolerance numeric mismatch at {path}: expected={expected!r} actual={actual!r}"
    if isinstance(expected, Mapping) and isinstance(actual, Mapping):
        if set(expected) != set(actual):
            return f"json_tolerance object keys differ at {path}"
        for key in expected:
            mismatch = _json_tolerance_mismatch(
                expected[key],
                actual[key],
                absolute_tolerance=absolute_tolerance,
                relative_tolerance=relative_tolerance,
                path=f"{path}.{key}",
            )
            if mismatch:
                return mismatch
        return ""
    if isinstance(expected, list) and isinstance(actual, list):
        if len(expected) != len(actual):
            return f"json_tolerance array lengths differ at {path}"
        for index, (expected_value, actual_value) in enumerate(zip(expected, actual)):
            mismatch = _json_tolerance_mismatch(
                expected_value,
                actual_value,
                absolute_tolerance=absolute_tolerance,
                relative_tolerance=relative_tolerance,
                path=f"{path}[{index}]",
            )
            if mismatch:
                return mismatch
        return ""
    return "" if expected == actual else f"json_tolerance value mismatch at {path}"


def _discovery_run_target_environment(
    target: Any,
    *,
    replay_root: Path,
    replay_source: Path,
    trace_path: Path | None = None,
) -> tuple[dict[str, str], str]:
    if not isinstance(target, dict):
        return {}, "run target does not exist"
    target_cwd = _resolve_replay_cwd(
        str(target.get("cwd", ".") or "."),
        replay_root,
        replay_source,
    )
    if target_cwd is None:
        return {}, "cwd escapes replay workspace"
    target_argv = [
        _render_discovery_template(
            str(value),
            project_root=replay_root,
            source_root=replay_source,
        )
        for value in target.get("argv") or []
    ]
    if not target_argv:
        return {}, "argv is empty"
    executable = Path(target_argv[0])
    if not executable.is_absolute() and (
        executable.parent != Path(".") or target_argv[0].startswith(".")
    ):
        executable = (target_cwd / executable).resolve(strict=False)
    elif not executable.is_absolute():
        resolved_executable = shutil.which(target_argv[0])
        if resolved_executable:
            executable = Path(resolved_executable).resolve(strict=False)
    if not executable.is_file() or not os.access(executable, os.X_OK):
        return {}, (
            "run target executable does not exist or is not executable: "
            + str(executable)
        )
    binary = str(executable)
    target_binary = binary
    if trace_path is not None:
        launcher_root = replay_root / "_discovery" / "target-launchers"
        launcher_root.mkdir(parents=True, exist_ok=True)
        launcher_name = hashlib.sha256(
            (binary + "\0" + str(trace_path)).encode("utf-8")
        ).hexdigest()[:16]
        launcher = launcher_root / f"{launcher_name}.py"
        launcher.write_text(
            "#!/usr/bin/env python3\n"
            "import json\n"
            "import os\n"
            "import pathlib\n"
            "import sys\n"
            f"actual = {binary!r}\n"
            f"target_cwd = {str(target_cwd)!r}\n"
            f"trace = pathlib.Path({str(trace_path)!r})\n"
            "trace.parent.mkdir(parents=True, exist_ok=True)\n"
            "with trace.open('a', encoding='utf-8') as stream:\n"
            "    stream.write(json.dumps({'argv': sys.argv[1:], 'pid': os.getpid()}) + '\\n')\n"
            "import subprocess\n"
            "try:\n"
            "    completed = subprocess.run([actual, *sys.argv[1:]], cwd=target_cwd)\n"
            "except OSError as exc:\n"
            "    with trace.open('a', encoding='utf-8') as stream:\n"
            "        stream.write(json.dumps({'phase': 'exec_error', 'error': str(exc)}) + '\\n')\n"
            "    sys.exit(127)\n"
            "with trace.open('a', encoding='utf-8') as stream:\n"
            "    stream.write(json.dumps({'phase': 'exit', 'returncode': completed.returncode}) + '\\n')\n"
            "sys.exit(completed.returncode)\n",
            encoding="utf-8",
        )
        launcher.chmod(0o700)
        binary = str(launcher)
    return {
        "BLACKBOX_TARGET_ARGV_JSON": json.dumps(
            [binary, *target_argv[1:]],
            ensure_ascii=False,
        ),
        "BLACKBOX_TARGET_BINARY": binary,
        "BLACKBOX_TARGET_ORIGINAL_BINARY": target_binary,
        "BLACKBOX_TARGET_CWD": str(target_cwd),
    }, ""


def _bind_direct_discovery_target_invocation(
    argv: list[str],
    *,
    command_cwd: Path,
    target_environment: dict[str, str],
) -> tuple[list[str], bool]:
    """Route a direct target command through the trace launcher.

    Generated harnesses remain unchanged and can invoke BLACKBOX_TARGET_ARGV_JSON
    themselves. A command is considered direct only when its executable resolves
    to the declared target executable and it preserves any fixed target arguments.
    """
    if not argv:
        return argv, False
    command_executable = _resolve_discovery_executable(argv[0], cwd=command_cwd)
    target_executable = str(
        target_environment.get("BLACKBOX_TARGET_ORIGINAL_BINARY", "") or ""
    )
    target_cwd_text = str(
        target_environment.get("BLACKBOX_TARGET_CWD", "") or command_cwd
    )
    target_executable_resolved = _resolve_discovery_executable(
        target_executable,
        cwd=Path(target_cwd_text),
    )
    if (
        not command_executable
        or not target_executable_resolved
        or command_executable != target_executable_resolved
    ):
        return argv, False
    try:
        target_argv = json.loads(
            target_environment.get("BLACKBOX_TARGET_ARGV_JSON", "")
        )
    except (TypeError, json.JSONDecodeError):
        return argv, False
    if (
        not isinstance(target_argv, list)
        or not target_argv
        or not all(isinstance(value, str) for value in target_argv)
    ):
        return argv, False
    fixed_arguments = target_argv[1:]
    if argv[1 : 1 + len(fixed_arguments)] != fixed_arguments:
        return argv, False
    launcher = str(target_environment.get("BLACKBOX_TARGET_BINARY", "") or "")
    if not launcher:
        return argv, False
    return [launcher, *argv[1:]], True


def _resolve_discovery_executable(value: str, *, cwd: Path) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    executable = Path(text)
    if executable.is_absolute():
        return str(executable.resolve(strict=False))
    if executable.parent != Path(".") or text.startswith("."):
        return str((cwd / executable).resolve(strict=False))
    resolved = shutil.which(text)
    return str(Path(resolved).resolve(strict=False)) if resolved else f"PATH:{text}"


def _read_discovery_target_invocations(
    trace_path: Path,
) -> tuple[list[dict[str, Any]], str]:
    if not trace_path.is_file():
        return [], ""
    invocations = []
    try:
        lines = trace_path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        return [], f"cannot read target invocation trace: {type(exc).__name__}: {exc}"
    pending: dict[str, Any] | None = None
    for index, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError as exc:
            return [], (
                f"target invocation trace line {index + 1} is invalid JSON: {exc}"
            )
        if not isinstance(item, dict):
            return [], f"target invocation trace line {index + 1} must be an object"
        if isinstance(item.get("argv"), list):
            if pending is not None:
                return [], "target invocation trace contains an invocation without an exit record"
            pending = item
            continue
        phase = str(item.get("phase", "") or "")
        if pending is None or phase not in {"exit", "exec_error"}:
            return [], (
                f"target invocation trace line {index + 1} must contain an argv array "
                "or a matching exit record"
            )
        if phase == "exit":
            returncode = item.get("returncode")
            if not isinstance(returncode, int):
                return [], f"target invocation trace line {index + 1} has invalid returncode"
            pending["returncode"] = returncode
        else:
            pending["exec_error"] = str(item.get("error", "") or "target exec failed")
        invocations.append(pending)
        pending = None
    if pending is not None:
        return [], "target invocation trace ended without an exit record"
    return invocations, ""


def required_discovery_test_point_ids(discovery: dict[str, Any] | None) -> set[str]:
    if not isinstance(discovery, dict):
        return set()
    return {
        str(point.get("id", "") or "")
        for point in discovery.get("test_points") or []
        if isinstance(point, dict) and point.get("priority") == "required" and point.get("id")
    }


def normalize_project_discovery_runtime_assets(
    discovery: dict[str, Any] | None,
) -> dict[str, Any]:
    """Remove only the run executable from runtime input assets.

    A build artifact can also be a required runtime input, such as a generated
    index, model, configuration, or data file. Those assets must remain in the
    run contract so isolated blackbox cases can stage or intentionally omit
    them.
    """
    discovery = normalize_project_discovery_candidate(discovery)
    if not isinstance(discovery, dict):
        return {}
    normalized = copy.deepcopy(discovery)

    for target in normalized.get("run_targets") or []:
        if not isinstance(target, dict):
            continue
        argv = target.get("argv")
        cwd = str(target.get("cwd", ".") or ".")
        executable_identities = (
            _discovery_path_identities(argv[0], cwd=cwd)
            if isinstance(argv, list) and argv
            else set()
        )
        filtered_assets = []
        seen_assets = set()
        for asset in target.get("required_assets") or []:
            asset_text = str(asset)
            identities = _discovery_path_identities(asset_text, cwd=cwd)
            if identities & executable_identities:
                continue
            if asset_text not in seen_assets:
                seen_assets.add(asset_text)
                filtered_assets.append(asset_text)
        target["required_assets"] = filtered_assets
    return normalized


def _discovery_path_identities(value: Any, *, cwd: str) -> set[str]:
    text = str(value or "").strip()
    if not text:
        return set()
    normalized = os.path.normpath(text)
    identities = {normalized}
    if not os.path.isabs(normalized):
        identities.add(os.path.normpath(os.path.join(cwd or ".", normalized)))
    return {identity.replace("\\", "/") for identity in identities}


def compact_project_discovery(discovery: dict[str, Any] | None) -> dict[str, Any]:
    """Keep only immutable evidence needed by a locked acceptance plan."""
    if not isinstance(discovery, dict):
        return {}
    discovery = normalize_project_discovery_runtime_assets(discovery)
    verified_ids = {
        str(point_id)
        for result in discovery.get("verification_results") or []
        if isinstance(result, dict) and result.get("ok") is True
        for point_id in result.get("verified_test_point_ids") or []
    }
    test_points = []
    for point in discovery.get("test_points") or []:
        if not isinstance(point, dict):
            continue
        point_id = str(point.get("id", "") or "")
        if not point_id:
            continue
        test_points.append(
            {
                "id": point_id,
                "priority": str(point.get("priority", "") or ""),
                "description": str(point.get("description", "") or ""),
                "verified_on_c": point_id in verified_ids or point.get("verified_on_c") is True,
            }
        )
        function_refs = point.get("function_refs")
        if isinstance(function_refs, list) and function_refs:
            test_points[-1]["function_refs"] = [
                str(value) for value in function_refs if str(value).strip()
            ]
    run_targets = []
    for target in discovery.get("run_targets") or []:
        if not isinstance(target, dict):
            continue
        target_id = str(target.get("id", "") or "").strip()
        argv = target.get("argv")
        if not target_id or not isinstance(argv, list) or not argv:
            continue
        compact_target = {
            "id": target_id,
            "argv": [str(value) for value in argv],
            "cwd": str(target.get("cwd", ".") or "."),
            "kind": str(target.get("kind", "") or ""),
            "lifecycle": str(target.get("lifecycle", "") or ""),
            "required_assets": [str(value) for value in target.get("required_assets") or []],
            "expected_returncodes": [
                int(value) for value in target.get("expected_returncodes") or [0]
            ],
            "interaction_contract": copy.deepcopy(target.get("interaction_contract")),
        }
        entry_source = str(target.get("entry_source", "") or "").strip()
        if entry_source:
            compact_target["entry_source"] = entry_source
        run_targets.append(compact_target)
    build_targets = []
    for target in discovery.get("build_targets") or []:
        if not isinstance(target, dict) or not isinstance(target.get("argv"), list):
            continue
        argv = [str(value) for value in target.get("argv") or []]
        if not argv:
            continue
        build_targets.append(
            {
                "id": str(target.get("id", "") or ""),
                "argv": argv,
                "cwd": str(target.get("cwd", ".") or "."),
                "artifacts": [str(value) for value in target.get("artifacts") or []],
                "env": copy.deepcopy(target.get("env") or {}),
                "timeout_seconds": int(target.get("timeout_seconds", 300) or 300),
            }
        )
    compact = {
        "schema_version": DISCOVERY_SCHEMA_VERSION,
        "pipeline_contract_version": DISCOVERY_PIPELINE_CONTRACT_VERSION,
        "status": str(discovery.get("status", "") or ""),
        "inventory_fingerprint": str(discovery.get("inventory_fingerprint", "") or ""),
        "build_targets": build_targets,
        "run_targets": run_targets,
        "test_points": test_points,
        "blockers": copy.deepcopy(discovery.get("blockers") or []),
    }
    acceptance_entry_source = str(
        discovery.get("acceptance_entry_source", "") or ""
    ).strip()
    if acceptance_entry_source:
        compact["acceptance_entry_source"] = acceptance_entry_source
    target_manifest = discovery.get("target_manifest")
    if isinstance(target_manifest, dict) and target_manifest:
        compact["target_manifest"] = copy.deepcopy(target_manifest)
    return compact


def _build_discovery_prompt(
    *,
    workspace_root: Path,
    workspace_source_root: Path,
    candidate_path: Path,
    inventory: dict[str, Any],
    allow_dependency_install: bool,
    allowed_capability_profiles: set[str],
    acceptance_entry_source: str = "",
    configured_project_kind: str = "",
    host_acceptance_evidence: Mapping[str, Any] | None = None,
) -> str:
    summary = copy.deepcopy(inventory)
    assets = list(summary.get("assets") or [])
    summary["assets"] = assets[:MAX_PROMPT_ASSETS]
    if len(assets) > MAX_PROMPT_ASSETS:
        summary["assets_omitted"] = len(assets) - MAX_PROMPT_ASSETS
    dependency_instruction = (
        "允许使用系统包管理器安装缺失的构建或测试依赖；安装前先确认缺失项，并在 dependencies 中记录包名、命令和结果。"
        if allow_dependency_install
        else "禁止安装或下载依赖；缺失依赖必须记录为 blocker。"
    )
    discovery_schema = render_blackbox_model_schema_contract(
        "project_discovery_candidate"
    )
    entry_scope_instruction = ""
    if str(acceptance_entry_source or "").strip():
        entry_scope_instruction = (
            "本次 Rust 可执行验收只导出了一个 translated entry source："
            f"{acceptance_entry_source}。discovery 必须只描述这个入口可直接观察的"
            "构建、run target 和测试点，不得把同一仓库内其他 main/工具程序的行为"
            "列为 required。每个 run_target.entry_source 必须逐字填写该值。"
            "共享库函数只有通过这个入口可触达时才能成为测试点。所有 required 测试点"
            "必须能通过同一个默认交付的 C executable artifact 触发；参数不同可以使用"
            "多个 run target，但由不同编译宏、feature 或链接选项生成的替代 executable "
            "不属于同一交付边界，其专属测试点只能标为 recommended。不要为了覆盖替代"
            "编译产物而要求一个 Rust executable 同时模拟多个 C executable。\n"
        )
    target_scope_instruction = ""
    selected_target = summary.get("target_manifest")
    if isinstance(selected_target, dict) and selected_target:
        target_label = str(selected_target.get("target", "") or "").strip()
        if not target_label:
            target_label = "未命名但无歧义的 compile database scope"
        target_scope_instruction = (
            "前置 target discovery 已通过结构化构建证据选定唯一交付目标："
            f"{target_label}（选择方式 "
            f"{selected_target.get('selection_method', '')}）。该 target_manifest 是本次"
            "转译与验收共同使用的只读边界。required build target、run target 和测试点"
            "必须属于该目标及其依赖闭包；同仓库其他 executable 或编译变体只能作为"
            "recommended 参考，不得替换已选目标。\n"
        )
    delivery_kind_instruction = ""
    normalized_kind = str(configured_project_kind or "").strip().lower()
    if normalized_kind in {"library", "executable"}:
        delivery_kind_instruction = (
            f"配置指定的交付类型是 {normalized_kind}，这是权威边界。"
            "原测试或工具中的 main 不会把 library 改判为 executable；"
            "project_kinds 可描述可观察形态，但不得改变本次交付类型。\n"
        )
        if normalized_kind == "library":
            delivery_kind_instruction += (
                "library API 的 self_check 可以直接加载 build target 生成的库并省略 "
                "run_target_id；不要为满足 run target 而把共享库伪装成 executable，"
                "也不要对 BLACKBOX_TARGET_ARGV_JSON 中的 executable launcher 执行 dlopen。"
                "没有真实进程边界时 run_targets 通常应为空；build_only 必须省略 "
                "run_target_id。\n"
            )
    host_evidence_instruction = ""
    if _has_required_host_acceptance_evidence(host_acceptance_evidence):
        host_evidence_instruction = (
            "宿主已把上游公开测试整理到只读 _discovery/acceptance_evidence.json。"
            "这些 required cases 是后续验收的权威输入/预期；disposition=skip 的 case 不得作为硬验收。"
            "不要复制、改写或重新实现这些向量，也不必为它们生成 self_check。"
            "本阶段仍需识别项目结构、构建方式、依赖和真实运行边界；没有额外独立证据时，"
            "test_points 和 verification_commands 可以为空。\n"
        )
    return (
        "你是 C 项目侦察与测试点发现 agent。当前阶段不要生成 Rust acceptance plan，也不要读取任何 Rust 输出。\n"
        "请在给定临时副本中自主阅读源码、头文件、README、构建文件、现有测试、fixtures、examples 和辅助工具，"
        "实际尝试构建并运行原 C 项目的现有测试或安全 probe。文件名仅是线索，不能只寻找 t1/t2/test_*。\n"
        "需要识别项目是命令、库、长期服务、交互程序、编译器或混合项目，并发现核心成功路径、主要输入输出、"
        "边界、稳定错误路径、生命周期及环境能力。现有测试可以整体复用，也可以只复用输入、oracle 或 workflow。\n"
        + entry_scope_instruction
        + target_scope_instruction
        + delivery_kind_instruction
        + host_evidence_instruction
        + "原项目副本中的功能源码和原测试必须保持不变。你生成的 probe、mock peer、fixture、客户端或 harness 只能写到"
        f" {workspace_root / '_discovery'}。不要把端口占用、权限不足、依赖缺失等环境失败当成功能测试点。\n"
        "优先复用项目已有的测试、示例、稳定命令行客户端或系统观察工具来获得证据。只有现有工具无法观察所需行为时才编写 harness；"
        "项目根存在 test_vectors、公开 runner 或同类测试资产时，必须先读取并复用其中的输入、expected、状态字段和比较精度；"
        "未检查现有测试契约时，不得自行放宽为近似比较或另行猜测 expected。"
        "harness 必须最小且可移植，避免重实现协议、平台 API 或项目本身的逻辑。编写前先用小型命令验证所依赖的编译选项、API 或工具可用，"
        "不要一次写入未经验证的大型 probe。\n"
        "verification_commands 必须使用 argv 数组，不使用 shell 字符串；pipeline 会在全新副本中 shell=False 重放。"
        "每个 build_target.artifacts 都是该条 argv 命令自身的执行后置条件，pipeline 会在运行下一条 build target 前立即检查；"
        "配置步骤只能声明它自己生成的文件，最终库或可执行文件只能声明在真正创建它的构建步骤上。"
        "复杂服务交互请生成自包含 Python harness 到 _discovery 后，把该 harness 作为一个 verification command。"
        "_discovery/managed_process.py 已提供 ManagedProcess；harness 应在 with ManagedProcess(...) 中启动每个长期服务，"
        "在 finally/上下文退出时自动清理其整个进程组。不得使用 shell 的 &、jobs、%1、裸 wait、全局 pkill/killall，"
        "也不得手工删除其他任务的锁文件。\n"
        "verification command 中的 harness 如果会启动某个 run target，必须填写 run_target_id，并从 pipeline 注入的 "
        "BLACKBOX_TARGET_ARGV_JSON 解析完整 argv、使用 BLACKBOX_TARGET_CWD 作为 cwd；不要把 C 可执行文件路径或参数"
        "写死在 harness 中。这样同一个已验证 harness 才能在后续 Rust 验收中原样复用。\n"
        "简单的直接命令可以同时填写 run_target_id，并把 argv 写成 run target 的可执行文件、固定参数前缀和本次附加参数；"
        "pipeline 会按解析后的路径和 argv 前缀将该命令自动路由到受控 launcher。不要为简单退出码或输出检查额外生成包装脚本。\n"
        "service/long_running run target 必须填写 interaction_contract，准确记录原 C 重放中 transport、事件顺序以及"
        "首次输出前客户端是否发送输入；后续 Rust 验收会锁定该契约，不得凭协议常识增加请求或握手。\n"
        "只有实际包含功能断言的 existing test、自检 harness、C differential probe 或退出码语义检查才能关联 test_point_ids；"
        "单纯编译、启动、文件存在、进程存活或进程返回 0 只能标 assertion_kind=build_only，不能证明功能测试点。\n"
        "错误或边界路径必须被专门触发，并断言触发后的可观察结果；"
        "某个错误在普通成功运行中没有出现，只能证明正常路径未报该错误，不能覆盖对应错误或边界测试点。\n"
        "对外部状态、文件内容、协议属性或服务响应，actual 必须是实际解析/读取到的结构化值，"
        "expected 必须来自原 C 的观测、现有测试或明确源码契约；不要自行实现第二套算法来猜 expected。\n"
        "若上游 reference artifact 的逐字节比较不稳定，应重复运行原 C 测量差异范围，保留 reference，"
        "并输出可供后续使用的确定性容差指标；不能把 reference 比较直接降级成文件存在、尺寸、非零或格式头检查。\n"
        "test_points.function_refs 是可选的稳定归因信息；只有能从源码证据可靠确定 fnref:source#name 时才填写，"
        "不能为了满足字段而猜测，省略它不会降低 discovery 的有效性。\n"
        "assertion_kind=self_check 时，pipeline 会为每次重放注入 BLACKBOX_REPORT_JSON。harness 必须向该路径写最小 JSON："
        "self_check 的 argv 本身必须执行这个 harness；只编译 harness 的命令应放入 build_targets 或标为 build_only，"
        "不能把编译命令标成 self_check。"
        "{\"assertions\":[{\"name\":\"对应 test point id\",\"expected\":...,\"actual\":...}]}。"
        "默认按 json_eq 精确比较；原测试使用浮点精度语义时使用 type=json_tolerance，并填写 "
        "absolute_tolerance 和/或 relative_tolerance；只有确实需要包含、数值容差或 artifact 属性比较时才填写 type。"
        "status 和 ok 可省略，pipeline 会自行计算。单个 test point 或 name 与 test point id 相同时可省略"
        " test_point_ids；存在多个且 name 无法对应时才明确填写。缺失报告、比较失败或关联歧义会使重放失败。\n"
        "本地隔离 loopback 可以用于服务和 mock；外部运行时网络默认不作为稳定 oracle。"
        f"当前允许的 capability profiles: {sorted(allowed_capability_profiles)}。"
        "sudo、mount、umount、losetup 等特权操作只有对应 root/mount/loop_device profile 明确启用时才能执行；"
        "否则应记录 blocker，不得尝试。"
        f"{dependency_instruction}\n"
        "依赖安装命令不能放进 verification_commands；该数组只记录在干净项目副本中可安全重复执行的"
        "构建、测试和 probe。依赖安装过程只记录到 dependencies。\n"
        "run_target.required_assets 只列程序运行时读取的输入文件或目录，不得列 argv[0] 或被测可执行文件。"
        "run_target.expected_returncodes 只描述被测目标自身的退出码，默认是 [0]，不要把 harness 的退出码当成目标退出码；"
        "如果要验证目标的错误路径，必须明确填写目标允许的非零退出码，并让 harness 对该结果作内容断言。"
        "如果某个 build_targets.artifacts 同时会被程序在运行时读取（例如生成的配置、网页、模型或数据文件），"
        "它必须同时出现在 required_assets；pipeline 需要该运行契约在隔离 case 中准备或有意省略资源。\n"
        "可省略机械默认字段：schema_version=1；顶层 build_targets/run_targets/existing_tests/capabilities/"
        "dependencies/blockers=[]；verification command 的 purpose=id、cwd='.'、env={}、timeout_seconds=120、"
        "repeat=1、expected_returncodes=[0]、replay=true。pipeline 会在校验前补全。\n"
        "status=complete 表示已经有可重放的构建/测试/probe 证据；partial 表示仍有未验证测试点；"
        "blocked 表示环境阻止了有意义验证，并必须填写 blockers。\n"
        "完成候选后先调用 ValidateProjectDiscovery；根据返回的全部 schema/replay 错误继续修复并复验。"
        "只有返回 pass 后才调用 SubmitProjectDiscovery。不要用 Write 创建或覆盖 discovery.json。\n"
        f"workspace_root: {workspace_root}\n"
        f"source_root_in_workspace: {workspace_source_root}\n"
        f"discovery_json_path: {candidate_path}\n\n"
        f"完整项目资产清单: {workspace_root / '_discovery' / 'project_inventory.json'}\n"
        "项目资产清单：\n"
        + json.dumps(summary, ensure_ascii=False, indent=2)
        + "\n\n必须写入并返回严格符合下面 JSON Schema 的单个 JSON object。"
        "required 数组中的字段必填；properties 中未列入 required 的字段可选；"
        "additionalProperties=false 时禁止额外字段。description 是字段含义，不是示例值。"
        "标记 readOnly 的字段由 pipeline 写入，agent 应省略：\n"
        + discovery_schema
    )


def _validate_verification_command(
    command: Any,
    *,
    index: int,
    point_ids: set[str],
    target_ids: set[str],
    allowed_capability_profiles: set[str],
    allow_unbound_library_self_check: bool = False,
) -> str:
    if not isinstance(command, dict):
        return f"discovery.verification_commands[{index}] must be an object"
    command_id = str(command.get("id", "") or "").strip()
    if not command_id:
        return f"discovery.verification_commands[{index}].id is required"
    argv = command.get("argv")
    if not isinstance(argv, list) or not argv or not all(isinstance(value, str) and value for value in argv):
        return f"verification command {command_id} requires a non-empty string argv list"
    executable = Path(str(argv[0])).name.lower()
    if executable in HOST_DESTRUCTIVE_COMMANDS:
        return f"verification command {command_id} may mutate shared host state: {executable}"
    if executable in DEPENDENCY_INSTALL_COMMANDS:
        return (
            f"verification command {command_id} is a dependency installation command; "
            "record it in dependencies instead"
        )
    required_profile = PRIVILEGED_COMMAND_PROFILES.get(executable)
    if required_profile and required_profile not in allowed_capability_profiles:
        return f"verification command {command_id} requires disabled capability profile: {required_profile}"
    assertion_kind = str(command.get("assertion_kind", "") or "")
    if assertion_kind not in ASSERTION_KINDS:
        return f"verification command {command_id} has invalid assertion_kind: {assertion_kind}"
    cwd = str(command.get("cwd", ".") or ".")
    if os.path.isabs(cwd) and "{project_root}" not in cwd and "{source_root}" not in cwd:
        return f"verification command {command_id} cwd must be relative or use a project placeholder"
    env = command.get("env", {})
    if not isinstance(env, dict):
        return f"verification command {command_id} env must be an object"
    try:
        timeout = int(command.get("timeout_seconds", 120) or 120)
        repeat = int(command.get("repeat", 1) or 1)
    except (TypeError, ValueError):
        return f"verification command {command_id} timeout/repeat must be integers"
    if timeout <= 0 or timeout > 600:
        return f"verification command {command_id} timeout_seconds must be between 1 and 600"
    if repeat <= 0 or repeat > 3:
        return f"verification command {command_id} repeat must be between 1 and 3"
    expected = command.get("expected_returncodes", [0])
    if not isinstance(expected, list) or not expected:
        return f"verification command {command_id} expected_returncodes must be a non-empty list"
    try:
        [int(value) for value in expected]
    except (TypeError, ValueError):
        return f"verification command {command_id} expected_returncodes must contain integers"
    linked = command.get("test_point_ids", [])
    if not isinstance(linked, list):
        return f"verification command {command_id} test_point_ids must be a list"
    unknown = sorted({str(value) for value in linked if str(value) not in point_ids})
    if unknown:
        return f"verification command {command_id} references unknown test points: {', '.join(unknown)}"
    run_target_id = str(command.get("run_target_id", "") or "").strip()
    if run_target_id and run_target_id not in target_ids:
        return (
            f"verification command {command_id} references unknown run target: "
            f"{run_target_id}"
        )
    if (
        assertion_kind == "self_check"
        and linked
        and not run_target_id
        and not allow_unbound_library_self_check
    ):
        return (
            f"verification command {command_id} self_check with test points "
            "requires run_target_id"
        )
    if linked and assertion_kind == "build_only":
        return f"verification command {command_id} build_only evidence cannot verify test points"
    return ""


def _run_argv(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout_seconds: int,
    sandbox_root: Path,
) -> dict[str, Any]:
    started = time.time()
    try:
        wrapped_argv = build_discovery_sandbox_argv(
            sandbox_root,
            cwd=cwd,
            argv=argv,
        )
        result = run_managed_argv(
            wrapped_argv,
            cwd=cwd,
            env=env,
            timeout_seconds=timeout_seconds,
        )
        if result.timed_out:
            return {
                "returncode": 124,
                "stdout": _clip(result.stdout),
                "stderr": _clip(result.stderr),
                "elapsed_seconds": result.elapsed_seconds,
            }
        return {
            "returncode": result.returncode,
            "stdout": _clip(result.stdout),
            "stderr": _clip(result.stderr),
            "elapsed_seconds": result.elapsed_seconds,
            "process_group_cleanup": False,
        }
    except (DiscoverySandboxUnavailable, OSError, ValueError) as exc:
        return {
            "returncode": 126,
            "stdout": "",
            "stderr": f"{type(exc).__name__}: {exc}",
            "elapsed_seconds": round(time.time() - started, 3),
        }


def _iter_project_files(root: Path) -> Iterable[Path]:
    for current_root, directories, files in os.walk(root):
        current = Path(current_root)
        directories[:] = sorted(
            name
            for name in directories
            if name not in IGNORED_DIRECTORY_NAMES
            and not name.startswith(".cache")
            and not _is_pipeline_output_directory(current / name)
        )
        for name in sorted(files):
            if name.endswith((".o", ".a", ".so", ".d", ".pyc")):
                continue
            yield current / name


def _classify_asset(path: Path, relative: str) -> str:
    name = path.name
    lower_name = name.lower()
    suffix = path.suffix.lower()
    parts = {part.lower() for part in Path(relative.replace("source:/", "")).parts}
    stem_tokens = set(re.split(r"[^a-z0-9]+", path.stem.lower()))
    if name in BUILD_FILE_NAMES:
        return "build"
    if name in DOCUMENTATION_NAMES or lower_name.startswith("readme"):
        return "documentation"
    if parts & REFERENCE_WORDS or stem_tokens & REFERENCE_WORDS:
        return "reference"
    if parts & TEST_WORDS or stem_tokens & TEST_WORDS or lower_name.startswith(("test", "t_")):
        return "test"
    if parts & EXAMPLE_WORDS or stem_tokens & EXAMPLE_WORDS:
        return "example"
    if parts & FIXTURE_WORDS:
        return "fixture"
    if suffix in SCRIPT_SUFFIXES or _has_shebang(path):
        return "script"
    if suffix in SOURCE_SUFFIXES:
        return "source"
    if suffix in HEADER_SUFFIXES:
        return "header"
    if suffix in {".json", ".txt", ".dat", ".bin", ".bmp", ".png", ".jpg", ".js", ".html"}:
        return "fixture"
    return "other"


def _asset_rank(role: str) -> int:
    order = {
        "build": 0,
        "documentation": 1,
        "test": 2,
        "reference": 3,
        "example": 4,
        "script": 5,
        "fixture": 6,
        "source": 7,
        "header": 8,
        "other": 9,
    }
    return order.get(role, 10)


def _project_root_score(path: Path) -> int:
    if not path.is_dir():
        return -1
    score = 0
    try:
        names = {child.name for child in path.iterdir()}
    except OSError:
        return -1
    if names & BUILD_FILE_NAMES:
        score += 3
    if any(name.lower().startswith("readme") for name in names):
        score += 2
    if names & {"tests", "test", "examples", "samples"}:
        score += 3
    if ".git" in names:
        score += 2
    if "compile_commands.json" in names:
        score += 1
    return score


def _display_relative_path(path: Path, *, project: Path, source: Path) -> str:
    try:
        return path.relative_to(project).as_posix()
    except ValueError:
        try:
            return "source:/" + path.relative_to(source).as_posix()
        except ValueError:
            return str(path)


def _resolve_inventory_path(path_text: str, *, project: Path, source: Path) -> Path | None:
    if path_text.startswith("source:/"):
        candidate = source / path_text[len("source:/") :]
    elif os.path.isabs(path_text):
        candidate = Path(path_text)
    else:
        candidate = project / path_text
    resolved = candidate.resolve(strict=False)
    if not (_is_within(resolved, project) or _is_within(resolved, source)):
        return None
    return resolved


def _compact_compile_target_manifest(
    target_manifest: Mapping[str, Any] | None,
) -> dict[str, Any]:
    if not isinstance(target_manifest, Mapping):
        return {}
    build_metadata = target_manifest.get("build_metadata", {})
    if not isinstance(build_metadata, Mapping):
        build_metadata = {}
    return {
        "schema_version": int(target_manifest.get("schema_version", 1) or 1),
        "status": str(target_manifest.get("status", "") or ""),
        "target": str(target_manifest.get("target", "") or ""),
        "selection_method": str(target_manifest.get("selection_method", "") or ""),
        "artifact": str(target_manifest.get("artifact", "") or ""),
        "compile_database_path": str(target_manifest.get("compile_database_path", "") or ""),
        "compile_database_sha256": str(target_manifest.get("compile_database_sha256", "") or ""),
        "source_root": str(target_manifest.get("source_root", "") or ""),
        "source_files": [
            str(value)
            for value in target_manifest.get("source_files", [])
            if str(value)
        ],
        "compile_entry_count": int(target_manifest.get("compile_entry_count", 0) or 0),
        "build_metadata": {
            "kind": str(build_metadata.get("kind", "") or ""),
            "sha256": str(build_metadata.get("sha256", "") or ""),
        },
    }


def _workspace_bound_project_inventory(
    inventory: Mapping[str, Any],
    *,
    project: Path,
    source: Path,
    workspace: Path,
    workspace_source: Path,
) -> dict[str, Any]:
    """Render actionable discovery paths against the disposable project copy."""
    bounded = copy.deepcopy(dict(inventory))
    bounded["project_root"] = str(workspace)
    bounded["source_root"] = str(workspace_source)
    manifest = bounded.get("target_manifest")
    if not isinstance(manifest, dict):
        return bounded

    def remap(value: Any) -> str:
        text = str(value or "")
        if not text or not os.path.isabs(text):
            return text
        path = Path(text).resolve(strict=False)
        try:
            return str(workspace / path.relative_to(project))
        except ValueError:
            pass
        try:
            return str(workspace_source / path.relative_to(source))
        except ValueError:
            return text

    for key in ("artifact", "compile_database_path", "source_root"):
        manifest[key] = remap(manifest.get(key, ""))
    manifest["source_files"] = [
        remap(value) for value in manifest.get("source_files", [])
    ]
    return bounded


def _inventory_fingerprint(
    project: Path,
    source: Path,
    assets: list[dict[str, Any]],
    *,
    target_manifest: Mapping[str, Any] | None = None,
) -> str:
    digest = hashlib.sha256()
    try:
        source_identity = source.relative_to(project).as_posix() or "."
    except ValueError:
        source_identity = "external-source"
    digest.update(source_identity.encode("utf-8"))
    if target_manifest:
        digest.update(
            json.dumps(target_manifest, sort_keys=True, ensure_ascii=False).encode("utf-8")
        )
    for item in sorted(assets, key=lambda value: str(value.get("path", ""))):
        digest.update(json.dumps(item, sort_keys=True, ensure_ascii=False).encode("utf-8"))
        path = _resolve_inventory_path(str(item.get("path", "")), project=project, source=source)
        if path is None or not path.is_file() or int(item.get("size", 0) or 0) > 2_000_000:
            continue
        if str(item.get("role", "")) not in {
            "build",
            "documentation",
            "test",
            "reference",
            "example",
            "script",
            "source",
            "header",
        }:
            continue
        try:
            digest.update(path.read_bytes())
        except OSError:
            continue
    return "sha256:" + digest.hexdigest()


def _map_source_root(project: Path, source: Path, destination_project: Path) -> Path:
    try:
        relative = source.relative_to(project)
    except ValueError:
        return destination_project
    return destination_project / relative


def _resolve_replay_cwd(cwd_text: str, project_root: Path, source_root: Path) -> Path | None:
    rendered = _render_discovery_template(cwd_text, project_root=project_root, source_root=source_root)
    candidate = Path(rendered)
    if not candidate.is_absolute():
        candidate = project_root / candidate
    resolved = candidate.resolve(strict=False)
    if not _is_within(resolved, project_root):
        return None
    resolved.mkdir(parents=True, exist_ok=True)
    return resolved


def _render_discovery_template(value: str, *, project_root: Path, source_root: Path) -> str:
    return value.replace("{project_root}", str(project_root)).replace("{source_root}", str(source_root))


def _copy_ignore(directory: str, names: list[str]) -> set[str]:
    ignored = {name for name in names if name in IGNORED_DIRECTORY_NAMES}
    ignored.update(
        name for name in names if _is_pipeline_output_directory(Path(directory) / name)
    )
    ignored.update(name for name in names if name.endswith((".o", ".a", ".so", ".d", ".pyc")))
    return ignored


def _copy_clean_project_tree(source: Path, destination: Path) -> None:
    """Copy source inputs without carrying path-bound CMake build state."""
    source = Path(source).resolve(strict=False)
    cmake_build_roots = []
    for directory, directory_names, file_names in os.walk(source):
        current = Path(directory)
        directory_names[:] = [
            name
            for name in directory_names
            if name not in IGNORED_DIRECTORY_NAMES
            and not _is_pipeline_output_directory(current / name)
        ]
        if "CMakeCache.txt" not in file_names:
            continue
        cmake_build_roots.append(current.relative_to(source))
        if current != source:
            directory_names.clear()

    shutil.copytree(source, destination, ignore=_copy_ignore)
    for relative in sorted(set(cmake_build_roots), key=lambda value: len(value.parts), reverse=True):
        copied_root = destination / relative
        if relative.parts:
            if copied_root.exists():
                shutil.rmtree(copied_root)
            continue
        for generated_name in (
            "CMakeCache.txt",
            "CMakeFiles",
            "build.ninja",
            ".ninja_deps",
            ".ninja_log",
            "cmake_install.cmake",
            "install_manifest.txt",
        ):
            generated = copied_root / generated_name
            if generated.is_dir():
                shutil.rmtree(generated)
            elif generated.exists() or generated.is_symlink():
                generated.unlink()


def _is_pipeline_output_directory(path: Path) -> bool:
    if path.name != "Output" or not path.is_dir():
        return False
    markers = (
        path / "Output" / "preflight_report.json",
        path / "Output" / "results.json",
        path / "Output" / "app.log",
        path / "tmp" / "compile_commands.normalized.json",
    )
    return any(marker.exists() for marker in markers)


def _has_shebang(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(2) == b"#!"
    except OSError:
        return False


def _extract_json_object(response: str) -> dict[str, Any] | None:
    text = str(response or "").strip()
    if not text:
        return None
    candidates = [text]
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, flags=re.DOTALL)
    if fenced:
        candidates.insert(0, fenced.group(1))
    sliced = _first_json_object_slice(text)
    if sliced:
        candidates.append(sliced)
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _first_json_object_slice(text: str) -> str:
    start = text.find("{")
    if start < 0:
        return ""
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    return ""


def _read_json_object(path: Path) -> tuple[dict[str, Any] | None, str]:
    if not path.is_file():
        return None, f"discovery file not found: {path}"
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"discovery file is not valid JSON: {exc}"
    if not isinstance(parsed, dict):
        return None, "discovery file is not a JSON object"
    return parsed, ""


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _clip(value: Any, limit: int = 20_000) -> str:
    text = str(value or "")
    return text if len(text) <= limit else text[:limit] + "...(truncated)"


def _terminate_process_group(process_group_id: int) -> bool:
    try:
        os.killpg(process_group_id, signal.SIGTERM)
    except OSError:
        return False
    time.sleep(0.05)
    try:
        os.killpg(process_group_id, signal.SIGKILL)
    except OSError:
        pass
    return True


def _workspace_process_ids(workspace: Path) -> set[int]:
    root = workspace.resolve(strict=False)
    result: set[int] = set()
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return result
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == os.getpid():
            continue
        try:
            cwd = (entry / "cwd").resolve(strict=False)
            executable = (entry / "exe").resolve(strict=False)
            cmdline = (entry / "cmdline").read_bytes().replace(b"\x00", b" ").decode(
                "utf-8",
                errors="ignore",
            )
        except OSError:
            continue
        if _is_within(cwd, root) or _is_within(executable, root) or str(root) in cmdline:
            result.add(pid)
    return result


def _cleanup_new_workspace_processes(workspace: Path, baseline: set[int]) -> list[int]:
    leaked = sorted(_workspace_process_ids(workspace) - set(baseline), reverse=True)
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid in leaked:
            try:
                os.kill(pid, sig)
            except OSError:
                pass
        if sig == signal.SIGTERM and leaked:
            time.sleep(0.1)
    return sorted(leaked)
