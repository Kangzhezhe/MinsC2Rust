import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path


SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC_ROOT))

from pipeline.translation_pipeline import TranslationPipeline
from pipeline.module_repair import ModuleItemRepairProtocol
from pipeline.module_revision import ModuleSourceRepository
from pipeline.function_worker import FunctionRunState
from pipeline.function_identity import make_function_ref
from pipeline.structured_translation import StructuredTranslationContext, StructuredUnit
from pipeline.function_retirement import build_retired_placeholder, sync_retirement_registry_from_archive


class _Logger:
    def __init__(self):
        self.messages = []

    def info(self, message):
        self.messages.append(str(message))

    def warning(self, message):
        self.messages.append(str(message))

    def error(self, message):
        self.messages.append(str(message))


class _DataManager:
    include_files_indices = {0}
    all_include_files = ["src"]
    all_pointer_funcs = set()
    include_dict = {}
    data = [{"foo": "int foo(void) { return 1; }"}]

    def get_content(self, func_name, respect_scope=True):
        return self.data[0].get(func_name, ""), "", 0

    def get_decl_owner(self, symbol):
        return ""


class _Verifier:
    pass


class _FakeCcMiniOptions:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


class _FakeCcMiniAgent:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.engine = type("_Engine", (), {"tools": []})()


