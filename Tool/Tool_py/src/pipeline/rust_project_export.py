"""Cargo project export helpers for translated Rust archives.

The translation pipeline verifies snippets frequently, but CC-MINI fallback and
runtime test checks need a real Cargo project layout. This module owns that
materialization step and keeps it separate from the scheduling/LLM loop.
"""

import os
import re
import sys
from typing import Any, Callable, Dict, List, Optional, Tuple

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir, os.pardir)))

from pipeline.rust_module_names import (
    RustModuleNameRegistry,
    rust_module_source_filename,
)


def infer_rust_main_signature(main_text: str) -> Dict[str, str]:
    """Infer how the binary wrapper should call translated Rust `main`.

    This is intentionally conservative. If the generated Rust signature is not
    recognized, the wrapper falls back to the historical no-arg i32 shape and
    lets `cargo build` surface the mismatch.
    """
    text = str(main_text or "")
    match = re.search(
        r"(?:pub\s+)?(?:async\s+)?(?:unsafe\s+)?fn\s+main\s*"
        r"\((?P<params>[^)]*)\)\s*(?:->\s*(?P<ret>[^{;\n]+))?",
        text,
        flags=re.DOTALL,
    )
    if not match:
        return {"style": "no_args_i32"}

    params = _split_rust_params(match.group("params") or "")
    ret = _collapse_ws(match.group("ret") or "")
    returns_result = bool(
        re.match(r"^(?:[A-Za-z_][A-Za-z0-9_:]*::)?Result\s*<", ret)
    )
    integer_returns = {
        "i8",
        "i16",
        "i32",
        "i64",
        "i128",
        "isize",
        "u8",
        "u16",
        "u32",
        "u64",
        "u128",
        "usize",
        "c_int",
    }
    return_name = ret.rsplit("::", 1)[-1]
    if returns_result:
        return_style = "result"
    elif not ret or ret == "()":
        return_style = "void"
    elif return_name in integer_returns:
        return_style = "i32"
    else:
        return_style = "termination"

    if not params:
        return {"style": f"no_args_{return_style}"}

    if len(params) == 1:
        param = _collapse_ws(params[0])
        if _is_string_vec_param(param):
            return {"style": f"argv_vec_{return_style}"}
        if _is_string_slice_param(param):
            return {"style": f"argv_ref_{return_style}"}
        return {"style": f"argv_ref_{return_style}"}

    second = _collapse_ws(params[1])
    if _is_string_vec_param(second):
        return {"style": f"argc_argv_vec_{return_style}"}
    return {"style": f"argc_argv_ref_{return_style}"}


def _split_rust_params(raw_params: str) -> List[str]:
    params: List[str] = []
    current: List[str] = []
    depth = 0
    for ch in str(raw_params or ""):
        if ch == "," and depth == 0:
            item = "".join(current).strip()
            if item:
                params.append(item)
            current = []
            continue
        current.append(ch)
        if ch in "([{<":
            depth += 1
        elif ch in ")]}>":
            depth = max(0, depth - 1)
    item = "".join(current).strip()
    if item:
        params.append(item)
    return params


def _collapse_ws(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip())


def _is_string_vec_param(value: str) -> bool:
    compact = value.replace(" ", "")
    return "Vec<String>" in compact or "Vec<OsString>" in compact


def _is_string_slice_param(value: str) -> bool:
    compact = value.replace(" ", "")
    return "&[String]" in compact or "&[OsString]" in compact or "&Vec<String>" in compact


