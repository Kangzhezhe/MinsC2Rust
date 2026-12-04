#!/usr/bin/env python3

import argparse
import importlib.util
import json
import os
import re
import shlex
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

from parse_config import _resolve_env_reference, get_project_kind, read_config
from src.pipeline.compile_targets import CompileTargetError, prepare_compile_target


REPORT_JSON = "preflight_report.json"
REPORT_MD = "preflight_report.md"

REQUIRED_PATH_KEYS = (
    "func_result_dir",
    "tmp_dir",
    "output_dir",
    "output_project_name",
    "compile_commands_path",
)

FATAL_TOOLS = ("clang", "cargo", "rustc")
WARNING_TOOLS = ("cmake", "ctags")
FATAL_MODULES = ("clang.cindex",)
WARNING_MODULES = ()

IGNORED_SOURCE_DIR_PARTS = {".git", "build", "Output", "output", "__pycache__"}

COMPLEX_FEATURE_PATTERNS = {
    "conditional_compilation": re.compile(r"^\s*#\s*(if|ifdef|ifndef)\b"),
    "function_like_macro": re.compile(r"^\s*#\s*define\s+[A-Za-z_]\w*\s*\("),
    "variadic": re.compile(r"\bva_list\b|\.\.\."),
    "setjmp_longjmp": re.compile(r"\b(setjmp|longjmp)\s*\("),
    "threads": re.compile(r"\bpthread_[A-Za-z_]\w*\b"),
    "signals": re.compile(r"\b(signal|sigaction)\s*\("),
    "inline_asm": re.compile(r"\b(__asm__|asm)\s*(volatile)?\s*\("),
    "compiler_attribute": re.compile(r"\b(__attribute__|__declspec)\s*\("),
    "external_io": re.compile(r"\b(fopen|open|read|write|socket|connect|fork)\s*\("),
}

TEST_FUNCTION_RE = re.compile(
    r"(?m)^\s*(?:static\s+)?(?:void|int|bool|char\s*\*|size_t|[A-Za-z_]\w*(?:\s*\*)?)\s+"
    r"(test[_A-Za-z0-9]*)\s*\("
)
MAIN_FUNCTION_RE = re.compile(r"(?m)^\s*(?:int|void)\s+(?:[A-Za-z_]\w*\s+)*main\s*\(")


def discover_config_paths(config_root: os.PathLike[str] | str, include_examples: bool = False) -> list[Path]:
    root = Path(config_root)
    paths = []
    for path in sorted(root.rglob("*.ini")):
        if not include_examples and "example" in path.name:
            continue
        paths.append(path)
    return paths


