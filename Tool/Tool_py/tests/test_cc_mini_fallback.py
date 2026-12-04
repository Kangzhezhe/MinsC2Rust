import sys
import tempfile
import unittest
import json
from types import SimpleNamespace
from unittest import mock
from pathlib import Path


SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC_ROOT))

from pipeline.cc_mini_fallback import CcMiniFallbackCoordinator
from pipeline.rust_archive import RustArchiveBuilder
from pipeline.rust_module_names import RustModuleNameRegistry
from pipeline.stats import PipelineStats, apply_pipeline_stats, current_pipeline_stats


class _Logger:
    def __init__(self):
        self.messages = []

    def info(self, message):
        self.messages.append(str(message))


class _Verifier:
    dependency_overrides = {}


class _DataManager:
    include_dict = {}

    def get_decl_owner(self, symbol):
        return ""

    def get_source_name_by_func_name(self, name, respect_scope=False):
        return ""


class _RuntimeFailingToolset:
    def run_command(self, command):
        return {"returncode": 101, "stdout": "still failing", "stderr": ""}


class _RuntimeFailingAgent:
    def __init__(self, name):
        self.name = name
        self.toolset = _RuntimeFailingToolset()
        self.tools = {}

    def register_tools(self, tools):
        self.tools = {getattr(tool, "__name__", str(idx)): tool for idx, tool in enumerate(tools)}

    def run_task(self, task, acceptance_criteria=None, extra_notes=""):
        return {
            "success": False,
            "final_response": f"{self.name} failed",
            "tool_calls": [
                {
                    "name": "run_command",
                    "args": {"command": "cargo test --quiet"},
                    "result": {"returncode": 101, "stdout": "still failing", "stderr": ""},
                }
            ],
        }


class _SuccessfulToolset:
    def run_command(self, command):
        return {"returncode": 0, "stdout": "", "stderr": ""}


class _SuccessfulAgent:
    def __init__(self):
        self.toolset = _SuccessfulToolset()
        self.tasks = []

    def run_task(self, task, acceptance_criteria=None, extra_notes=""):
        self.tasks.append(str(task))
        return {
            "success": True,
            "final_response": "[FINAL_STATUS] PASS",
            "tool_calls": [
                {
                    "name": "run_command",
                    "args": {"command": "cargo check --tests --quiet"},
                    "result": {"returncode": 0, "stdout": "", "stderr": ""},
                }
            ],
        }


class _RetirementCorrectingAgent:
    def __init__(self, project_root):
        self.project_root = Path(project_root)
        self.toolset = _SuccessfulToolset()
        self.tasks = []

    def run_task(self, task, acceptance_criteria=None, extra_notes=""):
        self.tasks.append(str(task))
        test_path = self.project_root / "tests" / "test_foo.rs"
        if len(self.tasks) == 1:
            test_path.write_text(
                """#[test]
/// [translation-retired]
pub fn test_foo() {}
""",
                encoding="utf-8",
            )
        else:
            test_path.write_text(
                """#[test]
#[ignore = "translation-retired"]
/// [translation-retired]
/// Reason: The translated safe API no longer exposes the allocator probe.
/// Caller action: Keep this legacy probe ignored and test the safe API instead.
pub fn test_foo() {
    unimplemented!("translation-retired")
}
""",
                encoding="utf-8",
            )
        return {
            "success": True,
            "final_response": "[FINAL_STATUS] PASS",
            "tool_calls": [],
        }


class _CapturingVerifier:
    def __init__(self):
        self.dependency_overrides = {}
        self.manifest_sections = {}
        self.module_sources = None

    def verify_modules(self, module_sources, crate_name):
        self.module_sources = dict(module_sources)
        return SimpleNamespace(success=True)


def _archive_builder():
    builder = RustArchiveBuilder()
    builder.source_names = ["src/foo"]
    builder.funcs_childs = {}
    builder.data_manager = _DataManager()
    builder.logger = _Logger()
    builder.enable_dependency_import_guessing = False
    builder._collect_source_dependency_sources = lambda source_name, include_file_set: []
    return builder


def _fallback_coordinator():
    builder = _archive_builder()
    coordinator = CcMiniFallbackCoordinator()
    coordinator.source_names = ["src/foo"]
    coordinator.funcs_childs = {}
    coordinator.data_manager = _DataManager()
    coordinator.enable_dependency_import_guessing = False
    coordinator.logger = _Logger()
    coordinator.verifier = _Verifier()
    coordinator.project_dependency_overrides = {}
    coordinator.swe_regen_assist_max_notes = 3
    coordinator._clip_text = lambda text, max_chars: str(text or "") if len(str(text or "")) <= max_chars else str(text or "")[:max_chars]
    coordinator._collect_source_dependency_sources = lambda source_name, include_file_set: []
    coordinator._dedupe_use_statements = RustArchiveBuilder._dedupe_use_statements
    coordinator._ensure_public_function = RustArchiveBuilder._ensure_public_function
    coordinator._is_test_source = RustArchiveBuilder._is_test_source
    coordinator._preserve_owned_declaration_blocks = builder._preserve_owned_declaration_blocks
    coordinator._sanitize_non_function_content = RustArchiveBuilder._sanitize_non_function_content
    coordinator._trim_to_function_definition = RustArchiveBuilder._trim_to_function_definition
    return coordinator