class CargoProjectWriter:
    """Write a Rust library archive into a Cargo project directory."""

    def __init__(self, verifier: Any = None):
        self.verifier = verifier

    def write_library_project(
        self,
        *,
        crate_name: str,
        output_project_path: str,
        module_sources: Dict[str, str],
    ) -> Tuple[bool, str]:
        src_dir = os.path.join(output_project_path, "src")
        os.makedirs(src_dir, exist_ok=True)

        # CargoVerifier knows how to include project-level dependency overrides.
        # Use it when available, otherwise fall back to a self-contained crate.
        if hasattr(self.verifier, "_write_cargo_project"):
            self.verifier._write_cargo_project(
                crate_name=crate_name,
                src_dir=src_dir,
                module_sources=module_sources,
            )
            return True, f"exported {len(module_sources)} modules via verifier"

        cargo_toml = os.path.join(output_project_path, "Cargo.toml")
        with open(cargo_toml, "w", encoding="utf-8") as f:
            f.write(
                "[package]\n"
                f"name = \"{crate_name}\"\n"
                "version = \"0.1.0\"\n"
                "edition = \"2021\"\n\n"
                "[lib]\n"
                "path = \"src/lib.rs\"\n\n"
                "[dependencies]\n"
                "libc = \"0.2\"\n"
            )

        lib_lines = ["#![allow(warnings)]"]
        for module_name in sorted(module_sources.keys()):
            module_path_name = rust_module_source_filename(module_name)
            if module_path_name != f"{module_name}.rs":
                lib_lines.append(f'#[path = "{module_path_name}"]')
            lib_lines.append(f"pub mod {module_name};")
            module_path = os.path.join(src_dir, module_path_name)
            with open(module_path, "w", encoding="utf-8") as mf:
                mf.write((module_sources[module_name] or "") + "\n")

        with open(os.path.join(src_dir, "lib.rs"), "w", encoding="utf-8") as f:
            f.write("\n".join(lib_lines) + "\n")

        return True, f"exported {len(module_sources)} modules via fallback writer"

    def write_executable_project(
        self,
        *,
        crate_name: str,
        output_project_path: str,
        module_sources: Dict[str, str],
        entry_module: str,
        main_signature: Dict[str, str],
        binary_wrapper_source: Optional[str] = None,
    ) -> Tuple[bool, str]:
        src_dir = os.path.join(output_project_path, "src")
        bin_dir = os.path.join(src_dir, "bin")
        os.makedirs(bin_dir, exist_ok=True)

        dependency_section = ""
        if hasattr(self.verifier, "_render_manifest_sections"):
            dependency_section = self.verifier._render_manifest_sections()
        elif hasattr(self.verifier, "_render_dependency_section"):
            dependency_section = self.verifier._render_dependency_section()
        if not dependency_section:
            dependency_section = "[dependencies]\nlibc = \"0.2\"\n"

        cargo_toml = os.path.join(output_project_path, "Cargo.toml")
        with open(cargo_toml, "w", encoding="utf-8") as f:
            f.write(
                "[package]\n"
                f"name = \"{crate_name}\"\n"
                "version = \"0.1.0\"\n"
                "edition = \"2021\"\n\n"
                "[lib]\n"
                "path = \"src/lib.rs\"\n\n"
                "[[bin]]\n"
                f"name = \"{crate_name}\"\n"
                f"path = \"src/bin/{crate_name}.rs\"\n\n"
                + dependency_section
            )

        lib_lines = ["#![allow(warnings)]"]
        for module_name in sorted(module_sources.keys()):
            module_path_name = rust_module_source_filename(
                module_name,
                path_aliased_module=entry_module,
            )
            if module_path_name != f"{module_name}.rs":
                lib_lines.append(f'#[path = "{module_path_name}"]')
            lib_lines.append(f"pub mod {module_name};")
            with open(os.path.join(src_dir, module_path_name), "w", encoding="utf-8") as mf:
                mf.write((module_sources[module_name] or "") + "\n")

        with open(os.path.join(src_dir, "lib.rs"), "w", encoding="utf-8") as f:
            f.write("\n".join(lib_lines) + "\n")

        wrapper_source = str(binary_wrapper_source or "")
        if binary_wrapper_source is not None:
            if not re.search(r"\bfn\s+main\s*\(", wrapper_source):
                return False, "verified binary wrapper does not define fn main"
            if not wrapper_source.endswith("\n"):
                wrapper_source += "\n"
        else:
            wrapper_source = self._render_binary_wrapper(
                crate_name,
                entry_module,
                main_signature,
            )
        with open(os.path.join(bin_dir, f"{crate_name}.rs"), "w", encoding="utf-8") as f:
            f.write(wrapper_source)

        return True, f"exported executable project with {len(module_sources)} modules"

    @staticmethod
    def _render_binary_wrapper(crate_name: str, entry_module: str, main_signature: Dict[str, str]) -> str:
        style = str((main_signature or {}).get("style", "") or "").strip().lower()
        result_calls = {
            "no_args_result": ("", f"{crate_name}::{entry_module}::main()"),
            "argv_ref_result": (
                "    let args: Vec<String> = std::env::args().collect();\n",
                f"{crate_name}::{entry_module}::main(&args)",
            ),
            "argv_vec_result": (
                "    let args: Vec<String> = std::env::args().collect();\n",
                f"{crate_name}::{entry_module}::main(args)",
            ),
            "argc_argv_ref_result": (
                "    let args: Vec<String> = std::env::args().collect();\n"
                "    let argc = args.len().try_into().expect(\"argument count does not fit translated main parameter\");\n",
                f"{crate_name}::{entry_module}::main(argc, &args)",
            ),
            "argc_argv_vec_result": (
                "    let args: Vec<String> = std::env::args().collect();\n"
                "    let argc = args.len().try_into().expect(\"argument count does not fit translated main parameter\");\n",
                f"{crate_name}::{entry_module}::main(argc, args)",
            ),
        }
        if style in result_calls:
            prelude, call = result_calls[style]
            return (
                "fn main() {\n"
                + prelude
                + f"    if {call}.is_err() {{\n"
                + "        std::process::exit(-1);\n"
                + "    }\n"
                + "}\n"
            )
        termination_calls = {
            "no_args_termination": ("", f"{crate_name}::{entry_module}::main()"),
            "argv_ref_termination": (
                "    let args: Vec<String> = std::env::args().collect();\n",
                f"{crate_name}::{entry_module}::main(&args)",
            ),
            "argv_vec_termination": (
                "    let args: Vec<String> = std::env::args().collect();\n",
                f"{crate_name}::{entry_module}::main(args)",
            ),
            "argc_argv_ref_termination": (
                "    let args: Vec<String> = std::env::args().collect();\n"
                "    let argc = args.len().try_into().expect(\"argument count does not fit translated main parameter\");\n",
                f"{crate_name}::{entry_module}::main(argc, &args)",
            ),
            "argc_argv_vec_termination": (
                "    let args: Vec<String> = std::env::args().collect();\n"
                "    let argc = args.len().try_into().expect(\"argument count does not fit translated main parameter\");\n",
                f"{crate_name}::{entry_module}::main(argc, args)",
            ),
        }
        if style in termination_calls:
            prelude, call = termination_calls[style]
            return (
                "fn main() -> impl std::process::Termination {\n"
                + prelude
                + f"    {call}\n"
                + "}\n"
            )
        if style == "argv_ref_i32":
            return (
                "fn main() {\n"
                "    let args: Vec<String> = std::env::args().collect();\n"
                f"    let code = {crate_name}::{entry_module}::main(&args);\n"
                "    std::process::exit(code);\n"
                "}\n"
            )
        if style == "argv_ref_void":
            return (
                "fn main() {\n"
                "    let args: Vec<String> = std::env::args().collect();\n"
                f"    {crate_name}::{entry_module}::main(&args);\n"
                "}\n"
            )
        if style == "argv_vec_i32":
            return (
                "fn main() {\n"
                "    let args: Vec<String> = std::env::args().collect();\n"
                f"    let code = {crate_name}::{entry_module}::main(args);\n"
                "    std::process::exit(code);\n"
                "}\n"
            )
        if style == "argv_vec_void":
            return (
                "fn main() {\n"
                "    let args: Vec<String> = std::env::args().collect();\n"
                f"    {crate_name}::{entry_module}::main(args);\n"
                "}\n"
            )
        if style == "argc_argv_ref_i32":
            return (
                "fn main() {\n"
                "    let args: Vec<String> = std::env::args().collect();\n"
                "    let argc = args.len().try_into().expect(\"argument count does not fit translated main parameter\");\n"
                f"    let code = {crate_name}::{entry_module}::main(argc, &args);\n"
                "    std::process::exit(code);\n"
                "}\n"
            )
        if style == "argc_argv_ref_void":
            return (
                "fn main() {\n"
                "    let args: Vec<String> = std::env::args().collect();\n"
                "    let argc = args.len().try_into().expect(\"argument count does not fit translated main parameter\");\n"
                f"    {crate_name}::{entry_module}::main(argc, &args);\n"
                "}\n"
            )
        if style == "argc_argv_vec_i32":
            return (
                "fn main() {\n"
                "    let args: Vec<String> = std::env::args().collect();\n"
                "    let argc = args.len().try_into().expect(\"argument count does not fit translated main parameter\");\n"
                f"    let code = {crate_name}::{entry_module}::main(argc, args);\n"
                "    std::process::exit(code);\n"
                "}\n"
            )
        if style == "argc_argv_vec_void":
            return (
                "fn main() {\n"
                "    let args: Vec<String> = std::env::args().collect();\n"
                "    let argc = args.len().try_into().expect(\"argument count does not fit translated main parameter\");\n"
                f"    {crate_name}::{entry_module}::main(argc, args);\n"
                "}\n"
            )
        if style == "no_args_void":
            return (
                "fn main() {\n"
                f"    {crate_name}::{entry_module}::main();\n"
                "}\n"
            )
        return (
            "fn main() {\n"
            f"    std::process::exit({crate_name}::{entry_module}::main());\n"
            "}\n"
        )


