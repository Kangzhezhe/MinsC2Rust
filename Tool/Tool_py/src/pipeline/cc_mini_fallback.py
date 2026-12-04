"""CC-MINI fallback and SWE-style repair support.

This is a core capability, not optional glue. The main pipeline calls into this
module when ordinary LLM repair cannot make progress or when runtime test
feedback needs a sandboxed Cargo project plus command/debug tooling.
"""

import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir, os.pardir)))

from utils import (
    build_rust_ast_inventory,
    dedupe_non_function_content,
    is_rust_snippet_brace_balanced,
    normalize_rust_module_name,
    split_rust_code_structural,
)
from pipeline.stats import (
    increment_roundtrip_verify_failure_count,
    increment_roundtrip_verify_success_count,
    record_ast_split_result,
)
from pipeline.rust_archive import RustArchiveBuilder
from pipeline.rust_module_names import (
    RustModuleNameRegistry,
    rust_module_source_filename,
)
from pipeline.cargo_manifest_policy import CargoManifestPolicy
from pipeline.function_retirement import (
    NON_RETIRABLE_FUNCTION_NAMES,
    has_retirement_marker,
    validate_retired_placeholder,
)
from pipeline.function_identity import (
    canonical_rust_identifier,
    rust_identifier_spelling,
)