class CcMiniFallbackCoordinatorTest(unittest.TestCase):
    def test_rejected_draft_evidence_is_materialized_read_only(self):
        harness = _fallback_coordinator()
        with tempfile.TemporaryDirectory() as tmp:
            relative_path = harness._materialize_rejected_draft_evidence(
                tmp,
                "Rejected target draft test::target:\npub fn target() {}",
            )
            evidence_path = Path(tmp) / relative_path

            self.assertEqual(
                relative_path,
                "repair_evidence/rejected_target_draft.txt",
            )
            self.assertIn("pub fn target()", evidence_path.read_text(encoding="utf-8"))
            self.assertEqual(evidence_path.stat().st_mode & 0o222, 0)

    def test_c_evidence_is_materialized_read_only_and_fingerprinted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_root = root / "original"
            sandbox = root / "sandbox"
            merged = root / "tmp/src/main.c"
            source_root.mkdir()
            sandbox.mkdir()
            merged.parent.mkdir(parents=True)
            original = source_root / "main.c"
            original.write_text("int main(void) { return values[0]; }\n", encoding="utf-8")
            merged.write_text("static int values[] = {1};\nint main(void) { return values[0]; }\n", encoding="utf-8")
            manifest = root / "tmp/target_manifest.json"
            manifest.write_text(
                json.dumps({"target": "app", "source_root": str(source_root), "source_files": [str(original)]}),
                encoding="utf-8",
            )
            normalized = root / "tmp/compile_commands.normalized.json"
            normalized.write_text("[]\n", encoding="utf-8")
            harness = _fallback_coordinator()
            harness.params = {
                "c_source_root": str(source_root),
                "target_manifest_path": str(manifest),
                "normalized_compile_commands_path": str(normalized),
            }
            harness.data_manager = SimpleNamespace(
                declaration_sidecars=[
                    {
                        "schema_version": 1,
                        "status": "pass",
                        "owner": "main",
                        "translation_unit": str(merged),
                        "declarations": [],
                        "function_dependencies": {},
                    }
                ]
            )

            snapshot = harness._materialize_c_evidence(str(sandbox))

            evidence_root = sandbox / "c_evidence"
            self.assertTrue((evidence_root / "original/main.c").is_file())
            self.assertTrue((evidence_root / "preprocessed/main.c").is_file())
            self.assertTrue((evidence_root / "declarations/main.json").is_file())
            self.assertTrue((evidence_root / "build/target_manifest.json").is_file())
            self.assertEqual((evidence_root / "original/main.c").stat().st_mode & 0o222, 0)
            self.assertEqual(harness._validate_c_evidence_snapshot(snapshot), "")

            repeated_snapshot = harness._materialize_c_evidence(str(sandbox))
            self.assertEqual(harness._validate_c_evidence_snapshot(repeated_snapshot), "")

            original.write_text("int main(void) { return 99; }\n", encoding="utf-8")
            self.assertIn("original C evidence changed", harness._validate_c_evidence_snapshot(snapshot))

    def test_same_agent_acceptance_repair_receives_exact_rejection(self):
        harness = _fallback_coordinator()
        agent = _SuccessfulAgent()

        ok, summary, error = harness._request_same_cc_mini_acceptance_repair(
            agent=agent,
            label="test-foo:test_foo",
            compile_cmd="cargo check --tests --quiet",
            acceptance_error=(
                "非法 retirement placeholder: test-foo::test_foo: "
                "retirement marker requires reason"
            ),
        )

        self.assertTrue(ok, error)
        self.assertIn("success=True", summary)
        self.assertEqual(len(agent.tasks), 1)
        self.assertIn("test-foo::test_foo", agent.tasks[0])
        self.assertIn("retirement marker requires reason", agent.tasks[0])
        self.assertIn("不可退休函数：main", agent.tasks[0])
        self.assertTrue(
            any("same_instance=1" in message for message in harness.logger.messages)
        )

    def test_staged_agent_module_sources_are_keyed_to_candidate_archive(self):
        harness = _fallback_coordinator()
        candidate = {"raytrace": {"main": "pub fn main() {}\n"}}
        accepted = {"raytrace": "pub struct Material;\npub fn main() {}\n"}

        harness.stage_candidate_module_sources(candidate, accepted)

        self.assertEqual(harness.candidate_module_sources(candidate), accepted)
        self.assertIsNone(
            harness.candidate_module_sources(
                {"raytrace": {"main": "pub fn main() { println!(\"changed\"); }\n"}}
            )
        )

    def test_fallback_reimports_and_reverifies_full_archive_scope(self):
        archive = {
            "dep": {"dep": "pub fn dep() -> i32 { 1 }\n"},
            "hidden": {"helper": "pub fn helper() -> i32 { 1 }\n"},
            "main": {"entry": "pub fn entry() {}\n"},
            "target": {"target": "pub fn target() -> i32 { 0 }\n"},
        }

        def build_module_sources(current_archive, sources):
            registry = RustModuleNameRegistry(current_archive.keys())
            rendered = {}
            module_to_source = {}
            for owner in sources:
                bucket = current_archive.get(owner, {})
                chunks = []
                if str(bucket.get("extra", "")).strip():
                    chunks.append(str(bucket["extra"]).strip())
                chunks.extend(
                    str(code).strip()
                    for name, code in bucket.items()
                    if name != "extra" and str(code).strip()
                )
                module_name = registry.module_for_source(owner)
                rendered[module_name] = "\n\n".join(chunks) + "\n"
                module_to_source[module_name] = owner
            return rendered, module_to_source

        with tempfile.TemporaryDirectory() as tmp:
            harness = _fallback_coordinator()
            agent = _SuccessfulAgent()
            harness.source_names = list(archive)
            harness._build_module_sources = build_module_sources
            harness._collect_archive_verify_sources = (
                lambda current_archive, source_name, include_files: list(archive)
            )
            harness._collect_swe_prompt_diagnostic_codes = lambda **kwargs: []
            harness._build_swe_strategy_notes = lambda **kwargs: ""
            harness._get_cc_mini_agent_instance = lambda workspace: agent
            harness.verifier = _CapturingVerifier()

            module_sources, _ = build_module_sources(archive, list(archive))
            src_dir = Path(tmp) / "src"
            src_dir.mkdir()
            (Path(tmp) / "Cargo.toml").write_text(
                "[package]\nname = \"verify_scope\"\nversion = \"0.1.0\"\n"
                "edition = \"2021\"\n\n[lib]\npath = \"src/lib.rs\"\n\n"
                "[dependencies]\n",
                encoding="utf-8",
            )
            lib_lines = []
            for module_name, code in module_sources.items():
                module_filename = "c_main.rs" if module_name == "main" else f"{module_name}.rs"
                if module_name == "main":
                    lib_lines.append('#[path = "c_main.rs"]')
                lib_lines.append(f"pub mod {module_name};")
                (src_dir / module_filename).write_text(code, encoding="utf-8")
            (src_dir / "lib.rs").write_text(
                "\n".join(lib_lines) + "\n",
                encoding="utf-8",
            )

            # Simulate a successful CC-MINI edit in both the target and a module
            # that is deliberately absent from the scheduler's include_files.
            (src_dir / "target.rs").write_text(
                "pub fn target() -> i32 { 2 }\n",
                encoding="utf-8",
            )
            (src_dir / "hidden.rs").write_text(
                "pub fn helper() -> i32 { 2 }\n",
                encoding="utf-8",
            )

            candidate, message = harness._attempt_cc_mini_agent_fallback(
                test_source_name="test-target",
                source_name="target",
                func_name="target",
                include_files=["dep", "target"],
                base_archive=archive,
                verify_result=SimpleNamespace(
                    sandbox_dir=tmp,
                    success=False,
                    diagnostics=[],
                ),
                rejected_draft_context=(
                    "Rejected target draft target::target:\n"
                    "pub fn target() -> i32 { 99 }"
                ),
            )

        self.assertIsNotNone(candidate, message)
        self.assertIn("2", candidate["target"]["target"])
        self.assertIn("2", candidate["hidden"]["helper"])
        self.assertEqual(
            set(harness.verifier.module_sources),
            {"dep", "hidden", "main", "target"},
        )
        self.assertEqual(
            set(harness.candidate_module_sources(candidate)),
            {"hidden", "target"},
        )
        self.assertEqual(len(agent.tasks), 1)
        self.assertIn("上一轮未提交的目标函数草稿", agent.tasks[0])
        self.assertIn(
            "repair_evidence/rejected_target_draft.txt",
            agent.tasks[0],
        )
        self.assertIn("pub fn target() -> i32 { 99 }", agent.tasks[0])

    def test_materialized_fallback_maps_main_module_to_c_main(self):
        harness = _fallback_coordinator()
        archive = {"main": {"main": "pub fn main() {}\n"}}

        with tempfile.TemporaryDirectory() as tmp:
            harness.verifier = SimpleNamespace(base_tmp_dir=tmp)
            harness._collect_archive_verify_sources = (
                lambda current_archive, source_name, include_files: ["main"]
            )
            harness._build_module_sources = lambda current_archive, scope: (
                {"main": "pub fn main() {}\n"},
                {"main": "main"},
            )

            sandbox = Path(
                harness._materialize_swe_failure_sandbox(
                    test_source_name="test-main",
                    source_name="main",
                    func_name="main",
                    include_files=["main"],
                    archive=archive,
                )
            )

            self.assertTrue((sandbox / "src" / "c_main.rs").is_file())
            self.assertFalse((sandbox / "src" / "main.rs").exists())
            self.assertIn(
                '#[path = "c_main.rs"]',
                (sandbox / "src" / "lib.rs").read_text(encoding="utf-8"),
            )
            self.assertEqual(
                harness._missing_sandbox_scope_modules(
                    str(sandbox),
                    {"main": "pub fn main() {}\n"},
                ),
                [],
            )

    def test_refresh_success_without_sandbox_reuses_current_archive(self):
        harness = _fallback_coordinator()
        archive = {"target": {"target": "pub fn target() -> i32 { 1 }\n"}}
        harness.source_names = ["target"]
        harness._collect_archive_verify_sources = (
            lambda current_archive, source_name, include_files: ["target"]
        )
        harness._build_module_sources = lambda current_archive, scope: (
            {"target": "pub fn target() -> i32 { 1 }\n"},
            {"target": "target"},
        )
        harness._refresh_verify_failure_sandbox = lambda **kwargs: SimpleNamespace(
            success=True,
            sandbox_dir="",
        )

        candidate, message = harness._attempt_cc_mini_agent_fallback(
            test_source_name="test-target",
            source_name="target",
            func_name="target",
            include_files=["target"],
            base_archive=archive,
            verify_result=SimpleNamespace(
                sandbox_dir="",
                success=False,
                diagnostics=[],
            ),
        )

        self.assertEqual(candidate, archive)
        self.assertIn("沿用当前 archive", message)

    def test_refresh_success_without_sandbox_does_not_accept_missing_target(self):
        harness = _fallback_coordinator()
        archive = {"target": {"other": "pub fn other() {}\n"}}
        harness.source_names = ["target"]
        harness._collect_archive_verify_sources = (
            lambda current_archive, source_name, include_files: ["target"]
        )
        harness._build_module_sources = lambda current_archive, scope: (
            {"target": "pub fn other() {}\n"},
            {"target": "target"},
        )
        harness._refresh_verify_failure_sandbox = lambda **kwargs: SimpleNamespace(
            success=True,
            sandbox_dir="",
        )
        materialize = mock.Mock(side_effect=RuntimeError("materialize failed"))
        harness._materialize_swe_failure_sandbox = materialize

        candidate, message = harness._attempt_cc_mini_agent_fallback(
            test_source_name="test-target",
            source_name="target",
            func_name="target",
            include_files=["target"],
            base_archive=archive,
            verify_result=SimpleNamespace(
                sandbox_dir="",
                success=False,
                diagnostics=[],
            ),
        )

        self.assertIsNone(candidate)
        self.assertIn("物化失败", message)
        materialize.assert_called_once()
        self.assertTrue(
            any(
                "CC-MINI-REFRESH-TARGET-MISSING" in entry
                for entry in harness.logger.messages
            )
        )

    def test_archive_required_target_rejects_mismatched_stored_function(self):
        self.assertFalse(
            CcMiniFallbackCoordinator._archive_has_required_target(
                {"parse": {"new_initializer": "pub fn other() {}\n"}},
                "parse",
                "new_initializer",
            )
        )
        self.assertTrue(
            CcMiniFallbackCoordinator._archive_has_required_target(
                {"hashmap": {"match": "pub fn r#match() {}\n"}},
                "hashmap",
                "match",
            )
        )

    def test_failure_context_rewrites_stale_verifier_workspace(self):
        active = "/tmp/run/cargo_verify_active"
        normalized = CcMiniFallbackCoordinator._normalize_cc_mini_workspace_paths(
            (
                "manifest=/tmp/run/cargo_verify_stale/Cargo.toml "
                "source=/tmp/run/cargo_verify_swe_old/src/parse.rs"
            ),
            active,
        )

        self.assertNotIn("cargo_verify_stale", normalized)
        self.assertNotIn("cargo_verify_swe_old", normalized)
        self.assertEqual(normalized.count(active), 2)

    def test_handoff_without_verify_materializes_sandbox_instead_of_refreshing(self):
        harness = _fallback_coordinator()
        materialize = mock.Mock(side_effect=RuntimeError("materialize failed"))
        refresh = mock.Mock(side_effect=AssertionError("refresh must not run without verify result"))
        harness._materialize_swe_failure_sandbox = materialize
        harness._refresh_verify_failure_sandbox = refresh
        harness._collect_archive_verify_sources = (
            lambda archive, source_name, include_files: [source_name]
        )
        harness._build_module_sources = lambda archive, scope: (
            {"target": archive["target"]["target"]},
            {"target": "target"},
        )

        candidate, message = harness._attempt_cc_mini_agent_fallback(
            test_source_name="test-target",
            source_name="target",
            func_name="target",
            include_files=["target"],
            base_archive={"target": {"target": "pub fn target() {}\n"}},
            verify_result=None,
        )

        self.assertIsNone(candidate)
        self.assertIn("物化失败", message)
        materialize.assert_called_once()
        refresh.assert_not_called()

    def test_refresh_success_rebuilds_archive_from_accepted_sandbox(self):
        harness = _fallback_coordinator()
        archive = {"target": {"target": "pub fn target() -> i32 { 1 }\n"}}
        harness.source_names = ["target"]
        harness._collect_archive_verify_sources = (
            lambda current_archive, source_name, include_files: ["target"]
        )
        harness._build_module_sources = lambda current_archive, scope: (
            {"target": "pub fn target() -> i32 { 1 }\n"},
            {"target": "target"},
        )

        with tempfile.TemporaryDirectory() as tmp:
            src_dir = Path(tmp) / "src"
            src_dir.mkdir()
            (src_dir / "target.rs").write_text(
                "pub fn target() -> i32 { 2 }\n"
                "pub fn repaired_dependency() -> i32 { 3 }\n",
                encoding="utf-8",
            )
            harness._refresh_verify_failure_sandbox = lambda **kwargs: SimpleNamespace(
                success=True,
                sandbox_dir=tmp,
            )

            candidate, message = harness._attempt_cc_mini_agent_fallback(
                test_source_name="test-target",
                source_name="target",
                func_name="target",
                include_files=["target"],
                base_archive=archive,
                verify_result=SimpleNamespace(
                    sandbox_dir="",
                    success=False,
                    diagnostics=[],
                ),
            )

        self.assertIsNotNone(candidate, message)
        self.assertIn("repaired_dependency", candidate["target"])
        self.assertIn("已从验收 sandbox 回灌 archive", message)

    def setUp(self):
        apply_pipeline_stats(PipelineStats())

    def tearDown(self):
        apply_pipeline_stats(PipelineStats())

    def test_acceptance_command_normalization_is_owned_by_coordinator(self):
        self.assertEqual(
            CcMiniFallbackCoordinator._collapse_whitespace(" cargo   check\n--tests\t--quiet "),
            "cargo check --tests --quiet",
        )

    def test_parse_dependency_overrides_ignores_libc_and_non_dependency_sections(self):
        cargo_toml = "\n".join(
            [
                "[package]",
                'name = "verify_project"',
                "",
                "[dependencies]",
                'libc = "0.2"',
                'regex = "1"',
                'serde = { version = "1", features = ["derive"] }',
                "",
                "[dev-dependencies]",
                'tempfile = "3"',
            ]
        )

        overrides = CcMiniFallbackCoordinator._parse_dependency_overrides_from_cargo_toml(cargo_toml)

        self.assertEqual(
            overrides,
            {
                "regex": '"1"',
                "serde": '{ version = "1", features = ["derive"] }',
            },
        )

    def test_update_dependency_overrides_syncs_verifier(self):
        with tempfile.TemporaryDirectory() as tmp:
            cargo_path = Path(tmp) / "Cargo.toml"
            cargo_path.write_text(
                "\n".join(
                    [
                        "[dependencies]",
                        'regex = "1"',
                        'rand = "0.8"',
                    ]
                ),
                encoding="utf-8",
            )
            harness = _fallback_coordinator()

            changed = harness._update_dependency_overrides_from_cargo_toml(str(cargo_path), "unit-test")

            self.assertEqual(changed, 2)
            self.assertEqual(harness.project_dependency_overrides, {"regex": '"1"', "rand": '"0.8"'})
            self.assertEqual(harness.verifier.dependency_overrides, harness.project_dependency_overrides)
            self.assertTrue(any("[DEPENDENCY-OVERRIDE]" in msg for msg in harness.logger.messages))

    def test_validate_acceptance_command_accepts_exact_success(self):
        ok, message = _fallback_coordinator()._validate_swe_acceptance_command(
            {
                "tool_calls": [
                    {
                        "name": "run_command",
                        "args": {"command": "cargo check --tests --quiet"},
                        "result": {"returncode": 0, "stdout": "", "stderr": ""},
                    }
                ]
            },
            "cargo check --tests --quiet",
        )

        self.assertTrue(ok)
        self.assertEqual(message, "")

    def test_validate_acceptance_command_uses_requested_command_instead_of_hardcoded_cargo_check(self):
        ok, message = _fallback_coordinator()._validate_swe_acceptance_command(
            {
                "tool_calls": [
                    {
                        "name": "run_command",
                        "args": {"command": "cargo test --quiet"},
                        "result": {"returncode": 0, "stdout": "", "stderr": ""},
                    }
                ]
            },
            "cargo test --quiet",
        )

        self.assertTrue(ok, message)

    def test_validate_acceptance_command_rejects_wrapped_or_failing_commands(self):
        harness = _fallback_coordinator()

        wrapped_ok, wrapped_message = harness._validate_swe_acceptance_command(
            {
                "tool_calls": [
                    {
                        "name": "run_command",
                        "args": {"command": "bash -lc 'cargo check --tests --quiet'"},
                        "result": {"returncode": 0, "stdout": "", "stderr": ""},
                    }
                ]
            },
            "cargo check --tests --quiet",
        )
        exact_fail_ok, exact_fail_message = harness._validate_swe_acceptance_command(
            {
                "tool_calls": [
                    {
                        "name": "run_command",
                        "args": {"command": "cargo check --tests --quiet"},
                        "result": {"returncode": 101, "stdout": "", "stderr": "error[E0425]: missing"},
                    }
                ]
            },
            "cargo check --tests --quiet",
        )

        self.assertFalse(wrapped_ok)
        self.assertIn("包装命令", wrapped_message)
        self.assertFalse(exact_fail_ok)
        self.assertIn("返回码非 0", exact_fail_message)

    def test_validate_acceptance_command_rejects_zero_returncode_with_error_output(self):
        ok, message = _fallback_coordinator()._validate_swe_acceptance_command(
            {
                "tool_calls": [
                    {
                        "name": "run_command",
                        "args": {"command": "cargo check --tests --quiet"},
                        "result": {"returncode": 0, "stdout": "", "stderr": "error[E0308]: mismatched"},
                    }
                ]
            },
            "cargo check --tests --quiet",
        )

        self.assertFalse(ok)
        self.assertIn("编译错误标记", message)

    def test_summarize_tool_output_prefers_stderr_then_stdout_and_limits_lines(self):
        summary = CcMiniFallbackCoordinator._summarize_tool_output(
            {
                "stderr": "err1\nerr2\nerr3",
                "stdout": "out1\nout2",
            },
            max_lines=4,
        )

        self.assertEqual(summary, "err1\nerr2\nerr3\nout1")

    def test_rebuild_bucket_from_module_text_uses_complete_module_as_authority(self):
        harness = _fallback_coordinator()
        module_text = "\n".join(
            [
                "pub struct Item { pub value: i32 }",
                "",
                "pub fn target() -> i32 { 2 }",
            ]
        )

        bucket, error = harness._rebuild_bucket_from_module_text(
            source_name="src/foo",
            module_text=module_text,
            required_func="target",
        )

        self.assertEqual(error, "")
        self.assertIn("pub struct Item", bucket["extra"])
        self.assertIn("pub fn target() -> i32", bucket["target"])
        self.assertEqual(set(bucket), {"extra", "target"})
        self.assertFalse(any("RESTORE" in msg or "PRESERVE" in msg for msg in harness.logger.messages))

    def test_rebuild_keeps_cc_mini_declaration_names_exactly(self):
        harness = _fallback_coordinator()
        module_text = "\n".join(
            [
                "pub static VARIABLE1: i32 = 0;",
                "",
                "pub fn target() -> i32 { VARIABLE1 }",
            ]
        )

        bucket, error = harness._rebuild_bucket_from_module_text(
            source_name="test-arraylist",
            module_text=module_text,
            required_func="target",
        )

        self.assertEqual(error, "")
        self.assertIn("VARIABLE1", bucket["extra"])
        self.assertNotIn("variable1", bucket["extra"])
        self.assertFalse(any("RESTORE" in msg or "PRESERVE-FN" in msg for msg in harness.logger.messages))

    def test_rebuild_bucket_uses_function_names_from_complete_module(self):
        harness = _fallback_coordinator()
        module_text = "\n".join(
            [
                "pub fn is_valid_binn_header() -> bool {",
                "    true",
                "}",
            ]
        )

        bucket, error = harness._rebuild_bucket_from_module_text(
            source_name="binn",
            module_text=module_text,
            required_func="is_valid_binn_header",
        )

        self.assertEqual(error, "")
        self.assertIn("is_valid_binn_header", bucket)
        self.assertNotIn("IsValidBinnHeader", bucket)
        self.assertEqual(set(bucket), {"is_valid_binn_header"})

    def test_rebuild_bucket_maps_raw_identifier_to_source_identity(self):
        harness = _fallback_coordinator()

        bucket, error = harness._rebuild_bucket_from_module_text(
            source_name="hashmap",
            module_text="pub fn r#match(value: i32) -> bool { value == 1 }\n",
            required_func="match",
        )

        self.assertEqual(error, "")
        self.assertEqual(set(bucket), {"match"})
        self.assertIn("pub fn r#match", bucket["match"])

    def test_rebuild_bucket_preserves_imports_from_complete_module(self):
        harness = _fallback_coordinator()
        module_text = "\n".join(
            [
                "use crate::colour::{colourMul as colour_mul, colour_add, colour_coef_mul};",
                "",
                "pub fn render() -> i32 {",
                "    colour_add(1, 2)",
                "}",
            ]
        )

        bucket, error = harness._rebuild_bucket_from_module_text(
            source_name="raytrace",
            module_text=module_text,
            required_func="render",
        )

        self.assertEqual(error, "")
        self.assertIn("use crate::colour::{colourMul as colour_mul, colour_add, colour_coef_mul};", bucket["extra"])
        self.assertIn("render", bucket)
        self.assertNotIn("colourAdd", bucket)
        self.assertNotIn("colourCoefMul", bucket)
        self.assertNotIn("colourMul", bucket)

    def test_rebuild_bucket_from_module_text_preserves_multiline_grouped_imports(self):
        harness = _fallback_coordinator()
        module_text = "\n".join(
            [
                "use crate::alloc_testing::{",
                "    alloc_test_calloc,",
                "    alloc_test_free,",
                "    alloc_test_malloc,",
                "};",
                "",
                "pub fn test_malloc_free() {",
                "    let block = alloc_test_malloc(8).unwrap();",
                "    alloc_test_free(block);",
                "}",
            ]
        )

        bucket, error = harness._rebuild_bucket_from_module_text(
            source_name="test-alloc-testing",
            module_text=module_text,
            required_func="test_malloc_free",
        )

        self.assertEqual(error, "")
        self.assertIn("alloc_test_malloc", bucket["extra"])
        self.assertIn("alloc_test_free", bucket["extra"])
        self.assertNotIn("use crate::alloc_testing::{\n};", bucket["extra"])

    def test_rebuild_bucket_reports_missing_required_function(self):
        bucket, error = _fallback_coordinator()._rebuild_bucket_from_module_text(
            source_name="src/foo",
            module_text="pub fn other() {}\n",
            required_func="target",
        )

        self.assertEqual(bucket, {})
        self.assertIn("缺少目标函数 target", error)

    def test_runtime_rebuild_reads_reserved_lib_module_from_c_lib(self):
        harness = _fallback_coordinator()
        archive = {
            "lib": {
                "bin2hex": (
                    "pub fn bin2hex(hex: &mut [u8], bin: &[u8]) -> Result<(), ()> {\n"
                    "    if hex.len() <= bin.len() * 2 { return Err(()); }\n"
                    "    Ok(())\n"
                    "}\n"
                ),
            },
            "test-uncovered_lib": {"extra": "// empty module\n"},
        }

        with tempfile.TemporaryDirectory() as tmp:
            project_root = Path(tmp)
            src_dir = project_root / "src"
            tests_dir = project_root / "tests"
            src_dir.mkdir()
            tests_dir.mkdir()
            (src_dir / "lib.rs").write_text(
                '#[path = "c_lib.rs"]\npub mod lib;\n',
                encoding="utf-8",
            )
            repaired = archive["lib"]["bin2hex"].replace("Ok(())", "hex[0] = 0;\n    Ok(())")
            (src_dir / "c_lib.rs").write_text(repaired, encoding="utf-8")
            (tests_dir / "test_uncovered_lib.rs").write_text(
                "// empty module\n",
                encoding="utf-8",
            )

            candidate, accepted_sources, error = (
                harness._rebuild_runtime_candidate_from_project(
                    archive=archive,
                    export_sources=["lib"],
                    test_sources=["test-uncovered_lib"],
                    module_names=RustModuleNameRegistry(archive.keys()),
                    project_root=str(project_root),
                    tests_dir=str(tests_dir),
                    crate_name="verify_project",
                    source_name="test-uncovered_lib",
                    func_name="__source_complete__",
                    source_level=True,
                )
            )

        self.assertEqual(error, "")
        self.assertIsNotNone(candidate)
        self.assertIn("hex[0] = 0", candidate["lib"]["bin2hex"])
        self.assertIn("bin2hex", accepted_sources["lib"])

    def test_runtime_repair_attempts_use_isolated_cc_mini_agents(self):
        with tempfile.TemporaryDirectory() as tmp:
            harness = _fallback_coordinator()
            harness.test_runtime_check_enabled = True
            harness.test_runtime_check_mode = "function"
            harness.test_runtime_check_timeout_seconds = 30
            harness.test_runtime_swe_max_attempts = 2
            harness.enable_cc_mini_agent_fallback = True
            harness.verifier = SimpleNamespace(base_tmp_dir=tmp, dependency_overrides={})
            harness._is_test_source = lambda source_name: source_name.startswith("test-")
            harness._ensure_swe_runtime_debug_tool = lambda agent: None
            def export_archive_to_project(**kwargs):
                output_project_path = Path(kwargs["output_project_path"])
                output_project_path.mkdir(parents=True, exist_ok=True)
                (output_project_path / "Cargo.toml").write_text(
                    '[package]\nname = "verify_project"\nversion = "0.1.0"\n',
                    encoding="utf-8",
                )
                return True, ""

            harness.export_archive_to_project = export_archive_to_project

            def export_tests_to_project(**kwargs):
                output_project_path = Path(kwargs["output_project_path"])
                tests_dir = output_project_path / "tests"
                tests_dir.mkdir(parents=True, exist_ok=True)
                (tests_dir / "test_foo.rs").write_text("pub fn test_foo() {}\n", encoding="utf-8")
                return True, ""

            harness.export_archive_tests_to_project = export_tests_to_project
            agents = []

            def new_agent(workspace):
                agent = _RuntimeFailingAgent(f"agent-{len(agents) + 1}")
                agents.append(agent)
                return agent

            harness._get_cc_mini_agent_instance = new_agent
            proc = SimpleNamespace(returncode=101, stderr="failed", stdout="")
            archive = {
                "foo": {"foo": "pub fn foo() {}\n"},
                "test-foo": {"test_foo": "pub fn test_foo() {}\n"},
            }

            with mock.patch("pipeline.cc_mini_fallback.subprocess.run", return_value=proc):
                ok, detail, candidate = harness._run_test_module_with_optional_swe_repair(
                    test_source_name="test-foo",
                    source_name="test-foo",
                    func_name="test_foo",
                    include_files=["foo", "test-foo"],
                    archive=archive,
                )

            self.assertFalse(ok)
            self.assertIsNone(candidate)
            self.assertIn("runtime cargo test failed after CC-MINI attempts", detail)
            self.assertEqual([agent.name for agent in agents], ["agent-1", "agent-2"])

    def test_runtime_retirement_format_rejection_is_repaired_by_same_agent(self):
        with tempfile.TemporaryDirectory() as tmp:
            harness = _fallback_coordinator()
            harness.test_runtime_check_enabled = True
            harness.test_runtime_check_mode = "function"
            harness.test_runtime_check_timeout_seconds = 30
            harness.test_runtime_swe_max_attempts = 2
            harness.enable_cc_mini_agent_fallback = True
            harness.verifier = SimpleNamespace(
                base_tmp_dir=tmp,
                dependency_overrides={},
                manifest_sections={},
            )
            harness._is_test_source = lambda source_name: source_name.startswith("test-")
            harness._ensure_swe_runtime_debug_tool = lambda agent: None

            def export_archive_to_project(**kwargs):
                project = Path(kwargs["output_project_path"])
                (project / "src").mkdir(parents=True, exist_ok=True)
                (project / "Cargo.toml").write_text(
                    '[package]\nname = "verify_project"\nversion = "0.1.0"\nedition = "2021"\n',
                    encoding="utf-8",
                )
                (project / "src" / "foo.rs").write_text(
                    "pub fn foo() {}\n",
                    encoding="utf-8",
                )
                return True, ""

            def export_tests_to_project(**kwargs):
                project = Path(kwargs["output_project_path"])
                tests_dir = project / "tests"
                tests_dir.mkdir(parents=True, exist_ok=True)
                (tests_dir / "test_foo.rs").write_text(
                    "#[test]\npub fn test_foo() { panic!(\"initial failure\"); }\n",
                    encoding="utf-8",
                )
                return True, ""

            harness.export_archive_to_project = export_archive_to_project
            harness.export_archive_tests_to_project = export_tests_to_project
            harness._verify_runtime_roundtrip_archive = mock.Mock(
                return_value=(True, "round-trip cargo test passed")
            )
            agents = []

            def new_agent(workspace):
                agent = _RetirementCorrectingAgent(workspace)
                agents.append(agent)
                return agent

            harness._get_cc_mini_agent_instance = new_agent
            archive = {
                "foo": {"foo": "pub fn foo() {}\n"},
                "test-foo": {
                    "test_foo": '#[test]\npub fn test_foo() { panic!("initial failure"); }\n'
                },
            }
            initial_failure = SimpleNamespace(returncode=101, stderr="test failed", stdout="")

            with mock.patch(
                "pipeline.cc_mini_fallback.subprocess.run",
                return_value=initial_failure,
            ):
                ok, detail, candidate = harness._run_test_module_with_optional_swe_repair(
                    test_source_name="test-foo",
                    source_name="test-foo",
                    func_name="test_foo",
                    include_files=["foo", "test-foo"],
                    archive=archive,
                )

            self.assertTrue(ok, detail)
            self.assertIsNotNone(candidate)
            self.assertEqual(len(agents), 1)
            self.assertEqual(len(agents[0].tasks), 2)
            self.assertIn("不可退休函数：main", agents[0].tasks[0])
            self.assertIn("系统验收错误", agents[0].tasks[1])
            self.assertIn("retirement marker requires reason", agents[0].tasks[1])
            self.assertIn("不可退休函数：main", agents[0].tasks[1])
            self.assertTrue(
                any(
                    "[CC-MINI-ACCEPTANCE-REPAIR-REQ]" in message
                    and "same_instance=1" in message
                    for message in harness.logger.messages
                )
            )

    def test_runtime_roundtrip_archive_rejects_failed_cargo_test(self):
        with tempfile.TemporaryDirectory() as tmp:
            harness = _fallback_coordinator()
            harness.verifier = SimpleNamespace(base_tmp_dir=tmp, dependency_overrides={})
            harness.test_runtime_check_timeout_seconds = 30
            harness.export_archive_to_project = mock.Mock(return_value=(True, "src exported"))
            harness.export_archive_tests_to_project = mock.Mock(return_value=(True, "tests exported"))
            proc = SimpleNamespace(returncode=101, stderr="error[E0432]: unresolved import", stdout="")

            with mock.patch("pipeline.cc_mini_fallback.subprocess.run", return_value=proc):
                ok, detail = harness._verify_runtime_roundtrip_archive(
                    archive={
                        "foo": {"foo": "pub fn foo() {}\n"},
                        "test-foo": {"test_foo": "pub fn test_foo() {}\n"},
                    },
                    export_sources=["foo"],
                    test_sources=["test-foo"],
                    crate_name="verify_project",
                    label="test-foo:test_foo",
                )

            self.assertFalse(ok)
            self.assertIn("round-trip cargo test failed", detail)
            self.assertEqual(current_pipeline_stats().roundtrip_verify_failure_count, 1)

    def test_source_complete_mode_defers_function_runtime_check(self):
        harness = _fallback_coordinator()
        harness.test_runtime_check_enabled = True
        harness.test_runtime_check_mode = "source_complete"
        harness._is_test_source = lambda source_name: source_name.startswith("test-")
        harness.export_archive_to_project = mock.Mock()
        archive = {
            "foo": {"foo": "pub fn foo() {}\n"},
            "test-foo": {"test_foo": "pub fn test_foo() {}\n"},
        }

        ok, detail, candidate = harness._run_test_module_with_optional_swe_repair(
            test_source_name="test-foo",
            source_name="test-foo",
            func_name="test_foo",
            include_files=["foo", "test-foo"],
            archive=archive,
        )

        self.assertTrue(ok)
        self.assertIsNone(candidate)
        self.assertIn("deferred", detail)
        harness.export_archive_to_project.assert_not_called()


    def test_implicit_function_deletion_is_detected_before_backfill(self):
        harness = _fallback_coordinator()
        before = {"src": {"keep": "pub fn keep() {}", "removed": "pub fn removed() {}"}}
        after = {"src": {"keep": "pub fn keep() {}"}}

        removed = harness._implicit_function_deletions(before, after, ["src"])

        self.assertEqual(removed, ["src::removed"])

    def test_implicit_function_deletion_uses_ast_name_not_archive_key(self):
        harness = _fallback_coordinator()
        before = {
            "lfs": {
                "lfs_file_tell": (
                    "pub fn lfs_file_tell_(_lfs: &Lfs, file: &LfsFile) -> i32 {\n"
                    "    file.pos\n"
                    "}\n"
                ),
            }
        }
        after = {
            "lfs": {
                "lfs_file_tell_": (
                    "pub fn lfs_file_tell_(_lfs: &Lfs, file: &LfsFile) -> i32 {\n"
                    "    file.pos\n"
                    "}\n"
                ),
            }
        }

        removed = harness._implicit_function_deletions(before, after, ["lfs"])

        self.assertEqual(removed, [])

    def test_implicit_function_deletion_distinguishes_public_and_internal_pair(self):
        harness = _fallback_coordinator()
        before = {
            "lfs": {
                "lfs_file_tell": "pub fn lfs_file_tell() {}\n",
                "lfs_file_tell_": "pub fn lfs_file_tell_() {}\n",
            }
        }
        after = {
            "lfs": {
                "lfs_file_tell_": "pub fn lfs_file_tell_() {}\n",
            }
        }

        removed = harness._implicit_function_deletions(before, after, ["lfs"])

        self.assertEqual(removed, ["lfs::lfs_file_tell"])

    def test_stale_retirement_metadata_is_removed_from_real_implementation(self):
        module = """/// [translation-retired]
/// Reason: old reason
/// Caller action: old action
pub fn restored() -> i32 {
    7
}
"""

        normalized, functions = (
            CcMiniFallbackCoordinator._normalize_stale_retirement_metadata(module)
        )

        self.assertEqual(functions, ["restored"])
        self.assertNotIn("translation-retired", normalized)
        self.assertNotIn("Reason:", normalized)
        self.assertIn("pub fn restored() -> i32", normalized)
        self.assertIn("    7", normalized)

    def test_real_retirement_placeholder_is_not_normalized(self):
        module = """/// [translation-retired]
/// Reason: still retired
/// Caller action: remove calls
pub fn retired() {
    unimplemented!("translation-retired")
}
"""

        normalized, functions = (
            CcMiniFallbackCoordinator._normalize_stale_retirement_metadata(module)
        )

        self.assertEqual(functions, [])
        self.assertEqual(normalized, module)

    def test_human_retirement_placeholder_is_accepted_for_cc_mini(self):
        harness = _fallback_coordinator()
        code = """/// [translation-retired]
/// Reason: Safe ownership supersedes this hook.
/// Caller action: Remove the call.
pub fn release() {
    unimplemented!("translation-retired")
}
"""

        invalid = harness._invalid_retirement_placeholders(
            {"src": {"release": code}},
            ["src"],
        )

        self.assertEqual(invalid, [])

    def test_new_valid_retirement_placeholder_is_accepted_for_cc_mini(self):
        harness = _fallback_coordinator()
        candidate = {
            "test-foo": {
                "test_foo": """#[test]
#[ignore = "translation-retired"]
/// [translation-retired]
/// Reason: the old allocation probe is not representable in safe Rust.
/// Caller action: keep this test ignored until the function-level migration is updated.
pub fn test_foo() {
    unimplemented!("translation-retired")
}
""",
            }
        }

        invalid = harness._invalid_retirement_placeholders(
            candidate,
            ["test-foo"],
        )

        self.assertEqual(invalid, [])

    def test_source_runtime_does_not_treat_ignore_reason_as_retirement(self):
        harness = _fallback_coordinator()
        candidate = {
            "test-foo": {
                "test_foo": '''#[test]
#[ignore = "translation-retired"]
pub fn test_foo() {}
''',
            }
        }

        invalid = harness._invalid_retirement_placeholders(candidate, ["test-foo"])

        self.assertEqual(invalid, [])

    def test_new_incomplete_retirement_marker_is_rejected(self):
        harness = _fallback_coordinator()
        candidate = {
            "src": {
                "release": "/// [translation-retired]\npub fn release() {}\n",
            }
        }

        invalid = harness._invalid_retirement_placeholders(candidate, ["src"])

        self.assertEqual(len(invalid), 1)
        self.assertIn("src::release", invalid[0])

    def test_main_retirement_placeholder_is_rejected_for_cc_mini(self):
        harness = _fallback_coordinator()
        code = """/// [translation-retired]
/// Reason: Legacy entrypoint uses unsafe global state.
/// Caller action: Call the new safe driver instead.
pub fn main() {
    unimplemented!("translation-retired")
}
"""

        invalid = harness._invalid_retirement_placeholders(
            {"raytrace": {"main": code}},
            ["raytrace"],
        )

        self.assertEqual(len(invalid), 1)
        self.assertIn("raytrace::main", invalid[0])
        self.assertIn("entrypoint function main cannot be retired", invalid[0])

    def test_required_target_guard_rejects_compile_only_success_without_target(self):
        harness = _fallback_coordinator()
        with tempfile.TemporaryDirectory() as tmp:
            module_path = Path(tmp) / "target.rs"
            module_path.write_text("pub fn existing() {}\n", encoding="utf-8")
            guard, error = harness._install_required_target_guard(
                str(module_path),
                "required_target",
            )

            self.assertEqual(error, "")
            self.assertIn("translation-required-target", module_path.read_text(encoding="utf-8"))
            validation_error = harness._validate_and_remove_required_target_guard(
                module_path=str(module_path),
                source_name="target",
                func_name="required_target",
                guard=guard,
            )

            self.assertIn("缺少目标函数", validation_error)

    def test_required_target_guard_is_removed_after_target_is_added(self):
        harness = _fallback_coordinator()
        with tempfile.TemporaryDirectory() as tmp:
            module_path = Path(tmp) / "target.rs"
            module_path.write_text("pub fn existing() {}\n", encoding="utf-8")
            guard, error = harness._install_required_target_guard(
                str(module_path),
                "required_target",
            )
            self.assertEqual(error, "")
            guarded = module_path.read_text(encoding="utf-8")
            module_path.write_text(
                guarded.replace(
                    guard,
                    "\npub fn required_target() {}\n" + guard,
                ),
                encoding="utf-8",
            )

            validation_error = harness._validate_and_remove_required_target_guard(
                module_path=str(module_path),
                source_name="target",
                func_name="required_target",
                guard=guard,
            )

            self.assertEqual(validation_error, "")
            cleaned = module_path.read_text(encoding="utf-8")
            self.assertIn("pub fn required_target", cleaned)
            self.assertNotIn("translation-required-target", cleaned)

    def test_required_target_guard_removal_is_tolerated_when_target_exists(self):
        harness = _fallback_coordinator()
        with tempfile.TemporaryDirectory() as tmp:
            module_path = Path(tmp) / "target.rs"
            module_path.write_text("pub fn existing() {}\n", encoding="utf-8")
            guard, error = harness._install_required_target_guard(
                str(module_path),
                "required_target",
            )
            self.assertEqual(error, "")
            module_path.write_text(
                "pub fn existing() {}\npub fn required_target() {}\n",
                encoding="utf-8",
            )

            validation_error = harness._validate_and_remove_required_target_guard(
                module_path=str(module_path),
                source_name="target",
                func_name="required_target",
                guard=guard,
            )

            self.assertEqual(validation_error, "")
            self.assertIn("pub fn required_target", module_path.read_text(encoding="utf-8"))

            module_path.write_text("pub fn existing() {}\n", encoding="utf-8")
            missing_error = harness._validate_and_remove_required_target_guard(
                module_path=str(module_path),
                source_name="target",
                func_name="required_target",
                guard=guard,
            )
            self.assertIn("缺少目标函数", missing_error)

    def test_required_target_guard_escapes_rust_keyword(self):
        harness = _fallback_coordinator()
        with tempfile.TemporaryDirectory() as tmp:
            module_path = Path(tmp) / "hashmap.rs"
            module_path.write_text("pub fn existing() {}\n", encoding="utf-8")

            guard, error = harness._install_required_target_guard(
                str(module_path),
                "match",
            )

            self.assertEqual(error, "")
            self.assertIn("use self::r#match as", guard)
            guarded = module_path.read_text(encoding="utf-8")
            module_path.write_text(
                guarded.replace(
                    guard,
                    "\npub fn r#match() {}\n" + guard,
                ),
                encoding="utf-8",
            )
            validation_error = harness._validate_and_remove_required_target_guard(
                module_path=str(module_path),
                source_name="hashmap",
                func_name="match",
                guard=guard,
            )

            self.assertEqual(validation_error, "")
            self.assertIn("pub fn r#match", module_path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
