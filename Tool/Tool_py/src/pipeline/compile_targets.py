"""Deterministic compile-target selection for C translation units.

The compile database is treated as build evidence, not as an ordered list where
later entries may overwrite earlier ones.  A source may occur more than once;
those entries are accepted only when they describe the same compiler
environment or when an explicit target selects one complete variant.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
from typing import Any, Iterable, Mapping, Sequence


class CompileTargetError(RuntimeError):
    def __init__(self, code: str, message: str, *, details: Mapping[str, Any] | None = None):
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.details = dict(details or {})


@dataclass(frozen=True)
class CompileTargetResolution:
    target: str
    selection_method: str
    entries: tuple[dict[str, Any], ...]
    source_files: tuple[str, ...]
    artifact: str = ""
    compile_database_path: str = ""
    compile_database_sha256: str = ""
    source_root: str = ""
    build_metadata_kind: str = ""
    build_metadata_files: tuple[str, ...] = ()
    build_metadata_root: str = ""
    build_metadata_sha256: str = ""

    def to_manifest(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "status": "pass",
            "target": self.target,
            "selection_method": self.selection_method,
            "artifact": self.artifact,
            "compile_database_path": self.compile_database_path,
            "compile_database_sha256": self.compile_database_sha256,
            "source_root": self.source_root,
            "build_metadata": {
                "kind": self.build_metadata_kind,
                "files": list(self.build_metadata_files),
                "root": self.build_metadata_root,
                "sha256": self.build_metadata_sha256,
            },
            "source_files": list(self.source_files),
            "compile_entry_count": len(self.entries),
            "compile_entries": [
                {
                    "file": str(entry.get("file", "") or ""),
                    "directory": str(entry.get("directory", "") or ""),
                    "output": str(entry.get("output", "") or ""),
                    "semantic_environment": _semantic_environment(entry),
                }
                for entry in self.entries
            ],
        }


def resolve_compile_target(
    entries: Iterable[Mapping[str, Any]],
    *,
    source_root: os.PathLike[str] | str,
    target: str = "",
) -> CompileTargetResolution:
    """Select one coherent set of compile entries without build-file guessing."""

    root = Path(source_root).resolve(strict=False)
    normalized = [_normalize_entry(entry, root) for entry in entries]
    normalized = [
        entry
        for entry in normalized
        if entry.get("file") and _is_c_translation_unit(entry)
    ]
    if not normalized:
        raise CompileTargetError(
            "target_resolution.compile_database_empty",
            "compile database contains no usable C translation units",
            details={"source_root": str(root)},
        )

    requested = str(target or "").strip()
    selection_method = "unambiguous_compile_database"
    selected = normalized
    artifact = ""
    if requested:
        selected = [entry for entry in normalized if _output_matches(entry, requested)]
        if not selected:
            raise CompileTargetError(
                "target_resolution.target_not_found",
                f"configured compile target `{requested}` is not represented by an exact compile output",
                details={
                    "target": requested,
                    "available_outputs": sorted(
                        {str(entry.get("output", "") or "") for entry in normalized if entry.get("output")}
                    ),
                },
            )
        selection_method = "exact_compile_output"
        artifact = _canonical_output(selected[0])

    deduped, conflicts = _deduplicate_by_source(selected)
    if conflicts:
        code = (
            "target_resolution.selected_target_conflict"
            if requested
            else "target_resolution.target_required"
        )
        message = (
            f"compile target `{requested}` still contains conflicting compiler environments"
            if requested
            else "the same C source has multiple compiler environments; configure [Compile] target"
        )
        raise CompileTargetError(
            code,
            message,
            details={
                "target": requested,
                "conflict_count": len(conflicts),
                "conflicts": conflicts,
            },
        )

    source_files = tuple(sorted({str(entry["file"]) for entry in deduped}))
    return CompileTargetResolution(
        target=requested,
        selection_method=selection_method,
        entries=tuple(deduped),
        source_files=source_files,
        artifact=artifact,
    )


def read_compile_database(path: os.PathLike[str] | str) -> list[dict[str, Any]]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise CompileTargetError(
            "target_resolution.compile_database_invalid",
            "compile_commands.json root must be a list",
        )
    return [dict(entry) for entry in raw if isinstance(entry, dict)]


def write_resolution(
    resolution: CompileTargetResolution,
    *,
    normalized_path: os.PathLike[str] | str,
    manifest_path: os.PathLike[str] | str,
) -> None:
    normalized = Path(normalized_path)
    manifest = Path(manifest_path)
    normalized.parent.mkdir(parents=True, exist_ok=True)
    manifest.parent.mkdir(parents=True, exist_ok=True)
    normalized.write_text(
        json.dumps(list(resolution.entries), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    manifest.write_text(
        json.dumps(resolution.to_manifest(), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


def prepare_compile_target(
    config,
    *,
    repo_root: os.PathLike[str] | str | None = None,
    reuse_existing: bool = True,
) -> CompileTargetResolution:
    """Normalize and select the configured target through one shared entrypoint.

    The manifest records the compile database digest and requested target. This
    lets every pipeline stage reuse the same selection without relying on the
    current contents of a mutable normalized file.
    """

    compile_database = Path(config.get("Paths", "compile_commands_path")).resolve(strict=False)
    tmp_dir = Path(config.get("Paths", "tmp_dir")).resolve(strict=False)
    source_root_raw = config.get("Paths", "src_dir", fallback="").strip()
    source_root = (
        Path(source_root_raw).resolve(strict=False)
        if source_root_raw
        else compile_database.parent.resolve(strict=False)
    )
    requested = config.get("Compile", "target", fallback="").strip()
    root = Path(repo_root).resolve(strict=False) if repo_root is not None else _default_repo_root()
    normalized_path = tmp_dir / "compile_commands.normalized.json"
    manifest_path = tmp_dir / "target_manifest.json"

    try:
        database_sha256 = hashlib.sha256(compile_database.read_bytes()).hexdigest()
    except OSError as exc:
        raise CompileTargetError(
            "target_resolution.compile_database_unreadable",
            f"cannot read compile database: {exc}",
            details={"path": str(compile_database)},
        ) from exc

    expected_evidence = {
        "compile_database_path": str(compile_database),
        "compile_database_sha256": database_sha256,
        "source_root": str(source_root),
        "target": requested,
    }
    if reuse_existing:
        cached = _load_cached_resolution(
            normalized_path=normalized_path,
            manifest_path=manifest_path,
            expected_evidence=expected_evidence,
        )
        if cached is not None:
            return cached

    try:
        from merge_c_h import process_compile_commands

        entries = process_compile_commands(
            str(compile_database),
            write_back=False,
            project_root=str(root),
        )
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        raise CompileTargetError(
            "target_resolution.compile_database_invalid",
            f"cannot normalize compile database: {type(exc).__name__}: {exc}",
            details={"path": str(compile_database)},
        ) from exc

    try:
        selected = resolve_compile_target(entries, source_root=source_root, target=requested)
    except CompileTargetError as exc:
        if (
            requested
            and exc.code in {
                "target_resolution.target_not_found",
                "target_resolution.compile_database_empty",
            }
            and (source_root / "CMakeLists.txt").is_file()
        ):
            selected = _configure_and_resolve_cmake_target(
                source_root=source_root,
                tmp_dir=tmp_dir,
                target=requested,
            )
        elif (
            requested
            and exc.code in {
                "target_resolution.target_not_found",
                "target_resolution.compile_database_empty",
            }
            and _has_make_project(source_root)
        ):
            selected = _capture_and_resolve_make_target(
                source_root=source_root,
                tmp_dir=tmp_dir,
                target=requested,
            )
        else:
            raise
    metadata_kind = selected.build_metadata_kind
    metadata_files = selected.build_metadata_files
    metadata_root = selected.build_metadata_root
    metadata_sha256 = selected.build_metadata_sha256
    if not metadata_kind and (
        (source_root / "CMakeLists.txt").is_file() or _has_make_project(source_root)
    ):
        metadata_kind = "source_tree"
        metadata_root = str(source_root)
        metadata_sha256 = _fingerprint_source_tree(
            source_root,
            excluded_roots=(tmp_dir,),
        )

    resolution = CompileTargetResolution(
        target=selected.target,
        selection_method=selected.selection_method,
        entries=selected.entries,
        source_files=selected.source_files,
        artifact=selected.artifact,
        compile_database_path=str(compile_database),
        compile_database_sha256=database_sha256,
        source_root=str(source_root),
        build_metadata_kind=metadata_kind,
        build_metadata_files=metadata_files,
        build_metadata_root=metadata_root,
        build_metadata_sha256=metadata_sha256,
    )
    write_resolution(
        resolution,
        normalized_path=normalized_path,
        manifest_path=manifest_path,
    )
    return resolution


def _load_cached_resolution(
    *,
    normalized_path: Path,
    manifest_path: Path,
    expected_evidence: Mapping[str, str],
) -> CompileTargetResolution | None:
    if not normalized_path.is_file() or not manifest_path.is_file():
        return None
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        entries = read_compile_database(normalized_path)
    except (OSError, ValueError, TypeError, json.JSONDecodeError, CompileTargetError):
        return None
    if not isinstance(manifest, dict) or manifest.get("status") != "pass":
        return None
    if any(str(manifest.get(key, "") or "") != value for key, value in expected_evidence.items()):
        return None
    source_files = tuple(str(value) for value in manifest.get("source_files", []) if str(value))
    entry_files = tuple(sorted({str(entry.get("file", "") or "") for entry in entries if entry.get("file")}))
    if tuple(sorted(source_files)) != entry_files:
        return None
    if int(manifest.get("compile_entry_count", -1)) != len(entries):
        return None
    metadata = manifest.get("build_metadata", {})
    if not isinstance(metadata, dict):
        return None
    metadata_kind = str(metadata.get("kind", "") or "")
    metadata_files = tuple(str(value) for value in metadata.get("files", []) if str(value))
    metadata_root = str(metadata.get("root", "") or "")
    metadata_sha256 = str(metadata.get("sha256", "") or "")
    if metadata_kind == "cmake_file_api":
        current_metadata_sha256 = _fingerprint_files(metadata_files)
    elif metadata_kind == "source_tree":
        if not metadata_root:
            return None
        current_metadata_sha256 = _fingerprint_source_tree(
            Path(metadata_root),
            excluded_roots=(normalized_path.parent,),
        )
    elif metadata_kind:
        return None
    else:
        current_metadata_sha256 = ""
        if str(manifest.get("selection_method", "") or "") in {
            "cmake_file_api",
            "make_bear_capture",
        }:
            return None
    if current_metadata_sha256 != metadata_sha256:
        return None
    return CompileTargetResolution(
        target=str(manifest.get("target", "") or ""),
        selection_method=str(manifest.get("selection_method", "") or ""),
        entries=tuple(entries),
        source_files=source_files,
        artifact=str(manifest.get("artifact", "") or ""),
        compile_database_path=str(manifest.get("compile_database_path", "") or ""),
        compile_database_sha256=str(manifest.get("compile_database_sha256", "") or ""),
        source_root=str(manifest.get("source_root", "") or ""),
        build_metadata_kind=metadata_kind,
        build_metadata_files=metadata_files,
        build_metadata_root=metadata_root,
        build_metadata_sha256=metadata_sha256,
    )


def _default_repo_root() -> Path:
    return Path(__file__).resolve().parents[4]


def _has_make_project(source_root: Path) -> bool:
    return any(
        (source_root / name).is_file()
        for name in ("GNUmakefile", "Makefile", "makefile")
    )


def _configure_and_resolve_cmake_target(
    *,
    source_root: Path,
    tmp_dir: Path,
    target: str,
) -> CompileTargetResolution:
    cmake = shutil.which("cmake")
    if not cmake:
        raise CompileTargetError(
            "target_resolution.cmake_unavailable",
            "CMake target resolution requires the `cmake` command",
            details={"target": target, "source_root": str(source_root)},
        )
    key = hashlib.sha256(f"{source_root}\0{target}".encode("utf-8")).hexdigest()[:16]
    build_dir = tmp_dir / "target_discovery" / f"cmake-{key}"
    query_dir = build_dir / ".cmake" / "api" / "v1" / "query"
    query_dir.mkdir(parents=True, exist_ok=True)
    (query_dir / "codemodel-v2").touch()
    (query_dir / "toolchains-v1").touch()
    (query_dir / "cmakeFiles-v1").touch()
    command = [
        cmake,
        "-S",
        str(source_root),
        "-B",
        str(build_dir),
        "-DCMAKE_EXPORT_COMPILE_COMMANDS=ON",
    ]
    try:
        completed = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=300,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CompileTargetError(
            "target_resolution.cmake_configure_failed",
            f"CMake configure could not complete: {type(exc).__name__}: {exc}",
            details={"target": target, "command": command},
        ) from exc
    if completed.returncode != 0:
        raise CompileTargetError(
            "target_resolution.cmake_configure_failed",
            f"CMake configure exited with status {completed.returncode}",
            details={
                "target": target,
                "command": command,
                "stdout": completed.stdout[-12000:],
                "stderr": completed.stderr[-12000:],
            },
        )
    reply_dir = build_dir / ".cmake" / "api" / "v1" / "reply"
    return resolve_cmake_file_api_target(reply_dir, target=target)


def _capture_and_resolve_make_target(
    *,
    source_root: Path,
    tmp_dir: Path,
    target: str,
) -> CompileTargetResolution:
    bear = shutil.which("bear")
    make = shutil.which("make")
    missing = [name for name, path in (("bear", bear), ("make", make)) if not path]
    if missing:
        raise CompileTargetError(
            "target_resolution.make_capture_tools_missing",
            "Make target resolution requires compiler capture tools",
            details={"target": target, "missing_commands": missing},
        )
    key = hashlib.sha256(f"{source_root}\0{target}".encode("utf-8")).hexdigest()[:16]
    discovery_root = tmp_dir / "target_discovery" / f"make-{key}"
    workspace = discovery_root / "workspace"
    if workspace.exists():
        shutil.rmtree(workspace)
    workspace.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source_root, workspace, symlinks=True)
    capture_path = discovery_root / "compile_commands.captured.json"
    command = [str(bear), "--output", str(capture_path), "--", str(make), "-B", target]
    try:
        completed = subprocess.run(
            command,
            cwd=str(workspace),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=300,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CompileTargetError(
            "target_resolution.make_capture_failed",
            f"Make target capture could not complete: {type(exc).__name__}: {exc}",
            details={"target": target, "command": command},
        ) from exc
    if completed.returncode != 0:
        raise CompileTargetError(
            "target_resolution.make_capture_failed",
            f"Make target `{target}` exited with status {completed.returncode}",
            details={
                "target": target,
                "command": command,
                "stdout": completed.stdout[-12000:],
                "stderr": completed.stderr[-12000:],
            },
        )
    try:
        captured = read_compile_database(capture_path)
    except (OSError, CompileTargetError, json.JSONDecodeError) as exc:
        raise CompileTargetError(
            "target_resolution.make_capture_invalid",
            f"Bear did not produce a valid compile database: {type(exc).__name__}: {exc}",
            details={"target": target, "capture_path": str(capture_path)},
        ) from exc
    remapped = [
        _remap_make_capture_entry(entry, workspace=workspace, source_root=source_root)
        for entry in captured
    ]
    resolved = resolve_compile_target(remapped, source_root=source_root)

    artifact_path = Path(target)
    if artifact_path.is_absolute():
        raise CompileTargetError(
            "target_resolution.make_target_not_single_artifact",
            "Make target must name one artifact inside the isolated workspace",
            details={"target": target, "workspace": str(workspace)},
        )
    artifact = (workspace / artifact_path).resolve(strict=False)
    try:
        artifact.relative_to(workspace.resolve(strict=False))
    except ValueError as exc:
        raise CompileTargetError(
            "target_resolution.make_target_not_single_artifact",
            "Make target resolves outside the isolated workspace",
            details={"target": target, "workspace": str(workspace)},
        ) from exc
    if not artifact.is_file():
        raise CompileTargetError(
            "target_resolution.make_target_not_single_artifact",
            f"Make target `{target}` did not produce a same-named artifact",
            details={
                "target": target,
                "workspace": str(workspace),
                "captured_source_files": list(resolved.source_files),
            },
        )
    metadata_root = str(source_root.resolve(strict=False))
    metadata_sha256 = _fingerprint_source_tree(
        source_root,
        excluded_roots=(tmp_dir,),
    )
    return CompileTargetResolution(
        target=target,
        selection_method="make_bear_capture",
        entries=resolved.entries,
        source_files=resolved.source_files,
        artifact=str(artifact),
        source_root=str(source_root),
        build_metadata_kind="source_tree",
        build_metadata_root=metadata_root,
        build_metadata_sha256=metadata_sha256,
    )


def _remap_make_capture_entry(
    entry: Mapping[str, Any],
    *,
    workspace: Path,
    source_root: Path,
) -> dict[str, Any]:
    result = dict(entry)
    directory = Path(str(result.get("directory", "") or workspace)).resolve(strict=False)
    raw_file = Path(str(result.get("file", "") or ""))
    captured_file = (raw_file if raw_file.is_absolute() else directory / raw_file).resolve(strict=False)
    result["file"] = str(_remap_workspace_path(captured_file, workspace, source_root))
    arguments = _entry_arguments(result)
    remapped_arguments: list[str] = []
    index = 0
    while index < len(arguments):
        token = arguments[index]
        if token in {"-I", "-isystem", "-iquote", "-include"} and index + 1 < len(arguments):
            remapped_arguments.extend(
                [token, _remap_workspace_token(arguments[index + 1], workspace, source_root)]
            )
            index += 2
            continue
        if token.startswith("-I") and len(token) > 2:
            remapped_arguments.append("-I" + _remap_workspace_token(token[2:], workspace, source_root))
        else:
            remapped_arguments.append(_remap_workspace_token(token, workspace, source_root))
        index += 1
    result["arguments"] = remapped_arguments
    result["command"] = shlex.join(remapped_arguments)
    return result


def _remap_workspace_token(token: str, workspace: Path, source_root: Path) -> str:
    path = Path(token)
    if not path.is_absolute():
        return token
    return str(_remap_workspace_path(path.resolve(strict=False), workspace, source_root))


def _remap_workspace_path(path: Path, workspace: Path, source_root: Path) -> Path:
    try:
        relative = path.relative_to(workspace.resolve(strict=False))
    except ValueError:
        return path
    original = (source_root / relative).resolve(strict=False)
    return original if original.exists() else path


def resolve_cmake_file_api_target(
    reply_dir: os.PathLike[str] | str,
    *,
    target: str,
) -> CompileTargetResolution:
    """Resolve one target from CMake's structured File API reply."""

    reply = Path(reply_dir).resolve(strict=False)
    index_files = sorted(reply.glob("index-*.json"), key=lambda path: (path.stat().st_mtime_ns, path.name))
    if not index_files and (reply / "index.json").is_file():
        index_files = [reply / "index.json"]
    if not index_files:
        raise CompileTargetError(
            "target_resolution.cmake_reply_missing",
            "CMake File API did not produce an index reply",
            details={"reply_dir": str(reply), "target": target},
        )
    index = _read_json_object(index_files[-1], "CMake File API index")
    reply_index = index.get("reply")
    if not isinstance(reply_index, dict):
        raise CompileTargetError(
            "target_resolution.cmake_reply_invalid",
            "CMake File API index has no reply object",
            details={"index": str(index_files[-1])},
        )
    codemodel_ref = reply_index.get("codemodel-v2")
    toolchains_ref = reply_index.get("toolchains-v1")
    cmake_files_ref = reply_index.get("cmakeFiles-v1")
    if not isinstance(codemodel_ref, dict) or not codemodel_ref.get("jsonFile"):
        raise CompileTargetError(
            "target_resolution.cmake_codemodel_missing",
            "CMake File API reply has no codemodel-v2 object",
            details={"index": str(index_files[-1])},
        )
    codemodel = _read_json_object(reply / str(codemodel_ref["jsonFile"]), "CMake codemodel")
    codemodel_paths = codemodel.get("paths", {})
    codemodel_source_root = Path(str(codemodel_paths.get("source", "") or ".")).resolve(strict=False)
    codemodel_build_root = Path(str(codemodel_paths.get("build", "") or ".")).resolve(strict=False)
    metadata_files: tuple[str, ...] = ()
    if isinstance(cmake_files_ref, dict) and cmake_files_ref.get("jsonFile"):
        cmake_files = _read_json_object(
            reply / str(cmake_files_ref["jsonFile"]),
            "CMake configuration inputs",
        )
        metadata_files = _cmake_input_files(
            cmake_files,
            default_source_root=codemodel_source_root,
            default_build_root=codemodel_build_root,
        )
    compiler = "cc"
    if isinstance(toolchains_ref, dict) and toolchains_ref.get("jsonFile"):
        toolchains = _read_json_object(reply / str(toolchains_ref["jsonFile"]), "CMake toolchains")
        for toolchain in toolchains.get("toolchains", []):
            if not isinstance(toolchain, dict) or toolchain.get("language") != "C":
                continue
            compiler_info = toolchain.get("compiler")
            if isinstance(compiler_info, dict) and compiler_info.get("path"):
                compiler = str(compiler_info["path"])
                break

    target_refs: list[dict[str, Any]] = []
    for configuration in codemodel.get("configurations", []):
        if not isinstance(configuration, dict):
            continue
        for ref in configuration.get("targets", []):
            if isinstance(ref, dict) and ref.get("id") and ref.get("jsonFile"):
                target_refs.append(ref)
    matching = [ref for ref in target_refs if str(ref.get("name", "")) == target]
    unique_matching_files = sorted({str(ref["jsonFile"]) for ref in matching})
    if not matching:
        raise CompileTargetError(
            "target_resolution.target_not_found",
            f"configured CMake target `{target}` does not exist",
            details={
                "target": target,
                "available_targets": sorted({str(ref.get("name", "")) for ref in target_refs}),
            },
        )
    if len(unique_matching_files) != 1:
        raise CompileTargetError(
            "target_resolution.cmake_configuration_ambiguous",
            f"CMake target `{target}` resolves differently in multiple configurations",
            details={"target": target, "target_files": unique_matching_files},
        )

    targets_by_id: dict[str, dict[str, Any]] = {}
    for ref in target_refs:
        target_id = str(ref["id"])
        if target_id in targets_by_id:
            continue
        targets_by_id[target_id] = _read_json_object(
            reply / str(ref["jsonFile"]),
            f"CMake target {ref.get('name', target_id)}",
        )
    selected_ref = matching[0]
    selected_id = str(selected_ref["id"])
    selected_target = targets_by_id[selected_id]
    target_type = str(selected_target.get("type", "") or "")
    if target_type not in {
        "EXECUTABLE",
        "STATIC_LIBRARY",
        "SHARED_LIBRARY",
        "MODULE_LIBRARY",
        "OBJECT_LIBRARY",
    }:
        raise CompileTargetError(
            "target_resolution.cmake_target_not_build_artifact",
            f"CMake target `{target}` is not one compilable artifact",
            details={"target": target, "type": target_type},
        )

    artifacts = selected_target.get("artifacts", [])
    if target_type != "OBJECT_LIBRARY" and len(artifacts) != 1:
        raise CompileTargetError(
            "target_resolution.cmake_artifact_ambiguous",
            f"CMake target `{target}` does not expose exactly one artifact",
            details={"target": target, "type": target_type, "artifacts": artifacts},
        )
    artifact = ""
    if artifacts:
        artifact_path = Path(str(artifacts[0].get("path", "") or ""))
        _, build_root = _cmake_target_roots(
            selected_target,
            codemodel_source_root=codemodel_source_root,
            codemodel_build_root=codemodel_build_root,
        )
        artifact = str((artifact_path if artifact_path.is_absolute() else build_root / artifact_path).resolve(strict=False))

    closure_ids: list[str] = []
    visited: set[str] = set()

    def visit(target_id: str) -> None:
        if target_id in visited:
            return
        visited.add(target_id)
        item = targets_by_id.get(target_id)
        if item is None:
            return
        for dependency in item.get("dependencies", []):
            if isinstance(dependency, dict) and dependency.get("id"):
                visit(str(dependency["id"]))
        closure_ids.append(target_id)

    visit(selected_id)
    entries: list[dict[str, Any]] = []
    for target_id in closure_ids:
        entries.extend(
            _cmake_target_compile_entries(
                targets_by_id[target_id],
                compiler=compiler,
                codemodel_source_root=codemodel_source_root,
                codemodel_build_root=codemodel_build_root,
            )
        )
    if not entries:
        raise CompileTargetError(
            "target_resolution.cmake_target_has_no_c_sources",
            f"CMake target `{target}` and its dependencies contain no C translation units",
            details={"target": target, "dependency_target_ids": closure_ids},
        )
    deduped, conflicts = _deduplicate_by_source(entries)
    if conflicts:
        raise CompileTargetError(
            "target_resolution.selected_target_conflict",
            f"CMake target `{target}` compiles the same source with incompatible environments",
            details={"target": target, "conflict_count": len(conflicts), "conflicts": conflicts},
        )
    source_files = tuple(sorted({str(entry["file"]) for entry in deduped}))
    return CompileTargetResolution(
        target=target,
        selection_method="cmake_file_api",
        entries=tuple(deduped),
        source_files=source_files,
        artifact=artifact,
        source_root=str(
            _cmake_target_roots(
                selected_target,
                codemodel_source_root=codemodel_source_root,
                codemodel_build_root=codemodel_build_root,
            )[0]
        ),
        build_metadata_kind="cmake_file_api" if metadata_files else "",
        build_metadata_files=metadata_files,
        build_metadata_sha256=_fingerprint_files(metadata_files) if metadata_files else "",
    )