class RustProjectExporter:
    """Export archive buckets into temporary Cargo projects."""

    def __init__(
        self,
        *,
        module_source_renderer: Any = None,
        cargo_project_writer: Any = None,
        test_source_classifier: Optional[Callable[[str], bool]] = None,
        verifier: Any = None,
    ):
        self._module_source_renderer = module_source_renderer
        self._cargo_project_writer = cargo_project_writer
        self._test_source_classifier = test_source_classifier
        self.verifier = verifier

    def export_archive_to_project(
        self,
        archive: Dict[str, Dict[str, str]],
        include_files: List[str],
        output_project_path: str,
        crate_name: str = "translation_export",
    ) -> Tuple[bool, str]:
        """Write selected non-test archive modules as a Cargo library project."""
        if not isinstance(archive, dict):
            return False, "archive is not a dict"

        export_sources = [name for name in include_files if name in archive]
        if not export_sources:
            return False, "no exportable source found"

        module_sources, _ = self._render_module_sources(archive, export_sources)
        if not module_sources:
            return False, "no module sources produced"

        writer = self._library_project_writer()
        return writer.write_library_project(
            crate_name=crate_name,
            output_project_path=output_project_path,
            module_sources=module_sources,
        )

    def export_archive_to_executable_project(
        self,
        archive: Dict[str, Dict[str, str]],
        include_files: List[str],
        output_project_path: str,
        crate_name: str = "translation_export",
        entry_source: str = "main",
        main_signature: Optional[Dict[str, str]] = None,
        binary_wrapper_source: Optional[str] = None,
    ) -> Tuple[bool, str]:
        """Write selected archive modules as a Cargo library plus binary wrapper."""
        if not isinstance(archive, dict):
            return False, "archive is not a dict"

        export_sources = [name for name in include_files if name in archive]
        if not export_sources:
            return False, "no exportable source found"

        module_sources, _ = self._render_module_sources(archive, export_sources)
        if not module_sources:
            return False, "no module sources produced"

        module_names = RustModuleNameRegistry(archive.keys())
        entry_module = module_names.module_for_source(entry_source)
        if entry_module not in module_sources:
            return False, f"entry source is not exportable: {entry_source}"

        writer = self._library_project_writer()
        if not hasattr(writer, "write_executable_project"):
            return False, "cargo project writer does not support executable export"
        return writer.write_executable_project(
            crate_name=crate_name,
            output_project_path=output_project_path,
            module_sources=module_sources,
            entry_module=entry_module,
            main_signature=main_signature or {"style": "no_args_i32"},
            binary_wrapper_source=binary_wrapper_source,
        )

    def export_archive_tests_to_project(
        self,
        archive: Dict[str, Dict[str, str]],
        include_test_files: List[str],
        output_project_path: str,
        crate_name: str,
    ) -> Tuple[bool, str]:
        """Write translated test modules under `tests/` for `cargo test`."""
        if not isinstance(archive, dict):
            return False, "archive is not a dict"

        test_sources = [
            name
            for name in include_test_files
            if name in archive and self._is_exportable_test_source(name)
        ]
        if not test_sources:
            return False, "no exportable test source found"

        module_sources, _ = self._render_module_sources(archive, test_sources)
        if not module_sources:
            return False, "no test module sources produced"

        tests_dir = os.path.join(output_project_path, "tests")
        os.makedirs(tests_dir, exist_ok=True)

        rendered = 0
        module_names = RustModuleNameRegistry(archive.keys())
        for source_name in test_sources:
            module_name = module_names.module_for_source(source_name)
            module_text = (module_sources.get(module_name) or "").strip()
            if not module_text:
                continue

            normalized_lines: List[str] = []
            has_timeout_import = False
            for raw in module_text.splitlines():
                stripped = raw.strip()
                if stripped == "#![allow(warnings)]":
                    continue
                line = self._rewrite_integration_test_paths(
                    raw,
                    crate_name=crate_name,
                    test_module=module_name,
                )
                if line.strip().startswith("use ntest::timeout"):
                    has_timeout_import = True
                normalized_lines.append(line)

            annotated_lines = self._ensure_test_attributes(normalized_lines)

            test_body = "\n".join(annotated_lines).strip()
            if not test_body:
                continue

            if not has_timeout_import and "#[timeout(" in test_body:
                test_body = "use ntest::timeout;\n\n" + test_body

            rendered_text = f"{test_body}\n"
            test_path = os.path.join(tests_dir, f"{module_name}.rs")
            with open(test_path, "w", encoding="utf-8") as tf:
                tf.write(rendered_text)
            rendered += 1

        if rendered == 0:
            return False, "no non-empty tests rendered"
        return True, f"exported {rendered} test modules"

    @staticmethod
    def _rewrite_integration_test_paths(
        line: str,
        *,
        crate_name: str,
        test_module: str,
    ) -> str:
        """Map archive module paths into one Cargo integration-test crate.

        Each file under ``tests/`` is its own crate. A path to the test source
        currently being rendered therefore refers to ``self``, while paths to
        translated library modules refer to the generated library crate.
        """
        rewritten = re.sub(
            rf"(?<![A-Za-z0-9_])crate::{re.escape(test_module)}(?=::|\b)",
            "self",
            str(line or ""),
        )
        return re.sub(
            r"(?<![A-Za-z0-9_])crate::",
            f"{crate_name}::",
            rewritten,
        )

    @staticmethod
    def _ensure_test_attributes(lines: List[str]) -> List[str]:
        """Add ``#[test]`` only when the function's attribute block lacks it."""
        annotated: List[str] = []
        pending_test_attr = False
        test_fn_pattern = re.compile(
            r"^(?:(?:pub(?:\s*\([^)]*\))?)\s+)?"
            r"(?:(?:async|unsafe|const|extern\s+\"[^\"]+\")\s+)*"
            r"fn\s+test_[A-Za-z0-9_]*\b"
        )
        for line in lines:
            stripped = line.strip()
            if re.fullmatch(r"#\s*\[\s*test\s*\]", stripped):
                pending_test_attr = True
                annotated.append(line)
                continue
            if stripped.startswith("#[") or stripped.startswith("///"):
                annotated.append(line)
                continue
            if not stripped or stripped.startswith("//"):
                annotated.append(line)
                continue
            if test_fn_pattern.match(stripped):
                if not pending_test_attr:
                    annotated.append("#[test]")
                annotated.append(line)
                pending_test_attr = False
                continue
            annotated.append(line)
            pending_test_attr = False
        return annotated

    def _render_module_sources(
        self,
        archive: Dict[str, Dict[str, str]],
        include_files: List[str],
    ) -> Tuple[Dict[str, str], Any]:
        """Render source buckets through the injected renderer or legacy seam."""
        if self._module_source_renderer is not None:
            return self._module_source_renderer.build_module_sources(archive, include_files)
        if hasattr(self, "_build_module_sources"):
            return self._build_module_sources(archive, include_files)
        return {}, ["module source renderer is not configured"]

    def _library_project_writer(self) -> Any:
        if self._cargo_project_writer is not None:
            return self._cargo_project_writer
        return CargoProjectWriter(verifier=getattr(self, "verifier", None))

    def _is_exportable_test_source(self, source_name: str) -> bool:
        if self._test_source_classifier is not None:
            return bool(self._test_source_classifier(source_name))
        if hasattr(self, "_is_test_source"):
            return bool(self._is_test_source(source_name))
        normalized = str(source_name or "").replace("\\", "/").lower()
        return normalized.startswith("tests/") or normalized.endswith("_test") or "/tests/" in normalized