def run_preflight(
    config_path: os.PathLike[str] | str,
    *,
    repo_root: os.PathLike[str] | str | None = None,
    write_report: bool = True,
    command_resolver: Callable[[str], str | None] | None = None,
    module_checker: Callable[[str], bool] | None = None,
) -> dict[str, object]:
    repo_root_path = Path(repo_root).resolve() if repo_root is not None else _default_repo_root()
    command_resolver = command_resolver or shutil.which
    module_checker = module_checker or _module_available
    config_path = Path(config_path).resolve()

    checks: list[dict[str, object]] = []

    def add_check(
        check_id: str,
        severity: str,
        ok: bool,
        message: str,
        *,
        details: dict[str, object] | None = None,
        recommendation: str | None = None,
    ) -> None:
        item: dict[str, object] = {
            "id": check_id,
            "severity": severity,
            "status": "pass" if ok else "fail",
            "message": message,
        }
        if details:
            item["details"] = details
        if recommendation:
            item["recommendation"] = recommendation
        checks.append(item)

    cfg = read_config(str(config_path))
    paths = dict(cfg.items("Paths")) if cfg.has_section("Paths") else {}
    project_kind = get_project_kind(cfg)
    project_kind_valid = project_kind in {"library", "executable"}

    add_check("config.readable", "fatal", True, "config parsed successfully")
    add_check("config.paths_section", "fatal", cfg.has_section("Paths"), "config has [Paths] section")
    add_check("config.params_section", "warning", cfg.has_section("Params"), "config has [Params] section")
    add_check("config.settings_section", "warning", cfg.has_section("Settings"), "config has [Settings] section")
    add_check(
        "project.kind.valid",
        "fatal",
        project_kind_valid,
        "Project.kind is supported",
        details={"kind": project_kind},
        recommendation="Use Project.kind=library or Project.kind=executable.",
    )

    for key in REQUIRED_PATH_KEYS:
        value = paths.get(key, "").strip()
        add_check(
            f"paths.{key}.configured",
            "fatal" if key not in {"func_result_dir"} else "warning",
            bool(value),
            f"Paths.{key} is configured",
        )

    src_dir_raw = paths.get("src_dir", "").strip()
    src_dir = Path(src_dir_raw).resolve() if src_dir_raw else None
    test_dir_raw = paths.get("test_dir", "").strip()
    test_dir = Path(test_dir_raw).resolve() if test_dir_raw else None
    output_dir = Path(paths.get("output_dir", "")).resolve() if paths.get("output_dir") else None
    tmp_dir = Path(paths.get("tmp_dir", "")).resolve() if paths.get("tmp_dir") else None
    func_result_dir = Path(paths.get("func_result_dir", "")).resolve() if paths.get("func_result_dir") else None
    compile_commands_path = (
        Path(paths.get("compile_commands_path", "")).resolve() if paths.get("compile_commands_path") else None
    )

    compile_commands = _read_compile_commands(compile_commands_path, repo_root_path)
    compile_command_entries = compile_commands.get("entries", [])
    compile_command_error = compile_commands.get("error")
    target_resolution = None
    target_resolution_error: CompileTargetError | None = None
    if compile_command_error is None:
        try:
            target_resolution = prepare_compile_target(cfg, repo_root=repo_root_path)
            compile_command_entries = _compile_entries_for_preflight(
                target_resolution.entries,
                repo_root_path,
            )
        except CompileTargetError as exc:
            target_resolution_error = exc

    add_check(
        "paths.func_result_dir.exists",
        "warning",
        bool(func_result_dir and func_result_dir.is_dir()),
        "function-result helper directory exists",
        details={"path": _stringify(func_result_dir)},
        recommendation="Ensure Tool/func_result is present in the working tree.",
    )
    add_check(
        "paths.output_dir.configured",
        "fatal",
        output_dir is not None,
        "output directory is configured",
        details={"path": _stringify(output_dir)},
    )
    add_check(
        "paths.tmp_dir.configured",
        "fatal",
        tmp_dir is not None,
        "temporary directory is configured",
        details={"path": _stringify(tmp_dir)},
    )

    excluded_files = _parse_csv(cfg.get("ExcludeFiles", "files", fallback="")) if cfg.has_section("ExcludeFiles") else []
    if src_dir_raw:
        add_check("paths.src_dir.configured", "fatal", True, "Paths.src_dir is configured")
        add_check(
            "paths.src_dir.exists",
            "fatal",
            bool(src_dir and src_dir.is_dir()),
            "source directory exists",
            details={"path": _stringify(src_dir)},
            recommendation="Fix Paths.src_dir before running makejson.py.",
        )
        source_c_files = (
            _selected_files_under(target_resolution.source_files, src_dir, suffix=".c", exclude_root=test_dir)
            if target_resolution is not None
            else (_list_files(src_dir, ".c") if src_dir and src_dir.is_dir() else [])
        )
        source_h_files = _list_files(src_dir, ".h") if src_dir and src_dir.is_dir() else []
        add_check(
            "sources.c_files.present",
            "fatal",
            len(source_c_files) > 0,
            "source directory contains C source files",
            details={"count": len(source_c_files)},
            recommendation="Set Paths.src_dir to a directory containing the C implementation files.",
        )
    else:
        source_c_files = _compile_entry_c_files(compile_command_entries, repo_root_path, test_dir=test_dir)
        source_h_files = []
        add_check(
            "paths.src_dir.compile_commands_fallback",
            "warning",
            False,
            "src_dir is empty; using compile_commands.json source discovery fallback",
            details={"compile_command_c_files": len(source_c_files)},
            recommendation="Prefer explicit Paths.src_dir when you need stable source/test scope separation.",
        )
    test_c_files = (
        _selected_files_under(target_resolution.source_files, test_dir, suffix=".c")
        if target_resolution is not None and test_dir and test_dir.is_dir()
        else (_list_files(test_dir, ".c") if test_dir and test_dir.is_dir() else [])
    )
    test_h_files = _list_files(test_dir, ".h") if test_dir and test_dir.is_dir() else []

    if test_dir_raw:
        add_check(
            "tests.test_dir.exists",
            "warning",
            bool(test_dir and test_dir.is_dir()),
            "test directory exists",
            details={"path": _stringify(test_dir)},
        )
        add_check(
            "tests.c_files.present",
            "warning",
            len(test_c_files) > 0,
            "test directory contains C test files",
            details={"count": len(test_c_files)},
        )
    elif project_kind == "executable":
        add_check(
            "tests.test_dir.optional_for_executable",
            "warning",
            True,
            "test_dir is optional for executable projects",
        )
    else:
        add_check(
            "tests.test_dir.configured",
            "warning",
            False,
            "test_dir is empty; preflight will treat main functions in src_dir as the test entry",
            recommendation="Prefer an explicit test_dir when validating execution semantics.",
        )

    add_check(
        "compile_commands.exists",
        "fatal",
        bool(compile_commands_path and compile_commands_path.is_file()),
        "compile_commands.json exists",
        details={"path": _stringify(compile_commands_path)},
        recommendation="Generate compile_commands.json with CMake, Bear, or an equivalent build adapter.",
    )
    add_check(
        "compile_commands.valid_json",
        "fatal",
        compile_command_error is None,
        "compile_commands.json is valid JSON list",
        details={"error": compile_command_error} if compile_command_error else None,
    )
    add_check(
        "compile_commands.entries_present",
        "fatal",
        len(compile_command_entries) > 0,
        "compile_commands.json has at least one compile entry",
        details={"count": len(compile_command_entries)},
    )
    if target_resolution_error is not None:
        add_check(
            target_resolution_error.code,
            "fatal",
            False,
            target_resolution_error.message,
            details=target_resolution_error.details,
            recommendation="Select one supported build artifact with [Compile] target, or fix its compile evidence.",
        )
    elif target_resolution is not None:
        add_check(
            "target_resolution.resolved",
            "fatal",
            True,
            "compile target resolved deterministically",
            details={
                "target": target_resolution.target,
                "selection_method": target_resolution.selection_method,
                "source_count": len(target_resolution.source_files),
                "artifact": target_resolution.artifact,
            },
        )
    missing_entry_files = _missing_compile_entry_files(compile_command_entries, repo_root_path)
    foreign_entry_files = _foreign_compile_entry_files(compile_command_entries, repo_root_path)
    add_check(
        "compile_commands.entry_files_exist",
        "fatal",
        not missing_entry_files,
        "compile_commands entry file paths exist after relocation normalization",
        details={"missing": missing_entry_files[:10], "missing_count": len(missing_entry_files)},
        recommendation="Regenerate compile_commands.json in the current checkout, or add a build adapter that rewrites stale absolute roots.",
    )
    add_check(
        "compile_commands.entry_files_under_repo",
        "fatal",
        not foreign_entry_files,
        "compile_commands entry file paths are inside the current repository",
        details={"outside_repo": foreign_entry_files[:10], "outside_repo_count": len(foreign_entry_files)},
        recommendation="Regenerate compile_commands.json in the current checkout; stale absolute worktree paths can make the pipeline parse the wrong code.",
    )

    coverage = _compile_command_coverage(
        source_c_files=source_c_files,
        test_c_files=test_c_files,
        entries=compile_command_entries,
        repo_root=repo_root_path,
        excluded_files=excluded_files,
    )
    add_check(
        "compile_commands.source_coverage",
        "warning",
        not coverage["missing_source_files"],
        "compile_commands covers all non-excluded source C files",
        details={"missing": coverage["missing_source_files"][:10], "missing_count": len(coverage["missing_source_files"])},
        recommendation="Regenerate compile_commands.json when missing files are part of the intended translation scope.",
    )
    if test_c_files:
        add_check(
            "compile_commands.test_coverage",
            "warning",
            not coverage["missing_test_files"],
            "compile_commands covers configured test C files",
            details={"missing": coverage["missing_test_files"][:10], "missing_count": len(coverage["missing_test_files"])},
            recommendation="Regenerate compile_commands.json with tests enabled.",
        )

    toolchain = _check_toolchain(command_resolver, module_checker)
    for name, info in toolchain["commands"].items():
        add_check(
            f"toolchain.command.{name}",
            "fatal" if name in FATAL_TOOLS else "warning",
            bool(info["path"]),
            f"command `{name}` availability",
        )
    for name, ok in toolchain["python_modules"].items():
        add_check(
            f"toolchain.python_module.{name}",
            "fatal" if name in FATAL_MODULES else "warning",
            ok,
            f"python module `{name}` availability",
        )

    model_check = _check_model_config(cfg, repo_root_path)
    add_check(
        "model.primary.configured",
        "warning",
        model_check["primary_configured"],
        "primary LLM model configuration is present",
        details=model_check["primary_details"],
        recommendation="Configure the selected model in [LLM_API_Keys] or via env: references.",
    )
    add_check(
        "model.cc_mini.config_exists",
        "warning",
        model_check["cc_mini_config_exists"],
        ".cc-mini.toml exists for runtime repair",
        details={"path": model_check["cc_mini_config_path"]},
    )

    test_discovery = _discover_tests(
        test_dir_raw,
        test_c_files,
        source_c_files,
        excluded_files=excluded_files,
        compile_command_entries=compile_command_entries,
    )
    if test_discovery["mode"] == "test_dir":
        add_check(
            "tests.standard_test_sources",
            "warning",
            len(test_discovery["standard_test_sources"]) > 0,
            "test_dir contains test-*.c or test_*.c sources",
            details={
                "standard_count": len(test_discovery["standard_test_sources"]),
                "nonstandard_count": len(test_discovery["nonstandard_test_sources"]),
            },
        )
        add_check(
            "tests.test_functions",
            "warning",
            test_discovery["test_function_count"] > 0,
            "test files contain test_* functions",
            details={"count": test_discovery["test_function_count"]},
        )
    else:
        add_check(
            "tests.main_entry",
            "warning",
            test_discovery["main_function_count"] > 0,
            "src_dir contains a main function for test extraction",
            details={"count": test_discovery["main_function_count"]},
        )

    if project_kind == "executable":
        main_count = int(test_discovery.get("main_function_count", 0) or 0)
        add_check(
            "executable.main.present",
            "fatal",
            main_count > 0,
            "executable project has a main function",
            details={"count": main_count, "files": test_discovery.get("main_files", [])},
            recommendation="Executable mode requires exactly one C main entry.",
        )
        add_check(
            "executable.main.unique",
            "fatal",
            main_count == 1,
            "executable project has exactly one main function",
            details={"count": main_count, "files": test_discovery.get("main_files", [])},
            recommendation="First executable support only handles a single binary/main.",
        )

    complex_features = _scan_complex_features(source_c_files + source_h_files + test_c_files + test_h_files, repo_root_path)

    counts = {
        "source_c_files": len(source_c_files),
        "source_h_files": len(source_h_files),
        "test_c_files": len(test_c_files),
        "test_h_files": len(test_h_files),
        "compile_command_entries": len(compile_command_entries),
        "excluded_files": len(excluded_files),
    }
    status = _overall_status(checks)
    summary = _summary(checks)

    report: dict[str, object] = {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "config_path": str(config_path),
        "repo_root": str(repo_root_path),
        "status": status,
        "summary": summary,
        "paths": {
            "src_dir": _stringify(src_dir),
            "test_dir": _stringify(test_dir) if test_dir_raw else "",
            "tmp_dir": _stringify(tmp_dir),
            "output_dir": _stringify(output_dir),
            "func_result_dir": _stringify(func_result_dir),
            "compile_commands_path": _stringify(compile_commands_path),
            "output_project_name": paths.get("output_project_name", ""),
        },
        "project": {
            "kind": project_kind,
        },
        "target": {
            "status": "fail" if target_resolution_error is not None else "pass",
            "name": (
                target_resolution.target
                if target_resolution is not None
                else cfg.get("Compile", "target", fallback="").strip()
            ),
            "selection_method": target_resolution.selection_method if target_resolution is not None else "",
            "artifact": target_resolution.artifact if target_resolution is not None else "",
            "source_files": list(target_resolution.source_files) if target_resolution is not None else [],
            "error": (
                {
                    "code": target_resolution_error.code,
                    "message": target_resolution_error.message,
                    "details": target_resolution_error.details,
                }
                if target_resolution_error is not None
                else None
            ),
        },
        "counts": counts,
        "excluded_files": excluded_files,
        "build_adapter": {
            "kind": "compile_commands_json",
            "status": "available" if compile_command_entries else "missing_or_invalid",
        },
        "compile_commands": {
            "entry_count": len(compile_command_entries),
            "coverage": coverage,
            "missing_entry_files": missing_entry_files,
            "foreign_entry_files": foreign_entry_files,
            "invalid_entry_count": compile_commands.get("invalid_entry_count", 0),
        },
        "toolchain": toolchain,
        "model_config": model_check,
        "test_discovery": test_discovery,
        "complex_features": complex_features,
        "checks": checks,
    }

    if write_report and output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / REPORT_JSON).write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        (output_dir / REPORT_MD).write_text(_render_markdown(report), encoding="utf-8")

    return report


