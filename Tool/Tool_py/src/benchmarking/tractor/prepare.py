"""Prepare isolated translation inputs for one TRACTOR case."""

from __future__ import annotations

import copy
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import sys
from typing import Any, Mapping

from parse_config import read_config
from src.pipeline.acceptance_evidence import (
    AcceptanceEvidenceError,
    normalize_acceptance_evidence,
    validate_acceptance_evidence,
)
from src.pipeline.managed_process import run_managed_argv

from .corpus import TractorCase
from .runner_contract import read_runner_contract


class TractorPreparationError(RuntimeError):
    pass


PREPARED_CASE_SCHEMA_VERSION = 2


@dataclass(frozen=True)
class CompileVariantMaterialization:
    compile_commands_path: Path
    manifest_path: Path
    variant_group_count: int
    generated_source_count: int


@dataclass(frozen=True)
class PreparedCase:
    case: TractorCase
    case_run_root: Path
    workspace_root: Path
    source_root: Path
    build_root: Path
    compile_commands_path: Path
    config_path: Path
    output_dir: Path

    def to_manifest(self) -> dict[str, Any]:
        return {
            "schema_version": PREPARED_CASE_SCHEMA_VERSION,
            "case": self.case.to_manifest(),
            "case_run_root": str(self.case_run_root),
            "workspace_root": str(self.workspace_root),
            "source_root": str(self.source_root),
            "build_root": str(self.build_root),
            "compile_commands_path": str(self.compile_commands_path),
            "config_path": str(self.config_path),
            "output_dir": str(self.output_dir),
        }


def _owned_case_root(run_root: Path, case: TractorCase) -> Path:
    return run_root / "cases" / case.visibility / case.suite / case.name


def _reset_owned_directory(path: Path, owner_root: Path) -> None:
    resolved = path.resolve(strict=False)
    owner = owner_root.resolve(strict=False)
    try:
        resolved.relative_to(owner)
    except ValueError as exc:
        raise TractorPreparationError(f"refusing to reset path outside run root: {resolved}") from exc
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True)


def _copy_translation_input(case: TractorCase, workspace_root: Path) -> tuple[Path, Path]:
    isolated_case = workspace_root / "case"
    isolated_case.mkdir(parents=True)
    source_root = isolated_case / "test_case"
    shutil.copytree(case.test_case_dir, source_root, symlinks=False)
    if case.visibility == "Public-Tests":
        for name in ("runner", "test_vectors"):
            source = case.case_root / name
            if source.is_dir():
                shutil.copytree(source, isolated_case / name, symlinks=False)
    for filename in ("CMakeLists.txt", "CMakePresets.json"):
        source = case.case_root / filename
        if source.is_file():
            shutil.copy2(source, isolated_case / filename)
    return isolated_case, source_root


def _output_expectation(spec: Mapping[str, Any], name: str) -> dict[str, Any]:
    raw = spec.get(name, {"pattern": "", "is_regex": False})
    if not isinstance(raw, Mapping):
        raise TractorPreparationError(
            f"TRACTOR vector {name} must be an object"
        )
    pattern = raw.get("pattern", "")
    is_regex = raw.get("is_regex", False)
    if not isinstance(pattern, str) or not isinstance(is_regex, bool):
        raise TractorPreparationError(
            f"TRACTOR vector {name} requires string pattern and boolean is_regex"
        )
    return {"pattern": pattern, "is_regex": is_regex}