def _cmake_input_files(
    cmake_files: Mapping[str, Any],
    *,
    default_source_root: Path,
    default_build_root: Path,
) -> tuple[str, ...]:
    paths = cmake_files.get("paths", {})
    if not isinstance(paths, dict):
        paths = {}
    source_root = Path(str(paths.get("source", "") or default_source_root))
    build_root = Path(str(paths.get("build", "") or default_build_root))
    if not source_root.is_absolute():
        source_root = default_source_root / source_root
    if not build_root.is_absolute():
        build_root = default_build_root / build_root

    inputs: set[str] = set()
    for item in cmake_files.get("inputs", []):
        if not isinstance(item, dict) or not item.get("path"):
            continue
        path = Path(str(item["path"]))
        base = build_root if item.get("isGenerated") else source_root
        resolved = (path if path.is_absolute() else base / path).resolve(strict=False)
        if resolved.is_file():
            inputs.add(str(resolved))
    return tuple(sorted(inputs))


def _fingerprint_files(paths: Iterable[os.PathLike[str] | str]) -> str:
    digest = hashlib.sha256()
    for raw_path in sorted({str(Path(path).resolve(strict=False)) for path in paths}):
        path = Path(raw_path)
        digest.update(raw_path.encode("utf-8", errors="surrogateescape"))
        digest.update(b"\0")
        try:
            digest.update(path.read_bytes())
        except OSError as exc:
            digest.update(f"<unreadable:{type(exc).__name__}:{exc}>".encode("utf-8"))
        digest.update(b"\0")
    return f"sha256:{digest.hexdigest()}"