def _default_repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _module_available(name: str) -> bool:
    return importlib.util.find_spec(name) is not None


def _stringify(path: Path | None) -> str:
    return "" if path is None else str(path)


def _parse_csv(raw: str) -> list[str]:
    return [part.strip() for part in str(raw or "").split(",") if part.strip()]


def _list_files(root: Path | None, suffix: str) -> list[Path]:
    if root is None or not root.is_dir():
        return []
    files = []
    for path in root.rglob(f"*{suffix}"):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(root).parts
        if any(part in IGNORED_SOURCE_DIR_PARTS for part in rel_parts):
            continue
        files.append(path.resolve())
    return sorted(files)


def _selected_files_under(
    selected_files: Iterable[str],
    root: Path | None,
    *,
    suffix: str,
    exclude_root: Path | None = None,
) -> list[Path]:
    if root is None or not root.is_dir():
        return []
    resolved_root = root.resolve(strict=False)
    resolved_exclude = exclude_root.resolve(strict=False) if exclude_root is not None else None
    result = []
    for raw in selected_files:
        path = Path(raw).resolve(strict=False)
        if path.suffix != suffix or not path.is_file():
            continue
        try:
            path.relative_to(resolved_root)
        except ValueError:
            continue
        if resolved_exclude is not None:
            try:
                path.relative_to(resolved_exclude)
                continue
            except ValueError:
                pass
        result.append(path)
    return sorted(set(result))


