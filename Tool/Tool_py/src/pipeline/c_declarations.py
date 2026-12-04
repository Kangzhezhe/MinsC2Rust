"""Extract complete non-function C declarations and their AST dependencies."""

from __future__ import annotations

from dataclasses import dataclass
import glob
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any, Iterable

from clang.cindex import Config, Cursor, CursorKind, Diagnostic, Index


class DeclarationExtractionError(RuntimeError):
    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = dict(details or {})


@dataclass
class _DeclarationGroup:
    start: int
    end: int
    cursors: list[Cursor]


def ensure_libclang_available() -> None:
    _configure_libclang()


def extract_declaration_sidecar(
    source_path: os.PathLike[str] | str,
    *,
    owner: str,
    output_path: os.PathLike[str] | str | None = None,
    clang_args: Iterable[str] = (),
    strict: bool = True,
) -> dict[str, Any]:
    """Return complete top-level declaration items for one translation unit."""

    source = Path(source_path).resolve(strict=False)
    if not source.is_file():
        raise DeclarationExtractionError(
            "declaration_extraction.source_missing",
            "declaration source file does not exist",
            details={"source": str(source), "owner": owner},
        )
    _configure_libclang()
    args = [str(value) for value in clang_args]
    if "-x" not in args:
        args[0:0] = ["-x", "c"]
    if not any(value == "-ferror-limit" or value.startswith("-ferror-limit=") for value in args):
        args.append("-ferror-limit=0")
    if not any(value == "-resource-dir" or value.startswith("-resource-dir=") for value in args):
        resource_dir = _clang_resource_dir()
        if resource_dir:
            args.append(f"-resource-dir={resource_dir}")
    try:
        translation_unit = Index.create().parse(str(source), args=args)
    except Exception as exc:
        raise DeclarationExtractionError(
            "declaration_extraction.clang_parse_failed",
            f"libclang could not parse the translation unit: {type(exc).__name__}: {exc}",
            details={"source": str(source), "owner": owner, "clang_args": args},
        ) from exc

    source_bytes = source.read_bytes()
    top_level = [
        cursor
        for cursor in _safe_children(translation_unit.cursor)
        if _cursor_belongs_to_file(cursor, source)
    ]
    function_definitions = [
        cursor
        for cursor in top_level
        if cursor.kind == CursorKind.FUNCTION_DECL and cursor.is_definition()
    ]
    error_diagnostics = [
        item
        for item in translation_unit.diagnostics
        if int(item.severity) >= int(Diagnostic.Error)
    ]
    diagnostics = [
        _diagnostic_payload(item, source=source, function_definitions=function_definitions)
        for item in error_diagnostics
    ]
    blocking_diagnostics = [item for item in diagnostics if item["blocking"]]
    if strict and blocking_diagnostics:
        raise DeclarationExtractionError(
            "declaration_extraction.clang_diagnostics",
            "Clang reported errors that may invalidate top-level declaration boundaries",
            details={
                "source": str(source),
                "owner": owner,
                "clang_args": args,
                "diagnostics": diagnostics,
                "blocking_diagnostics": blocking_diagnostics,
            },
        )

    declaration_cursors = [cursor for cursor in top_level if _is_non_function_declaration(cursor)]
    groups = _group_overlapping_declarations(declaration_cursors)
    tokens = list(translation_unit.get_tokens(extent=translation_unit.cursor.extent))
    _extend_groups_to_terminators(groups, tokens)

    declarations: list[dict[str, Any]] = []
    skipped_declarations: list[dict[str, Any]] = []
    accepted_groups: list[_DeclarationGroup] = []
    cursor_usr_to_id: dict[str, str] = {}
    group_cursor_usrs: list[set[str]] = []
    for index, group in enumerate(groups):
        code = source_bytes[group.start : group.end].decode("utf-8", errors="replace").strip()
        overlapping_diagnostics = [
            diagnostics[diagnostic_index]
            for diagnostic_index, diagnostic in enumerate(error_diagnostics)
            if diagnostics[diagnostic_index]["blocking"]
            and _location_within_declaration_group(
                diagnostic.location,
                source=source,
                group=group,
            )
        ]
        if not strict and overlapping_diagnostics:
            skipped_declarations.append(
                {
                    "start_offset": group.start,
                    "end_offset": group.end,
                    "preview": code[-500:],
                    "diagnostics": overlapping_diagnostics,
                }
            )
            continue
        if not code.endswith(";"):
            if not strict:
                skipped_declarations.append(
                    {
                        "start_offset": group.start,
                        "end_offset": group.end,
                        "preview": code[-500:],
                        "diagnostics": [],
                    }
                )
                continue
            raise DeclarationExtractionError(
                "declaration_extraction.incomplete_item",
                "Clang declaration range could not be extended to a complete top-level item",
                details={
                    "source": str(source),
                    "owner": owner,
                    "start_offset": group.start,
                    "end_offset": group.end,
                    "preview": code[-500:],
                },
            )
        names = _ordered_unique(cursor.spelling for cursor in group.cursors if cursor.spelling)
        kinds = _ordered_unique(str(cursor.kind).split(".")[-1] for cursor in group.cursors)
        digest = hashlib.sha256(code.encode("utf-8", errors="replace")).hexdigest()[:20]
        declaration_id = f"{owner}::decl:{index:04d}:{digest}"
        usrs = {usr for usr in (_safe_usr(cursor) for cursor in group.cursors) if usr}
        accepted_groups.append(group)
        group_cursor_usrs.append(usrs)
        for usr in usrs:
            cursor_usr_to_id[usr] = declaration_id
        declarations.append(
            {
                "id": declaration_id,
                "owner": owner,
                "names": names,
                "kinds": kinds,
                "source": str(source),
                "start_offset": group.start,
                "end_offset": group.end,
                "start_line": min(int(cursor.extent.start.line) for cursor in group.cursors),
                "end_line": max(int(cursor.extent.end.line) for cursor in group.cursors),
                "code": code,
                "dependencies": [],
            }
        )

    declaration_order = {item["id"]: index for index, item in enumerate(declarations)}
    definition_usr_to_id: dict[str, str] = {}
    for group, item in zip(accepted_groups, declarations):
        for cursor in group.cursors:
            if not cursor.is_definition():
                continue
            usr = _safe_usr(cursor)
            if usr:
                definition_usr_to_id[usr] = item["id"]

    for group, item, own_usrs in zip(accepted_groups, declarations, group_cursor_usrs):
        references: set[str] = set()
        completion_ids: set[str] = set()
        for cursor in group.cursors:
            references.update(_referenced_usrs(cursor))
            definition = _safe_definition(cursor)
            definition_usr = _safe_usr(definition) if definition is not None else ""
            definition_id = definition_usr_to_id.get(definition_usr, "")
            if definition_id and definition_id != item["id"]:
                completion_ids.add(definition_id)
        dependency_ids = {
            cursor_usr_to_id[usr]
            for usr in references
            if usr in cursor_usr_to_id and usr not in own_usrs
        }
        dependency_ids.update(completion_ids)
        item["dependencies"] = sorted(dependency_ids, key=declaration_order.__getitem__)

    function_dependencies: dict[str, list[str]] = {}
    for function in top_level:
        if function.kind != CursorKind.FUNCTION_DECL or not function.is_definition():
            continue
        dependency_ids = {
            cursor_usr_to_id[usr]
            for usr in _referenced_usrs(function)
            if usr in cursor_usr_to_id
        }
        function_dependencies[function.spelling] = sorted(
            dependency_ids,
            key=declaration_order.__getitem__,
        )

    payload = {
        "schema_version": 1,
        "status": "partial" if blocking_diagnostics or skipped_declarations else "pass",
        "owner": owner,
        "translation_unit": str(source),
        "diagnostics": diagnostics,
        "blocking_diagnostics": blocking_diagnostics,
        "skipped_declarations": skipped_declarations,
        "declarations": declarations,
        "function_dependencies": function_dependencies,
    }
    if output_path is not None:
        destination = Path(output_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return payload


def _diagnostic_payload(
    diagnostic: Any,
    *,
    source: Path,
    function_definitions: list[Cursor],
) -> dict[str, Any]:
    severity = int(diagnostic.severity)
    in_function_body = _location_within_function_definition(
        diagnostic.location,
        source=source,
        function_definitions=function_definitions,
    )
    return {
        "severity": severity,
        "spelling": str(diagnostic.spelling),
        "location": str(diagnostic.location),
        "in_function_definition": in_function_body,
        "blocking": severity >= int(Diagnostic.Fatal) or not in_function_body,
    }


def _location_within_function_definition(
    location: Any,
    *,
    source: Path,
    function_definitions: list[Cursor],
) -> bool:
    try:
        location_file = location.file
    except (AttributeError, ValueError):
        return False
    if location_file is None:
        return False
    if Path(location_file.name).resolve(strict=False) != source:
        return False
    try:
        offset = int(location.offset)
        line = int(location.line)
    except (AttributeError, TypeError, ValueError):
        return False
    for function in function_definitions:
        start = function.extent.start
        end = function.extent.end
        if offset and int(start.offset) <= offset <= int(end.offset):
            return True
        if int(start.line) <= line <= int(end.line):
            return True
    return False


def _location_within_declaration_group(
    location: Any,
    *,
    source: Path,
    group: _DeclarationGroup,
) -> bool:
    try:
        location_file = location.file
        offset = int(location.offset)
    except (AttributeError, TypeError, ValueError):
        return False
    if location_file is None:
        return False
    if Path(location_file.name).resolve(strict=False) != source:
        return False
    return bool(offset and group.start <= offset <= group.end)


def _configure_libclang() -> None:
    if Config.loaded:
        return
    candidates: list[str] = []
    configured = str(Config.library_file or "")
    if configured:
        candidates.append(configured)
    env_value = os.environ.get("LIBCLANG_PATH", "").strip()
    if env_value:
        env_path = Path(env_value)
        if env_path.is_dir():
            candidates.extend(glob.glob(str(env_path / "libclang.so*")))
        else:
            candidates.append(str(env_path))
    for pattern in (
        "/usr/lib/libclang.so*",
        "/usr/lib/llvm-*/lib/libclang.so*",
        "/usr/local/lib/libclang.so*",
    ):
        candidates.extend(glob.glob(pattern))
    candidates = sorted(set(candidates), reverse=True)
    errors = []
    for candidate in candidates:
        if not Path(candidate).is_file():
            continue
        try:
            Config.set_library_file(candidate)
            Index.create()
            return
        except Exception as exc:
            errors.append(f"{candidate}: {type(exc).__name__}: {exc}")
    raise DeclarationExtractionError(
        "declaration_extraction.libclang_unavailable",
        "no compatible libclang shared library could be loaded",
        details={"candidates": candidates, "errors": errors},
    )


def _clang_resource_dir() -> str:
    clang = shutil.which("clang")
    if not clang:
        return ""
    try:
        completed = subprocess.run(
            [clang, "-print-resource-dir"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if completed.returncode != 0:
        return ""
    candidate = completed.stdout.strip()
    return candidate if candidate and Path(candidate).is_dir() else ""


def _is_non_function_declaration(cursor: Cursor) -> bool:
    names = {
        "STRUCT_DECL",
        "UNION_DECL",
        "ENUM_DECL",
        "TYPEDEF_DECL",
        "TYPE_ALIAS_DECL",
        "VAR_DECL",
        "STATIC_ASSERT",
    }
    return str(cursor.kind).split(".")[-1] in names


def _group_overlapping_declarations(cursors: list[Cursor]) -> list[_DeclarationGroup]:
    ordered = sorted(
        cursors,
        key=lambda cursor: (int(cursor.extent.start.offset), int(cursor.extent.end.offset)),
    )
    groups: list[_DeclarationGroup] = []
    for cursor in ordered:
        start = int(cursor.extent.start.offset)
        end = int(cursor.extent.end.offset)
        if groups and start < groups[-1].end:
            groups[-1].end = max(groups[-1].end, end)
            groups[-1].cursors.append(cursor)
        else:
            groups.append(_DeclarationGroup(start=start, end=end, cursors=[cursor]))
    return groups


def _extend_groups_to_terminators(groups: list[_DeclarationGroup], tokens: list[Any]) -> None:
    for index, group in enumerate(groups):
        next_start = groups[index + 1].start if index + 1 < len(groups) else None
        for token in tokens:
            token_start = int(token.extent.start.offset)
            token_end = int(token.extent.end.offset)
            if token_end < group.end:
                continue
            if next_start is not None and token_start >= next_start:
                break
            if token.spelling == ";":
                group.end = token_end
                break


def _referenced_usrs(cursor: Cursor) -> set[str]:
    result: set[str] = set()
    stack = _safe_children(cursor)
    while stack:
        current = stack.pop()
        try:
            referenced = current.referenced
        except (AttributeError, ValueError):
            referenced = None
        if referenced is not None:
            usr = _safe_usr(referenced)
            if usr:
                result.add(usr)
        stack.extend(_safe_children(current))
    return result


def _cursor_belongs_to_file(cursor: Cursor, source: Path) -> bool:
    try:
        location_file = cursor.location.file
    except (AttributeError, ValueError):
        return False
    if location_file is None:
        return False
    return Path(location_file.name).resolve(strict=False) == source


def _safe_children(cursor: Cursor) -> list[Cursor]:
    try:
        return list(cursor.get_children())
    except ValueError:
        return []


def _safe_usr(cursor: Cursor) -> str:
    try:
        return str(cursor.get_usr() or "")
    except (AttributeError, ValueError):
        return ""


def _safe_definition(cursor: Cursor) -> Cursor | None:
    try:
        return cursor.get_definition()
    except (AttributeError, ValueError):
        return None


def _ordered_unique(values: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(value for value in values if value))