def _materialize_public_acceptance_evidence(
    case: TractorCase,
    destination: Path,
) -> Path | None:
    """Convert public corpus vectors to the pipeline's dataset-neutral contract."""
    if case.visibility != "Public-Tests":
        return None
    cases: list[dict[str, Any]] = []
    for vector_path in case.vector_files:
        try:
            spec = json.loads(vector_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise TractorPreparationError(
                f"cannot read TRACTOR vector {vector_path}: {exc}"
            ) from exc
        if not isinstance(spec, Mapping):
            raise TractorPreparationError(
                f"TRACTOR vector must be a JSON object: {vector_path}"
            )
        stdin = spec.get("stdin", "")
        if not isinstance(stdin, str):
            raise TractorPreparationError(
                f"TRACTOR vector stdin must be a string: {vector_path}"
            )
        vector_input: dict[str, Any] = {"stdin": stdin}
        expected: dict[str, Any] = {
            "stdout": _output_expectation(spec, "stdout"),
            "stderr": _output_expectation(spec, "stderr"),
        }
        if case.kind == "executable":
            argv = spec.get("argv", [])
            if not isinstance(argv, list) or not all(
                isinstance(value, str) for value in argv
            ):
                raise TractorPreparationError(
                    f"TRACTOR vector argv must be a string array: {vector_path}"
                )
            vector_input["argv"] = list(argv)
            try:
                expected["rc"] = int(spec.get("rc", 0) or 0)
            except (TypeError, ValueError) as exc:
                raise TractorPreparationError(
                    f"TRACTOR vector rc must be an integer: {vector_path}"
                ) from exc
            vector_input = {"argv": vector_input.pop("argv"), **vector_input}
        else:
            if "lib_state_in" in spec:
                vector_input["lib_state_in"] = copy.deepcopy(spec["lib_state_in"])
                vector_input = {
                    "lib_state_in": vector_input.pop("lib_state_in"),
                    **vector_input,
                }
            if "lib_state_out" in spec:
                expected["lib_state_out"] = copy.deepcopy(spec["lib_state_out"])
                expected = {
                    "lib_state_out": expected.pop("lib_state_out"),
                    **expected,
                }
        item = {
            "id": vector_path.stem,
            "disposition": "skip" if "has_ub" in spec else "required",
            "evidence": [f"test_vectors/{vector_path.name}"],
            "input": vector_input,
            "expected": expected,
        }
        if "has_ub" in spec:
            item["skip_reason"] = str(spec.get("has_ub") or "marked has_ub")
        cases.append(item)

    manifest = {
        "schema_version": 1,
        "source": "upstream_test_vectors",
        "project_kind": case.kind,
        "cases": cases,
    }
    if case.kind == "library" and case.runner_dir is not None and case.vector_files:
        tool_root = Path(__file__).resolve().parents[3]
        manifest["validation"] = {
            "argv": [
                sys.executable,
                str(tool_root / "run_tractor_bench.py"),
                "validate-project",
                "--corpus",
                str(case.corpus_root),
                "--visibility",
                "public",
                "--case",
                case.relative_name,
                "--rust-project",
                "{rust_project_root}",
                "--report-root",
                "{validation_root}",
            ],
            "cwd": str(tool_root),
            "timeout_seconds": 900,
        }
    errors = validate_acceptance_evidence(manifest)
    if errors:
        raise AcceptanceEvidenceError("; ".join(errors))
    normalized = normalize_acceptance_evidence(manifest)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        json.dumps(normalized, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return destination


def _preset_binary_dir(presets_path: Path, source_dir: Path) -> Path | None:
    try:
        payload = json.loads(presets_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise TractorPreparationError(f"cannot read CMake presets: {exc}") from exc
    for preset in payload.get("configurePresets", []):
        if isinstance(preset, dict) and preset.get("name") == "test":
            raw = str(preset.get("binaryDir", "") or "")
            if not raw:
                return None
            expanded = raw.replace("${sourceDir}", str(source_dir))
            candidate = Path(expanded)
            return candidate if candidate.is_absolute() else source_dir / candidate
    raise TractorPreparationError(f"CMakePresets.json has no `test` configure preset: {presets_path}")


def _configure_case(isolated_case: Path, source_root: Path, *, timeout_seconds: int) -> tuple[Path, list[str]]:
    presets = isolated_case / "CMakePresets.json"
    if presets.is_file():
        build_root = _preset_binary_dir(presets, isolated_case) or isolated_case / "build-ninja"
        command = [
            "cmake",
            "-S",
            str(isolated_case),
            "--preset",
            "test",
            "-DCMAKE_EXPORT_COMPILE_COMMANDS=ON",
            "-DCMAKE_C_COMPILER=clang",
        ]
    else:
        build_root = isolated_case / "build-translate"
        command = [
            "cmake",
            "-S",
            str(source_root),
            "-B",
            str(build_root),
            "-G",
            "Ninja",
            "-DCMAKE_EXPORT_COMPILE_COMMANDS=ON",
            "-DCMAKE_C_COMPILER=clang",
        ]
    result = run_managed_argv(
        command,
        cwd=isolated_case,
        env=os.environ.copy(),
        timeout_seconds=timeout_seconds,
        memory_limit_bytes=0,
    )
    if result.returncode != 0:
        detail = (result.stdout + "\n" + result.stderr).strip()
        raise TractorPreparationError(
            f"CMake configure failed for {isolated_case}: rc={result.returncode}\n{detail}"
        )
    compile_commands = build_root / "compile_commands.json"
    if not compile_commands.is_file():
        candidates = sorted(isolated_case.rglob("compile_commands.json"))
        if len(candidates) != 1:
            raise TractorPreparationError(
                f"expected one compile_commands.json, found {len(candidates)} under {isolated_case}"
            )
        compile_commands = candidates[0]
        build_root = compile_commands.parent
    return compile_commands.resolve(), command


def _entry_arguments(entry: Mapping[str, Any]) -> list[str]:
    arguments = entry.get("arguments")
    if isinstance(arguments, list):
        return [str(value) for value in arguments]
    command = str(entry.get("command", "") or "")
    if not command:
        return []
    try:
        return shlex.split(command)
    except ValueError as exc:
        raise TractorPreparationError(f"cannot parse compiler command: {exc}") from exc


def _entry_source(entry: Mapping[str, Any]) -> Path:
    raw = str(entry.get("file", "") or "")
    if not raw:
        raise TractorPreparationError("compile database entry has no source file")
    source = Path(raw)
    if not source.is_absolute():
        source = Path(str(entry.get("directory", "") or ".")) / source
    return source.resolve(strict=False)


def _token_is_source(token: str, source: Path, directory: Path) -> bool:
    if not token or token.startswith("-"):
        return False
    candidate = Path(token)
    if not candidate.is_absolute():
        candidate = directory / candidate
    return candidate.resolve(strict=False) == source


def _compiler_environment(entry: Mapping[str, Any], source: Path) -> tuple[str, ...]:
    arguments = _entry_arguments(entry)
    directory = Path(str(entry.get("directory", "") or ".")).resolve(strict=False)
    retained: list[str] = []
    index = 1 if arguments else 0
    while index < len(arguments):
        token = arguments[index]
        if token in {"-o", "-MF", "-MT", "-MQ"} and index + 1 < len(arguments):
            index += 2
            continue
        if token in {"-c", "-MMD", "-MD", "-MP"}:
            index += 1
            continue
        if _token_is_source(token, source, directory):
            index += 1
            continue
        retained.append(token)
        if token in {"-D", "-U", "-I", "-isystem", "-iquote", "-include", "-x"} and index + 1 < len(arguments):
            retained.append(arguments[index + 1])
            index += 2
            continue
        index += 1
    return tuple(retained)


def _rewrite_entry_source(entry: Mapping[str, Any], source: Path, replacement: Path) -> dict[str, Any]:
    rewritten = dict(entry)
    arguments = _entry_arguments(entry)
    directory = Path(str(entry.get("directory", "") or ".")).resolve(strict=False)
    replacement_count = 0
    for index, token in enumerate(arguments):
        if _token_is_source(token, source, directory):
            arguments[index] = str(replacement)
            replacement_count += 1
    if arguments and replacement_count == 0:
        raise TractorPreparationError(
            f"compiler command does not reference its source operand: {source}"
        )
    rewritten["file"] = str(replacement)
    if arguments:
        rewritten["arguments"] = arguments
        rewritten["command"] = shlex.join(arguments)
    return rewritten


def materialize_compile_variants(
    compile_commands_path: str | Path,
    *,
    source_root: str | Path,
) -> CompileVariantMaterialization:
    """Give conflicting compiler environments distinct source identities.

    CMake may compile one source more than once with different defines or
    include paths. Tool_py deliberately rejects that ambiguity. The TRACTOR
    adapter preserves each environment in an adjacent source copy and writes a
    separate compile database, leaving CMake's evidence untouched.
    """

    raw_path = Path(compile_commands_path).resolve(strict=False)
    root = Path(source_root).resolve(strict=False)
    try:
        payload = json.loads(raw_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise TractorPreparationError(f"cannot read compile database: {exc}") from exc
    if not isinstance(payload, list) or not all(isinstance(entry, dict) for entry in payload):
        raise TractorPreparationError("compile_commands.json must contain a JSON array of objects")

    grouped: dict[Path, list[tuple[int, dict[str, Any]]]] = {}
    entries = [dict(entry) for entry in payload]
    for index, entry in enumerate(entries):
        source = _entry_source(entry)
        grouped.setdefault(source, []).append((index, entry))

    variant_groups: list[dict[str, Any]] = []
    generated_sources: list[Path] = []
    for source in sorted(grouped, key=lambda path: str(path)):
        candidates = grouped[source]
        environments: dict[tuple[str, ...], list[tuple[int, dict[str, Any]]]] = {}
        for index, entry in candidates:
            environments.setdefault(_compiler_environment(entry, source), []).append((index, entry))
        if len(environments) < 2:
            continue
        try:
            source.relative_to(root)
        except ValueError as exc:
            raise TractorPreparationError(
                f"cannot materialize compiler variants for source outside translation input: {source}"
            ) from exc
        if not source.is_file():
            raise TractorPreparationError(f"compiler variant source does not exist: {source}")

        variants: list[dict[str, Any]] = []
        for environment_index, (environment, environment_entries) in enumerate(
            sorted(environments.items(), key=lambda item: item[0])
        ):
            if environment_index == 0:
                replacement = source
            else:
                digest = hashlib.sha256(
                    json.dumps(environment, ensure_ascii=True).encode("utf-8")
                ).hexdigest()[:12]
                replacement = source.with_name(
                    f"{source.stem}.__tractor_{digest}{source.suffix}"
                )
                if replacement != source:
                    shutil.copy2(source, replacement)
                    generated_sources.append(replacement)
            for entry_index, entry in environment_entries:
                entries[entry_index] = _rewrite_entry_source(entry, source, replacement)
            variants.append(
                {
                    "source": str(replacement),
                    "environment_sha256": "sha256:"
                    + hashlib.sha256(json.dumps(environment).encode("utf-8")).hexdigest(),
                    "compile_entry_count": len(environment_entries),
                }
            )
        variant_groups.append({"original_source": str(source), "variants": variants})

    adapted_path = raw_path.with_name("compile_commands.tractor.json")
    adapted_path.write_text(
        json.dumps(entries, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    manifest_path = raw_path.with_name("compile_variants.tractor.json")
    manifest = {
        "schema_version": 1,
        "raw_compile_commands": str(raw_path),
        "adapted_compile_commands": str(adapted_path),
        "variant_group_count": len(variant_groups),
        "generated_source_count": len(generated_sources),
        "variant_groups": variant_groups,
    }
    manifest_path.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return CompileVariantMaterialization(
        compile_commands_path=adapted_path,
        manifest_path=manifest_path,
        variant_group_count=len(variant_groups),
        generated_source_count=len(generated_sources),
    )


def _write_case_config(
    base_config: Path,
    destination: Path,
    *,
    case: TractorCase,
    case_run_root: Path,
    project_root: Path,
    source_root: Path,
    compile_commands: Path,
    acceptance_evidence_path: Path | None = None,
) -> Path:
    config = read_config(str(base_config))
    config.remove_section("Config")
    for section in ("Paths", "Settings", "LLM_API_Keys", "Params", "ExcludeFiles"):
        if not config.has_section(section):
            config.add_section(section)
    if not config.has_section("Project"):
        config.add_section("Project")

    output_dir = case_run_root / "Output"
    paths = config["Paths"]
    paths["func_result_dir"] = str(case_run_root / "func_result")
    paths["project_root"] = str(project_root)
    paths["src_dir"] = str(source_root)
    paths["test_dir"] = ""
    paths["tmp_dir"] = str(case_run_root / "tmp")
    paths["output_dir"] = str(output_dir)
    paths["output_project_name"] = "test_project"
    paths["compile_commands_path"] = str(compile_commands)
    config["Project"]["kind"] = case.kind
    config["ExcludeFiles"]["files"] = ""
    if acceptance_evidence_path is not None:
        config["Params"]["acceptance_evidence_path"] = str(
            acceptance_evidence_path
        )
    else:
        config["Params"].pop("acceptance_evidence_path", None)
    if case.kind == "library":
        runner_contract = read_runner_contract(case)
        contract_path = case_run_root / "translation_contract.json"
        contract_path.write_text(
            json.dumps(
                {
                    "artifact_kind": "cdylib",
                    "required_exports": [
                        {
                            "function": runner_contract.symbol,
                            "symbol": runner_contract.symbol,
                            "abi": "C",
                            "preserve_c_signature": True,
                        }
                    ],
                },
                indent=2,
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        config["Params"]["translation_contract_path"] = str(contract_path)

    for key in ("func_result_dir", "tmp_dir", "output_dir"):
        Path(paths[key]).mkdir(parents=True, exist_ok=True)

    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("w", encoding="utf-8") as handle:
        config.write(handle)
    return destination


def prepare_case(
    case: TractorCase,
    *,
    run_root: str | Path,
    base_config: str | Path,
    timeout_seconds: int = 300,
    reset: bool = True,
) -> PreparedCase:
    root = Path(run_root).expanduser().resolve(strict=False)
    base = Path(base_config).expanduser().resolve(strict=False)
    if not base.is_file():
        raise FileNotFoundError(f"base config not found: {base}")
    root.mkdir(parents=True, exist_ok=True)
    case_run_root = _owned_case_root(root, case)
    workspace_root = case_run_root / "translation-input"
    if reset:
        _reset_owned_directory(workspace_root, root)
    else:
        workspace_root.mkdir(parents=True, exist_ok=True)

    isolated_case, source_root = _copy_translation_input(case, workspace_root)
    raw_compile_commands, configure_command = _configure_case(
        isolated_case,
        source_root,
        timeout_seconds=timeout_seconds,
    )
    variant_materialization = materialize_compile_variants(
        raw_compile_commands,
        source_root=source_root,
    )
    compile_commands = variant_materialization.compile_commands_path
    acceptance_evidence_path = _materialize_public_acceptance_evidence(
        case,
        case_run_root / "acceptance_evidence.json",
    )
    config_path = _write_case_config(
        base,
        case_run_root / "config.ini",
        case=case,
        case_run_root=case_run_root,
        project_root=isolated_case if case.visibility == "Public-Tests" else source_root,
        source_root=source_root,
        compile_commands=compile_commands,
        acceptance_evidence_path=acceptance_evidence_path,
    )
    prepared = PreparedCase(
        case=case,
        case_run_root=case_run_root,
        workspace_root=workspace_root,
        source_root=source_root,
        build_root=compile_commands.parent,
        compile_commands_path=compile_commands,
        config_path=config_path,
        output_dir=case_run_root / "Output",
    )
    manifest = prepared.to_manifest()
    manifest["configure_command"] = configure_command
    manifest["raw_compile_commands_path"] = str(raw_compile_commands)
    manifest["compile_variants_manifest"] = str(variant_materialization.manifest_path)
    manifest["acceptance_evidence_path"] = (
        str(acceptance_evidence_path) if acceptance_evidence_path is not None else ""
    )
    (case_run_root / "prepared_case.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return prepared