def _read_compile_commands(path: Path | None, repo_root: Path) -> dict[str, object]:
    if path is None or not path.is_file():
        return {"entries": [], "error": "missing compile_commands.json", "invalid_entry_count": 0}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"entries": [], "error": f"{type(exc).__name__}: {exc}", "invalid_entry_count": 0}
    if not isinstance(raw, list):
        return {"entries": [], "error": "compile_commands.json root is not a list", "invalid_entry_count": 0}

    invalid = sum(1 for item in raw if not isinstance(item, dict) or not item.get("file"))
    entries = _compile_entries_for_preflight(
        [item for item in raw if isinstance(item, dict)],
        repo_root,
    )
    return {"entries": entries, "error": None, "invalid_entry_count": invalid}


def _compile_entries_for_preflight(
    entries: Iterable[dict[str, object]],
    repo_root: Path,
) -> list[dict[str, object]]:
    normalized = []
    for item in entries:
        raw_file = str(item.get("file", "") or "")
        directory = str(item.get("directory", "") or "")
        normalized.append(
            {
                "file": _normalize_path(raw_file, directory, repo_root),
                "raw_file": raw_file,
                "directory": _normalize_path(directory, "", repo_root) if directory else "",
                "has_command": bool(item.get("command") or item.get("arguments")),
                "defines": sorted(_compile_command_defines(item)),
                "output": str(item.get("output", "") or ""),
            }
        )
    return normalized


