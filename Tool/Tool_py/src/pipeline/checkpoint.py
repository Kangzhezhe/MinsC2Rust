"""Checkpoint load/save helpers with legacy file compatibility."""

import json
import os
import hashlib
import tempfile
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, DefaultDict, Dict, List, Optional

from .output_layout import artifact_path, ensure_output_subdirs, resolve_existing_artifact, state_dir
from .stats import PipelineStats
from utils import is_rust_snippet_brace_balanced


@dataclass
class CheckpointState:
    """Runtime state reconstructed from old checkpoint/result JSON files."""

    results: DefaultDict[str, Dict[str, str]] = field(default_factory=lambda: defaultdict(dict))
    once_retry_count_dict: DefaultDict[str, Dict[str, int]] = field(default_factory=lambda: defaultdict(dict))
    all_error_funcs_content: DefaultDict[str, Dict[str, str]] = field(default_factory=lambda: defaultdict(dict))
    pending_accepted: DefaultDict[str, Dict[str, str]] = field(default_factory=lambda: defaultdict(dict))
    runtime_status: DefaultDict[str, Dict[str, Dict[str, Any]]] = field(default_factory=lambda: defaultdict(dict))
    source_runtime_status: DefaultDict[str, Dict[str, Any]] = field(default_factory=lambda: defaultdict(dict))
    source_runtime_pass_cache: Dict[str, Any] = field(default_factory=dict)
    repair_records: DefaultDict[str, List[Dict[str, Any]]] = field(default_factory=lambda: defaultdict(list))
    dependency_overrides: Dict[str, str] = field(default_factory=dict)
    module_sources: Dict[str, str] = field(default_factory=dict)
    module_revision: Dict[str, Any] = field(default_factory=dict)
    cargo_manifest_sections: Dict[str, Any] = field(default_factory=dict)
    retired_functions: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    executable_entrypoint: Dict[str, Any] = field(default_factory=dict)
    load_warnings: List[str] = field(default_factory=list)
    stats: PipelineStats = field(default_factory=PipelineStats)


def _current_error_record_count(all_error_funcs_content) -> int:
    return sum(
        len(funcs)
        for funcs in (all_error_funcs_content or {}).values()
        if isinstance(funcs, dict)
    )


def reconcile_error_records_with_results(results, all_error_funcs_content) -> int:
    """Remove error records for functions that now have valid result snippets."""
    removed = 0
    if not isinstance(results, dict) or not isinstance(all_error_funcs_content, dict):
        return removed

    for source_name in list(all_error_funcs_content.keys()):
        source_errors = all_error_funcs_content.get(source_name)
        if not isinstance(source_errors, dict):
            continue
        source_results = results.get(source_name, {})
        if not isinstance(source_results, dict):
            continue
        for func_name in list(source_errors.keys()):
            if func_name == "extra":
                continue
            snippet = str(source_results.get(func_name, "") or "")
            if snippet.strip() and is_rust_snippet_brace_balanced(snippet):
                del source_errors[func_name]
                removed += 1
        if not source_errors:
            del all_error_funcs_content[source_name]

    return removed


def _checkpoint_stats_with_reconciled_errors(
    stats: Optional[PipelineStats],
    all_error_funcs_content,
) -> PipelineStats:
    checkpoint_stats = stats or PipelineStats()
    return PipelineStats(
        total_retry_count=checkpoint_stats.total_retry_count,
        total_regenerate_count=checkpoint_stats.total_regenerate_count,
        total_error_count=_current_error_record_count(all_error_funcs_content),
        total_input_tokens=checkpoint_stats.total_input_tokens,
        total_output_tokens=checkpoint_stats.total_output_tokens,
        total_tokens=checkpoint_stats.total_tokens,
        ast_split_success_count=checkpoint_stats.ast_split_success_count,
        ast_split_failure_count=checkpoint_stats.ast_split_failure_count,
        ast_fallback_used_count=checkpoint_stats.ast_fallback_used_count,
        roundtrip_verify_success_count=checkpoint_stats.roundtrip_verify_success_count,
        roundtrip_verify_failure_count=checkpoint_stats.roundtrip_verify_failure_count,
        dynamic_dependency_add_count=checkpoint_stats.dynamic_dependency_add_count,
    )


def _atomic_write_text(path: os.PathLike[str] | str, content: str) -> None:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        if destination.is_file() and destination.read_text(encoding="utf-8") == content:
            return
    except (OSError, UnicodeError):
        pass
    temp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=destination.parent,
            prefix=f".{destination.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temp_path = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, destination)
        temp_path = None
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink()
            except FileNotFoundError:
                pass


