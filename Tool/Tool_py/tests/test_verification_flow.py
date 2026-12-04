import sys
import unittest
from pathlib import Path
from types import SimpleNamespace


SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC_ROOT))

from pipeline.verification_flow import VerificationFlow


def _verification_flow():
    flow = VerificationFlow()
    flow._clip_text = lambda text, max_chars: str(text or "") if len(str(text or "")) <= max_chars else str(text or "")[:max_chars]
    return flow


class VerificationFlowTest(unittest.TestCase):
    def test_force_fresh_verification_bypasses_cache_and_restores_setting(self):
        observed_cache_settings = []

        class Verifier:
            verify_cache_enabled = True
            manifest_sections = {}

            def verify_modules(self, module_sources, crate_name):
                observed_cache_settings.append(self.verify_cache_enabled)
                return SimpleNamespace(success=True)

        flow = _verification_flow()
        flow.verifier = Verifier()
        flow.logger = SimpleNamespace(info=lambda message: None)
        flow._resolve_verify_scopes = lambda **kwargs: (["src"], [])
        flow._build_module_sources = lambda archive, scope: ({"src": "pub fn f() {}"}, {})

        result, used, stage, scope = flow._verify_archive_with_strategy(
            archive={"src": {"f": "pub fn f() {}"}},
            source_name="src",
            include_files=["src"],
            crate_name="roundtrip_src_f",
            remaining_budget=2,
            log_label="roundtrip:src:f",
            force_fresh=True,
        )

        self.assertTrue(result.success)
        self.assertEqual((used, stage, scope), (1, "primary", ["src"]))
        self.assertEqual(observed_cache_settings, [False])
        self.assertTrue(flow.verifier.verify_cache_enabled)

    def test_verify_archive_uses_candidate_manifest_and_restores_verifier_state(self):
        observed_manifests = []

        class Verifier:
            def __init__(self):
                self.manifest_sections = {"dependencies": {"serde": "1"}}

            def verify_modules(self, module_sources, crate_name):
                observed_manifests.append(dict(self.manifest_sections))
                return SimpleNamespace(success=True)

        flow = _verification_flow()
        flow.verifier = Verifier()
        flow.logger = SimpleNamespace(info=lambda message: None)
        flow._resolve_verify_scopes = lambda **kwargs: (["raytrace"], [])
        flow._build_module_sources = lambda archive, scope: ({"raytrace": "pub fn render() {}"}, {})
        candidate_manifest = {"dependencies": {"fastrand": "2"}}
        flow.manifest_sections_resolver = lambda archive: candidate_manifest

        result, used, stage, scope = flow._verify_archive_with_strategy(
            archive={"raytrace": {"render": "pub fn render() {}"}},
            source_name="raytrace",
            include_files=["raytrace"],
            crate_name="roundtrip_raytrace_render",
            remaining_budget=2,
            log_label="roundtrip:raytrace:render",
        )

        self.assertTrue(result.success)
        self.assertEqual((used, stage, scope), (1, "primary", ["raytrace"]))
        self.assertEqual(observed_manifests, [candidate_manifest])
        self.assertEqual(
            flow.verifier.manifest_sections,
            {"dependencies": {"serde": "1"}},
        )

    def test_strip_cargo_check_raw_keeps_model_relevant_prefix(self):
        detail = "first useful line\n[cargo-check-raw]\nraw cargo noise"

        self.assertEqual(VerificationFlow._strip_cargo_check_raw(detail), "first useful line")

    def test_score_single_diagnostic_prioritizes_timeouts(self):
        timeout_diag = SimpleNamespace(code="TIMEOUT", message="", rendered="")
        missing_value_diag = SimpleNamespace(code="E0425", message="cannot find value", rendered="")

        self.assertGreater(
            VerificationFlow._score_single_diagnostic(timeout_diag),
            VerificationFlow._score_single_diagnostic(missing_value_diag),
        )

    def test_format_verify_diagnostics_filters_focus_modules_and_keeps_raw_output(self):
        verify_result = SimpleNamespace(
            diagnostics=[
                SimpleNamespace(
                    module="target_mod",
                    level="error",
                    code="E0425",
                    line=7,
                    column=9,
                    message="cannot find value",
                    rendered="rendered target",
                ),
                SimpleNamespace(
                    module="other_mod",
                    level="error",
                    code="E0308",
                    line=1,
                    column=1,
                    message="mismatched types",
                    rendered="rendered other",
                ),
            ],
            raw_output="raw cargo output",
            summarize_for_llm=lambda max_items=12: "summary",
        )

        formatted = _verification_flow()._format_verify_diagnostics_for_debug(
            verify_result,
            focus_modules={"target_mod"},
        )

        self.assertIn("[error] E0425 target_mod:7:9 cannot find value", formatted)
        self.assertIn("rendered target", formatted)
        self.assertIn("[cargo-check-raw]", formatted)
        self.assertIn("raw cargo output", formatted)
        self.assertNotIn("other_mod", formatted)

    def test_bucket_has_translated_content_checks_extra_and_functions(self):
        self.assertFalse(VerificationFlow._bucket_has_translated_content({}))
        self.assertFalse(VerificationFlow._bucket_has_translated_content({"extra": "  ", "foo": ""}))
        self.assertTrue(VerificationFlow._bucket_has_translated_content({"extra": "pub const X: usize = 1;"}))
        self.assertTrue(VerificationFlow._bucket_has_translated_content({"foo": "pub fn foo() {}"}))

    def test_collect_verify_scope_sources_follows_includes_and_direct_callees(self):
        class DataManager:
            include_dict = {"src_a": ["src_b"], "src_b": []}

            def get_source_name_by_func_name(self, name, respect_scope=False):
                return {"child": "src_c"}.get(name, "")

        harness = _verification_flow()
        harness.owner_scoped_verify = True
        harness.data_manager = DataManager()
        harness.funcs_childs = {"src_a": {"root": ["child"]}}
        harness._is_test_source = lambda source_name: source_name.startswith("tests/")

        scope = harness._collect_verify_scope_sources(
            source_name="src_a",
            include_files=["src_a", "src_b", "src_c", "tests/foo_test"],
        )

        self.assertEqual(scope, ["src_a", "src_b", "src_c"])

    def test_collect_verify_scope_sources_includes_callers_of_changed_module(self):
        class DataManager:
            include_dict = {"caller": ["support"], "callee": [], "support": []}

            def get_source_name_by_func_name(self, name, respect_scope=False):
                return {"call": "caller", "work": "callee"}.get(name, "")

        harness = _verification_flow()
        harness.owner_scoped_verify = True
        harness.data_manager = DataManager()
        harness.funcs_childs = {"test_root": {"call": ["work"]}}
        harness._is_test_source = lambda source_name: False

        scope = harness._collect_verify_scope_sources(
            source_name="callee",
            include_files=["callee", "caller", "support"],
        )

        self.assertEqual(scope, ["callee", "caller", "support"])

    def test_verify_scope_follows_rust_crate_imports_and_reverse_consumers(self):
        class DataManager:
            include_dict = {}

            def get_source_name_by_func_name(self, name, respect_scope=False):
                return ""

        archive = {
            "rb-tree": {
                "extra": (
                    "use crate::alloc_testing::{alloc_count_increment, "
                    "alloc_test_can_allocate};\n"
                ),
                "parent": "pub fn parent() {}\n",
            },
            "alloc-testing": {
                "alloc": "pub fn alloc_count_increment() {}\n",
            },
            "unrelated": {"work": "pub fn work() {}\n"},
        }

        def build_modules(current_archive, sources):
            mapping = {
                "rb-tree": "rb_tree",
                "alloc-testing": "alloc_testing",
                "unrelated": "unrelated",
            }
            modules = {}
            owners = {}
            for source in sources:
                bucket = current_archive[source]
                modules[mapping[source]] = "\n".join(bucket.values())
                owners[mapping[source]] = source
            return modules, owners

        flow = _verification_flow()
        flow.owner_scoped_verify = True
        flow.data_manager = DataManager()
        flow.funcs_childs = {}
        flow._is_test_source = lambda source_name: False
        flow._build_module_sources = build_modules
        include_files = ["rb-tree", "alloc-testing", "unrelated"]

        owner_scope = flow._collect_verify_scope_sources(
            "rb-tree",
            include_files,
            archive=archive,
        )
        reverse_scope = flow._collect_verify_scope_sources(
            "alloc-testing",
            include_files,
            archive=archive,
        )

        self.assertEqual(owner_scope, ["rb-tree", "alloc-testing"])
        self.assertEqual(reverse_scope, ["rb-tree", "alloc-testing"])

        excluded_dependency_scope = flow._collect_verify_scope_sources(
            "rb-tree",
            ["rb-tree"],
            archive=archive,
        )
        self.assertEqual(
            excluded_dependency_scope,
            ["rb-tree", "alloc-testing"],
        )

    def test_non_test_entry_keeps_explicit_test_named_dependency(self):
        class DataManager:
            include_dict = {}

            def get_source_name_by_func_name(self, name, respect_scope=False):
                return ""

        archive = {
            "testmain": {
                "main": "pub fn main() { crate::test::run(); }\n",
            },
            "test": {
                "run": "pub fn run() {}\n",
            },
            "unrelated-test": {
                "run": "pub fn run() {}\n",
            },
        }

        def build_modules(current_archive, sources):
            modules = {
                source.replace("-", "_"): "\n".join(current_archive[source].values())
                for source in sources
            }
            owners = {source.replace("-", "_"): source for source in sources}
            return modules, owners

        flow = _verification_flow()
        flow.owner_scoped_verify = True
        flow.data_manager = DataManager()
        flow.funcs_childs = {}
        flow._is_test_source = lambda source_name: source_name in {
            "test",
            "unrelated-test",
        }
        flow._build_module_sources = build_modules

        scope = flow._collect_verify_scope_sources(
            "testmain",
            ["testmain", "test", "unrelated-test"],
            archive=archive,
        )

        self.assertEqual(scope, ["testmain", "test"])


if __name__ == "__main__":
    unittest.main()