def _normalize_path(raw_path: str, directory: str, repo_root: Path) -> str:
    value = str(raw_path or "").strip()
    base = str(directory or "").strip()
    if value.startswith("/app"):
        value = str(repo_root) + value[len("/app") :]
    if base.startswith("/app"):
        base = str(repo_root) + base[len("/app") :]
    if value and not os.path.isabs(value) and base:
        value = os.path.join(base, value)
    if not value:
        return ""
    return str(_relocate_known_moved_path(Path(value).expanduser().resolve(strict=False), repo_root))


def _compile_command_defines(item: dict[str, object]) -> set[str]:
    arguments = item.get("arguments")
    if isinstance(arguments, list):
        tokens = [str(token) for token in arguments]
    else:
        try:
            tokens = shlex.split(str(item.get("command", "") or ""))
        except ValueError:
            tokens = str(item.get("command", "") or "").split()

    defines: set[str] = set()
    index = 0
    while index < len(tokens):
        token = tokens[index]
        value = ""
        if token == "-D" and index + 1 < len(tokens):
            index += 1
            value = tokens[index]
        elif token.startswith("-D") and len(token) > 2:
            value = token[2:]
        if value:
            name = value.split("=", 1)[0]
            if re.fullmatch(r"[A-Za-z_]\w*", name):
                defines.add(name)
        index += 1
    return defines


def _relocate_known_moved_path(path: Path, repo_root: Path) -> Path:
    """Relocate known archived benchmark roots after unpacking into this repo."""
    if path.exists():
        return path
    text = str(path)
    marker = "/benchmarks/contest-master/"
    if marker in text:
        candidate = Path(text.replace(marker, "/benchmarks/contest/", 1)).resolve(strict=False)
        if candidate.exists():
            return candidate
    try:
        rel = path.relative_to(repo_root)
    except ValueError:
        return path
    parts = rel.parts
    if len(parts) >= 2 and parts[0] == "benchmarks" and parts[1] == "contest-master":
        candidate = (repo_root / "benchmarks" / "contest" / Path(*parts[2:])).resolve(strict=False)
        if candidate.exists():
            return candidate
    return path


def _compile_command_coverage(
    *,
    source_c_files: list[Path],
    test_c_files: list[Path],
    entries: Iterable[dict[str, object]],
    repo_root: Path,
    excluded_files: list[str],
) -> dict[str, object]:
    entry_files = {Path(str(entry.get("file", ""))).resolve(strict=False) for entry in entries if entry.get("file")}
    excluded_names = {Path(name).stem for name in excluded_files}

    def rel(path: Path) -> str:
        return _rel(path, repo_root)

    def is_excluded(path: Path) -> bool:
        return path.stem in excluded_names

    source_expected = [path for path in source_c_files if not is_excluded(path)]
    test_expected = [path for path in test_c_files if not is_excluded(path)]
    covered_sources = [path for path in source_expected if path in entry_files]
    missing_sources = [path for path in source_expected if path not in entry_files]
    covered_tests = [path for path in test_expected if path in entry_files]
    missing_tests = [path for path in test_expected if path not in entry_files]

    return {
        "covered_source_files": [rel(path) for path in covered_sources],
        "missing_source_files": [rel(path) for path in missing_sources],
        "covered_test_files": [rel(path) for path in covered_tests],
        "missing_test_files": [rel(path) for path in missing_tests],
        "excluded_c_files": [rel(path) for path in source_c_files + test_c_files if is_excluded(path)],
    }