def _atomic_write_json(path: os.PathLike[str] | str, payload: Any) -> None:
    _atomic_write_text(
        path,
        json.dumps(payload, indent=4, ensure_ascii=False),
    )


def _load_checkpoint_object(
    path: os.PathLike[str] | str,
    state: CheckpointState,
) -> Optional[Dict[str, Any]]:
    source = Path(path)
    if not source.exists():
        return None
    try:
        loaded = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        state.load_warnings.append(
            f"{source}: ignored invalid checkpoint JSON: {type(exc).__name__}: {exc}"
        )
        return None
    if not isinstance(loaded, dict):
        state.load_warnings.append(
            f"{source}: ignored checkpoint JSON with non-object root "
            f"({type(loaded).__name__})"
        )
        return None
    return loaded


def save_checkpoint(
    results,
    once_retry_count_dict,
    all_error_funcs_content,
    output_dir,
    *,
    stats: Optional[PipelineStats] = None,
    dependency_overrides: Optional[Dict[str, str]] = None,
    pending_accepted: Optional[Dict[str, Dict[str, str]]] = None,
    runtime_status: Optional[Dict[str, Dict[str, Dict[str, Any]]]] = None,
    source_runtime_status: Optional[Dict[str, Dict[str, Any]]] = None,
    source_runtime_pass_cache: Optional[Dict[str, Any]] = None,
    repair_records: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    module_sources: Optional[Dict[str, str]] = None,
    module_revision: Optional[Dict[str, Any]] = None,
    cargo_manifest_sections: Optional[Dict[str, Any]] = None,
    retired_functions: Optional[Dict[str, Dict[str, Any]]] = None,
    executable_entrypoint: Optional[Dict[str, Any]] = None,
) -> None:
    """Persist pipeline state using the legacy multi-file checkpoint layout."""
    os.makedirs(output_dir, exist_ok=True)
    ensure_output_subdirs(output_dir)
    reconcile_error_records_with_results(results, all_error_funcs_content)
    checkpoint_stats = _checkpoint_stats_with_reconciled_errors(stats, all_error_funcs_content)

    _atomic_write_json(os.path.join(output_dir, "results.json"), results)
    _atomic_write_json(
        os.path.join(output_dir, "all_error_funcs_content.json"),
        all_error_funcs_content,
    )
    _atomic_write_json(
        os.path.join(output_dir, "checkpoint.json"),
        checkpoint_stats.to_checkpoint_dict(),
    )
    _atomic_write_json(
        artifact_path(output_dir, "once_retry_count_dict.json"),
        once_retry_count_dict,
    )
    _atomic_write_json(
        artifact_path(output_dir, "dependency_overrides.json"),
        dict(dependency_overrides or {}),
    )
    _atomic_write_json(
        artifact_path(output_dir, "pending_accepted.json"),
        pending_accepted or {},
    )
    _atomic_write_json(
        artifact_path(output_dir, "runtime_status.json"),
        runtime_status or {},
    )
    _atomic_write_json(
        artifact_path(output_dir, "source_runtime_status.json"),
        source_runtime_status or {},
    )
    _atomic_write_json(
        artifact_path(output_dir, "source_runtime_pass_cache.json"),
        source_runtime_pass_cache or {},
    )
    _atomic_write_json(
        artifact_path(output_dir, "repair_records.json"),
        repair_records or {},
    )
    _atomic_write_json(
        artifact_path(output_dir, "retired_functions.json"),
        retired_functions or {},
    )
    _atomic_write_json(
        artifact_path(output_dir, "executable_entrypoint.json"),
        executable_entrypoint or {},
    )

    if module_sources is not None:
        modules_dir = state_dir(output_dir) / "module_sources"
        modules_dir.mkdir(parents=True, exist_ok=True)
        source_files: Dict[str, str] = {}
        for source_name, module_text in sorted(module_sources.items()):
            digest = hashlib.sha256(source_name.encode("utf-8", errors="ignore")).hexdigest()[:16]
            filename = f"{digest}.rs"
            _atomic_write_text(modules_dir / filename, str(module_text or ""))
            source_files[source_name] = filename
        manifest = {
            "schema_version": 1,
            "sources": source_files,
            "revision": dict(module_revision or {}),
        }
        _atomic_write_json(
            state_dir(output_dir) / "module_revisions.json",
            manifest,
        )
    if cargo_manifest_sections is not None:
        _atomic_write_json(
            state_dir(output_dir) / "cargo_manifest_sections.json",
            cargo_manifest_sections,
        )