def _fingerprint_source_tree(
    source_root: Path,
    *,
    excluded_roots: Sequence[Path] = (),
) -> str:
    root = source_root.resolve(strict=False)
    excluded = tuple(path.resolve(strict=False) for path in excluded_roots)
    files: list[str] = []
    for path in root.rglob("*"):
        resolved = path.resolve(strict=False)
        if any(_path_is_within(resolved, excluded_root) for excluded_root in excluded):
            continue
        try:
            relative_parts = path.relative_to(root).parts
        except ValueError:
            continue
        if any(part in {".git", ".hg", ".svn"} for part in relative_parts):
            continue
        if resolved.is_file():
            files.append(str(resolved))
    return _fingerprint_files(files)


def _path_is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _cmake_target_compile_entries(
    target: Mapping[str, Any],
    *,
    compiler: str,
    codemodel_source_root: Path,
    codemodel_build_root: Path,
) -> list[dict[str, Any]]:
    groups = target.get("compileGroups", [])
    source_base, build_base = _cmake_target_roots(
        target,
        codemodel_source_root=codemodel_source_root,
        codemodel_build_root=codemodel_build_root,
    )
    entries = []
    for source in target.get("sources", []):
        if not isinstance(source, dict) or "compileGroupIndex" not in source:
            continue
        try:
            group = groups[int(source["compileGroupIndex"])]
        except (IndexError, TypeError, ValueError):
            continue
        if not isinstance(group, dict) or group.get("language") != "C":
            continue
        raw_path = Path(str(source.get("path", "") or ""))
        base = build_base if source.get("isGenerated") else source_base
        source_path = (raw_path if raw_path.is_absolute() else base / raw_path).resolve(strict=False)
        if source_path.suffix.lower() != ".c":
            continue
        arguments = [compiler]
        for fragment in group.get("compileCommandFragments", []):
            if isinstance(fragment, dict) and fragment.get("fragment"):
                arguments.extend(shlex.split(str(fragment["fragment"])))
        for define in group.get("defines", []):
            if isinstance(define, dict) and define.get("define"):
                arguments.append(f"-D{define['define']}")
        for include in group.get("includes", []):
            if not isinstance(include, dict) or not include.get("path"):
                continue
            arguments.extend(["-isystem" if include.get("isSystem") else "-I", str(include["path"])])
        arguments.extend(["-c", str(source_path)])
        entries.append(
            {
                "directory": str(build_base.resolve(strict=False)),
                "file": str(source_path),
                "arguments": arguments,
                "command": shlex.join(arguments),
                "output": "",
            }
        )
    return entries