def _compile_entry_c_files(entries: Iterable[dict[str, object]], repo_root: Path, test_dir: Path | None = None) -> list[Path]:
    files = []
    seen = set()
    for entry in entries:
        raw = str(entry.get("file", "") or "")
        if not raw:
            continue
        path = Path(raw).resolve(strict=False)
        if path.suffix != ".c" or not path.exists():
            continue
        try:
            rel_parts = path.relative_to(repo_root).parts
        except ValueError:
            continue
        if any(part in IGNORED_SOURCE_DIR_PARTS for part in rel_parts):
            continue
        if test_dir is not None:
            try:
                path.relative_to(test_dir)
                continue
            except ValueError:
                pass
        if path in seen:
            continue
        seen.add(path)
        files.append(path)
    return sorted(files)


def _missing_compile_entry_files(entries: Iterable[dict[str, object]], repo_root: Path) -> list[str]:
    missing = []
    for entry in entries:
        raw = str(entry.get("file", "") or "")
        if not raw:
            continue
        path = Path(raw).resolve(strict=False)
        if path.exists():
            continue
        missing.append(_rel(path, repo_root))
    return sorted(missing)


def _foreign_compile_entry_files(entries: Iterable[dict[str, object]], repo_root: Path) -> list[str]:
    outside = []
    for entry in entries:
        raw = str(entry.get("file", "") or "")
        if not raw:
            continue
        path = Path(raw).resolve(strict=False)
        try:
            path.relative_to(repo_root)
        except ValueError:
            outside.append(str(path))
    return sorted(outside)


def _check_toolchain(command_resolver, module_checker) -> dict[str, object]:
    commands = {}
    for name in FATAL_TOOLS + WARNING_TOOLS:
        path = command_resolver(name)
        commands[name] = {"path": path or ""}
    modules = {}
    for name in FATAL_MODULES + WARNING_MODULES:
        modules[name] = bool(module_checker(name))
    return {"commands": commands, "python_modules": modules}


def _check_model_config(cfg, repo_root: Path) -> dict[str, object]:
    model = cfg.get("Settings", "model", fallback="").strip()
    primary_configured = True
    details: dict[str, object] = {"model": model or ""}
    if model == "openai":
        url = _resolve_env_reference(cfg.get("LLM_API_Keys", "openai_url", fallback=""))
        key = _resolve_env_reference(cfg.get("LLM_API_Keys", "openai_api_key", fallback=""))
        openai_model = _resolve_env_reference(cfg.get("LLM_API_Keys", "openai_model", fallback=""))
        primary_configured = bool(url and key and openai_model)
        details = {
            "model": model,
            "openai_url_configured": bool(url),
            "openai_api_key_configured": bool(key),
            "openai_model_configured": bool(openai_model),
        }
    elif model:
        key = _resolve_env_reference(cfg.get("LLM_API_Keys", model, fallback=""))
        primary_configured = bool(key)
        details = {"model": model, "api_key_configured": bool(key)}
    else:
        primary_configured = False

    cc_mini_config = repo_root / ".cc-mini.toml"
    return {
        "primary_configured": primary_configured,
        "primary_details": details,
        "cc_mini_config_exists": cc_mini_config.is_file(),
        "cc_mini_config_path": str(cc_mini_config),
    }