class TranslationPipelineSmokeTest(unittest.TestCase):
    def test_pretranslation_manifest_commit_updates_revision_and_verifier(self):
        pipeline = TranslationPipeline.__new__(TranslationPipeline)
        pipeline.module_source_repository = ModuleSourceRepository(
            {"app": "pub fn run() {}\n"},
            manifest_sections={"dependencies": {"existing": "1"}},
        )
        pipeline.verifier = type("Verifier", (), {"manifest_sections": {}})()

        result = pipeline.commit_pretranslation_manifest(
            {
                "dependencies": {
                    "existing": "1",
                    "x11rb": "0.13",
                }
            }
        )

        self.assertTrue(result.ok)
        self.assertEqual(
            pipeline.cargo_manifest_sections_snapshot()["dependencies"]["x11rb"],
            "0.13",
        )
        self.assertEqual(
            pipeline.verifier.manifest_sections,
            pipeline.cargo_manifest_sections_snapshot(),
        )

    def test_heuristic_callee_extraction_ignores_canonical_target_declaration(self):
        data_manager = _DataManager()
        data_manager.data = [
            {
                "foo": "void foo(void) { bar(); }",
                "bar": "void bar(void) {}",
            }
        ]
        data_manager.func_to_indices = {"foo": [0], "bar": [0]}
        pipeline = TranslationPipeline(
            data_manager=data_manager,
            source_names=["src"],
            funcs_childs={"src": {}},
            logger=_Logger(),
            llm_model="openai",
            verifier=_Verifier(),
            params={},
        )

        callees = pipeline._extract_direct_callees_from_c_body(
            "src",
            make_function_ref("src", "foo"),
        )

        self.assertEqual(callees, [make_function_ref("src", "bar")])

    def test_heuristic_callee_extraction_prefers_caller_owner_for_duplicate_names(self):
        data_manager = _DataManager()
        data_manager.data = [
            {
                "caller": "void caller(void) { new_value(); }",
                "new_value": "int *new_value(int value) { return 0; }",
            },
            {
                "new_value": "int *new_value(int value) { return 1; }",
            },
        ]
        data_manager.func_to_indices = {"caller": [0], "new_value": [0, 1]}
        data_manager.source_names = ["test-hash-table", "test-set"]
        data_manager.include_files_indices = {0, 1}

        def resolve(name, preferred_source="", **_kwargs):
            if name == "new_value" and preferred_source == "test-hash-table":
                return preferred_source
            return ""

        data_manager.get_source_name_by_func_name = resolve
        pipeline = TranslationPipeline(
            data_manager=data_manager,
            source_names=data_manager.source_names,
            funcs_childs={"test-hash-table": {}},
            logger=_Logger(),
            llm_model="openai",
            verifier=_Verifier(),
            params={},
        )

        callees = pipeline._extract_direct_callees_from_c_body(
            "test-hash-table",
            make_function_ref("test-hash-table", "caller"),
        )

        self.assertEqual(callees, [make_function_ref("test-hash-table", "new_value")])

    def test_heuristic_callee_extraction_reads_qualified_owner_body(self):
        data_manager = _DataManager()
        data_manager.data = [
            {
                "caller": "void caller(void) { wrong_dependency(); }",
                "wrong_dependency": "void wrong_dependency(void) {}",
            },
            {
                "caller": "void caller(void) { right_dependency(); }",
                "right_dependency": "void right_dependency(void) {}",
            },
        ]
        data_manager.func_to_indices = {
            "caller": [0, 1],
            "wrong_dependency": [0],
            "right_dependency": [1],
        }
        data_manager.source_names = ["tests", "library"]
        data_manager.include_files_indices = {0, 1}

        pipeline = TranslationPipeline(
            data_manager=data_manager,
            source_names=data_manager.source_names,
            funcs_childs={"tests": {}},
            logger=_Logger(),
            llm_model="openai",
            verifier=_Verifier(),
            params={},
        )

        callees = pipeline._extract_direct_callees_from_c_body(
            "tests",
            make_function_ref("library", "caller"),
        )

        self.assertEqual(callees, [make_function_ref("library", "right_dependency")])

    def test_structured_dependency_patch_commits_with_candidate_archive(self):
        pipeline = TranslationPipeline(
            data_manager=_DataManager(),
            source_names=["src"],
            funcs_childs={"test_src": {"foo": []}},
            logger=_Logger(),
            llm_model="openai",
            verifier=_Verifier(),
            params={},
        )
        archive = {"src": {}}
        pipeline.initialize_module_sources(archive)
        context = StructuredTranslationContext(
            mode="gen",
            revision="R1",
            writable_sources=("src", "Cargo.toml"),
            known_sources=("src", "Cargo.toml"),
            units=(
                StructuredUnit(
                    unit_id="F1", owner="src", kind="function",
                    name="foo", allow=("add",), code="",
                ),
                StructuredUnit(
                    unit_id="P1", owner="Cargo.toml", kind="cargo_dependencies",
                    name="dependencies", allow=("add",), code="[dependencies]\n",
                    language="toml",
                ),
            ),
            target_unit_id="F1",
            allow_legacy_response=False,
            require_referenced_changes=True,
        )
        response = """<response v="1" rev="R1">
  <unit ref="F1" action="add"><![CDATA[pub fn foo() { fastrand::bool(); }]]></unit>
  <unit ref="P1" action="add"><![CDATA[[dependencies]
fastrand = "2"]]></unit>
</response>"""

        candidate, error = pipeline.archive_builder._apply_response_to_archive(
            response,
            "foo",
            "src",
            ["src"],
            archive,
            allowed_function_names={"foo"},
            structured_context=context,
        )
        staged_manifest = pipeline.cc_mini_fallback.candidate_manifest_sections(
            candidate
        )
        commit = pipeline.commit_archive_revision(
            candidate,
            include_files=["src"],
            origin="translation",
        )

        self.assertEqual(error, "")
        self.assertEqual(
            staged_manifest,
            {"dependencies": {"fastrand": "2"}},
        )
        self.assertTrue(commit.ok, commit.message)
        self.assertEqual(
            pipeline.cargo_manifest_sections_snapshot(),
            {"dependencies": {"fastrand": "2"}},
        )
        self.assertIsNone(
            pipeline.cc_mini_fallback.candidate_manifest_sections(candidate)
        )

    def test_unsafe_pointer_policy_rejects_by_default(self):
        pipeline = TranslationPipeline(
            data_manager=_DataManager(),
            source_names=["src"],
            funcs_childs={"test_src": {"foo": []}},
            logger=_Logger(),
            llm_model="openai",
            verifier=_Verifier(),
            params={},
        )

        self.assertTrue(pipeline.hard_reject_c_pointers)
        self.assertEqual(pipeline.safety_gate_reject_retries, 2)

    def test_explicit_module_repair_delete_commits_through_revision_gate(self):
        pipeline = TranslationPipeline(
            data_manager=_DataManager(),
            source_names=["src"],
            funcs_childs={"test_src": {"run": []}},
            logger=_Logger(),
            llm_model="openai",
            verifier=_Verifier(),
            params={},
        )
        extra = "\n".join(
            [
                "#[derive(Clone)]",
                "pub struct Item;",
                "impl Clone for Item { fn clone(&self) -> Self { Item } }",
            ]
        )
        function = "pub fn run() {}\n"
        archive = {"src": {"extra": extra, "run": function}}
        pipeline.initialize_module_sources(archive)
        module_sources, module_to_source = pipeline.archive_builder._build_module_sources(
            archive,
            ["src"],
        )
        diagnostic = type(
            "Diagnostic",
            (),
            {
                "level": "error",
                "related_spans": [
                    type("Span", (), {"module": "src", "line": 1})(),
                    type("Span", (), {"module": "src", "line": 3})(),
                ],
            },
        )()
        context = ModuleItemRepairProtocol().build_context(
            archive=archive,
            module_sources=module_sources,
            module_to_source=module_to_source,
            diagnostics=[diagnostic],
        )

        candidate, merge_error = pipeline.archive_builder._apply_response_to_archive(
            "// ast_delete: M2",
            "run",
            "src",
            ["src"],
            archive,
            module_repair_context=context,
        )
        commit = pipeline.commit_archive_revision(
            candidate,
            include_files=["src"],
            origin="translation",
        )

        self.assertEqual(merge_error, "")
        self.assertTrue(commit.ok, commit.message)
        self.assertNotIn("impl Clone", pipeline.module_source_snapshot()["src"])

    def test_pipeline_bootstraps_authoritative_modules_from_legacy_results(self):
        pipeline = TranslationPipeline(
            data_manager=_DataManager(),
            source_names=["src"],
            funcs_childs={"test_src": {"foo": []}},
            logger=_Logger(),
            llm_model="openai",
            verifier=_Verifier(),
            params={},
        )
        results = {
            "src": {
                "extra": "pub struct Item { pub value: i32 }\n",
                "foo": "pub fn foo() -> i32 { 1 }\n",
            }
        }

        pipeline.initialize_module_sources(results)

        source = pipeline.module_source_snapshot()["src"]
        self.assertIn("pub struct Item", source)
        self.assertIn("pub fn foo()", source)
        self.assertFalse(pipeline.module_revision_metadata()["verified"])

    def test_pipeline_commits_verified_archive_as_new_module_revision(self):
        pipeline = TranslationPipeline(
            data_manager=_DataManager(),
            source_names=["src"],
            funcs_childs={"test_src": {"foo": []}},
            logger=_Logger(),
            llm_model="openai",
            verifier=_Verifier(),
            params={},
        )
        initial = {"src": {"foo": "pub fn foo() -> i32 { 1 }\n"}}
        pipeline.initialize_module_sources(initial)
        candidate = {
            "src": {
                "extra": "pub struct Item { pub value: i64 }\n",
                "foo": "pub fn foo() -> i32 { 2 }\n",
            }
        }
        pipeline.cc_mini_fallback.stage_candidate_manifest_sections(
            candidate,
            {"dependencies": {"serde": "1"}},
        )
        accepted_modules, module_to_source = pipeline.archive_builder._build_module_sources(
            candidate,
            ["src"],
        )
        pipeline.cc_mini_fallback.stage_candidate_module_sources(
            candidate,
            {
                module_to_source[module_name]: module_text
                for module_name, module_text in accepted_modules.items()
            },
        )

        result = pipeline.commit_archive_revision(
            candidate,
            include_files=["src"],
            origin="llm",
        )

        self.assertTrue(result.ok, result.message)
        source = pipeline.module_source_snapshot()["src"]
        self.assertIn("pub value: i64", source)
        self.assertIn("{ 2 }", source)
        self.assertTrue(pipeline.module_revision_metadata()["verified"])
        self.assertEqual(
            pipeline.cargo_manifest_sections_snapshot()["dependencies"],
            {"serde": "1"},
        )
        self.assertIsNone(
            pipeline.cc_mini_fallback.candidate_module_sources(candidate)
        )

    def test_pipeline_renders_exact_accepted_module_until_bucket_changes(self):
        pipeline = TranslationPipeline(
            data_manager=_DataManager(),
            source_names=["src"],
            funcs_childs={"test_src": {"foo": []}},
            logger=_Logger(),
            llm_model="openai",
            verifier=_Verifier(),
            params={},
        )
        initial = {"src": {"foo": "pub fn foo() -> i32 { 1 }\n"}}
        pipeline.initialize_module_sources(initial)
        candidate = {"src": {"foo": "pub fn foo() -> i32 { 2 }\n"}}
        accepted = "pub struct Kept;\n\npub fn foo() -> i32 { 2 }\n"
        pipeline.cc_mini_fallback.stage_candidate_module_sources(
            candidate,
            {"src": accepted},
        )

        committed = pipeline.commit_archive_revision(
            candidate,
            include_files=["src"],
            origin="cc_mini",
        )
        rendered, _ = pipeline.archive_builder._build_module_sources(candidate, ["src"])

        self.assertTrue(committed.ok, committed.message)
        self.assertEqual(rendered["src"], accepted)
        candidate["src"]["foo"] = "pub fn foo() -> i32 { 3 }\n"
        changed, _ = pipeline.archive_builder._build_module_sources(candidate, ["src"])
        self.assertIn("{ 3 }", changed["src"])
        self.assertNotEqual(changed["src"], accepted)

    def test_authoritative_module_revision_replaces_stale_function_bucket(self):
        pipeline = TranslationPipeline(
            data_manager=_DataManager(),
            source_names=["src"],
            funcs_childs={"test_src": {"foo": []}},
            logger=_Logger(),
            llm_model="openai",
            verifier=_Verifier(),
            params={},
        )
        stale_extra = "#[cfg(not(test))]\npub mod testing {}\n"
        initial = {
            "src": {
                "extra": stale_extra,
                "foo": "pub fn foo() -> i32 { 1 }\n",
            }
        }
        pipeline.initialize_module_sources(initial)

        candidate = {
            "src": {
                "extra": "pub mod testing {}\n",
                "foo": "pub fn foo() -> i32 { 1 }\n",
            }
        }
        accepted = "pub mod testing {}\n\npub fn foo() -> i32 { 1 }\n"
        pipeline.cc_mini_fallback.stage_candidate_module_sources(
            candidate,
            {"src": accepted},
        )
        committed = pipeline.commit_archive_revision(
            candidate,
            include_files=["src"],
            origin="cc_mini",
        )
        self.assertTrue(committed.ok, committed.message)

        stale_results = {
            "src": {
                "extra": stale_extra,
                "foo": "pub fn foo() -> i32 { 1 }\n",
            }
        }
        changed = pipeline.sync_archive_from_module_revision(stale_results)

        self.assertEqual(changed, ["src"])
        self.assertNotIn("cfg(not(test))", stale_results["src"]["extra"])
        rendered, _ = pipeline.archive_builder._build_module_sources(
            stale_results,
            ["src"],
        )
        self.assertEqual(rendered["src"], accepted)

    def test_stability_defaults_use_layered_verification_and_delayed_assist(self):
        pipeline = TranslationPipeline(
            data_manager=_DataManager(),
            source_names=["src"],
            funcs_childs={"test_src": {"foo": []}},
            logger=_Logger(),
            llm_model="openai",
            verifier=_Verifier(),
            params={},
        )

        self.assertEqual(pipeline.verify_scope_mode, "layered")
        self.assertEqual(pipeline.module_noop_handoff_retries, 2)
        self.assertEqual(pipeline.swe_regen_assist_min_regeneration, 2)
        self.assertEqual(pipeline.function_worker.module_noop_handoff_retries, 2)
        self.assertEqual(
            pipeline.function_worker.swe_regen_assist_min_regeneration,
            2,
        )

    def test_candidate_persistence_preflight_rejects_implicit_impl_deletion(self):
        pipeline = TranslationPipeline(
            data_manager=_DataManager(),
            source_names=["src"],
            funcs_childs={"test_src": {"foo": []}},
            logger=_Logger(),
            llm_model="openai",
            verifier=_Verifier(),
            params={},
        )
        before = {
            "src": {
                "extra": (
                    "pub struct Item;\n"
                    "impl Item { pub fn value(&self) -> i32 { 1 } }\n"
                ),
                "foo": "pub fn foo() -> i32 { 1 }\n",
            }
        }
        after = {
            "src": {
                "extra": "pub struct Item;\n",
                "foo": "pub fn foo() -> i32 { 2 }\n",
            }
        }

        error = pipeline.validate_archive_candidate_persistence(
            before,
            after,
            ["src"],
        )
        function_only = pipeline.validate_archive_candidate_persistence(
            before,
            {
                "src": {
                    "extra": before["src"]["extra"],
                    "foo": "pub fn foo() -> i32 { 2 }\n",
                }
            },
            ["src"],
        )

        self.assertIn("implicit AST item deletion", error)
        self.assertIn("Impl Item", error)
        self.assertEqual(function_only, "")

    def test_pipeline_rejects_revision_that_implicitly_drops_declaration(self):
        pipeline = TranslationPipeline(
            data_manager=_DataManager(),
            source_names=["src"],
            funcs_childs={"test_src": {"main": []}},
            logger=_Logger(),
            llm_model="openai",
            verifier=_Verifier(),
            params={},
        )
        initial = {
            "src": {
                "extra": "pub struct Material { pub id: u32 }\n",
                "main": "pub fn main() {}\n",
            }
        }
        pipeline.initialize_module_sources(initial)
        candidate = {"src": {"main": "pub fn main() {}\n"}}

        result = pipeline.commit_archive_revision(
            candidate,
            include_files=["src"],
            origin="translation",
        )

        self.assertFalse(result.ok)
        self.assertIn("Material", pipeline.module_source_snapshot()["src"])

    def test_pipeline_allows_verified_private_use_binding_cleanup(self):
        pipeline = TranslationPipeline(
            data_manager=_DataManager(),
            source_names=["binary-heap"],
            funcs_childs={"test-binary-heap": {"binary_heap_new": []}},
            logger=_Logger(),
            llm_model="openai",
            verifier=_Verifier(),
            params={},
        )
        initial = {
            "binary-heap": {
                "extra": "use std::collections::BinaryHeap;\n",
                "binary_heap_new": "pub fn binary_heap_new<T>() -> BinaryHeap<T> { BinaryHeap::new() }\n",
            }
        }
        pipeline.initialize_module_sources(initial)
        candidate = {
            "binary-heap": {
                "extra": "pub struct BinaryHeap { pub values: Vec<i32> }\n",
                "binary_heap_new": "pub fn binary_heap_new() -> BinaryHeap { BinaryHeap { values: Vec::new() } }\n",
            }
        }

        result = pipeline.commit_archive_revision(
            candidate,
            include_files=["binary-heap"],
            origin="translation",
            allowed_function_replacements={"binary-heap": 1},
        )

        self.assertTrue(result.ok, result.message)
        committed = pipeline.module_source_snapshot()["binary-heap"]
        self.assertNotIn("use std::collections::BinaryHeap", committed)
        self.assertIn("pub struct BinaryHeap", committed)

    def test_pipeline_still_rejects_verified_public_use_binding_cleanup(self):
        pipeline = TranslationPipeline(
            data_manager=_DataManager(),
            source_names=["api"],
            funcs_childs={"test-api": {"run": []}},
            logger=_Logger(),
            llm_model="openai",
            verifier=_Verifier(),
            params={},
        )
        initial = {
            "api": {
                "extra": "pub use std::io::Read;\n",
                "run": "pub fn run() {}\n",
            }
        }
        pipeline.initialize_module_sources(initial)
        candidate = {"api": {"run": "pub fn run() {}\n"}}

        result = pipeline.commit_archive_revision(
            candidate,
            include_files=["api"],
            origin="translation",
        )

        self.assertFalse(result.ok)
        self.assertIn("UseBinding", result.message)

    def test_pipeline_restores_function_index_from_authoritative_modules(self):
        authoritative = {"src": "pub fn foo() -> i32 { 2 }\n"}
        pipeline = TranslationPipeline(
            data_manager=_DataManager(),
            source_names=["src"],
            funcs_childs={"test_src": {"foo": []}},
            logger=_Logger(),
            llm_model="openai",
            verifier=_Verifier(),
            params={},
            module_sources=authoritative,
            module_revision={"revision": 3, "verified": True},
        )
        stale_results = {"src": {"foo": "pub fn foo() -> i32 { 1 }\n"}}

        pipeline.initialize_module_sources(stale_results)

        self.assertIn("{ 2 }", stale_results["src"]["foo"])
        self.assertEqual(pipeline.module_revision_metadata()["revision"], 3)

    def test_main_script_imports_cleanly_before_usage_exit(self):
        proc = subprocess.run(
            [sys.executable, str(SRC_ROOT / "main.py")],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )

        combined = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Usage: python src/main.py <config_path>", combined)
        self.assertNotIn("ImportError", combined)
        self.assertNotIn("ModuleNotFoundError", combined)

    def test_static_error_classifiers_keep_retry_policy_stable(self):
        self.assertTrue(TranslationPipeline._is_llm_transport_error("请求超时: model endpoint did not answer"))
        self.assertTrue(TranslationPipeline._is_llm_transport_error("Error: OPENAI_API_KEY is not set"))
        self.assertFalse(TranslationPipeline._is_llm_transport_error("error[E0425]: cannot find value"))
        self.assertFalse(
            TranslationPipeline._is_retryable_llm_transport_error(
                "pub fn connection_error() -> Result<(), Error> { Ok(()) }"
            )
        )
        self.assertTrue(TranslationPipeline._is_structural_syntax_failure("unclosed delimiter in generated module"))
        self.assertFalse(TranslationPipeline._is_structural_syntax_failure("cannot find value `x`"))
        self.assertEqual(
            TranslationPipeline._find_forbidden_c_pointer_tokens("let p: *mut libc::c_void; let q: void *;"),
            ["c_void(any namespace)", "void*", "raw pointer"],
        )
        self.assertEqual(
            TranslationPipeline._find_forbidden_c_pointer_tokens(
                'pub unsafe extern "C" fn call(ptr: *const i32) {}'
            ),
            ["unsafe", 'extern "C"', "raw pointer"],
        )

    def test_call_llm_logged_uses_configured_max_prompt_chars(self):
        logger = _Logger()
        with tempfile.TemporaryDirectory() as tmp:
            pipeline = TranslationPipeline(
                data_manager=_DataManager(),
                source_names=["src"],
                funcs_childs={"test_src": {"foo": []}},
                logger=logger,
                llm_model="openai",
                verifier=_Verifier(),
                params={
                    "max_retries": 3,
                    "max_regenerations": 2,
                    "max_prompt_chars": 42,
                },
                output_dir=tmp,
            )
            with mock.patch(
                "pipeline.translation_pipeline.generate_response",
                return_value={
                    "content": "pub fn foo() {}",
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                },
            ) as fake_generate:
                pipeline._call_llm_logged(
                    prompt="x" * 100,
                    llm_model="openai",
                    timeout_seconds=5,
                    temperature=0.0,
                    test_source_name="test_src",
                    source_name="src",
                    func_name="foo",
                    stage="initial",
                )

        self.assertEqual(fake_generate.call_args.kwargs["max_prompt_length"], 42)

    def test_call_llm_logged_retries_retryable_transport_error(self):
        logger = _Logger()
        with tempfile.TemporaryDirectory() as tmp:
            pipeline = TranslationPipeline(
                data_manager=_DataManager(),
                source_names=["src"],
                funcs_childs={"test_src": {"foo": []}},
                logger=logger,
                llm_model="openai",
                verifier=_Verifier(),
                params={
                    "max_retries": 3,
                    "max_regenerations": 2,
                    "llm_transport_max_retries": 2,
                    "llm_transport_retry_backoff_seconds": 0,
                },
                output_dir=tmp,
            )
            with mock.patch(
                "pipeline.translation_pipeline.generate_response",
                side_effect=[
                    {
                        "content": "请求超时: 超过 600 秒未返回",
                        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                    },
                    {
                        "content": "pub fn foo() {}",
                        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                    },
                ],
            ) as fake_generate:
                response, chat_id, usage = pipeline._call_llm_logged(
                    prompt="translate foo",
                    llm_model="openai",
                    timeout_seconds=5,
                    temperature=0.0,
                    test_source_name="test_src",
                    source_name="src",
                    func_name="foo",
                    stage="initial",
                )

        self.assertEqual(response, "pub fn foo() {}")
        self.assertEqual(chat_id, "chat_000002")
        self.assertEqual(usage, {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2})
        self.assertEqual(fake_generate.call_count, 2)
        self.assertTrue(any("[LLM-CALL-RETRY]" in message for message in logger.messages), logger.messages)

    def test_call_llm_logged_does_not_retry_context_limit(self):
        logger = _Logger()
        with tempfile.TemporaryDirectory() as tmp:
            pipeline = TranslationPipeline(
                data_manager=_DataManager(),
                source_names=["src"],
                funcs_childs={"test_src": {"foo": []}},
                logger=logger,
                llm_model="openai",
                verifier=_Verifier(),
                params={
                    "max_retries": 3,
                    "max_regenerations": 2,
                    "llm_transport_max_retries": 3,
                    "llm_transport_retry_backoff_seconds": 0,
                },
                output_dir=tmp,
            )
            with mock.patch(
                "pipeline.translation_pipeline.generate_response",
                return_value={
                    "content": "上下文长度超过限制",
                    "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                    "error": {
                        "type": "context_length_exceeded",
                        "prompt_chars": 101,
                        "max_prompt_chars": 100,
                        "over_by_chars": 1,
                    },
                },
            ) as fake_generate:
                response, chat_id, usage = pipeline._call_llm_logged(
                    prompt="x" * 101,
                    llm_model="openai",
                    timeout_seconds=5,
                    temperature=0.0,
                    test_source_name="test_src",
                    source_name="src",
                    func_name="foo",
                    stage="initial",
                )

        self.assertEqual(response, "上下文长度超过限制")
        self.assertEqual(chat_id, "chat_000001")
        self.assertEqual(usage, {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0})
        self.assertEqual(fake_generate.call_count, 1)
        self.assertFalse(any("[LLM-CALL-RETRY]" in message for message in logger.messages), logger.messages)

    def test_call_llm_logged_does_not_retry_nonretryable_account_error(self):
        logger = _Logger()
        with tempfile.TemporaryDirectory() as tmp:
            pipeline = TranslationPipeline(
                data_manager=_DataManager(),
                source_names=["src"],
                funcs_childs={"test_src": {"foo": []}},
                logger=logger,
                llm_model="openai",
                verifier=_Verifier(),
                params={
                    "max_retries": 3,
                    "max_regenerations": 2,
                    "llm_transport_max_retries": 3,
                    "llm_transport_retry_backoff_seconds": 0,
                },
                output_dir=tmp,
            )
            arrearage = "请求出错: Error code: 400 - {'error': {'type': 'Arrearage'}}"
            with mock.patch(
                "pipeline.translation_pipeline.generate_response",
                return_value={
                    "content": arrearage,
                    "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                },
            ) as fake_generate:
                response, chat_id, _ = pipeline._call_llm_logged(
                    prompt="translate foo",
                    llm_model="openai",
                    timeout_seconds=5,
                    temperature=0.0,
                    test_source_name="test_src",
                    source_name="src",
                    func_name="foo",
                    stage="initial",
                )

        self.assertEqual(response, arrearage)
        self.assertEqual(chat_id, "chat_000001")
        self.assertEqual(fake_generate.call_count, 1)
        self.assertFalse(any("[LLM-CALL-RETRY]" in message for message in logger.messages), logger.messages)

    def test_call_llm_logged_returns_last_error_after_retry_exhaustion(self):
        logger = _Logger()
        with tempfile.TemporaryDirectory() as tmp:
            pipeline = TranslationPipeline(
                data_manager=_DataManager(),
                source_names=["src"],
                funcs_childs={"test_src": {"foo": []}},
                logger=logger,
                llm_model="openai",
                verifier=_Verifier(),
                params={
                    "max_retries": 3,
                    "max_regenerations": 2,
                    "llm_transport_max_retries": 1,
                    "llm_transport_retry_backoff_seconds": 0,
                },
                output_dir=tmp,
            )
            final_error = "请求出错: connection reset by peer"
            with mock.patch(
                "pipeline.translation_pipeline.generate_response",
                side_effect=[
                    {
                        "content": "请求超时: 超过 600 秒未返回",
                        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                    },
                    {
                        "content": final_error,
                        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                    },
                ],
            ) as fake_generate:
                response, chat_id, usage = pipeline._call_llm_logged(
                    prompt="translate foo",
                    llm_model="openai",
                    timeout_seconds=5,
                    temperature=0.0,
                    test_source_name="test_src",
                    source_name="src",
                    func_name="foo",
                    stage="initial",
                )

        self.assertEqual(response, final_error)
        self.assertEqual(chat_id, "chat_000002")
        self.assertEqual(usage, {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0})
        self.assertEqual(fake_generate.call_count, 2)

    def test_initial_llm_response_fallback_defaults_enabled(self):
        logger = _Logger()
        with tempfile.TemporaryDirectory() as tmp:
            pipeline = TranslationPipeline(
                data_manager=_DataManager(),
                source_names=["src"],
                funcs_childs={"test_src": {"foo": []}},
                logger=logger,
                llm_model="openai",
                verifier=_Verifier(),
                params={"max_retries": 3, "max_regenerations": 2},
                output_dir=tmp,
            )

            self.assertTrue(pipeline.enable_llm_response_fallback)
            self.assertTrue(pipeline.function_worker.enable_llm_response_fallback)
            self.assertTrue(pipeline.function_worker._should_retry_initial_llm_with_fallback())

    def test_initial_llm_response_fallback_can_be_disabled(self):
        logger = _Logger()
        with tempfile.TemporaryDirectory() as tmp:
            pipeline = TranslationPipeline(
                data_manager=_DataManager(),
                source_names=["src"],
                funcs_childs={"test_src": {"foo": []}},
                logger=logger,
                llm_model="openai",
                verifier=_Verifier(),
                params={
                    "max_retries": 3,
                    "max_regenerations": 2,
                    "enable_llm_response_fallback": 0,
                    "enable_swe_agent_fallback": 1,
                },
                output_dir=tmp,
            )

            self.assertFalse(pipeline.enable_llm_response_fallback)
            self.assertFalse(pipeline.function_worker.enable_llm_response_fallback)
            self.assertFalse(pipeline.function_worker._should_retry_initial_llm_with_fallback())
            self.assertTrue(pipeline.enable_cc_mini_agent_fallback)

    def test_process_func_preserves_valid_existing_checkpoint_without_llm(self):
        logger = _Logger()
        with tempfile.TemporaryDirectory() as tmp:
            pipeline = TranslationPipeline(
                data_manager=_DataManager(),
                source_names=["src"],
                funcs_childs={"test_src": {"foo": []}},
                logger=logger,
                llm_model="openai",
                verifier=_Verifier(),
                params={"max_retries": 3, "max_regenerations": 2},
                output_dir=tmp,
            )
            results = {"src": {"foo": "pub fn foo() -> i32 { 1 }"}}
            errors = {"src": {"foo": "historical failure"}}
            retry_counts = {}

            pipeline.process_func(
                test_source_name="test_src",
                func_name="foo",
                depth=0,
                results=results,
                all_error_funcs_content=errors,
                once_retry_count_dict=retry_counts,
            )

            self.assertEqual(results, {"src": {"foo": "pub fn foo() -> i32 { 1 }"}})
            self.assertEqual(errors, {})
            self.assertEqual(retry_counts, {})
            self.assertTrue(
                any("[CLEAR-STALE-ERROR] src:foo" in message for message in logger.messages),
                logger.messages,
            )

    def test_pipeline_components_do_not_fallback_to_global_pipeline_namespace(self):
        logger = _Logger()
        with tempfile.TemporaryDirectory() as tmp:
            pipeline = TranslationPipeline(
                data_manager=_DataManager(),
                source_names=["src"],
                funcs_childs={"test_src": {"foo": []}},
                logger=logger,
                llm_model="openai",
                verifier=_Verifier(),
                params={"max_retries": 3, "max_regenerations": 2},
                output_dir=tmp,
            )

            self.assertNotEqual(type(pipeline.function_worker).__name__, "_PipelineComponentAdapter")
            self.assertFalse(hasattr(pipeline.function_worker, "_merge_extra"))
            self.assertFalse(hasattr(TranslationPipeline, "__getattr__"))

    def test_pipeline_wired_function_worker_records_final_failure(self):
        logger = _Logger()
        with tempfile.TemporaryDirectory() as tmp:
            pipeline = TranslationPipeline(
                data_manager=_DataManager(),
                source_names=["src"],
                funcs_childs={"test_src": {"foo": []}},
                logger=logger,
                llm_model="openai",
                verifier=_Verifier(),
                params={"max_retries": 3, "max_regenerations": 2},
                output_dir=tmp,
            )
            errors = {}
            state = FunctionRunState(
                test_source_name="test_src",
                source_name="src",
                func_name="foo",
                include_files=["src"],
                results={},
                all_error_funcs_content=errors,
                once_retry_count_dict={},
                last_template="pub fn foo() {}\n",
                last_feedback="LLM failed",
                last_detailed_compile_feedback="transport error",
            )

            pipeline.function_worker.record_final_failure(state)

            self.assertIn("foo", errors["src"])
            self.assertIn("LLM failed", errors["src"]["foo"])
            self.assertIn("transport error", errors["src"]["foo"])

    def test_cc_mini_default_config_can_come_from_environment(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".cc-mini.toml"
            config_path.write_text("model = 'test'\n", encoding="utf-8")

            with mock.patch.dict(os.environ, {"CC_MINI_CONFIG": str(config_path)}, clear=False):
                self.assertEqual(
                    TranslationPipeline._derive_cc_mini_default_config_path(),
                    str(config_path),
                )

    def test_cc_mini_agent_instances_are_isolated_per_request(self):
        logger = _Logger()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".cc-mini.toml"
            config_path.write_text("model = 'test'\n", encoding="utf-8")
            pipeline = TranslationPipeline(
                data_manager=_DataManager(),
                source_names=["src"],
                funcs_childs={"test_src": {"foo": []}},
                logger=logger,
                llm_model="openai",
                verifier=_Verifier(),
                params={
                    "enable_cc_mini_agent_fallback": 1,
                    "cc_mini_config": str(config_path),
                },
                output_dir=tmp,
            )

            with mock.patch.object(TranslationPipeline, "_cc_mini_agent_class", _FakeCcMiniAgent), \
                 mock.patch.object(TranslationPipeline, "_cc_mini_options_class", _FakeCcMiniOptions), \
                 mock.patch.object(TranslationPipeline, "_cc_mini_agent_import_attempted", True), \
                 mock.patch.object(TranslationPipeline, "_cc_mini_agent_import_error", ""):
                first = pipeline._get_cc_mini_agent_instance(tmp)
                second = pipeline._get_cc_mini_agent_instance(tmp)

            self.assertIsNotNone(first)
            self.assertIsNotNone(second)
            self.assertIsNot(first, second)
            self.assertEqual(len(pipeline._cc_mini_agent_instances), 2)
            self.assertTrue(any("isolated=1" in msg for msg in logger.messages))

    def test_cc_mini_memory_dir_is_scoped_to_current_run_output(self):
        logger = _Logger()
        with tempfile.TemporaryDirectory() as tmp:
            output_dir = Path(tmp) / "Output"
            output_dir.mkdir()
            config_path = Path(tmp) / ".cc-mini.toml"
            config_path.write_text("model = 'test'\n", encoding="utf-8")
            pipeline = TranslationPipeline(
                data_manager=_DataManager(),
                source_names=["src"],
                funcs_childs={"test_src": {"foo": []}},
                logger=logger,
                llm_model="openai",
                verifier=_Verifier(),
                params={
                    "enable_cc_mini_agent_fallback": 1,
                    "cc_mini_config": str(config_path),
                },
                output_dir=str(output_dir),
            )

            with mock.patch.object(TranslationPipeline, "_cc_mini_agent_class", _FakeCcMiniAgent), \
                 mock.patch.object(TranslationPipeline, "_cc_mini_options_class", _FakeCcMiniOptions), \
                 mock.patch.object(TranslationPipeline, "_cc_mini_agent_import_attempted", True), \
                 mock.patch.object(TranslationPipeline, "_cc_mini_agent_import_error", ""):
                agent = pipeline._get_cc_mini_agent_instance(tmp)

            expected = output_dir / "state" / "cc_mini_memory"
            self.assertIsNotNone(agent)
            cc_mini_options = agent._agent.kwargs["options"]
            self.assertEqual(cc_mini_options.kwargs["memory_dir"], str(expected))
            self.assertTrue(expected.is_dir())

    def test_source_complete_runtime_check_merges_repaired_archive(self):
        logger = _Logger()
        with tempfile.TemporaryDirectory() as tmp:
            data_manager = _DataManager()
            data_manager.all_include_files = ["src", "test_src"]
            pipeline = TranslationPipeline(
                data_manager=data_manager,
                source_names=["src", "test_src"],
                funcs_childs={"test_src": {"test_foo": []}},
                logger=logger,
                llm_model="openai",
                verifier=_Verifier(),
                params={
                    "test_runtime_check_enabled": 1,
                    "test_runtime_check_mode": "source_complete",
                },
                output_dir=tmp,
            )
            results = {
                "src": {"foo": "pub fn foo() -> i32 { 1 }\n"},
                "test_src": {"test_foo": "#[test]\npub fn test_foo() { assert_eq!(1, 1); }\n"},
                "shared": {"helper": "pub fn helper() -> i32 { 1 }\n"},
                "test_other": {"test_other": "#[test]\npub fn test_other() {}\n"},
            }
            errors = {
                "shared": {
                    "helper": "stale helper failure",
                    "still_failed": "do not clear unrelated failed function",
                }
            }
            repaired = {
                "src": {"foo": "pub fn foo() -> i32 { 2 }\n"},
                "test_src": {
                    "test_foo": "#[test]\npub fn test_foo() { assert_eq!(2, 2); }\n",
                    "test_bar": "#[test]\npub fn test_bar() {}\n",
                },
                "shared": {"helper": "pub fn helper() -> i32 { 2 }\n"},
                "test_other": {"test_other": "#[test]\npub fn test_other() { assert!(true); }\n"},
            }
            calls = []

            def fake_source_runtime(**kwargs):
                calls.append(kwargs)
                return True, "runtime cargo test passed via CC-MINI", repaired

            pipeline.cc_mini_fallback._run_source_module_with_optional_swe_repair = fake_source_runtime

            pipeline._run_source_runtime_check_after_completion(
                test_source_name="test_src",
                results=results,
                all_error_funcs_content=errors,
            )

            self.assertEqual(len(calls), 1)
            self.assertEqual(results["src"]["foo"], "pub fn foo() -> i32 { 2 }\n")
            self.assertIn("test_bar", results["test_src"])
            self.assertEqual(results["shared"]["helper"], "pub fn helper() -> i32 { 2 }\n")
            self.assertEqual(
                results["test_other"]["test_other"],
                "#[test]\npub fn test_other() { assert!(true); }\n",
            )
            self.assertEqual(errors, {"shared": {"still_failed": "do not clear unrelated failed function"}})
            self.assertEqual(
                pipeline.source_runtime_status["test_src"]["status"],
                "source_runtime_ok",
            )
            self.assertEqual(
                pipeline.runtime_status["test_src"]["__source_complete__"]["status"],
                "source_runtime_passed",
            )
            self.assertEqual(
                pipeline.repair_records["test_src"][0]["modified_files"],
                ["src", "test_src", "shared", "test_other"],
            )
            self.assertIn("{ 2 }", pipeline.module_source_snapshot()["src"])
            self.assertTrue(pipeline.module_revision_metadata()["verified"])

    def test_executable_without_test_dir_skips_source_complete_runtime_check(self):
        logger = _Logger()
        with tempfile.TemporaryDirectory() as tmp:
            data_manager = _DataManager()
            data_manager.has_test = False
            data_manager.all_include_files = ["md5", "main", "test-uncovered_md5"]
            pipeline = TranslationPipeline(
                data_manager=data_manager,
                source_names=["md5", "main", "test-uncovered_md5"],
                funcs_childs={"test-uncovered_md5": {"md5": []}},
                logger=logger,
                llm_model="openai",
                verifier=_Verifier(),
                params={
                    "project_kind": "executable",
                    "test_runtime_check_enabled": 1,
                    "test_runtime_check_mode": "source_complete",
                },
                output_dir=tmp,
            )
            calls = []

            def fake_source_runtime(**kwargs):
                calls.append(kwargs)
                return False, "should not run", None

            pipeline.cc_mini_fallback._run_source_module_with_optional_swe_repair = fake_source_runtime

            pipeline._run_source_runtime_check_after_completion(
                test_source_name="test-uncovered_md5",
                results={"md5": {"md5": "pub fn md5() {}\n"}},
                all_error_funcs_content={},
            )

            self.assertEqual(calls, [])
            self.assertEqual(
                pipeline.source_runtime_status["test-uncovered_md5"]["status"],
                "source_runtime_skipped_executable_blackbox",
            )
            self.assertEqual(
                pipeline.runtime_status["test-uncovered_md5"]["__source_complete__"]["status"],
                "source_runtime_skipped_executable_blackbox",
            )

    def test_source_complete_runtime_check_skips_when_full_project_pass_cache_matches(self):
        logger = _Logger()
        with tempfile.TemporaryDirectory() as tmp:
            data_manager = _DataManager()
            data_manager.all_include_files = ["src", "test_src"]
            pipeline = TranslationPipeline(
                data_manager=data_manager,
                source_names=["src", "test_src"],
                funcs_childs={"test_src": {"test_foo": []}},
                logger=logger,
                llm_model="openai",
                verifier=_Verifier(),
                params={
                    "test_runtime_check_enabled": 1,
                    "test_runtime_check_mode": "source_complete",
                },
                output_dir=tmp,
                source_runtime_pass_cache={},
            )
            results = {
                "src": {"foo": "pub fn foo() -> i32 { 1 }\n"},
                "test_src": {"test_foo": "#[test]\npub fn test_foo() { assert_eq!(1, 1); }\n"},
            }
            errors = {}
            runtime_archive = pipeline.function_worker._build_runtime_test_archive(
                results,
                {},
                ["src", "test_src"],
            )
            fingerprint = pipeline._fingerprint_source_runtime_archive(
                runtime_archive,
                ["src", "test_src"],
            )
            pipeline.source_runtime_pass_cache.update(
                {
                    "version": 2,
                    "passes": {
                        fingerprint: {
                            "fingerprint": fingerprint,
                            "command": "cargo test --quiet",
                            "mode": "source_complete",
                            "passed_by_source": "test_src",
                        }
                    },
                }
            )

            def fail_if_called(**kwargs):
                raise AssertionError("source runtime repair should be skipped on cache hit")

            pipeline.cc_mini_fallback._run_source_module_with_optional_swe_repair = fail_if_called

            pipeline._run_source_runtime_check_after_completion(
                test_source_name="test_src",
                results=results,
                all_error_funcs_content=errors,
            )

            self.assertEqual(
                pipeline.source_runtime_status["test_src"]["status"],
                "source_runtime_ok",
            )
            self.assertEqual(
                pipeline.runtime_status["test_src"]["__source_complete__"]["status"],
                "source_runtime_passed_cached",
            )
            self.assertTrue(any("[SOURCE-RUNTIME-SKIP-CACHED-PASS]" in msg for msg in logger.messages))

    def test_source_runtime_fingerprint_ignores_source_specific_include_scope(self):
        logger = _Logger()
        with tempfile.TemporaryDirectory() as tmp:
            data_manager = _DataManager()
            data_manager.all_include_files = ["src", "test_src"]
            pipeline = TranslationPipeline(
                data_manager=data_manager,
                source_names=["src", "test_src"],
                funcs_childs={"test_src": {"test_foo": []}},
                logger=logger,
                llm_model="openai",
                verifier=_Verifier(),
                params={
                    "test_runtime_check_enabled": 1,
                    "test_runtime_check_mode": "source_complete",
                },
                output_dir=tmp,
            )
            archive = {
                "src": {"foo": "pub fn foo() -> i32 { 1 }\n"},
                "test_src": {"test_foo": "#[test]\npub fn test_foo() { assert_eq!(1, 1); }\n"},
            }

            self.assertEqual(
                pipeline._fingerprint_source_runtime_archive(archive, ["src", "test_src"]),
                pipeline._fingerprint_source_runtime_archive(archive, ["src"]),
            )

    def test_source_runtime_fingerprint_changes_with_candidate_manifest(self):
        pipeline = TranslationPipeline(
            data_manager=_DataManager(),
            source_names=["src"],
            funcs_childs={"test_src": {"foo": []}},
            logger=_Logger(),
            llm_model="openai",
            verifier=_Verifier(),
            params={},
        )
        archive = {"src": {"foo": "pub fn foo() {}\n"}}
        before = pipeline._fingerprint_source_runtime_archive(archive, ["src"])

        pipeline.cc_mini_fallback.stage_candidate_manifest_sections(
            archive,
            {"dependencies": {"fastrand": "2"}},
        )
        after = pipeline._fingerprint_source_runtime_archive(archive, ["src"])

        self.assertNotEqual(before, after)

    def test_source_complete_runtime_check_reruns_when_pass_cache_fingerprint_changes(self):
        logger = _Logger()
        with tempfile.TemporaryDirectory() as tmp:
            data_manager = _DataManager()
            data_manager.all_include_files = ["src", "test_src"]
            pipeline = TranslationPipeline(
                data_manager=data_manager,
                source_names=["src", "test_src"],
                funcs_childs={"test_src": {"test_foo": []}},
                logger=logger,
                llm_model="openai",
                verifier=_Verifier(),
                params={
                    "test_runtime_check_enabled": 1,
                    "test_runtime_check_mode": "source_complete",
                },
                output_dir=tmp,
                source_runtime_pass_cache={
                    "version": 2,
                    "passes": {
                        "sha256:stale": {
                            "fingerprint": "sha256:stale",
                            "command": "cargo test --quiet",
                            "mode": "source_complete",
                            "passed_by_source": "test_src",
                        }
                    }
                },
            )
            results = {
                "src": {"foo": "pub fn foo() -> i32 { 1 }\n"},
                "test_src": {"test_foo": "#[test]\npub fn test_foo() { assert_eq!(1, 1); }\n"},
            }
            errors = {}
            calls = []

            def fake_source_runtime(**kwargs):
                calls.append(kwargs)
                return True, "cargo test passed", None

            pipeline.cc_mini_fallback._run_source_module_with_optional_swe_repair = fake_source_runtime

            pipeline._run_source_runtime_check_after_completion(
                test_source_name="test_src",
                results=results,
                all_error_funcs_content=errors,
            )

            self.assertEqual(len(calls), 1)
            self.assertEqual(pipeline.source_runtime_pass_cache["version"], 2)
            self.assertIn("sha256:stale", pipeline.source_runtime_pass_cache["passes"])
            self.assertEqual(len(pipeline.source_runtime_pass_cache["passes"]), 2)
            new_entries = [
                entry
                for key, entry in pipeline.source_runtime_pass_cache["passes"].items()
                if key != "sha256:stale"
            ]
            self.assertEqual(len(new_entries), 1)
            self.assertEqual(new_entries[0]["passed_by_source"], "test_src")

    def test_source_complete_runtime_check_ignores_legacy_last_pass_cache(self):
        logger = _Logger()
        with tempfile.TemporaryDirectory() as tmp:
            data_manager = _DataManager()
            data_manager.all_include_files = ["src", "test_src"]
            pipeline = TranslationPipeline(
                data_manager=data_manager,
                source_names=["src", "test_src"],
                funcs_childs={"test_src": {"test_foo": []}},
                logger=logger,
                llm_model="openai",
                verifier=_Verifier(),
                params={
                    "test_runtime_check_enabled": 1,
                    "test_runtime_check_mode": "source_complete",
                },
                output_dir=tmp,
                source_runtime_pass_cache={},
            )
            results = {
                "src": {"foo": "pub fn foo() -> i32 { 1 }\n"},
                "test_src": {"test_foo": "#[test]\npub fn test_foo() { assert_eq!(1, 1); }\n"},
            }
            runtime_archive = pipeline.function_worker._build_runtime_test_archive(
                results,
                {},
                ["src", "test_src"],
            )
            fingerprint = pipeline._fingerprint_source_runtime_archive(
                runtime_archive,
                ["src", "test_src"],
            )
            pipeline.source_runtime_pass_cache["last_pass"] = {
                "fingerprint": fingerprint,
                "command": "cargo test --quiet",
                "mode": "source_complete",
                "passed_by_source": "test_src",
            }
            calls = []

            def fake_source_runtime(**kwargs):
                calls.append(kwargs)
                return True, "cargo test passed", None

            pipeline.cc_mini_fallback._run_source_module_with_optional_swe_repair = fake_source_runtime

            pipeline._run_source_runtime_check_after_completion(
                test_source_name="test_src",
                results=results,
                all_error_funcs_content={},
            )

            self.assertEqual(len(calls), 1)
            self.assertNotIn("last_pass", pipeline.source_runtime_pass_cache)
            self.assertEqual(pipeline.source_runtime_pass_cache["version"], 2)

    def test_cc_mini_loader_accepts_environment_package_path(self):
        old_sys_path = list(sys.path)
        old_module = sys.modules.pop("cc_mini", None)
        old_cache = (
            TranslationPipeline._cc_mini_agent_import_attempted,
            TranslationPipeline._cc_mini_agent_import_error,
            TranslationPipeline._cc_mini_agent_class,
            TranslationPipeline._cc_mini_options_class,
        )
        TranslationPipeline._cc_mini_agent_import_attempted = False
        TranslationPipeline._cc_mini_agent_import_error = ""
        TranslationPipeline._cc_mini_agent_class = None
        TranslationPipeline._cc_mini_options_class = None

        try:
            with tempfile.TemporaryDirectory() as tmp:
                package_dir = Path(tmp) / "cc_mini"
                package_dir.mkdir()
                (package_dir / "__init__.py").write_text(
                    "class CCMini:\n"
                    "    pass\n\n"
                    "class CCMiniOptions:\n"
                    "    pass\n",
                    encoding="utf-8",
                )

                with mock.patch.dict(os.environ, {"CC_MINI_PATH": str(package_dir)}, clear=False):
                    cc_mini_cls = TranslationPipeline._load_cc_mini_agent_class()

                self.assertIsNotNone(cc_mini_cls)
                self.assertEqual(cc_mini_cls.__name__, "CCMini")
                self.assertEqual(TranslationPipeline._cc_mini_agent_import_error, "")
        finally:
            sys.path[:] = old_sys_path
            sys.modules.pop("cc_mini", None)
            if old_module is not None:
                sys.modules["cc_mini"] = old_module
            (
                TranslationPipeline._cc_mini_agent_import_attempted,
                TranslationPipeline._cc_mini_agent_import_error,
                TranslationPipeline._cc_mini_agent_class,
                TranslationPipeline._cc_mini_options_class,
            ) = old_cache


    def test_pending_retirement_forces_caller_migration_then_finalizes(self):
        data_manager = _DataManager()
        data_manager.func_to_indices = {"release": [0], "caller": [0]}
        pipeline = TranslationPipeline(
            data_manager=data_manager,
            source_names=["src"],
            funcs_childs={
                "test_src": {
                    make_function_ref("src", "caller"): [make_function_ref("src", "release")],
                }
            },
            logger=_Logger(),
            llm_model="openai",
            verifier=_Verifier(),
            params={},
        )
        placeholder, error = build_retired_placeholder(
            name="release",
            signature="pub fn release()",
            reason="Ownership makes the hook redundant.",
            caller_action="Remove the call.",
        )
        self.assertEqual(error, "")
        archive = {
            "src": {
                "release": placeholder,
                "caller": "pub fn caller() { release(); }",
            }
        }
        sync_retirement_registry_from_archive(archive, pipeline.retired_functions)

        notes = pipeline._retirement_notes_for_caller(
            "test_src", make_function_ref("src", "caller"), archive
        )
        pipeline._refresh_retirement_statuses(archive)

        self.assertTrue(notes)
        key = make_function_ref("src", "release")
        self.assertEqual(pipeline.retired_functions[key]["status"], "retired_pending")

        archive["src"]["caller"] = "pub fn caller() {}"
        pipeline._refresh_retirement_statuses(archive, allow_finalize=True)
        self.assertEqual(pipeline.retired_functions[key]["status"], "retired")


if __name__ == "__main__":
    unittest.main()