class CcMiniFallbackCoordinator:
    """CC-MINI assisted repair behavior used by `TranslationPipeline`."""

    @staticmethod
    def _materialize_rejected_draft_evidence(
        sandbox_dir: str,
        rejected_draft_context: str,
    ) -> str:
        """Persist an untrusted model draft outside Cargo's compiled sources."""
        if not str(rejected_draft_context or "").strip():
            return ""
        evidence_dir = Path(sandbox_dir) / "repair_evidence"
        evidence_dir.mkdir(parents=True, exist_ok=True)
        evidence_path = evidence_dir / "rejected_target_draft.txt"
        if evidence_path.exists():
            evidence_path.chmod(0o644)
        evidence_path.write_text(
            str(rejected_draft_context).rstrip() + "\n",
            encoding="utf-8",
        )
        evidence_path.chmod(0o444)
        return str(evidence_path.relative_to(Path(sandbox_dir)))

    def _materialize_c_evidence(self, sandbox_dir: str) -> Dict[str, Any]:
        params = getattr(self, "params", {}) or {}
        manifest_path = Path(str(params.get("target_manifest_path", "") or ""))
        if not manifest_path.is_file():
            return {}
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"cannot read target manifest for C evidence: {exc}") from exc
        if not isinstance(manifest, dict):
            raise RuntimeError("target manifest for C evidence must be a JSON object")

        source_root = Path(
            str(manifest.get("source_root", "") or params.get("c_source_root", "") or ".")
        ).resolve(strict=False)
        original_paths = [
            Path(str(raw)).resolve(strict=False)
            for raw in manifest.get("source_files", [])
            if str(raw) and Path(str(raw)).is_file()
        ]
        evidence_root = Path(sandbox_dir) / "c_evidence"
        if evidence_root.exists():
            for path in sorted(evidence_root.rglob("*")):
                if path.is_dir():
                    path.chmod(0o755)
            evidence_root.chmod(0o755)
            shutil.rmtree(evidence_root)
        (evidence_root / "original").mkdir(parents=True)
        (evidence_root / "preprocessed").mkdir()
        (evidence_root / "declarations").mkdir()
        (evidence_root / "build").mkdir()

        copied_original = []
        for source in original_paths:
            try:
                relative = source.relative_to(source_root)
            except ValueError:
                digest = hashlib.sha256(str(source).encode("utf-8")).hexdigest()[:12]
                relative = Path("external") / f"{digest}-{source.name}"
            destination = evidence_root / "original" / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
            copied_original.append({"source": str(source), "evidence": str(destination.relative_to(evidence_root))})

        copied_sidecars = []
        for sidecar in getattr(getattr(self, "data_manager", None), "declaration_sidecars", []) or []:
            if (
                not isinstance(sidecar, dict)
                or sidecar.get("status") not in {"pass", "partial"}
            ):
                continue
            owner = re.sub(r"[^0-9A-Za-z_.-]+", "_", str(sidecar.get("owner", "source") or "source"))
            declaration_path = evidence_root / "declarations" / f"{owner}.json"
            declaration_path.write_text(
                json.dumps(sidecar, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            translation_unit = Path(str(sidecar.get("translation_unit", "") or ""))
            if translation_unit.is_file():
                preprocessed_path = evidence_root / "preprocessed" / f"{owner}.c"
                shutil.copy2(translation_unit, preprocessed_path)
            copied_sidecars.append(owner)

        build_files = [manifest_path]
        normalized_path = Path(str(params.get("normalized_compile_commands_path", "") or ""))
        if normalized_path.is_file():
            build_files.append(normalized_path)
        for build_file in build_files:
            shutil.copy2(build_file, evidence_root / "build" / build_file.name)

        evidence_manifest = {
            "schema_version": 1,
            "read_only": True,
            "target": str(manifest.get("target", "") or ""),
            "source_root": str(source_root),
            "original_files": copied_original,
            "declaration_owners": copied_sidecars,
        }
        (evidence_root / "manifest.json").write_text(
            json.dumps(evidence_manifest, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        for path in sorted(evidence_root.rglob("*"), reverse=True):
            path.chmod(0o555 if path.is_dir() else 0o444)
        evidence_root.chmod(0o555)
        return {
            "original_paths": [str(path) for path in original_paths],
            "original_fingerprint": self._fingerprint_c_evidence(original_paths),
            "evidence_root": str(evidence_root),
            "evidence_fingerprint": self._fingerprint_c_evidence(
                [path for path in evidence_root.rglob("*") if path.is_file()]
            ),
        }

    @staticmethod
    def _fingerprint_c_evidence(paths: List[Path]) -> str:
        digest = hashlib.sha256()
        for path in sorted((Path(path).resolve(strict=False) for path in paths), key=str):
            digest.update(str(path).encode("utf-8", errors="replace"))
            digest.update(b"\0")
            try:
                digest.update(path.read_bytes())
            except OSError as exc:
                digest.update(f"<unreadable:{type(exc).__name__}:{exc}>".encode("utf-8"))
            digest.update(b"\0")
        return digest.hexdigest()

    def _validate_c_evidence_snapshot(self, snapshot: Dict[str, Any]) -> str:
        if not snapshot:
            return ""
        original_paths = [Path(path) for path in snapshot.get("original_paths", [])]
        if self._fingerprint_c_evidence(original_paths) != snapshot.get("original_fingerprint"):
            return "original C evidence changed during CC-MINI repair"
        evidence_root = Path(str(snapshot.get("evidence_root", "") or ""))
        evidence_paths = [path for path in evidence_root.rglob("*") if path.is_file()]
        if self._fingerprint_c_evidence(evidence_paths) != snapshot.get("evidence_fingerprint"):
            return "read-only C evidence copy changed during CC-MINI repair"
        return ""

    @staticmethod
    def _retirement_policy_note() -> str:
        blocked = ", ".join(sorted(NON_RETIRABLE_FUNCTION_NAMES))
        if not blocked:
            return ""
        return (
            f"不可退休函数：{blocked}。这些函数是入口或系统保留函数，必须保留真实实现；"
            "不得使用 translation-retired 占位体，也不得通过删除/改名绕过。\n"
        )

    @staticmethod
    def _implicit_function_deletions(
        before: Dict[str, Dict[str, str]],
        after: Dict[str, Dict[str, str]],
        owners: List[str],
    ) -> List[str]:
        def function_names(bucket: Dict[str, str]) -> set[str]:
            names: set[str] = set()
            for archive_key, code in (bucket or {}).items():
                inventory = build_rust_ast_inventory(str(code or ""))
                ast_names = {
                    canonical_rust_identifier(item.name)
                    for item in (inventory or [])
                    if item.item_type == "Function" and item.name
                }
                if ast_names:
                    names.update(ast_names)
                elif archive_key != "extra":
                    names.add(canonical_rust_identifier(archive_key))
            return names

        removed: List[str] = []
        for owner in owners:
            before_bucket = before.get(owner, {}) or {}
            after_bucket = after.get(owner, {}) or {}
            before_names = function_names(before_bucket)
            after_names = function_names(after_bucket)
            removed.extend(
                f"{owner}::{name}"
                for name in sorted(before_names - after_names)
            )
        return removed

    @staticmethod
    def _normalize_stale_retirement_metadata(
        module_text: str,
    ) -> Tuple[str, List[str]]:
        """Remove retirement docs left on functions with real implementations."""
        split = split_rust_code_structural(str(module_text or ""), tmp_dir=None)
        normalized_module = str(module_text or "")
        normalized_functions: List[str] = []
        for function_name, function_code in split.function_content_dict.items():
            if not has_retirement_marker(function_code):
                continue
            if re.search(r"\b(?:unimplemented|todo)!\s*\(", function_code):
                continue
            normalized_code = re.sub(
                r"(?m)^\s*///\s*\[translation-retired(?:\]|:[^\]\r\n]*\])\s*\r?\n?",
                "",
                function_code,
            )
            normalized_code = re.sub(
                r"(?m)^\s*///\s*(?:Reason|Caller action):[^\r\n]*\r?\n?",
                "",
                normalized_code,
            )
            if normalized_code == function_code:
                continue
            normalized_module = normalized_module.replace(
                function_code,
                normalized_code,
                1,
            )
            normalized_functions.append(canonical_rust_identifier(function_name))
        return normalized_module, normalized_functions

    @staticmethod
    def _archive_has_required_target(
        archive: Dict[str, Dict[str, str]],
        source_name: str,
        func_name: str,
    ) -> bool:
        """Return whether a function-level archive actually defines its target."""
        target = canonical_rust_identifier(func_name)
        if not target or target == "__source_complete__":
            return True
        bucket = (archive or {}).get(source_name, {}) or {}
        function_pattern = re.compile(
            rf"\bfn\s+(?:r#)?{re.escape(target)}\b"
        )
        for stored_name, code in bucket.items():
            if stored_name == "extra":
                continue
            if canonical_rust_identifier(stored_name) != target:
                continue
            if function_pattern.search(str(code or "")):
                return True
        return False

    @staticmethod
    def _normalize_cc_mini_workspace_paths(text: str, sandbox_dir: str) -> str:
        """Map stale verifier paths in diagnostics onto the active sandbox."""
        raw = str(text or "")
        workspace = os.path.abspath(str(sandbox_dir or ""))
        if not raw or not workspace:
            return raw
        verify_parent = os.path.dirname(workspace)
        stale_workspace_pattern = re.compile(
            re.escape(verify_parent)
            + r"/cargo_verify(?:_swe)?_[A-Za-z0-9_.-]+"
        )
        return stale_workspace_pattern.sub(workspace, raw)

    def _invalid_retirement_placeholders(
        self,
        archive: Dict[str, Dict[str, str]],
        owners: List[str],
    ) -> List[str]:
        invalid: List[str] = []
        for owner in owners:
            for name, code in (archive.get(owner, {}) or {}).items():
                if name == "extra" or not has_retirement_marker(code):
                    continue
                error = validate_retired_placeholder(
                    code,
                    is_test=(
                        bool(re.search(r"(?m)^\s*#\s*\[\s*test\s*\]", str(code or "")))
                        or (
                            self._is_test_source(owner)
                            and str(name or "").startswith("test_")
                        )
                    ),
                )
                if error:
                    invalid.append(f"{owner}::{name}: {error}")
        return invalid

    @staticmethod
    def _install_required_target_guard(
        module_path: str,
        func_name: str,
    ) -> Tuple[str, str]:
        """Make Cargo fail until the current fallback target exists."""
        name = str(func_name or "").strip()
        if not name or name == "__source_complete__":
            return "", ""
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            return "", f"invalid required target function name: {name}"
        try:
            with open(module_path, "r", encoding="utf-8") as f:
                module_text = f.read()
        except OSError as exc:
            return "", f"cannot read target module for required-function guard: {exc}"
        guard_id = hashlib.sha256(name.encode("utf-8", errors="ignore")).hexdigest()[:12]
        rust_name = rust_identifier_spelling(name)
        guard = (
            f"\n// [translation-required-target:{name}]\n"
            "#[allow(unused_imports)]\n"
            f"use self::{rust_name} as __translation_required_target_{guard_id};\n"
            f"// [translation-required-target-end:{name}]\n"
        )
        if guard in module_text:
            return guard, ""
        try:
            with open(module_path, "w", encoding="utf-8") as f:
                f.write(module_text.rstrip() + "\n" + guard)
        except OSError as exc:
            return "", f"cannot write required-function guard: {exc}"
        return guard, ""

    def _validate_and_remove_required_target_guard(
        self,
        *,
        module_path: str,
        source_name: str,
        func_name: str,
        guard: str,
    ) -> str:
        if not guard:
            return ""
        try:
            with open(module_path, "r", encoding="utf-8") as f:
                module_text = f.read()
        except OSError as exc:
            return f"cannot read guarded target module: {exc}"
        guard_present = guard in module_text
        _, rebuild_error = self._rebuild_bucket_from_module_text(
            source_name,
            module_text,
            required_func=func_name,
        )
        if rebuild_error:
            return rebuild_error
        try:
            with open(module_path, "w", encoding="utf-8") as f:
                cleaned = module_text.replace(guard, "") if guard_present else module_text
                f.write(cleaned.rstrip() + "\n")
        except OSError as exc:
            return f"cannot remove required-function guard: {exc}"
        return ""

    def _build_module_sources_with_accepted(
        self,
        archive: Dict[str, Dict[str, str]],
        include_files: List[str],
        accepted_sources: Dict[str, str],
    ) -> Tuple[Dict[str, str], Dict[str, str]]:
        """Build a verification snapshot with repaired files kept byte-exact."""
        module_sources, module_to_source = self._build_module_sources(
            archive,
            include_files,
        )
        for module_name, source_name in module_to_source.items():
            accepted = (accepted_sources or {}).get(source_name)
            if accepted is not None:
                module_sources[module_name] = accepted
        return module_sources, module_to_source

    def _cc_mini_archive_scope_snapshot(
        self,
        archive: Dict[str, Dict[str, str]],
        source_name: str,
        include_files: List[str],
    ) -> Tuple[List[str], Dict[str, str], Dict[str, str]]:
        """Resolve the one archive scope used by every CC-MINI repair phase."""
        scope = self._collect_archive_verify_sources(
            archive,
            source_name,
            include_files,
        )
        if not scope:
            scope = [source_name]
        module_sources, module_to_source = self._build_module_sources(archive, scope)
        return list(scope), module_sources, module_to_source

    @staticmethod
    def _missing_sandbox_scope_modules(
        sandbox_dir: str,
        module_sources: Dict[str, str],
    ) -> List[str]:
        src_dir = os.path.join(sandbox_dir, "src")
        return [
            module_name
            for module_name in module_sources
            if not os.path.isfile(
                os.path.join(src_dir, rust_module_source_filename(module_name))
            )
        ]

    def _rebuild_cc_mini_scope_from_sandbox(
        self,
        *,
        sandbox_dir: str,
        source_name: str,
        func_name: str,
        base_archive: Dict[str, Dict[str, str]],
        base_module_sources: Dict[str, str],
        module_to_source: Dict[str, str],
    ) -> Tuple[Optional[Dict[str, Dict[str, str]]], Dict[str, str], str]:
        """Import every changed module from the exact scope accepted by CC-MINI."""
        candidate_results = copy.deepcopy(base_archive)
        accepted_module_sources: Dict[str, str] = {}
        target_seen = False

        for module_name, owner in module_to_source.items():
            module_filename = rust_module_source_filename(module_name)
            module_path = os.path.join(sandbox_dir, "src", module_filename)
            if not os.path.isfile(module_path):
                return (
                    None,
                    {},
                    f"回灌失败: CC-MINI 验收 scope 缺少模块文件 {module_filename}",
                )
            try:
                with open(module_path, "r", encoding="utf-8") as f:
                    module_text = f.read()
            except Exception as exc:
                return None, {}, f"回灌失败: 读取模块 {module_filename} 失败: {exc}"

            is_target = owner == source_name
            target_seen = target_seen or is_target
            baseline = base_module_sources.get(module_name, "")
            changed = module_text.rstrip() != baseline.rstrip()
            if not is_target and not changed:
                continue

            rebuilt_bucket, rebuilt_error = self._rebuild_bucket_from_module_text(
                owner,
                module_text,
                required_func=func_name if is_target else "",
            )
            if rebuilt_error:
                return None, {}, f"回灌失败: {owner}: {rebuilt_error}"
            if not rebuilt_bucket and module_text.strip():
                return None, {}, f"回灌失败: {owner}: 完整模块无法重建 archive bucket"

            candidate_results[owner] = rebuilt_bucket
            accepted_module_sources[owner] = module_text

        if not target_seen:
            return None, {}, f"回灌失败: 验收 scope 中缺少目标模块 {source_name}"

        removed_functions = self._implicit_function_deletions(
            base_archive,
            candidate_results,
            list(accepted_module_sources),
        )
        if removed_functions:
            return (
                None,
                {},
                "回灌失败: CC-MINI 隐式删除函数身份: "
                + ", ".join(removed_functions[:12])
                + "。请保留原签名；若语义确实应退休，使用标准 retirement placeholder。",
            )

        invalid_retirements = self._invalid_retirement_placeholders(
            candidate_results,
            list(accepted_module_sources),
        )
        if invalid_retirements:
            return None, {}, "回灌失败: 非法 retirement placeholder: " + "; ".join(invalid_retirements[:8])

        return candidate_results, accepted_module_sources, ""

    @staticmethod
    def _archive_fingerprint(archive: Dict[str, Dict[str, str]]) -> str:
        payload = json.dumps(archive or {}, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(payload.encode("utf-8", errors="ignore")).hexdigest()

    def stage_candidate_manifest_sections(
        self,
        archive: Dict[str, Dict[str, str]],
        sections: Dict[str, Any],
    ) -> None:
        staged = getattr(self, "_staged_manifest_sections", None)
        if staged is None:
            staged = {}
            self._staged_manifest_sections = staged
        staged[self._archive_fingerprint(archive)] = copy.deepcopy(sections)

    def stage_candidate_module_sources(
        self,
        archive: Dict[str, Dict[str, str]],
        module_sources: Dict[str, str],
    ) -> None:
        staged = getattr(self, "_staged_module_sources", None)
        if staged is None:
            staged = {}
            self._staged_module_sources = staged
        staged[self._archive_fingerprint(archive)] = copy.deepcopy(module_sources)

    def candidate_module_sources(
        self,
        archive: Dict[str, Dict[str, str]],
    ) -> Optional[Dict[str, str]]:
        staged = getattr(self, "_staged_module_sources", None)
        if not isinstance(staged, dict):
            return None
        sources = staged.get(self._archive_fingerprint(archive))
        return copy.deepcopy(sources) if isinstance(sources, dict) else None

    def discard_candidate_module_sources(
        self,
        archive: Dict[str, Dict[str, str]],
    ) -> None:
        staged = getattr(self, "_staged_module_sources", None)
        if isinstance(staged, dict):
            staged.pop(self._archive_fingerprint(archive), None)

    def consume_candidate_manifest_sections(
        self,
        archive: Dict[str, Dict[str, str]],
    ) -> Optional[Dict[str, Any]]:
        staged = getattr(self, "_staged_manifest_sections", None)
        if not isinstance(staged, dict):
            return None
        return staged.pop(self._archive_fingerprint(archive), None)

    def candidate_manifest_sections(
        self,
        archive: Dict[str, Dict[str, str]],
    ) -> Optional[Dict[str, Any]]:
        staged = getattr(self, "_staged_manifest_sections", None)
        if not isinstance(staged, dict):
            return None
        sections = staged.get(self._archive_fingerprint(archive))
        return copy.deepcopy(sections) if isinstance(sections, dict) else None

    def discard_candidate_manifest_sections(
        self,
        archive: Dict[str, Dict[str, str]],
    ) -> None:
        staged = getattr(self, "_staged_manifest_sections", None)
        if isinstance(staged, dict):
            staged.pop(self._archive_fingerprint(archive), None)

    @staticmethod
    def _read_cargo_manifest(project_root: str) -> Tuple[str, str]:
        cargo_path = os.path.join(project_root, "Cargo.toml")
        try:
            with open(cargo_path, "r", encoding="utf-8") as f:
                return f.read(), ""
        except Exception as exc:
            return "", f"读取 Cargo.toml 失败: {exc}"

    @staticmethod
    def _collapse_whitespace(text: str) -> str:
        """Normalize command text before comparing acceptance commands."""
        return " ".join(str(text or "").split())

    @staticmethod
    def _extract_rust_function_name_from_code(code: str) -> str:
        text = (code or "").strip()
        if not text:
            return ""
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or stripped.startswith("//"):
                continue
            match = re.search(r"\bfn\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(", stripped)
            return match.group(1) if match else ""
        return ""

    def _ensure_swe_runtime_debug_tool(self, agent) -> None:
        """Expose the Rust debug helper to the active CC-MINI agent session."""
        if agent is None:
            return

        toolset = getattr(agent, "toolset", None)
        if toolset is not None and hasattr(toolset, "debug_script_dependency_overrides"):
            toolset.debug_script_dependency_overrides.clear()
            toolset.debug_script_dependency_overrides.update(self.project_dependency_overrides)

        tools_map = getattr(agent, "tools", {}) or {}
        if "run_rust_debug_script" in tools_map:
            return
        debug_tool = getattr(toolset, "run_rust_debug_script", None)
        if debug_tool is None:
            return
        existing_tools = list(tools_map.values())
        existing_names = {getattr(t, "__name__", "") for t in existing_tools}
        if "run_rust_debug_script" not in existing_names:
            existing_tools.append(debug_tool)
        try:
            agent.register_tools(existing_tools)
            self.logger.info("[CC-MINI-TOOL-ENABLE] runtime debug tool enabled for current CC-MINI session")
        except Exception as exc:
            self.logger.info(f"[CC-MINI-TOOL-ENABLE-FAIL] runtime debug tool err={exc}")

    def _verify_runtime_roundtrip_archive(
        self,
        *,
        archive: Dict[str, Dict[str, str]],
        export_sources: List[str],
        test_sources: List[str],
        crate_name: str,
        label: str,
    ) -> Tuple[bool, str]:
        base_tmp_dir = os.path.abspath(getattr(self.verifier, "base_tmp_dir", tempfile.gettempdir()))
        os.makedirs(base_tmp_dir, exist_ok=True)
        timeout = int(getattr(self, "test_runtime_check_timeout_seconds", 120) or 120)

        with tempfile.TemporaryDirectory(
            prefix=f"roundtrip_runtime_{normalize_rust_module_name(label)}_",
            dir=base_tmp_dir,
        ) as roundtrip_root:
            ok, msg = self.export_archive_to_project(
                archive=archive,
                include_files=export_sources,
                output_project_path=roundtrip_root,
                crate_name=crate_name,
            )
            if not ok:
                increment_roundtrip_verify_failure_count()
                return False, f"round-trip cargo test export src failed: {msg}"

            test_ok, test_msg = self.export_archive_tests_to_project(
                archive=archive,
                include_test_files=test_sources,
                output_project_path=roundtrip_root,
                crate_name=crate_name,
            )
            if not test_ok:
                increment_roundtrip_verify_failure_count()
                return False, f"round-trip cargo test export tests failed: {test_msg}"

            try:
                env = os.environ.copy()
                shared_target_dir = os.path.join(base_tmp_dir, "cargo_target_shared")
                os.makedirs(shared_target_dir, exist_ok=True)
                env["CARGO_TARGET_DIR"] = shared_target_dir
                proc = subprocess.run(
                    ["cargo", "test", "--quiet"],
                    cwd=roundtrip_root,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    check=False,
                    timeout=timeout,
                    env=env,
                )
            except subprocess.TimeoutExpired:
                increment_roundtrip_verify_failure_count()
                return False, f"round-trip cargo test timeout after {timeout}s"

            output = "\n".join([(proc.stderr or "").strip(), (proc.stdout or "").strip()]).strip()
            if proc.returncode == 0:
                increment_roundtrip_verify_success_count()
                self.logger.info(f"[ROUNDTRIP-TEST-PASS] {label} cargo test passed")
                return True, "round-trip cargo test passed"

            increment_roundtrip_verify_failure_count()
            return (
                False,
                "round-trip cargo test failed: "
                + self._clip_text(output or f"returncode={proc.returncode}", 1600),
            )

    def _rebuild_runtime_candidate_from_project(
        self,
        *,
        archive: Dict[str, Dict[str, str]],
        export_sources: List[str],
        test_sources: List[str],
        module_names: RustModuleNameRegistry,
        project_root: str,
        tests_dir: str,
        crate_name: str,
        source_name: str,
        func_name: str,
        source_level: bool,
    ) -> Tuple[
        Optional[Dict[str, Dict[str, str]]],
        Dict[str, str],
        str,
    ]:
        """Rebuild and structurally validate a runtime-repaired workspace."""
        candidate_results = copy.deepcopy(archive)
        accepted_module_sources: Dict[str, str] = {}

        for src in export_sources:
            src_module = module_names.module_for_source(src)
            src_path = os.path.join(
                project_root,
                "src",
                rust_module_source_filename(src_module),
            )
            if not os.path.isfile(src_path):
                continue
            try:
                with open(src_path, "r", encoding="utf-8") as f:
                    module_text = f.read()
                accepted_module_sources[src] = module_text
                rebuilt_bucket, rebuilt_error = self._rebuild_bucket_from_module_text(
                    src,
                    module_text,
                )
                if rebuilt_error or not rebuilt_bucket:
                    continue
                candidate_results[src] = rebuilt_bucket
            except Exception:
                continue

        rebuilt_current_test = False
        for test_src in test_sources:
            test_module = module_names.module_for_source(test_src)
            test_path = os.path.join(tests_dir, f"{test_module}.rs")
            if not os.path.isfile(test_path):
                continue
            try:
                with open(test_path, "r", encoding="utf-8") as f:
                    test_text = f.read()
                test_text = test_text.replace(f"use {crate_name}::", "use crate::")
                test_text = test_text.replace(f"{crate_name}::", "crate::")
                accepted_module_sources[test_src] = test_text
                rebuilt_bucket, rebuild_error = self._rebuild_bucket_from_module_text(
                    test_src,
                    test_text,
                    required_func=(
                        "" if source_level or test_src != source_name else func_name
                    ),
                )
                if rebuild_error or not rebuilt_bucket:
                    if test_src == source_name:
                        return (
                            None,
                            {},
                            "测试模块回灌失败: "
                            + (rebuild_error or "empty rebuilt bucket"),
                        )
                    self.logger.info(
                        f"[TEST-REBUILD-SKIP] {test_src} "
                        f"error={rebuild_error or 'empty rebuilt bucket'}"
                    )
                    continue
                candidate_results[test_src] = rebuilt_bucket
                if test_src == source_name:
                    rebuilt_current_test = True
            except Exception as exc:
                if test_src == source_name:
                    return None, {}, f"读取测试模块失败: {exc}"
                self.logger.info(f"[TEST-REBUILD-SKIP] {test_src} error={exc}")

        removed_functions = self._implicit_function_deletions(
            archive,
            candidate_results,
            list(accepted_module_sources),
        )
        if removed_functions:
            return (
                None,
                {},
                "隐式删除函数身份: "
                + ", ".join(removed_functions[:12])
                + "。请恢复原函数名和签名；若确需退休，改用标准 retirement placeholder。",
            )

        invalid_retirements = self._invalid_retirement_placeholders(
            candidate_results,
            list(accepted_module_sources),
        )
        if invalid_retirements:
            return (
                None,
                {},
                "非法 retirement placeholder: "
                + "; ".join(invalid_retirements[:8]),
            )

        if not rebuilt_current_test:
            return None, {}, "当前测试模块未能从修复后的 workspace 重建"

        return candidate_results, accepted_module_sources, ""

    def _request_same_cc_mini_acceptance_repair(
        self,
        *,
        agent,
        label: str,
        compile_cmd: str,
        acceptance_error: str,
    ) -> Tuple[bool, str, str]:
        """Let the active CC-MINI instance repair one deterministic rejection."""
        task = "".join(
            [
                "系统验收拒绝了当前 workspace 中刚才的候选。Cargo 成功不足以回灌；",
                "请继续编辑当前文件并修复下面的确定性结构错误，不要只解释或重复提交原候选。\n",
                "系统验收错误：\n",
                self._clip_text(acceptance_error, 4000),
                "\n",
                self._retirement_policy_note(),
                "\n修复后重新原样执行验收命令：",
                compile_cmd,
                "\n",
            ]
        )
        self.logger.info(
            f"[CC-MINI-ACCEPTANCE-REPAIR-REQ] {label} same_instance=1 correction=1/1"
        )
        try:
            result = agent.run_task(
                task,
                acceptance_criteria=[
                    f"必须直接执行 `{compile_cmd}` 且返回码为0并且无编译错误",
                    "必须修复系统给出的结构/retirement 验收错误后才能结束",
                ],
            )
        except Exception as exc:
            return False, "", f"当前 CC-MINI 验收纠正调用异常: {exc}"

        summary = self._summarize_cc_mini_agent_result(result)
        protocol_ok, protocol_error = self._validate_swe_acceptance_command(
            result,
            compile_cmd,
        )
        if not protocol_ok:
            return False, summary, "当前 CC-MINI 验收纠正未执行指定命令: " + protocol_error

        try:
            rerun = agent.toolset.run_command(compile_cmd)
        except Exception as exc:
            return False, summary, f"当前 CC-MINI 验收纠正复验异常: {exc}"
        if int((rerun or {}).get("returncode", 1)) != 0 or self._cargo_output_has_error_markers(rerun):
            return (
                False,
                summary,
                "当前 CC-MINI 验收纠正后 Cargo 仍失败: "
                + self._summarize_tool_output(rerun, max_lines=40),
            )
        return True, summary, ""

    def _run_test_module_with_optional_swe_repair(
        self,
        *,
        test_source_name: str,
        source_name: str,
        func_name: str,
        include_files: List[str],
        archive: Dict[str, Dict[str, str]],
        source_level: bool = False,
    ) -> Tuple[bool, str, Optional[Dict[str, Dict[str, str]]]]:
        """Run translated Rust tests and optionally let CC-MINI repair failures."""
        if not self.test_runtime_check_enabled:
            return True, "runtime test check disabled", None
        runtime_mode = str(getattr(self, "test_runtime_check_mode", "function") or "function").strip().lower()
        if runtime_mode == "off":
            return True, "runtime test check disabled", None
        if runtime_mode == "source_complete" and not source_level:
            return True, "runtime test check deferred to source completion", None
        if runtime_mode == "function" and source_level:
            return True, "source-level runtime test check disabled in function mode", None
        if not self._is_test_source(source_name):
            return True, "non-test source", None
        if not source_level and not func_name.startswith("test_"):
            return True, "non-test function", None

        project_root = os.path.join(
            os.path.abspath(getattr(self.verifier, "base_tmp_dir", tempfile.gettempdir())),
            "verify_project_runtime",
            normalize_rust_module_name(test_source_name),
            normalize_rust_module_name(source_name),
        )
        os.makedirs(project_root, exist_ok=True)

        # Runtime check now executes full `cargo test`, so sandbox must always contain
        # the full non-test crate surface (all src modules), not only current include scope.
        export_sources = [
            name for name in archive.keys() if not self._is_test_source(name)
        ]
        if not export_sources:
            return False, "runtime test check skipped: no exportable src modules", None

        crate_name = "verify_project"
        ok, msg = self.export_archive_to_project(
            archive=archive,
            include_files=export_sources,
            output_project_path=project_root,
            crate_name=crate_name,
        )
        if not ok:
            return False, f"runtime test check export src failed: {msg}", None

        all_test_sources = [name for name in archive.keys() if self._is_test_source(name)]
        if source_name not in all_test_sources:
            all_test_sources.append(source_name)

        test_ok, test_msg = self.export_archive_tests_to_project(
            archive=archive,
            include_test_files=all_test_sources,
            output_project_path=project_root,
            crate_name=crate_name,
        )
        if not test_ok:
            return False, f"runtime test check export tests failed: {test_msg}", None

        tests_dir = os.path.join(project_root, "tests")
        cargo_before, cargo_before_error = self._read_cargo_manifest(project_root)
        if cargo_before_error:
            return False, cargo_before_error, None
        module_names = RustModuleNameRegistry(archive.keys())
        module_name = module_names.module_for_source(source_name)
        test_file = os.path.join(tests_dir, f"{module_name}.rs")
        if not os.path.isdir(tests_dir) or not os.path.isfile(test_file):
            return False, "runtime test check missing verify_project/tests module file", None

        test_cmd = ["cargo", "test", "--quiet"]

        def run_direct_test() -> Tuple[bool, str]:
            try:
                env = os.environ.copy()
                shared_target_dir = os.path.join(
                    os.path.abspath(getattr(self.verifier, "base_tmp_dir", tempfile.gettempdir())),
                    "cargo_target_shared",
                )
                os.makedirs(shared_target_dir, exist_ok=True)
                env["CARGO_TARGET_DIR"] = shared_target_dir

                proc = subprocess.run(
                    test_cmd,
                    cwd=project_root,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    check=False,
                    timeout=self.test_runtime_check_timeout_seconds,
                    env=env,
                )
            except subprocess.TimeoutExpired:
                return False, f"cargo test timeout after {self.test_runtime_check_timeout_seconds}s"
            output = "\n".join([(proc.stderr or "").strip(), (proc.stdout or "").strip()]).strip()
            if proc.returncode == 0:
                return True, "cargo test passed"
            return False, self._clip_text(output or f"cargo test failed returncode={proc.returncode}", 1600)

        passed, detail = run_direct_test()
        if passed:
            return True, detail, None

        if not self.enable_cc_mini_agent_fallback:
            return False, "runtime cargo test failed (no CC-MINI fallback): " + detail, None

        swe_summary = ""
        initial_failure_detail = detail
        max_acceptance_repairs_per_agent = 1
        for attempt in range(1, self.test_runtime_swe_max_attempts + 1):
            agent = self._get_cc_mini_agent_instance(project_root)
            if agent is None:
                return False, "runtime cargo test failed and CC-MINI Agent unavailable: " + detail, None
            self._ensure_swe_runtime_debug_tool(agent)

            scope_label = "测试源" if source_level else "测试模块"
            base_task = "".join(
                [
                    f"当前{scope_label} `{source_name}` 的测试运行失败。请修复工程并确保命令通过。\n",
                    "初始系统复验错误：\n"
                    + self._clip_text(initial_failure_detail, 2400)
                    + "\n",
                    f"测试用例本身的逻辑也可能有问题，允许在有充分理由时修改测试。\n"
                    f"由于代码是从C翻译过来的，如果代码本身在内存上不是Rust风格，允许重构为Rust安全惯用风格\n"
                    "注意：不得删除或改名已有函数。若函数语义已被 safe Rust API 完整取代，或测试依赖已经退休且"
                    "无法再观察的 C 专用机制，可保留原签名并退休。函数前必须写 "
                    "`/// [translation-retired]`、`/// Reason: <单行原因>`、"
                    "`/// Caller action: <单行调用方动作>`，函数体只能是 "
                    "`unimplemented!(\"translation-retired\")`；测试函数还必须保留 #[test] 并添加 #[ignore]。"
                    "不得仅因实现困难或临时编译错误退休函数。合法 retirement 在完整 cargo test 和 round-trip 通过后"
                    "可以回灌。\n",
                    self._retirement_policy_note(),
                    "必须执行并通过：cargo test --quiet\n",
                    "你可以使用工具 `run_rust_debug_script(script_code)` 做行为调试，多设计可复现实验帮助定位错误根因，打印关键中间状态，辅助诊断错误：\n"
                    "- 仅提供脚本正文（不需要 shebang/cargo 头）；工具会自动保存并执行；\n"
                    "- 调试脚本默认优先 `use verify_project::<module>::...` 复用已有模块/类型/函数；\n"
                    "- 若定位困难，可采用半隔离：仅抽取目标函数 + 必需的非函数元素（type/const/static）完整定义到脚本中，其余依赖保持 use 模式；\n"
                    "- 禁止重复定义大量同名 API；如需本地对照实现，请使用 `debug_` 前缀避免同名冲突；\n"
                    "- 符号导入优先参考 tests 文件中的现有 use 语句。\n",
                    "当测试主要约束 C 特有内存模型（如裸指针生命周期、分配器内部计数/limit/allocation_limit 细节）且与 Rust 安全内存语义冲突时，可在给出明确理由后调整测试：\n"
                    "- 调整原则：保留函数功能/语义一致性断言，仅替换删除实现机制耦合断言（memory-model-specific assertions）；\n"
                ]
            )
            acceptance_feedback = ""
            for acceptance_round in range(max_acceptance_repairs_per_agent + 1):
                task = base_task
                if acceptance_feedback:
                    task += (
                        "\n系统刚刚拒绝了当前 workspace 中的上一候选。Cargo 测试通过并不代表可以回灌；"
                        "请继续编辑当前文件，直接修复下面的确定性验收错误，然后重新执行 cargo test。"
                        "不要只解释或重新提交原候选。\n"
                        "系统验收错误：\n"
                        + self._clip_text(acceptance_feedback, 4000)
                        + "\n"
                    )
                    self.logger.info(
                        f"[CC-MINI-ACCEPTANCE-REPAIR-REQ] {test_source_name}:{func_name} "
                        f"attempt={attempt}/{self.test_runtime_swe_max_attempts} "
                        f"same_instance=1 correction={acceptance_round}/{max_acceptance_repairs_per_agent}"
                    )

                try:
                    run_task_result = agent.run_task(
                        task,
                        acceptance_criteria=[
                            "必须执行 `cargo test --quiet` 且返回码为0",
                            "系统还会执行 retirement 格式、函数身份、manifest 和 round-trip 验收；"
                            "任何一项失败都必须在当前 workspace 继续修复",
                        ],
                    )
                    swe_summary = self._summarize_cc_mini_agent_result(run_task_result)
                except Exception as exc:
                    detail = f"CC-MINI run_task 异常: {exc}"
                    break

                try:
                    rerun = agent.toolset.run_command("cargo test --quiet")
                    rc = int((rerun or {}).get("returncode", 1))
                    out = self._summarize_tool_output(rerun, max_lines=60)
                except Exception as exc:
                    rc = 1
                    out = f"复验异常: {exc}"

                if rc != 0:
                    detail = self._clip_text(out, 1600)
                    self.logger.info(
                        f"[TEST-RUNTIME-CC-MINI-FAIL] {test_source_name}:{func_name} "
                        f"attempt={attempt}/{self.test_runtime_swe_max_attempts} "
                        f"correction={acceptance_round}/{max_acceptance_repairs_per_agent} "
                        f"detail={detail[:260]}"
                    )
                    break

                acceptance_error = ""
                cargo_after, cargo_after_error = self._read_cargo_manifest(project_root)
                if cargo_after_error:
                    acceptance_error = cargo_after_error
                    manifest_edit = None
                else:
                    manifest_edit = CargoManifestPolicy.validate_edit(cargo_before, cargo_after)
                    if not manifest_edit.ok:
                        acceptance_error = manifest_edit.message

                candidate_results = None
                accepted_module_sources: Dict[str, str] = {}
                if not acceptance_error:
                    (
                        candidate_results,
                        accepted_module_sources,
                        acceptance_error,
                    ) = self._rebuild_runtime_candidate_from_project(
                        archive=archive,
                        export_sources=export_sources,
                        test_sources=all_test_sources,
                        module_names=module_names,
                        project_root=project_root,
                        tests_dir=tests_dir,
                        crate_name=crate_name,
                        source_name=source_name,
                        func_name=func_name,
                        source_level=source_level,
                    )

                if not acceptance_error and candidate_results is not None and manifest_edit is not None:
                    previous_manifest_sections = copy.deepcopy(
                        getattr(self.verifier, "manifest_sections", {})
                    )
                    if hasattr(self.verifier, "manifest_sections"):
                        self.verifier.manifest_sections = copy.deepcopy(manifest_edit.sections)
                    self.stage_candidate_module_sources(
                        candidate_results,
                        accepted_module_sources,
                    )
                    try:
                        roundtrip_ok, roundtrip_detail = self._verify_runtime_roundtrip_archive(
                            archive=candidate_results,
                            export_sources=export_sources,
                            test_sources=all_test_sources,
                            crate_name=crate_name,
                            label=f"{test_source_name}:{func_name}",
                        )
                    finally:
                        if hasattr(self.verifier, "manifest_sections"):
                            self.verifier.manifest_sections = previous_manifest_sections
                    if not roundtrip_ok:
                        self.discard_candidate_module_sources(candidate_results)
                        acceptance_error = roundtrip_detail
                        self.logger.info(
                            f"[ROUNDTRIP-TEST-FAIL] {test_source_name}:{func_name} "
                            f"detail={roundtrip_detail[:260]}"
                        )

                if not acceptance_error and candidate_results is not None and manifest_edit is not None:
                    self.stage_candidate_manifest_sections(candidate_results, manifest_edit.sections)
                    self.stage_candidate_module_sources(candidate_results, accepted_module_sources)
                    return True, "runtime cargo test passed via CC-MINI", candidate_results

                detail = "CC-MINI cargo test 已通过，但系统回灌验收拒绝候选: " + (
                    acceptance_error or "unknown acceptance error"
                )
                if "非法 retirement placeholder" in detail:
                    self.logger.info(
                        f"[CC-MINI-INVALID-RETIREMENT] {test_source_name}:{func_name} "
                        + detail[:400]
                    )
                elif "隐式删除函数身份" in detail:
                    self.logger.info(
                        f"[CC-MINI-IMPLICIT-FUNCTION-DELETE] {test_source_name}:{func_name} "
                        + detail[:400]
                    )
                self.logger.info(
                    f"[CC-MINI-ACCEPTANCE-REJECT] {test_source_name}:{func_name} "
                    f"attempt={attempt}/{self.test_runtime_swe_max_attempts} "
                    f"correction={acceptance_round}/{max_acceptance_repairs_per_agent} "
                    f"detail={detail[:400]}"
                )
                if acceptance_round < max_acceptance_repairs_per_agent:
                    acceptance_feedback = detail
                    continue
                break

        tail = f"\n[CC-MINI run]\n{swe_summary}" if swe_summary else ""
        return False, "runtime cargo test failed after CC-MINI attempts: " + detail + tail, None

    def _run_source_module_with_optional_swe_repair(
        self,
        *,
        test_source_name: str,
        source_name: str,
        include_files: List[str],
        archive: Dict[str, Dict[str, str]],
    ) -> Tuple[bool, str, Optional[Dict[str, Dict[str, str]]]]:
        return self._run_test_module_with_optional_swe_repair(
            test_source_name=test_source_name,
            source_name=source_name,
            func_name="__source_complete__",
            include_files=include_files,
            archive=archive,
            source_level=True,
        )

    @staticmethod
    def _parse_dependency_overrides_from_cargo_toml(cargo_toml_text: str) -> Dict[str, str]:
        text = str(cargo_toml_text or "")
        if not text.strip():
            return {}

        in_dependencies = False
        overrides: Dict[str, str] = {}
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("[") and line.endswith("]"):
                in_dependencies = line == "[dependencies]"
                continue
            if not in_dependencies:
                continue
            if "=" not in line:
                continue
            name, value = line.split("=", 1)
            dep_name = name.strip()
            dep_value = value.strip()
            if not dep_name or dep_name == "libc":
                continue
            overrides[dep_name] = dep_value
        return overrides

    def _sync_dependency_overrides_to_verifier(self) -> None:
        if hasattr(self.verifier, "dependency_overrides"):
            self.verifier.dependency_overrides = dict(self.project_dependency_overrides)

    def _update_dependency_overrides_from_cargo_toml(
        self,
        cargo_toml_path: str,
        log_label: str = "",
    ) -> int:
        if not cargo_toml_path or not os.path.isfile(cargo_toml_path):
            return 0
        try:
            with open(cargo_toml_path, "r", encoding="utf-8") as f:
                cargo_text = f.read()
        except Exception:
            return 0

        parsed = self._parse_dependency_overrides_from_cargo_toml(cargo_text)
        if not parsed:
            return 0

        changed = 0
        for name, value in parsed.items():
            prev = self.project_dependency_overrides.get(name)
            if prev == value:
                continue
            self.project_dependency_overrides[name] = value
            changed += 1

        if changed > 0:
            self._sync_dependency_overrides_to_verifier()
            self.logger.info(
                f"[DEPENDENCY-OVERRIDE] {log_label} updated={changed} deps={','.join(sorted(parsed.keys())[:12])}"
            )
        return changed

    @staticmethod
    def _summarize_tool_output(result: Dict[str, Any], max_lines: int = 20) -> str:
        if not isinstance(result, dict):
            return str(result)
        stderr = str(result.get("stderr", "") or "").strip()
        stdout = str(result.get("stdout", "") or "").strip()
        combined = "\n".join([part for part in (stderr, stdout) if part]).strip()
        if not combined:
            return "(empty output)"
        return "\n".join(combined.splitlines()[:max_lines])

    def _summarize_cc_mini_agent_result(self, run_task_result: Any) -> str:
        if not isinstance(run_task_result, dict):
            return self._clip_text(str(run_task_result), 1200)

        lines: List[str] = []
        success = bool(run_task_result.get("success", False))
        iterations = run_task_result.get("iterations", "?")
        error_msg = (run_task_result.get("error", "") or "").strip()
        final_response = (run_task_result.get("final_response", "") or "").strip()
        tool_calls = run_task_result.get("tool_calls") or []

        lines.append(f"success={success} iterations={iterations} tool_calls={len(tool_calls)}")
        if error_msg:
            lines.append(f"error={self._clip_text(error_msg, 300)}")
        if final_response:
            lines.append("final_response=")
            lines.append(self._clip_text(final_response, 700))

        for idx, call in enumerate(tool_calls[-5:], start=max(1, len(tool_calls) - 4)):
            if not isinstance(call, dict):
                lines.append(f"tool#{idx}: {self._clip_text(str(call), 260)}")
                continue
            name = str(call.get("name", "")).strip() or "unknown"
            args = self._clip_text(json.dumps(call.get("args", {}), ensure_ascii=False), 220)
            result_text = self._clip_text(str(call.get("result", "") or ""), 280)
            lines.append(f"tool#{idx} {name} args={args}")
            if result_text:
                lines.append(f"tool#{idx} result={result_text}")

        return "\n".join(lines).strip()

    def _cargo_output_has_error_markers(self, result: Any) -> bool:
        if not isinstance(result, dict):
            return False

        stdout = str(result.get("stdout", "") or "")
        stderr = str(result.get("stderr", "") or "")
        combined = "\n".join(part for part in (stderr, stdout) if part)
        if not combined.strip():
            return False

        patterns = [
            r"(?m)^\s*error\[E\d{4}\]:",
            r"(?m)^\s*error:",
            r"(?m)^\s*\[error\]\s*E?\d{0,4}",
            r"\bcould not compile\b",
        ]
        return any(re.search(pat, combined, flags=re.IGNORECASE) for pat in patterns)

    def _validate_swe_acceptance_command(
        self,
        run_task_result: Any,
        compile_cmd: str,
    ) -> Tuple[bool, str]:
        if not isinstance(run_task_result, dict):
            return False, "CC-MINI run_task 缺少可校验的 tool_calls 记录"

        compile_cmd_norm = self._collapse_whitespace(compile_cmd)
        tool_calls = run_task_result.get("tool_calls") or []
        saw_exact = False
        saw_exact_success = False
        saw_exact_error_output = False
        wrapped_commands: List[str] = []

        for call in tool_calls:
            if not isinstance(call, dict):
                continue
            if str(call.get("name", "")).strip() != "run_command":
                continue

            args = call.get("args", {}) or {}
            command = self._collapse_whitespace(str(args.get("command", "") or ""))
            if not command or not compile_cmd_norm or compile_cmd_norm not in command:
                continue

            result = call.get("result", {}) or {}
            try:
                returncode = int(result.get("returncode", 1))
            except Exception:
                returncode = 1

            if command == compile_cmd_norm:
                saw_exact = True
                if returncode == 0:
                    if self._cargo_output_has_error_markers(result):
                        saw_exact_error_output = True
                    else:
                        saw_exact_success = True
            else:
                wrapped_commands.append(command)

        if saw_exact_success:
            return True, ""
        if saw_exact_error_output:
            return False, (
                f"CC-MINI 执行了 `{compile_cmd}` 且返回码为 0，但输出仍包含编译错误标记"
            )
        if saw_exact:
            return False, f"CC-MINI 执行了 `{compile_cmd}`，但返回码非 0"
        if wrapped_commands:
            return False, (
                "CC-MINI 未直接执行保留原始退出码的验收命令；检测到包装命令: "
                + " | ".join(wrapped_commands[:3])
            )
        return False, f"CC-MINI 未执行要求的原始验收命令 `{compile_cmd}`"

    def _compose_regen_prompt_with_swe_notes(
        self,
        base_prompt: str,
        swe_notes: List[str],
    ) -> str:
        if not swe_notes:
            return base_prompt

        rendered_notes: List[str] = []
        recent_notes = swe_notes[-self.swe_regen_assist_max_notes :]
        for idx, note in enumerate(recent_notes, start=1):
            text = self._clip_text(str(note or "").strip(), self.swe_regen_assist_note_max_chars)
            if not text:
                continue
            rendered_notes.append(f"[CC-MINI失败归因#{idx}]\n{text}")

        if not rendered_notes:
            return base_prompt

        return (
            base_prompt
            + "\n\n"
            + "上轮 gen/regen 后 CC-MINI Agent 单次修复失败归因（用于下一轮避免重复）：\n"
            + "\n\n".join(rendered_notes)
            + "\n"
            + "请在本轮显式规避上述失败模式，优先采用与其相反的修复策略。\n"
        )

    def _extract_swe_regen_failure_note(
        self,
        run_task_result: Any,
        summary_feedback: str,
        detailed_feedback: str,
        cargo_check_output: str,
    ) -> str:
        note_lines: List[str] = []

        if summary_feedback:
            note_lines.append("本轮主要失败摘要:")
            note_lines.append(self._clip_text(summary_feedback, 280))

        if detailed_feedback:
            detail = self._strip_cargo_check_raw(detailed_feedback)
            if detail:
                note_lines.append("关键诊断细节:")
                note_lines.append(self._clip_text(detail, 360))

        if isinstance(run_task_result, dict):
            final_response = (run_task_result.get("final_response", "") or "").strip()
            if final_response:
                note_lines.append("CC-MINI Agent 失败分析:")
                note_lines.append(self._clip_text(final_response, 420))

        if cargo_check_output:
            note_lines.append("CC-MINI 复验关键输出:")
            note_lines.append(self._clip_text(cargo_check_output, 360))

        note = "\n".join(note_lines).strip()
        return self._clip_text(note, self.swe_regen_assist_note_max_chars)

    def _refresh_verify_failure_sandbox(
        self,
        test_source_name: str,
        source_name: str,
        func_name: str,
        include_files: List[str],
        archive: Dict[str, Dict[str, str]],
    ):
        refresh_scope = self._collect_archive_verify_sources(archive, source_name, include_files)
        if not refresh_scope:
            refresh_scope = [source_name]

        module_sources, _ = self._build_module_sources(archive, refresh_scope)
        prev_cache_enabled = bool(getattr(self.verifier, "verify_cache_enabled", False))
        prev_keep_sandbox = bool(getattr(self.verifier, "keep_sandbox_on_failure", False))

        try:
            # CC-MINI assist requires a real sandbox path. Bypass verify cache for one refresh.
            self.verifier.verify_cache_enabled = False
            self.verifier.keep_sandbox_on_failure = True
            refreshed = self.verifier.verify_modules(
                module_sources=module_sources,
                crate_name=f"verify_{normalize_rust_module_name(test_source_name)}_swe_refresh",
            )
        except Exception as exc:
            self.logger.info(
                f"[CC-MINI-SANDBOX-REFRESH-FAIL] {test_source_name}:{func_name} err={exc}"
            )
            return None
        finally:
            self.verifier.verify_cache_enabled = prev_cache_enabled
            self.verifier.keep_sandbox_on_failure = prev_keep_sandbox

        self.logger.info(
            f"[CC-MINI-SANDBOX-REFRESH] {test_source_name}:{func_name} success={refreshed.success} diagnostics={len(refreshed.diagnostics)} cache_hit={int(getattr(refreshed, 'cache_hit', False))} sandbox={refreshed.sandbox_dir}"
        )
        return refreshed

    def _materialize_swe_failure_sandbox(
        self,
        test_source_name: str,
        source_name: str,
        func_name: str,
        include_files: List[str],
        archive: Dict[str, Dict[str, str]],
    ) -> str:
        """Create the Cargo sandbox used for CC-MINI failure investigation."""
        scope = self._collect_archive_verify_sources(archive, source_name, include_files)
        if not scope:
            scope = [source_name]

        module_sources, _ = self._build_module_sources(archive, scope)
        base_tmp_dir = os.path.abspath(getattr(self.verifier, "base_tmp_dir", "") or tempfile.gettempdir())
        os.makedirs(base_tmp_dir, exist_ok=True)

        sandbox_dir = tempfile.mkdtemp(prefix="cargo_verify_swe_", dir=base_tmp_dir)
        src_dir = os.path.join(sandbox_dir, "src")
        os.makedirs(src_dir, exist_ok=True)

        try:
            if hasattr(self.verifier, "_write_cargo_project"):
                self.verifier._write_cargo_project(
                    crate_name=f"verify_{normalize_rust_module_name(test_source_name)}_swe_materialized",
                    src_dir=src_dir,
                    module_sources=module_sources,
                )
            else:
                cargo_toml = os.path.join(sandbox_dir, "Cargo.toml")
                with open(cargo_toml, "w", encoding="utf-8") as f:
                    f.write(
                        "[package]\n"
                        "name = \"translation_sandbox\"\n"
                        "version = \"0.1.0\"\n"
                        "edition = \"2021\"\n\n"
                        "[lib]\n"
                        "path = \"src/lib.rs\"\n\n"
                        "[dependencies]\n"
                        "libc = \"0.2\"\n"
                    )

                lib_lines = ["#![allow(warnings)]"]
                for module_name in sorted(module_sources.keys()):
                    module_filename = rust_module_source_filename(module_name)
                    if module_filename != f"{module_name}.rs":
                        lib_lines.append(f'#[path = "{module_filename}"]')
                    lib_lines.append(f"pub mod {module_name};")
                    module_path = os.path.join(src_dir, module_filename)
                    with open(module_path, "w", encoding="utf-8") as mf:
                        mf.write((module_sources[module_name] or "") + "\n")
                with open(os.path.join(src_dir, "lib.rs"), "w", encoding="utf-8") as f:
                    f.write("\n".join(lib_lines) + "\n")
        except Exception:
            try:
                import shutil

                shutil.rmtree(sandbox_dir, ignore_errors=True)
            except Exception:
                pass
            raise

        self.logger.info(
            f"[CC-MINI-SANDBOX-MATERIALIZED] {test_source_name}:{func_name} sandbox={sandbox_dir} scope={len(scope)}"
        )
        return sandbox_dir

    def _attempt_cc_mini_agent_regen_assist(
        self,
        test_source_name: str,
        source_name: str,
        func_name: str,
        include_files: List[str],
        base_archive: Dict[str, Dict[str, str]],
        verify_result,
        summary_feedback: str,
        detailed_feedback: str,
    ) -> Tuple[Optional[Dict[str, Dict[str, str]]], str, str]:
        """Ask CC-MINI to assist a regeneration attempt without taking full ownership."""
        verification_scope, base_module_sources, scope_module_to_source = (
            self._cc_mini_archive_scope_snapshot(
                base_archive,
                source_name,
                include_files,
            )
        )
        sandbox_dir = getattr(verify_result, "sandbox_dir", "")
        if sandbox_dir and os.path.isdir(sandbox_dir):
            missing_modules = self._missing_sandbox_scope_modules(
                sandbox_dir,
                base_module_sources,
            )
            if missing_modules:
                self.logger.info(
                    f"[CC-MINI-SCOPE-REFRESH] {test_source_name}:{func_name} "
                    f"missing={','.join(missing_modules)}"
                )
                sandbox_dir = ""
        if not sandbox_dir or not os.path.isdir(sandbox_dir):
            refreshed = self._refresh_verify_failure_sandbox(
                test_source_name=test_source_name,
                source_name=source_name,
                func_name=func_name,
                include_files=include_files,
                archive=base_archive,
            )
            if refreshed is not None:
                verify_result = refreshed
                sandbox_dir = getattr(verify_result, "sandbox_dir", "")
                if verify_result.success:
                    return None, "skip: sandbox 刷新后已通过，无需 assist", ""
            if not sandbox_dir or not os.path.isdir(sandbox_dir):
                try:
                    sandbox_dir = self._materialize_swe_failure_sandbox(
                        test_source_name=test_source_name,
                        source_name=source_name,
                        func_name=func_name,
                        include_files=include_files,
                        archive=base_archive,
                    )
                except Exception as exc:
                    return None, f"skip: 失败 sandbox 不可用（cache-hit 或目录已清理，且物化失败: {exc}）", ""

        missing_modules = self._missing_sandbox_scope_modules(
            sandbox_dir,
            base_module_sources,
        )
        if missing_modules:
            return (
                None,
                "skip: CC-MINI sandbox 未覆盖完整 archive scope: "
                + ", ".join(missing_modules),
                "",
            )

        try:
            c_evidence_snapshot = self._materialize_c_evidence(sandbox_dir)
        except Exception as exc:
            return None, f"skip: C evidence 物化失败: {exc}", ""

        agent = self._get_cc_mini_agent_instance(sandbox_dir)
        if agent is None:
            return None, "skip: CC-MINI Agent 不可用", ""

        source_to_module = {
            owner: module_name
            for module_name, owner in scope_module_to_source.items()
        }
        module_name = source_to_module.get(
            source_name,
            RustModuleNameRegistry(base_archive.keys()).module_for_source(source_name),
        )
        module_filename = rust_module_source_filename(module_name)
        module_path = os.path.join(sandbox_dir, "src", module_filename)
        if not os.path.exists(module_path):
            return None, f"skip: sandbox 缺少模块文件 {module_filename}", ""
        cargo_before, cargo_before_error = self._read_cargo_manifest(sandbox_dir)
        if cargo_before_error:
            return None, cargo_before_error, ""
        required_guard, required_guard_error = self._install_required_target_guard(
            module_path,
            func_name,
        )
        if required_guard_error:
            return None, required_guard_error, ""

        compile_cmd = "cargo check --tests --quiet"
        context_feedback = self._compose_model_compile_feedback(summary_feedback, detailed_feedback)
        prompt_diagnostic_codes = self._collect_swe_prompt_diagnostic_codes(
            summary_feedback=summary_feedback,
            detailed_feedback=detailed_feedback,
            verify_result=verify_result,
        )
        # strategy_notes = self._build_swe_strategy_notes(
        #     source_name=source_name,
        #     func_name=func_name,
        #     module_name=module_name,
        #     diagnostic_codes=prompt_diagnostic_codes,
        #     compile_cmd=compile_cmd,
        # )
        semantic_guidance = ""
        translation_context_view = getattr(self, "translation_context_view", None)
        if translation_context_view is not None:
            semantic_guidance = str(
                translation_context_view.render_for_function(source_name, func_name)
                or ""
            ).strip()
        task_description = "".join(
            [
                "请在当前 sandbox 中执行修复尝试：对代码库中的Bug进行编辑修复并执行复验。",
                "若复验成功则停止并调用finish；若失败，且无法修复，转而总结失败根因。\n",
                (
                    "完整原 C、预处理 TU、声明 sidecar 与构建证据位于只读目录 `c_evidence/`；"
                    "需要恢复语义时直接读取。\n"
                    if c_evidence_snapshot
                    else ""
                ),
                (f"关键诊断码：{', '.join(prompt_diagnostic_codes)}\n" if prompt_diagnostic_codes else ""),
                ("当前失败上下文（必须作为根因输入）：\n" + context_feedback + "\n" if context_feedback else ""),
                (
                    "项目级语义指导（修复必须保持，推断不得覆盖原 C）：\n"
                    + semantic_guidance
                    + "\n"
                    if semantic_guidance
                    else ""
                ),
                f"复验命令：{compile_cmd}\n",
                (
                    f"目标函数存在性是验收契约：`{source_name}::{func_name}` 必须保留或新增。"
                    "模块末尾的 translation-required-target guard 由系统维护，禁止删除或修改；"
                    "它会让缺少目标函数的工程无法通过 Cargo。\n"
                    if required_guard
                    else ""
                ),
                "执行协议（必须严格按顺序）：\n",
                f"1) 先调查失败原因，使用replace工具编辑修复，再直接执行且仅执行验收命令 `{compile_cmd}`（原样，不包装）。\n",
                "2) 只有当该命令返回码为 0，且编译无报错输出，才允许调用 finish。\n",
                "提示：验收成功后可以通过调用 finish 结束任务。\n",
                "验收命令必须原样直接执行，禁止使用 `|`、`head`、`tail`、`&&`、`||`、`;` 等包装该命令；",
                "如需查看输出，请在单独命令中查看，不要把截断输出的命令当作验收。\n",
                "严禁在未执行验收命令、或验收命令未确认成功前输出最终回复。\n",
                "不得删除或改名任何已有函数。若确需退休函数，必须保留原签名，在函数前写 "
                "`/// [translation-retired]`、`/// Reason: <单行原因>`、"
                "`/// Caller action: <单行调用方动作>`，并把函数体写成唯一语句 "
                "`unimplemented!(\"translation-retired\")`；测试函数同时添加 #[ignore]。\n",
                self._retirement_policy_note(),
                "最终回复必须包含以下头部字段（逐行给出）：\n",
                "[FINAL_STATUS] PASS 或 FAIL\n",
                f"[CHECK_CMD] {compile_cmd}\n",
                "[CHECK_RESULT] returncode=<数字>\n",
                "失败时请在最终回复中给出两段：\n",
                "[FAIL_SUMMARY]\n- 本轮未通过的关键原因\n",
                "[AVOID_NEXT_REGEN]\n- 下一轮生成的代码要避免的错误模式\n",
            ]
        )

        run_task_summary = ""
        run_task_result: Any = {}
        try:
            run_task_result = agent.run_task(
                task_description,
                acceptance_criteria=[
                    f"必须直接执行 `{compile_cmd}`（原样，无管道/无包装），并且该次执行 returncode=0 且输出无编译错误才能视为 PASS",
                    f"目标函数 `{source_name}::{func_name}` 必须存在，且不得删除系统 translation-required-target guard",
                    "未执行验收命令或 returncode!=0 时，最终状态必须为 [FINAL_STATUS] FAIL，且不得宣称通过",
                    "若失败，输出 [FAIL_SUMMARY] 与 [AVOID_NEXT_REGEN]",
                ],
            )
            run_task_summary = self._summarize_cc_mini_agent_result(run_task_result)
        except Exception as exc:
            return None, f"run_task 异常: {exc}", ""

        evidence_error = self._validate_c_evidence_snapshot(c_evidence_snapshot)
        if evidence_error:
            return None, evidence_error, ""

        acceptance_ok, acceptance_msg = self._validate_swe_acceptance_command(
            run_task_result,
            compile_cmd,
        )
        if not acceptance_ok:
            self.logger.info(
                f"[CC-MINI-ACCEPT-CMD-INVALID] {test_source_name}:{func_name} {acceptance_msg}"
            )
            protocol_output = "(not executed)"
            try:
                protocol_rerun = agent.toolset.run_command(compile_cmd)
                protocol_output = self._summarize_tool_output(protocol_rerun, max_lines=40)
            except Exception as exc:
                protocol_output = f"复验命令执行失败: {exc}"
            note = self._extract_swe_regen_failure_note(
                run_task_result=run_task_result,
                summary_feedback=summary_feedback,
                detailed_feedback=detailed_feedback,
                cargo_check_output=protocol_output,
            )
            msg = "CC-MINI Agent 未按验收协议执行（可能提前 finish）"
            if run_task_summary:
                msg += f"\n[CC-MINI run]\n{run_task_summary}"
            msg += f"\n[CC-MINI acceptance]\n{acceptance_msg}"
            msg += f"\n[CC-MINI cargo check]\n{protocol_output}"
            return None, msg, note

        target_guard_error = self._validate_and_remove_required_target_guard(
            module_path=module_path,
            source_name=source_name,
            func_name=func_name,
            guard=required_guard,
        )
        if target_guard_error:
            note = self._extract_swe_regen_failure_note(
                run_task_result=run_task_result,
                summary_feedback=summary_feedback,
                detailed_feedback=detailed_feedback,
                cargo_check_output=target_guard_error,
            )
            return None, "CC-MINI target contract failed: " + target_guard_error, note

        try:
            rerun = agent.toolset.run_command(compile_cmd)
        except Exception as exc:
            return None, f"复验命令执行失败: {exc}", ""

        rerun_returncode_ok = int((rerun or {}).get("returncode", 1)) == 0
        rerun_clean_output = not self._cargo_output_has_error_markers(rerun)
        rerun_ok = rerun_returncode_ok and rerun_clean_output
        rerun_output = self._summarize_tool_output(rerun, max_lines=40)

        if not rerun_ok:
            note = self._extract_swe_regen_failure_note(
                run_task_result=run_task_result,
                summary_feedback=summary_feedback,
                detailed_feedback=detailed_feedback,
                cargo_check_output=rerun_output,
            )
            msg = "单次 CC-MINI 修复未通过"
            if run_task_summary:
                msg += f"\n[CC-MINI run]\n{run_task_summary}"
            if not acceptance_ok:
                msg += f"\n[CC-MINI acceptance]\n{acceptance_msg}"
            msg += f"\n[CC-MINI cargo check]\n{rerun_output}"
            return None, msg, note

        cargo_after, cargo_after_error = self._read_cargo_manifest(sandbox_dir)
        if cargo_after_error:
            return None, cargo_after_error, ""
        manifest_edit = CargoManifestPolicy.validate_edit(cargo_before, cargo_after)
        if not manifest_edit.ok:
            return None, manifest_edit.message, ""

        candidate_results, accepted_module_sources, rebuild_error = (
            self._rebuild_cc_mini_scope_from_sandbox(
                sandbox_dir=sandbox_dir,
                source_name=source_name,
                func_name=func_name,
                base_archive=base_archive,
                base_module_sources=base_module_sources,
                module_to_source=scope_module_to_source,
            )
        )
        if candidate_results is None:
            correction_ok, correction_summary, correction_error = (
                self._request_same_cc_mini_acceptance_repair(
                    agent=agent,
                    label=f"{test_source_name}:{func_name}",
                    compile_cmd=compile_cmd,
                    acceptance_error=rebuild_error,
                )
            )
            if not correction_ok:
                return None, correction_error or rebuild_error, ""
            if correction_summary:
                run_task_summary = (
                    run_task_summary
                    + "\n[CC-MINI acceptance correction]\n"
                    + correction_summary
                ).strip()
            cargo_after, cargo_after_error = self._read_cargo_manifest(sandbox_dir)
            if cargo_after_error:
                return None, cargo_after_error, ""
            manifest_edit = CargoManifestPolicy.validate_edit(cargo_before, cargo_after)
            if not manifest_edit.ok:
                return None, manifest_edit.message, ""
            candidate_results, accepted_module_sources, rebuild_error = (
                self._rebuild_cc_mini_scope_from_sandbox(
                    sandbox_dir=sandbox_dir,
                    source_name=source_name,
                    func_name=func_name,
                    base_archive=base_archive,
                    base_module_sources=base_module_sources,
                    module_to_source=scope_module_to_source,
                )
            )
            if candidate_results is None:
                return None, rebuild_error, ""

        module_sources, module_to_source = self._build_module_sources_with_accepted(
            candidate_results,
            verification_scope,
            accepted_module_sources,
        )
        previous_manifest_sections = copy.deepcopy(
            getattr(self.verifier, "manifest_sections", {})
        )
        if hasattr(self.verifier, "manifest_sections"):
            self.verifier.manifest_sections = copy.deepcopy(manifest_edit.sections)
        try:
            verify_after = self.verifier.verify_modules(
                module_sources=module_sources,
                crate_name=f"verify_{normalize_rust_module_name(test_source_name)}_swe_regen_assist",
            )
        finally:
            if hasattr(self.verifier, "manifest_sections"):
                self.verifier.manifest_sections = previous_manifest_sections
        if not verify_after.success:
            verify_after_detail = self._format_verify_diagnostics_for_debug(
                verify_after,
                focus_modules={module_name},
                max_items=10,
                max_rendered_chars=300,
            )
            msg = (
                "单次 CC-MINI 修复在回灌后验证失败: "
                + verify_after.summarize_for_llm(
                    max_items=10,
                    focus_modules={module_name},
                )
            )
            if verify_after_detail:
                msg += f"\n{verify_after_detail}"
            return None, msg, ""

        success_msg = "单次 CC-MINI 修复通过并已回灌"
        self.stage_candidate_manifest_sections(candidate_results, manifest_edit.sections)
        self.stage_candidate_module_sources(candidate_results, accepted_module_sources)
        if run_task_summary:
            success_msg += f"\n[CC-MINI run]\n{run_task_summary}"
        return candidate_results, success_msg, ""

    def _attempt_cc_mini_agent_fallback(
        self,
        test_source_name: str,
        source_name: str,
        func_name: str,
        include_files: List[str],
        base_archive: Dict[str, Dict[str, str]],
        verify_result=None,
        failure_context: str = "",
        target_source_context: str = "",
        rejected_draft_context: str = "",
    ) -> Tuple[Optional[Dict[str, Dict[str, str]]], str]:
        """Run the full CC-MINI fallback path and merge accepted repairs."""
        verification_scope, base_module_sources, scope_module_to_source = (
            self._cc_mini_archive_scope_snapshot(
                base_archive,
                source_name,
                include_files,
            )
        )
        sandbox_dir = getattr(verify_result, "sandbox_dir", "")
        if sandbox_dir and os.path.isdir(sandbox_dir):
            missing_modules = self._missing_sandbox_scope_modules(
                sandbox_dir,
                base_module_sources,
            )
            if missing_modules:
                self.logger.info(
                    f"[CC-MINI-SCOPE-REFRESH] {test_source_name}:{func_name} "
                    f"missing={','.join(missing_modules)}"
                )
                sandbox_dir = ""
        if not sandbox_dir or not os.path.isdir(sandbox_dir):
            # A model handoff can happen before the normal verifier has run.
            # In that case materialize the complete archive directly; do not
            # treat a clean pre-agent check as a successful fallback.
            if verify_result is not None:
                refreshed = self._refresh_verify_failure_sandbox(
                    test_source_name=test_source_name,
                    source_name=source_name,
                    func_name=func_name,
                    include_files=include_files,
                    archive=base_archive,
                )
                if refreshed is not None:
                    verify_result = refreshed
                    sandbox_dir = getattr(verify_result, "sandbox_dir", "")
                    if verify_result.success:
                        # A refreshed verifier sandbox may contain a complete CC-MINI
                        # repair even when base_archive is stale or missing the
                        # function that was just repaired. Rebuild the archive from
                        # that accepted sandbox before returning; otherwise the
                        # scheduler will continue to see the dependency as unfinished.
                        if sandbox_dir and os.path.isdir(sandbox_dir):
                            refreshed_archive, refreshed_sources, rebuild_error = (
                                self._rebuild_cc_mini_scope_from_sandbox(
                                    sandbox_dir=sandbox_dir,
                                    source_name=source_name,
                                    func_name=func_name,
                                    base_archive=base_archive,
                                    base_module_sources=base_module_sources,
                                    module_to_source=scope_module_to_source,
                                )
                            )
                            if refreshed_archive is not None and self._archive_has_required_target(
                                refreshed_archive,
                                source_name,
                                func_name,
                            ):
                                self.stage_candidate_module_sources(
                                    refreshed_archive,
                                    refreshed_sources,
                                )
                                return (
                                    refreshed_archive,
                                    "fallback 前刷新校验已通过，已从验收 sandbox 回灌 archive",
                                )
                            self.logger.info(
                                f"[CC-MINI-REFRESH-TARGET-MISSING] {test_source_name}:{func_name} "
                                f"{rebuild_error or 'refreshed archive does not define the scheduled target'}"
                            )
                        elif self._archive_has_required_target(
                            base_archive,
                            source_name,
                            func_name,
                        ):
                            return (
                                copy.deepcopy(base_archive),
                                "fallback 前刷新校验已通过，沿用当前 archive（sandbox 未提供）",
                            )
                        else:
                            self.logger.info(
                                f"[CC-MINI-REFRESH-TARGET-MISSING] {test_source_name}:{func_name} "
                                "clean refresh omitted the scheduled target; materializing a guarded sandbox"
                            )
            if not sandbox_dir or not os.path.isdir(sandbox_dir):
                try:
                    sandbox_dir = self._materialize_swe_failure_sandbox(
                        test_source_name=test_source_name,
                        source_name=source_name,
                        func_name=func_name,
                        include_files=include_files,
                        archive=base_archive,
                    )
                except Exception as exc:
                    return (
                        None,
                        f"fallback 无法获取失败 sandbox（cache-hit 或目录已清理，且物化失败: {exc}）",
                    )

        missing_modules = self._missing_sandbox_scope_modules(
            sandbox_dir,
            base_module_sources,
        )
        if missing_modules:
            return (
                None,
                "CC-MINI sandbox 未覆盖完整 archive scope: "
                + ", ".join(missing_modules),
            )

        try:
            c_evidence_snapshot = self._materialize_c_evidence(sandbox_dir)
        except Exception as exc:
            return None, f"C evidence 物化失败: {exc}"

        agent = self._get_cc_mini_agent_instance(sandbox_dir)
        if agent is None:
            return None, "CC-MINI Agent 不可用"

        source_to_module = {
            owner: module_name
            for module_name, owner in scope_module_to_source.items()
        }
        module_name = source_to_module.get(
            source_name,
            RustModuleNameRegistry(base_archive.keys()).module_for_source(source_name),
        )
        module_filename = rust_module_source_filename(module_name)
        module_path = os.path.join(sandbox_dir, "src", module_filename)
        if not os.path.exists(module_path):
            return None, f"sandbox 缺少模块文件: {module_filename}"
        cargo_before, cargo_before_error = self._read_cargo_manifest(sandbox_dir)
        if cargo_before_error:
            return None, cargo_before_error
        required_guard, required_guard_error = self._install_required_target_guard(
            module_path,
            func_name,
        )
        if required_guard_error:
            return None, required_guard_error

        compile_cmd = "cargo check --tests --quiet"
        prompt_diagnostic_codes = self._collect_swe_prompt_diagnostic_codes(
            summary_feedback="",
            detailed_feedback="",
            verify_result=verify_result,
        )
        strategy_notes = self._build_swe_strategy_notes(
            source_name=source_name,
            func_name=func_name,
            module_name=module_name,
            diagnostic_codes=prompt_diagnostic_codes,
            compile_cmd=compile_cmd,
        )
        normalized_failure_context = self._normalize_cc_mini_workspace_paths(
            failure_context,
            sandbox_dir,
        )
        normalized_rejected_draft = self._normalize_cc_mini_workspace_paths(
            rejected_draft_context,
            sandbox_dir,
        )
        semantic_guidance = ""
        translation_context_view = getattr(self, "translation_context_view", None)
        if translation_context_view is not None:
            semantic_guidance = str(
                translation_context_view.render_for_function(source_name, func_name)
                or ""
            ).strip()
        try:
            rejected_draft_evidence = self._materialize_rejected_draft_evidence(
                sandbox_dir,
                normalized_rejected_draft,
            )
        except OSError as exc:
            return None, f"拒绝草稿 evidence 物化失败: {exc}"
        task_description = "".join(
            [
                "当前目标函数的转译/修复尚未完成，请解决转交根因并确保完整工程编译通过。",
                "优先修改目标模块；若根因在共享定义，可扩展到相关文件联动修复。不得删除或改名函数。"
                "若确需退休，保留原签名，写 `/// [translation-retired]`、`/// Reason: <单行原因>`、"
                "`/// Caller action: <单行调用方动作>`，函数体只写 `unimplemented!(\"translation-retired\")`；"
                "测试函数同时添加 #[ignore]。",
                self._retirement_policy_note(),
                (
                    "完整原 C、预处理 TU、声明 sidecar 与构建证据位于只读目录 `c_evidence/`；"
                    "需要恢复语义时直接读取。\n"
                    if c_evidence_snapshot
                    else ""
                ),
                f"优先修复目标函数：{func_name}，并保持函数名不变。\n",
                (
                    f"该函数在 Rust 源码中的合法标识符拼写是 `{rust_identifier_spelling(func_name)}`；"
                    "`r#` 仅为关键字转义，声明和调用必须使用该拼写，archive 函数身份仍保持原名。\n"
                    if rust_identifier_spelling(func_name) != func_name
                    else ""
                ),
                f"出错模块：src/{module_filename}\n",
                (
                    "项目级语义指导（修复必须保持，推断不得覆盖原 C）：\n"
                    + semantic_guidance
                    + "\n"
                    if semantic_guidance
                    else ""
                ),
                (
                    f"目标函数存在性是硬验收契约：`{source_name}::{func_name}` 必须保留或新增。"
                    "模块末尾的 translation-required-target guard 由系统维护，禁止删除或修改；"
                    "缺少目标函数时，即使其他代码能编译也不算修复。\n"
                    if required_guard
                    else ""
                ),
                (f"关键诊断码：{', '.join(prompt_diagnostic_codes)}\n" if prompt_diagnostic_codes else ""),
                (
                    "进入兜底的真实失败/转交根因（必须先解决，不能只运行当前已通过的 Cargo）：\n"
                    + self._clip_text(normalized_failure_context, 6000)
                    + "\n"
                    if normalized_failure_context.strip()
                    else ""
                ),
                (
                    "目标函数的原始 C 定义（用于恢复语义；不能照抄不安全表示）：\n"
                    + self._clip_text(str(target_source_context or ""), 38000)
                    + "\n"
                    if str(target_source_context or "").strip()
                    else ""
                ),
                (
                    "上一轮未提交的目标函数草稿（仅供定位和修复参考；它未通过协议验收，"
                    "不得假定正确，也不得跳过完整复验）：\n"
                    + (
                        f"完整内容位于只读文件 `{rejected_draft_evidence}`。\n"
                        if rejected_draft_evidence
                        else ""
                    )
                    + self._clip_text(normalized_rejected_draft, 12000)
                    + "\n"
                    if normalized_rejected_draft.strip()
                    else ""
                ),
                f"复验命令：{compile_cmd}\n",
                "执行协议（必须严格按顺序）：\n",
                f"1) 先编辑修复，再直接执行且仅执行验收命令 `{compile_cmd}`（原样，不包装）。\n",
                "2) 只有当该命令返回码为 0 且无编译错误输出，才允许调用 finish。\n",
                "3) 若返回码非 0 或输出仍有编译错误且暂时无法修复，可调用 finish，但必须先执行过验收命令并报告失败。\n",
                "验收命令必须原样直接执行，禁止使用 `|`、`head`、`tail`、`&&`、`||`、`;` 等包装该命令；",
                "如需查看输出，请在单独命令中查看，不要把截断输出的命令当作验收。\n",
                "严禁在未执行验收命令、或验收命令未成功前直接 finish。\n",
                "最终回复必须包含以下头部字段（逐行给出）：\n",
                "[FINAL_STATUS] PASS 或 FAIL\n",
                f"[CHECK_CMD] {compile_cmd}\n",
                "[CHECK_RESULT] returncode=<数字>\n",
                "失败时额外输出：\n",
                "[FAIL_SUMMARY]\n- 本轮未通过的关键原因",
            ]
        )

        self.logger.info(
            f"[CC-MINI-FALLBACK-TRY] {test_source_name}:{func_name} sandbox={sandbox_dir}"
        )

        run_task_summary = ""
        run_task_result: Any = {}
        try:
            run_task_result = agent.run_task(
                task_description,
                acceptance_criteria=[
                    f"必须直接执行 `{compile_cmd}`（原样，无管道/无包装），并且该次执行 returncode=0 且输出无编译错误才能视为 PASS",
                    f"目标函数 `{source_name}::{func_name}` 必须存在，且不得删除系统 translation-required-target guard",
                    "未执行验收命令或 returncode!=0 时，最终状态必须为 [FINAL_STATUS] FAIL，且不得宣称通过",
                    "若失败，输出 [FAIL_SUMMARY]",
                ],
                extra_notes=strategy_notes,
            )
            run_task_summary = self._summarize_cc_mini_agent_result(run_task_result)
            if run_task_summary:
                self.logger.info(
                    f"[CC-MINI-FALLBACK-RUN] {test_source_name}:{func_name}\n{run_task_summary}"
                )
        except Exception as exc:
            return None, f"run_task 异常: {exc}"

        evidence_error = self._validate_c_evidence_snapshot(c_evidence_snapshot)
        if evidence_error:
            return None, evidence_error

        acceptance_ok, acceptance_msg = self._validate_swe_acceptance_command(
            run_task_result,
            compile_cmd,
        )
        if not acceptance_ok:
            self.logger.info(
                f"[CC-MINI-ACCEPT-CMD-INVALID] {test_source_name}:{func_name} {acceptance_msg}"
            )
            protocol_output = "(not executed)"
            try:
                protocol_rerun = agent.toolset.run_command(compile_cmd)
                protocol_output = self._summarize_tool_output(protocol_rerun, max_lines=40)
            except Exception as exc:
                protocol_output = f"复验命令执行失败: {exc}"
            msg = "CC-MINI Agent 未按验收协议执行（可能提前 finish）"
            if run_task_summary:
                msg += f"\n[CC-MINI run]\n{run_task_summary}"
            msg += f"\n[CC-MINI acceptance]\n{acceptance_msg}"
            msg += f"\n[CC-MINI cargo check]\n{protocol_output}"
            return None, msg

        target_guard_error = self._validate_and_remove_required_target_guard(
            module_path=module_path,
            source_name=source_name,
            func_name=func_name,
            guard=required_guard,
        )
        if target_guard_error:
            return None, "CC-MINI target contract failed: " + target_guard_error

        try:
            rerun = agent.toolset.run_command(compile_cmd)
        except Exception as exc:
            return None, f"复验命令执行失败: {exc}"

        rerun_returncode_ok = int((rerun or {}).get("returncode", 1)) == 0
        rerun_clean_output = not self._cargo_output_has_error_markers(rerun)
        if not (rerun_returncode_ok and rerun_clean_output):
            output = self._summarize_tool_output(rerun, max_lines=40)
            self.logger.info(
                f"[CC-MINI-FALLBACK-CHECK-FAIL] {test_source_name}:{func_name}\n{output}"
            )
            msg = "CC-MINI Agent 修复后仍未通过:"
            if run_task_summary:
                msg += f"\n[CC-MINI run]\n{run_task_summary}"
            if not acceptance_ok:
                msg += f"\n[CC-MINI acceptance]\n{acceptance_msg}"
            msg += f"\n[CC-MINI cargo check]\n{output}"
            return None, msg

        cargo_after, cargo_after_error = self._read_cargo_manifest(sandbox_dir)
        if cargo_after_error:
            return None, cargo_after_error
        manifest_edit = CargoManifestPolicy.validate_edit(cargo_before, cargo_after)
        if not manifest_edit.ok:
            return None, manifest_edit.message

        candidate_results, accepted_module_sources, rebuild_error = (
            self._rebuild_cc_mini_scope_from_sandbox(
                sandbox_dir=sandbox_dir,
                source_name=source_name,
                func_name=func_name,
                base_archive=base_archive,
                base_module_sources=base_module_sources,
                module_to_source=scope_module_to_source,
            )
        )
        if candidate_results is None:
            correction_ok, correction_summary, correction_error = (
                self._request_same_cc_mini_acceptance_repair(
                    agent=agent,
                    label=f"{test_source_name}:{func_name}",
                    compile_cmd=compile_cmd,
                    acceptance_error=rebuild_error,
                )
            )
            if not correction_ok:
                return None, correction_error or rebuild_error
            if correction_summary:
                run_task_summary = (
                    run_task_summary
                    + "\n[CC-MINI acceptance correction]\n"
                    + correction_summary
                ).strip()
            cargo_after, cargo_after_error = self._read_cargo_manifest(sandbox_dir)
            if cargo_after_error:
                return None, cargo_after_error
            manifest_edit = CargoManifestPolicy.validate_edit(cargo_before, cargo_after)
            if not manifest_edit.ok:
                return None, manifest_edit.message
            candidate_results, accepted_module_sources, rebuild_error = (
                self._rebuild_cc_mini_scope_from_sandbox(
                    sandbox_dir=sandbox_dir,
                    source_name=source_name,
                    func_name=func_name,
                    base_archive=base_archive,
                    base_module_sources=base_module_sources,
                    module_to_source=scope_module_to_source,
                )
            )
            if candidate_results is None:
                return None, rebuild_error

        module_sources, module_to_source = self._build_module_sources_with_accepted(
            candidate_results,
            verification_scope,
            accepted_module_sources,
        )
        previous_manifest_sections = copy.deepcopy(
            getattr(self.verifier, "manifest_sections", {})
        )
        if hasattr(self.verifier, "manifest_sections"):
            self.verifier.manifest_sections = copy.deepcopy(manifest_edit.sections)
        try:
            verify_after = self.verifier.verify_modules(
                module_sources=module_sources,
                crate_name=f"verify_{normalize_rust_module_name(test_source_name)}_swe",
            )
        finally:
            if hasattr(self.verifier, "manifest_sections"):
                self.verifier.manifest_sections = previous_manifest_sections
        if not verify_after.success:
            verify_after_detail = self._format_verify_diagnostics_for_debug(
                verify_after,
                focus_modules={module_name},
                max_items=10,
                max_rendered_chars=300,
            )
            return (
                None,
                "回灌后验证失败: "
                + verify_after.summarize_for_llm(
                    max_items=10,
                    focus_modules={module_name},
                )
                + (f"\n{verify_after_detail}" if verify_after_detail else ""),
            )

        if not self._archive_has_required_target(
            candidate_results,
            source_name,
            func_name,
        ):
            return (
                None,
                f"CC-MINI 回灌结果缺少目标函数 {source_name}::{func_name}",
            )

        success_msg = "CC-MINI Agent 修复并通过验证"
        self.stage_candidate_manifest_sections(candidate_results, manifest_edit.sections)
        self.stage_candidate_module_sources(candidate_results, accepted_module_sources)
        if run_task_summary:
            success_msg += f"\n[CC-MINI run]\n{run_task_summary}"
        return candidate_results, success_msg

    def _rebuild_bucket_from_module_text(
        self,
        source_name: str,
        module_text: str,
        required_func: str = "",
    ) -> Tuple[Dict[str, str], str]:
        split = split_rust_code_structural(module_text, tmp_dir=None)
        record_ast_split_result(split.ast_ok, split.fallback_used)
        if split.fallback_used:
            self.logger.info(
                f"[AST-SPLIT-FALLBACK] {source_name}:{required_func or '*'} {split.diagnostic}"
            )
        non_function_content = split.non_function_content
        function_content_dict = split.function_content_dict

        rebuilt_bucket: Dict[str, str] = {}
        if non_function_content.strip():
            if self._is_test_source(source_name):
                if split.ast_ok:
                    rebuilt_extra = non_function_content.strip()
                else:
                    rebuilt_extra = self._sanitize_non_function_content(non_function_content)
            else:
                rebuilt_extra = dedupe_non_function_content(non_function_content).strip()

            if rebuilt_extra:
                rebuilt_extra = self._dedupe_use_statements(rebuilt_extra).strip()
                rebuilt_bucket["extra"] = rebuilt_extra if rebuilt_extra.endswith("\n") else rebuilt_extra + "\n"

        for name, code in function_content_dict.items():
            trimmed = self._trim_to_function_definition(code)
            if not trimmed or not is_rust_snippet_brace_balanced(trimmed):
                continue
            normalized_code = trimmed
            if not self._is_test_source(source_name):
                normalized_code = self._ensure_public_function(normalized_code)
            storage_name = canonical_rust_identifier(name)
            rebuilt_bucket[storage_name] = (
                normalized_code
                if normalized_code.endswith("\n")
                else normalized_code + "\n"
            )

        required_storage_name = canonical_rust_identifier(required_func)
        if required_storage_name and required_storage_name not in rebuilt_bucket:
            return {}, f"修复结果中缺少目标函数 {required_func}"

        if not rebuilt_bucket:
            return {}, "修复结果未解析到有效模块内容"

        return rebuilt_bucket, ""