def _discover_tests(
    test_dir_raw: str,
    test_c_files: list[Path],
    source_c_files: list[Path],
    excluded_files: list[str] | None = None,
    compile_command_entries: Iterable[dict[str, object]] | None = None,
) -> dict[str, object]:
    excluded_names = {Path(name).stem for name in (excluded_files or [])}

    def is_excluded(path: Path) -> bool:
        return path.stem in excluded_names

    if test_dir_raw:
        standard_sources = []
        nonstandard_sources = []
        test_functions: list[str] = []
        for path in test_c_files:
            if re.match(r"test[-_].*\.c$", path.name):
                standard_sources.append(path.name)
            else:
                nonstandard_sources.append(path.name)
            text = _read_text(path)
            test_functions.extend(TEST_FUNCTION_RE.findall(text))
        return {
            "mode": "test_dir",
            "test_source_count": len(test_c_files),
            "standard_test_sources": sorted(standard_sources),
            "nonstandard_test_sources": sorted(nonstandard_sources),
            "test_function_count": len(test_functions),
            "sample_test_functions": sorted(test_functions)[:20],
            "main_function_count": 0,
        }

    main_count = 0
    main_files = []
    for path in source_c_files:
        if is_excluded(path):
            continue
        defines = _source_compile_defines(path, compile_command_entries or [])
        active_source = _active_preprocessor_source(_read_text(path), defines)
        if MAIN_FUNCTION_RE.search(active_source):
            main_count += 1
            main_files.append(path.name)
    return {
        "mode": "main_in_src",
        "test_source_count": 0,
        "standard_test_sources": [],
        "nonstandard_test_sources": [],
        "test_function_count": 0,
        "sample_test_functions": [],
        "main_function_count": main_count,
        "main_files": sorted(main_files),
    }


def _source_compile_defines(path: Path, entries: Iterable[dict[str, object]]) -> set[str]:
    source = path.resolve(strict=False)
    defines: set[str] = set()
    for entry in entries:
        raw_file = str(entry.get("file", "") or "")
        if raw_file and Path(raw_file).resolve(strict=False) == source:
            defines.update(str(name) for name in entry.get("defines", []) if name)
    return defines


def _preprocessor_condition(directive: str, macros: set[str]) -> bool | None:
    expression = directive.strip()
    if expression == "0":
        return False
    if expression == "1":
        return True
    match = re.fullmatch(r"defined\s*(?:\(\s*([A-Za-z_]\w*)\s*\)|([A-Za-z_]\w*))", expression)
    if match:
        return (match.group(1) or match.group(2)) in macros
    match = re.fullmatch(r"!\s*defined\s*(?:\(\s*([A-Za-z_]\w*)\s*\)|([A-Za-z_]\w*))", expression)
    if match:
        return (match.group(1) or match.group(2)) not in macros
    return None


def _active_preprocessor_source(text: str, initial_macros: set[str]) -> str:
    macros = set(initial_macros)
    stack: list[dict[str, object]] = []
    active = True
    output: list[str] = []

    for line in text.splitlines(keepends=True):
        match = re.match(r"^\s*#\s*(\w+)\b(.*)$", line)
        if not match:
            if active:
                output.append(line)
            continue

        directive, argument = match.group(1), match.group(2).strip()
        condition: bool | None = None
        if directive == "ifdef":
            condition = argument in macros
        elif directive == "ifndef":
            condition = argument not in macros
        elif directive == "if":
            condition = _preprocessor_condition(argument, macros)

        if directive in {"if", "ifdef", "ifndef"}:
            stack.append({"parent": active, "taken": condition})
            active = active and (condition if condition is not None else True)
        elif directive == "else" and stack:
            frame = stack[-1]
            parent = bool(frame["parent"])
            taken = frame["taken"]
            active = parent and (not taken if isinstance(taken, bool) else True)
        elif directive == "elif" and stack:
            frame = stack[-1]
            parent = bool(frame["parent"])
            taken = frame["taken"]
            next_condition = _preprocessor_condition(argument, macros)
            if isinstance(taken, bool) and next_condition is not None:
                active = parent and not taken and next_condition
                frame["taken"] = taken or next_condition
            else:
                active = parent
                frame["taken"] = None
        elif directive == "endif" and stack:
            active = bool(stack.pop()["parent"])
        elif directive == "define" and active:
            name = argument.split(None, 1)[0].split("(", 1)[0] if argument else ""
            if re.fullmatch(r"[A-Za-z_]\w*", name):
                macros.add(name)
        elif directive == "undef" and active:
            macros.discard(argument.split(None, 1)[0] if argument else "")

    return "".join(output)


def _scan_complex_features(files: list[Path], repo_root: Path) -> dict[str, dict[str, object]]:
    result = {kind: {"count": 0, "samples": []} for kind in COMPLEX_FEATURE_PATTERNS}
    for path in files:
        try:
            lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for line_no, line in enumerate(lines, start=1):
            for kind, pattern in COMPLEX_FEATURE_PATTERNS.items():
                if not pattern.search(line):
                    continue
                data = result[kind]
                data["count"] = int(data["count"]) + 1
                samples = data["samples"]
                if len(samples) < 5:
                    samples.append({"path": _rel(path, repo_root), "line": line_no, "text": line.strip()[:160]})
    return result


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def _rel(path: Path, repo_root: Path) -> str:
    try:
        return path.resolve(strict=False).relative_to(repo_root).as_posix()
    except ValueError:
        return str(path)