def load_checkpoint(output_dir) -> CheckpointState:
    """Load all known checkpoint files while tolerating missing old fields."""
    state = CheckpointState()

    results_path = os.path.join(output_dir, "results.json")
    retry_path = resolve_existing_artifact(output_dir, "once_retry_count_dict.json")
    error_path = os.path.join(output_dir, "all_error_funcs_content.json")
    checkpoint_path = os.path.join(output_dir, "checkpoint.json")
    dependency_path = resolve_existing_artifact(output_dir, "dependency_overrides.json")
    pending_path = resolve_existing_artifact(output_dir, "pending_accepted.json")
    runtime_status_path = resolve_existing_artifact(output_dir, "runtime_status.json")
    source_runtime_status_path = resolve_existing_artifact(output_dir, "source_runtime_status.json")
    source_runtime_pass_cache_path = resolve_existing_artifact(output_dir, "source_runtime_pass_cache.json")
    repair_records_path = resolve_existing_artifact(output_dir, "repair_records.json")
    retired_functions_path = resolve_existing_artifact(output_dir, "retired_functions.json")
    executable_entrypoint_path = resolve_existing_artifact(output_dir, "executable_entrypoint.json")
    module_manifest_path = state_dir(output_dir) / "module_revisions.json"
    cargo_manifest_sections_path = state_dir(output_dir) / "cargo_manifest_sections.json"

    loaded = _load_checkpoint_object(results_path, state)
    if loaded is not None:
        for k, v in loaded.items():
            state.results[k] = v if isinstance(v, dict) else {}

    loaded = _load_checkpoint_object(retry_path, state)
    if loaded is not None:
        for k, v in loaded.items():
            state.once_retry_count_dict[k] = v if isinstance(v, dict) else {}

    loaded = _load_checkpoint_object(error_path, state)
    if loaded is not None:
        for k, v in loaded.items():
            state.all_error_funcs_content[k] = v if isinstance(v, dict) else {}

    loaded = _load_checkpoint_object(checkpoint_path, state)
    if loaded is not None:
        state.stats = PipelineStats.from_checkpoint(loaded)

    loaded = _load_checkpoint_object(dependency_path, state)
    if loaded is not None:
        state.dependency_overrides = {
            str(k): str(v)
            for k, v in loaded.items()
            if str(k).strip() and str(k).strip() != "libc"
        }

    loaded = _load_checkpoint_object(pending_path, state)
    if loaded is not None:
        for k, v in loaded.items():
            state.pending_accepted[k] = v if isinstance(v, dict) else {}

    loaded = _load_checkpoint_object(runtime_status_path, state)
    if loaded is not None:
        for k, v in loaded.items():
            state.runtime_status[k] = v if isinstance(v, dict) else {}

    loaded = _load_checkpoint_object(source_runtime_status_path, state)
    if loaded is not None:
        for k, v in loaded.items():
            state.source_runtime_status[k] = v if isinstance(v, dict) else {}

    loaded = _load_checkpoint_object(source_runtime_pass_cache_path, state)
    if loaded is not None:
        state.source_runtime_pass_cache = loaded

    loaded = _load_checkpoint_object(repair_records_path, state)
    if loaded is not None:
        for k, v in loaded.items():
            state.repair_records[k] = v if isinstance(v, list) else []

    loaded = _load_checkpoint_object(retired_functions_path, state)
    if loaded is not None:
        state.retired_functions = {
            str(k): v
            for k, v in loaded.items()
            if isinstance(v, dict)
        }

    loaded = _load_checkpoint_object(executable_entrypoint_path, state)
    if loaded is not None:
        state.executable_entrypoint = loaded

    manifest = _load_checkpoint_object(module_manifest_path, state)
    if manifest is not None:
        source_files = manifest.get("sources", {})
        modules_dir = state_dir(output_dir) / "module_sources"
        if isinstance(source_files, dict):
            for source_name, filename in source_files.items():
                module_path = modules_dir / str(filename)
                if module_path.parent != modules_dir or not module_path.is_file():
                    continue
                try:
                    state.module_sources[str(source_name)] = module_path.read_text(
                        encoding="utf-8"
                    )
                except (OSError, UnicodeError) as exc:
                    state.load_warnings.append(
                        f"{module_path}: ignored unreadable module checkpoint: "
                        f"{type(exc).__name__}: {exc}"
                    )
        revision = manifest.get("revision", {})
        state.module_revision = revision if isinstance(revision, dict) else {}

    loaded_sections = _load_checkpoint_object(cargo_manifest_sections_path, state)
    if loaded_sections is not None:
        state.cargo_manifest_sections = loaded_sections

    return state