def _cmake_target_roots(
    target: Mapping[str, Any],
    *,
    codemodel_source_root: Path,
    codemodel_build_root: Path,
) -> tuple[Path, Path]:
    paths = target.get("paths", {})
    source = Path(str(paths.get("source", "") or "."))
    build = Path(str(paths.get("build", "") or "."))
    if not source.is_absolute():
        source = codemodel_source_root / source
    if not build.is_absolute():
        build = codemodel_build_root / build
    return source.resolve(strict=False), build.resolve(strict=False)


def _read_json_object(path: Path, label: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CompileTargetError(
            "target_resolution.cmake_reply_invalid",
            f"cannot read {label}: {type(exc).__name__}: {exc}",
            details={"path": str(path)},
        ) from exc
    if not isinstance(value, dict):
        raise CompileTargetError(
            "target_resolution.cmake_reply_invalid",
            f"{label} must be a JSON object",
            details={"path": str(path)},
        )
    return value


def _normalize_entry(entry: Mapping[str, Any], source_root: Path) -> dict[str, Any]:
    result = dict(entry)
    directory_raw = str(result.get("directory", "") or "")
    directory = Path(directory_raw).expanduser() if directory_raw else source_root
    if not directory.is_absolute():
        directory = source_root / directory
    directory = directory.resolve(strict=False)

    file_raw = str(result.get("file", "") or "")
    file_path = Path(file_raw).expanduser()
    if file_raw and not file_path.is_absolute():
        file_path = directory / file_path
    file_path = file_path.resolve(strict=False) if file_raw else Path()

    result["directory"] = str(directory)
    result["file"] = str(file_path) if file_raw else ""
    arguments = _entry_arguments(result)
    if arguments:
        result["arguments"] = arguments
        result["command"] = shlex.join(arguments)
    result["output"] = str(result.get("output", "") or "")
    return result


def _entry_arguments(entry: Mapping[str, Any]) -> list[str]:
    arguments = entry.get("arguments")
    if isinstance(arguments, list):
        return [str(value) for value in arguments]
    command = str(entry.get("command", "") or "")
    if not command:
        return []
    try:
        return shlex.split(command)
    except ValueError:
        return command.split()


def _is_c_translation_unit(entry: Mapping[str, Any]) -> bool:
    tokens = _entry_arguments(entry)
    explicit_language = ""
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "-x" and index + 1 < len(tokens):
            explicit_language = tokens[index + 1].strip().lower()
            index += 2
            continue
        if token.startswith("-x") and len(token) > 2:
            explicit_language = token[2:].strip().lower()
        index += 1
    if explicit_language and explicit_language != "none":
        return explicit_language in {
            "c",
            "c-cpp-output",
            "c-header",
        }
    suffix = Path(str(entry.get("file", "") or "")).suffix
    return suffix in {".c", ".i"}


def _output_matches(entry: Mapping[str, Any], requested: str) -> bool:
    output = str(entry.get("output", "") or "")
    if output == requested:
        return True
    if not output:
        return False
    directory = Path(str(entry.get("directory", "") or "."))
    output_path = Path(output)
    if not output_path.is_absolute():
        output_path = directory / output_path
    requested_path = Path(requested)
    if not requested_path.is_absolute():
        requested_path = directory / requested_path
    return output_path.resolve(strict=False) == requested_path.resolve(strict=False)


def _canonical_output(entry: Mapping[str, Any]) -> str:
    output = str(entry.get("output", "") or "")
    if not output:
        return ""
    path = Path(output)
    if not path.is_absolute():
        path = Path(str(entry.get("directory", "") or ".")) / path
    return str(path.resolve(strict=False))


def _deduplicate_by_source(
    entries: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    for entry in entries:
        grouped.setdefault(str(entry.get("file", "") or ""), []).append(entry)

    deduped: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    for source in sorted(grouped):
        candidates = grouped[source]
        by_environment: dict[str, list[Mapping[str, Any]]] = {}
        for candidate in candidates:
            key = json.dumps(_semantic_environment(candidate), sort_keys=True, ensure_ascii=True)
            by_environment.setdefault(key, []).append(candidate)
        if len(by_environment) > 1:
            conflicts.append(
                {
                    "file": source,
                    "variants": [
                        {
                            "output": str(candidate.get("output", "") or ""),
                            "directory": str(candidate.get("directory", "") or ""),
                            **_semantic_environment(candidate),
                        }
                        for candidate in candidates
                    ],
                }
            )
            continue
        deduped.append(dict(candidates[0]))
    return deduped, conflicts


def _semantic_environment(entry: Mapping[str, Any]) -> dict[str, Any]:
    tokens = _entry_arguments(entry)
    source = str(entry.get("file", "") or "")
    directory = Path(str(entry.get("directory", "") or "."))
    retained: list[str] = []
    defines: list[str] = []
    undefines: list[str] = []
    includes: list[str] = []
    standards: list[str] = []

    index = 1 if tokens else 0
    while index < len(tokens):
        token = tokens[index]
        if token in {"-o", "-MF", "-MT", "-MQ"} and index + 1 < len(tokens):
            index += 2
            continue
        if token in {"-c", "-MMD", "-MD", "-MP"}:
            index += 1
            continue
        if _token_is_source(token, source, directory):
            index += 1
            continue

        retained.append(token)
        if token in {"-D", "-U", "-I", "-isystem", "-iquote", "-include"} and index + 1 < len(tokens):
            value = tokens[index + 1]
            retained.append(value)
            if token == "-D":
                defines.append(value)
            elif token == "-U":
                undefines.append(value)
            else:
                includes.append(f"{token}{value}")
            index += 2
            continue
        if token.startswith("-D") and len(token) > 2:
            defines.append(token[2:])
        elif token.startswith("-U") and len(token) > 2:
            undefines.append(token[2:])
        elif token.startswith(("-I", "-isystem", "-iquote")):
            includes.append(token)
        elif token.startswith("-std="):
            standards.append(token[5:])
        index += 1

    return {
        "arguments": retained,
        "defines": defines,
        "undefines": undefines,
        "includes": includes,
        "standards": standards,
    }


def _token_is_source(token: str, source: str, directory: Path) -> bool:
    if not source or token.startswith("-"):
        return False
    candidate = Path(token)
    if not candidate.is_absolute():
        candidate = directory / candidate
    return candidate.resolve(strict=False) == Path(source).resolve(strict=False)