def _overall_status(checks: list[dict[str, object]]) -> str:
    if any(check["severity"] == "fatal" and check["status"] == "fail" for check in checks):
        return "fail"
    if any(check["severity"] == "warning" and check["status"] == "fail" for check in checks):
        return "warn"
    return "pass"


def _summary(checks: list[dict[str, object]]) -> dict[str, int]:
    return {
        "total_checks": len(checks),
        "failed_fatal_checks": sum(1 for check in checks if check["severity"] == "fatal" and check["status"] == "fail"),
        "failed_warning_checks": sum(
            1 for check in checks if check["severity"] == "warning" and check["status"] == "fail"
        ),
        "passed_checks": sum(1 for check in checks if check["status"] == "pass"),
    }


def _render_markdown(report: dict[str, object]) -> str:
    checks = report["checks"]
    failed = [check for check in checks if check["status"] == "fail"]
    warning_failed = [check for check in failed if check["severity"] == "warning"]
    fatal_failed = [check for check in failed if check["severity"] == "fatal"]

    lines = [
        "# Preflight Report",
        "",
        f"- Status: `{report['status']}`",
        f"- Config: `{report['config_path']}`",
        f"- Output: `{report['paths']['output_dir']}`",
        f"- Generated: `{report['generated_at']}`",
        "",
        "## Counts",
        "",
    ]
    counts = report["counts"]
    for key in sorted(counts):
        lines.append(f"- {key}: `{counts[key]}`")

    lines.extend(["", "## Failing Fatal Checks", ""])
    if fatal_failed:
        lines.extend(_format_check_lines(fatal_failed))
    else:
        lines.append("- none")

    lines.extend(["", "## Warning Checks", ""])
    if warning_failed:
        lines.extend(_format_check_lines(warning_failed))
    else:
        lines.append("- none")

    lines.extend(["", "## Test Discovery", ""])
    test = report["test_discovery"]
    lines.append(f"- mode: `{test['mode']}`")
    lines.append(f"- test_source_count: `{test['test_source_count']}`")
    lines.append(f"- test_function_count: `{test['test_function_count']}`")
    lines.append(f"- main_function_count: `{test['main_function_count']}`")

    lines.extend(["", "## Compile Commands Coverage", ""])
    coverage = report["compile_commands"]["coverage"]
    lines.append(f"- missing_source_files: `{len(coverage['missing_source_files'])}`")
    for path in coverage["missing_source_files"][:10]:
        lines.append(f"  - `{path}`")
    lines.append(f"- missing_test_files: `{len(coverage['missing_test_files'])}`")
    for path in coverage["missing_test_files"][:10]:
        lines.append(f"  - `{path}`")

    lines.extend(["", "## Complex Feature Signals", ""])
    features = report["complex_features"]
    for kind in sorted(features):
        data = features[kind]
        if data["count"]:
            lines.append(f"- {kind}: `{data['count']}`")
    if not any(data["count"] for data in features.values()):
        lines.append("- none")

    lines.append("")
    return "\n".join(lines)


def _format_check_lines(checks: list[dict[str, object]]) -> list[str]:
    lines = []
    for check in checks:
        line = f"- `{check['severity']}` `{check['id']}`: {check['message']}"
        if check.get("recommendation"):
            line += f" Recommendation: {check['recommendation']}"
        lines.append(line)
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run MinsC2Rust preflight checks")
    parser.add_argument("configs", nargs="*", help="Config files to check")
    parser.add_argument("--all", action="store_true", help="Check every non-example .ini under --config-root")
    parser.add_argument("--config-root", default=str(_default_repo_root() / "configs"))
    parser.add_argument("--include-examples", action="store_true")
    parser.add_argument("--no-write", action="store_true", help="Do not write report files")
    parser.add_argument("--json", action="store_true", help="Print full JSON reports to stdout")
    args = parser.parse_args(argv)

    config_paths = [Path(path) for path in args.configs]
    if args.all:
        config_paths.extend(discover_config_paths(args.config_root, include_examples=args.include_examples))
    if not config_paths:
        parser.error("provide at least one config path or --all")

    seen = set()
    reports = []
    for config_path in config_paths:
        resolved = Path(config_path).resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        report = run_preflight(resolved, write_report=not args.no_write)
        reports.append(report)

    if args.json:
        print(json.dumps(reports, indent=2, ensure_ascii=False))
    else:
        for report in reports:
            summary = report["summary"]
            print(
                f"{report['status']:4} "
                f"fatal={summary['failed_fatal_checks']} "
                f"warn={summary['failed_warning_checks']} "
                f"src={report['counts']['source_c_files']} "
                f"test={report['counts']['test_c_files']} "
                f"{report['config_path']}"
            )

    return 1 if any(report["status"] == "fail" for report in reports) else 0


if __name__ == "__main__":
    raise SystemExit(main())
