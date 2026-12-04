import sys
import unittest
from pathlib import Path


SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC_ROOT))

from pipeline.rust_archive import RustArchiveBuilder
from pipeline.module_repair import ModuleItemRepairProtocol, ModuleRepairContext
from pipeline.structured_translation import (
    StructuredTranslationContext,
    StructuredUnit,
)
from pipeline.stats import PipelineStats, apply_pipeline_stats


class _Logger:
    def info(self, *args, **kwargs):
        return None


class _CapturingLogger:
    def __init__(self):
        self.messages = []

    def info(self, message, *args, **kwargs):
        self.messages.append(str(message))


class _DataManager:
    include_dict = {}

    def get_decl_owner(self, symbol):
        return ""

    def get_source_name_by_func_name(self, name, respect_scope=False):
        return ""


def _archive_builder():
    builder = RustArchiveBuilder()
    builder.source_names = []
    builder.funcs_childs = {}
    builder.data_manager = _DataManager()
    builder.logger = _Logger()
    builder.params = {"allow_cross_module_writeback": 0}
    builder.enable_dependency_import_guessing = False
    builder._collect_source_dependency_sources = lambda source_name, include_file_set: []
    builder._extract_editable_function_directives = lambda response: (response, None, None)
    builder._find_forbidden_c_pointer_tokens = lambda response: []
    builder._is_cycle_placeholder_function = lambda code: False
    return builder


class RustArchiveBuilderTest(unittest.TestCase):
    def test_test_extra_sanitizer_preserves_ast_parsed_invocation_macros(self):
        extra = """use std::cell::RefCell;

thread_local! {
    static COUNTER: RefCell<i32> = RefCell::new(0);
}

cfg_if::cfg_if! {
    if #[cfg(unix)] {
        const PLATFORM: &str = "unix";
    } else {
        const PLATFORM: &str = "other";
    }
}

pub static NUM_ASSERT: usize = 0;
"""

        sanitized = RustArchiveBuilder._sanitize_non_function_content(extra)

        self.assertEqual(sanitized, extra.strip())
        self.assertIn("thread_local!", sanitized)
        self.assertIn("cfg_if::cfg_if!", sanitized)

    def test_import_sync_does_not_delete_macro_from_unmodified_test_module(self):
        builder = _archive_builder()
        builder.source_names = ["avl-tree", "test-avl-tree"]
        builder._collect_source_dependency_sources = (
            lambda source_name, include_file_set: []
        )
        archive = {
            "avl-tree": {
                "avl_tree_lookup": "pub fn avl_tree_lookup() {}\n",
            },
            "test-avl-tree": {
                "extra": """use std::cell::RefCell;

thread_local! {
    static COUNTER: RefCell<i32> = RefCell::new(0);
}
""",
                "validate_tree": "pub fn validate_tree() {}\n",
            },
        }
        original_test_bucket = dict(archive["test-avl-tree"])

        builder.sync_archive_imports(
            archive,
            include_files=["avl-tree", "test-avl-tree"],
        )

        self.assertEqual(archive["test-avl-tree"], original_test_bucket)

    def test_structured_function_change_does_not_rewrite_unrelated_macro_extra(self):
        builder = _archive_builder()
        builder.source_names = ["avl-tree", "test-avl-tree"]
        archive = {
            "avl-tree": {
                "avl_tree_lookup": "pub fn avl_tree_lookup() -> i32 { 0 }\n",
            },
            "test-avl-tree": {
                "extra": """use std::cell::RefCell;

thread_local! {
    static COUNTER: RefCell<i32> = RefCell::new(0);
}
""",
                "validate_tree": "pub fn validate_tree() {}\n",
            },
        }
        original_test_bucket = dict(archive["test-avl-tree"])
        context = StructuredTranslationContext(
            mode="repair",
            revision="R1",
            writable_sources=("avl-tree",),
            known_sources=("avl-tree", "test-avl-tree"),
            units=(
                StructuredUnit(
                    unit_id="F1",
                    owner="avl-tree",
                    kind="function",
                    name="avl_tree_lookup",
                    allow=("replace",),
                    code=archive["avl-tree"]["avl_tree_lookup"],
                ),
            ),
            target_unit_id="F1",
        )
        response = """<response v="1" rev="R1">
  <unit ref="F1" action="replace"><![CDATA[pub fn avl_tree_lookup() -> i32 { 1 }]]></unit>
</response>"""

        candidate, error = builder._apply_response_to_archive(
            response,
            "avl_tree_lookup",
            "avl-tree",
            ["avl-tree", "test-avl-tree"],
            archive,
            structured_context=context,
        )

        self.assertEqual(error, "")
        self.assertEqual(candidate["test-avl-tree"], original_test_bucket)
        self.assertIn("{ 1 }", candidate["avl-tree"]["avl_tree_lookup"])

    def test_structured_replace_rejects_implicit_nested_trait_method_deletion(self):
        builder = _archive_builder()
        trait_code = """pub trait SetValueTrait: std::any::Any {
    fn clone_box(&self) -> Box<dyn SetValueTrait>;
    fn as_any(&self) -> &dyn std::any::Any;
    fn any_ref(&self) -> &dyn std::any::Any where Self: Sized { self }
}"""
        archive = {"set": {"extra": trait_code}}
        context = StructuredTranslationContext(
            mode="repair",
            revision="R1",
            writable_sources=("set",),
            known_sources=("set",),
            units=(
                StructuredUnit(
                    unit_id="M1",
                    owner="set",
                    kind="Trait",
                    name="SetValueTrait",
                    allow=("replace", "delete"),
                    code=trait_code,
                ),
            ),
            target_unit_id="",
        )
        response = """<response v="1" rev="R1">
  <unit ref="M1" action="replace"><![CDATA[pub trait SetValueTrait: std::any::Any {
    fn clone_box(&self) -> Box<dyn SetValueTrait>;
    fn as_any(&self) -> &dyn std::any::Any;
}]]></unit>
</response>"""

        candidate, error = builder._apply_response_to_archive(
            response,
            "test_set_iterating_remove",
            "set",
            ["set"],
            archive,
            structured_context=context,
        )

        self.assertIsNone(candidate)
        self.assertIn(
            "TraitMethod SetValueTrait::any_ref",
            error,
        )

    def test_structured_replace_allows_preserved_nested_trait_methods(self):
        builder = _archive_builder()
        trait_code = """pub trait Worker {
    fn run(&self);
}"""
        archive = {"jobs": {"extra": trait_code}}
        context = StructuredTranslationContext(
            mode="repair",
            revision="R1",
            writable_sources=("jobs",),
            known_sources=("jobs",),
            units=(
                StructuredUnit(
                    unit_id="M1",
                    owner="jobs",
                    kind="Trait",
                    name="Worker",
                    allow=("replace", "delete"),
                    code=trait_code,
                ),
            ),
            target_unit_id="",
        )
        response = """<response v="1" rev="R1">
  <unit ref="M1" action="replace"><![CDATA[pub trait Worker {
    fn run(&self);
    fn name(&self) -> &str;
}]]></unit>
</response>"""

        candidate, error = builder._apply_response_to_archive(
            response,
            "repair_worker",
            "jobs",
            ["jobs"],
            archive,
            structured_context=context,
        )

        self.assertEqual(error, "")
        self.assertIn("fn run(&self)", candidate["jobs"]["extra"])
        self.assertIn("fn name(&self)", candidate["jobs"]["extra"])

    def test_structured_response_stages_dependency_patch_with_rust_changes(self):
        builder = _archive_builder()
        staged = []
        builder._candidate_manifest_sections = lambda archive: None
        builder._cargo_manifest_sections_snapshot = lambda: {
            "dependencies": {"serde": "1"}
        }
        builder._stage_candidate_manifest_sections = (
            lambda archive, sections: staged.append((archive, sections))
        )
        archive = {"raytrace": {}}
        context = StructuredTranslationContext(
            mode="gen",
            revision="R1",
            writable_sources=("raytrace", "Cargo.toml"),
            known_sources=("raytrace", "Cargo.toml"),
            units=(
                StructuredUnit(
                    unit_id="F1", owner="raytrace", kind="function",
                    name="render", allow=("add",), code="",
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
  <unit ref="F1" action="add"><![CDATA[pub fn render() { fastrand::bool(); }]]></unit>
  <unit ref="P1" action="add"><![CDATA[[dependencies]
fastrand = "2"]]></unit>
</response>"""

        candidate, error = builder._apply_response_to_archive(
            response,
            "render",
            "raytrace",
            ["raytrace"],
            archive,
            allowed_function_names={"render"},
            structured_context=context,
        )

        self.assertEqual(error, "")
        self.assertNotIn("Cargo.toml", candidate)
        self.assertEqual(len(staged), 1)
        self.assertEqual(staged[0][0], candidate)
        self.assertEqual(
            staged[0][1]["dependencies"],
            {"serde": "1", "fastrand": "2"},
        )

    def test_forbidden_pointer_tokens_warn_without_blocking_archive_merge(self):
        builder = _archive_builder()
        builder.logger = _CapturingLogger()
        builder._find_forbidden_c_pointer_tokens = lambda response: ["unsafe", "raw pointer"]
        archive = {"collector": {}}

        candidate, error = builder._apply_response_to_archive(
            "pub fn update(ptr: *mut i32) { unsafe { *ptr = 1; } }",
            "update",
            "collector",
            ["collector"],
            archive,
            allowed_function_names={"update"},
        )

        self.assertEqual(error, "")
        self.assertIn("unsafe", candidate["collector"]["update"])
        self.assertTrue(
            any(
                "[UNSAFE-WARN]" in message
                and "unsafe,raw pointer" in message
                for message in builder.logger.messages
            )
        )

    def test_structured_response_applies_cross_module_changes_atomically(self):
        builder = _archive_builder()
        archive = {
            "raytrace": {
                "extra": "pub struct Ray { pub distance: f64 }",
                "raytrace": "pub fn raytrace() {}",
            },
            "sphere": {
                "extra": "pub struct Ray { pub distance: f64 }",
                "collide": "pub fn collide(_: &Ray) {}",
            },
        }
        context = StructuredTranslationContext(
            mode="repair",
            revision="R1",
            writable_sources=("raytrace", "sphere"),
            known_sources=("raytrace", "sphere"),
            units=(
                StructuredUnit(
                    unit_id="F1", owner="raytrace", kind="function",
                    name="raytrace", allow=("replace",),
                    code=archive["raytrace"]["raytrace"],
                ),
                StructuredUnit(
                    unit_id="I1", owner="sphere", kind="Struct",
                    name="Ray", allow=("replace", "delete"),
                    code=archive["sphere"]["extra"],
                ),
            ),
            target_unit_id="F1",
        )
        response = """<response v="1" rev="R1">
  <unit ref="F1" action="replace"><![CDATA[pub fn raytrace() { let _ = 1; }]]></unit>
  <unit ref="I1" action="delete" />
  <unit owner="sphere" action="add"><![CDATA[use crate::raytrace::Ray;]]></unit>
</response>"""

        candidate, error = builder._apply_response_to_archive(
            response,
            "raytrace",
            "raytrace",
            ["raytrace", "sphere"],
            archive,
            allowed_function_names={"raytrace"},
            structured_context=context,
        )

        self.assertEqual(error, "")
        self.assertIn("let _ = 1", candidate["raytrace"]["raytrace"])
        self.assertNotIn("pub struct Ray", candidate["sphere"]["extra"])
        self.assertIn("use crate::raytrace::Ray", candidate["sphere"]["extra"])

    def test_structured_generation_adds_target_to_existing_configured_module(self):
        builder = _archive_builder()
        archive = {"calculator": {"extra": ""}}
        context = StructuredTranslationContext(
            mode="gen",
            revision="R1",
            writable_sources=("calculator",),
            known_sources=("calculator",),
            units=(
                StructuredUnit(
                    unit_id="F1", owner="calculator", kind="function",
                    name="calculate", allow=("add",), code="",
                ),
            ),
            target_unit_id="F1",
        )
        response = """<response v="1" rev="R1">
  <unit ref="F1" action="add"><![CDATA[pub fn calculate() -> i32 { 42 }]]></unit>
  <unit owner="calculator" action="add"><![CDATA[use std::fmt::Debug;]]></unit>
</response>"""

        candidate, error = builder._apply_response_to_archive(
            response,
            "calculate",
            "calculator",
            ["calculator"],
            archive,
            allowed_function_names={"calculate"},
            structured_context=context,
        )

        self.assertEqual(error, "")
        self.assertIn("pub fn calculate", candidate["calculator"]["calculate"])
        self.assertIn("use std::fmt::Debug", candidate["calculator"]["extra"])

    def test_referenced_add_slot_writes_non_function_ast_to_its_owner(self):
        builder = _archive_builder()
        archive = {"colour": {"extra": ""}}
        context = StructuredTranslationContext(
            mode="gen",
            revision="R1",
            writable_sources=("colour",),
            known_sources=("colour",),
            units=(
                StructuredUnit(
                    unit_id="F1", owner="colour", kind="function",
                    name="colourMul", allow=("add",), code="",
                ),
                StructuredUnit(
                    unit_id="A1", owner="colour", kind="module_items",
                    name="new_non_function_items", allow=("add",), code="",
                ),
            ),
            target_unit_id="F1",
            allow_legacy_response=False,
            require_referenced_changes=True,
        )
        response = """<response v="1" rev="R1">
  <unit ref="F1" action="add"><![CDATA[pub fn colourMul() {}]]></unit>
  <unit ref="A1" action="add"><![CDATA[pub struct Colour { pub red: f64 }]]></unit>
</response>"""

        candidate, error = builder._apply_response_to_archive(
            response,
            "colourMul",
            "colour",
            ["colour"],
            archive,
            allowed_function_names={"colourMul"},
            structured_context=context,
        )

        self.assertEqual(error, "")
        self.assertIn("pub struct Colour", candidate["colour"]["extra"])

    def test_referenced_add_slot_is_order_independent_for_known_empty_owner(self):
        builder = _archive_builder()
        context = StructuredTranslationContext(
            mode="gen",
            revision="R1",
            writable_sources=("3dsloader",),
            known_sources=("3dsloader",),
            units=(
                StructuredUnit(
                    unit_id="F1", owner="3dsloader", kind="function",
                    name="filelength", allow=("add",), code="",
                ),
                StructuredUnit(
                    unit_id="A1", owner="3dsloader", kind="module_items",
                    name="new_non_function_items", allow=("add",), code="",
                ),
            ),
            target_unit_id="F1",
            allow_legacy_response=False,
            require_referenced_changes=True,
        )
        response = """<response v="1" rev="R1">
  <unit ref="A1" action="add"><![CDATA[use std::fs::File;]]></unit>
  <unit ref="F1" action="add"><![CDATA[pub fn filelength() -> u64 { 0 }]]></unit>
</response>"""

        candidate, error = builder._apply_response_to_archive(
            response,
            "filelength",
            "3dsloader",
            ["3dsloader"],
            {},
            allowed_function_names={"filelength"},
            structured_context=context,
        )

        self.assertEqual(error, "")
        self.assertIn("use std::fs::File", candidate["3dsloader"]["extra"])
        self.assertIn("pub fn filelength", candidate["3dsloader"]["filelength"])

    def test_referenced_add_slot_rejects_foreign_function_declarations(self):
        builder = _archive_builder()
        context = StructuredTranslationContext(
            mode="gen",
            revision="R1",
            writable_sources=("3dsloader",),
            known_sources=("3dsloader",),
            units=(
                StructuredUnit(
                    unit_id="F1", owner="3dsloader", kind="function",
                    name="filelength", allow=("add",), code="",
                ),
                StructuredUnit(
                    unit_id="A1", owner="3dsloader", kind="module_items",
                    name="new_non_function_items", allow=("add",), code="",
                ),
            ),
            target_unit_id="F1",
            require_referenced_changes=True,
        )
        response = """<response v="1" rev="R1">
  <unit ref="F1" action="add"><![CDATA[pub fn filelength() -> u64 { 0 }]]></unit>
  <unit ref="A1" action="add"><![CDATA[extern "C" { pub fn Load3DS(); }]]></unit>
</response>"""

        candidate, error = builder._apply_response_to_archive(
            response,
            "filelength",
            "3dsloader",
            ["3dsloader"],
            {},
            allowed_function_names={"filelength"},
            structured_context=context,
        )

        self.assertIsNone(candidate)
        self.assertIn("A1", error)
        self.assertIn("ForeignMod", error)

    def test_structured_add_accepts_multiple_complete_non_function_ast_items(self):
        builder = _archive_builder()
        archive = {"calculator": {"extra": "", "calculate": "pub fn calculate() {}"}}
        context = StructuredTranslationContext(
            mode="repair",
            revision="R1",
            writable_sources=("calculator",),
            known_sources=("calculator",),
            units=(
                StructuredUnit(
                    unit_id="F1", owner="calculator", kind="function",
                    name="calculate", allow=("replace",),
                    code=archive["calculator"]["calculate"],
                ),
            ),
            target_unit_id="F1",
        )
        response = """<response v="1" rev="R1">
  <unit owner="calculator" action="add"><![CDATA[
use std::fmt::Debug;
use std::io::Read;
  ]]></unit>
</response>"""

        candidate, error = builder._apply_response_to_archive(
            response,
            "calculate",
            "calculator",
            ["calculator"],
            archive,
            structured_context=context,
        )

        self.assertEqual(error, "")
        self.assertIn("use std::fmt::Debug", candidate["calculator"]["extra"])
        self.assertIn("use std::io::Read", candidate["calculator"]["extra"])

    def test_structured_function_rejects_mixed_items_transactionally(self):
        builder = _archive_builder()
        archive = {"calculator": {"extra": ""}}
        context = StructuredTranslationContext(
            mode="gen",
            revision="R1",
            writable_sources=("calculator",),
            known_sources=("calculator",),
            units=(
                StructuredUnit(
                    unit_id="F1", owner="calculator", kind="function",
                    name="calculate", allow=("add",), code="",
                ),
            ),
            target_unit_id="F1",
        )
        response = """<response v="1" rev="R1">
  <unit ref="F1" action="add"><![CDATA[
use std::io::Read;
pub fn calculate() -> i32 { 42 }
  ]]></unit>
</response>"""

        candidate, error = builder._apply_response_to_archive(
            response,
            "calculate",
            "calculator",
            ["calculator"],
            archive,
            structured_context=context,
        )

        self.assertIsNone(candidate)
        self.assertIn("F1", error)
        self.assertIn("Use", error)
        self.assertIn("no part of this unit was applied", error)
        self.assertNotIn("calculate", archive["calculator"])

    def test_structured_function_normalizes_case_and_underscore_name_drift(self):
        builder = _archive_builder()
        archive = {"raytrace": {"extra": ""}}
        context = StructuredTranslationContext(
            mode="gen",
            revision="R1",
            writable_sources=("raytrace",),
            known_sources=("raytrace",),
            units=(
                StructuredUnit(
                    unit_id="F1", owner="raytrace", kind="function",
                    name="renderThread", allow=("add",), code="",
                ),
            ),
            target_unit_id="F1",
        )
        response = """<response v="1" rev="R1">
  <unit ref="F1" action="add"><![CDATA[pub fn render_thread() {}]]></unit>
</response>"""

        candidate, error = builder._apply_response_to_archive(
            response,
            "renderThread",
            "raytrace",
            ["raytrace"],
            archive,
            structured_context=context,
        )

        self.assertEqual(error, "")
        self.assertIn("pub fn renderThread", candidate["raytrace"]["renderThread"])
        self.assertNotIn("fn render_thread", candidate["raytrace"]["renderThread"])

    def test_structured_function_accepts_raw_identifier_for_c_keyword_name(self):
        builder = _archive_builder()
        archive = {"hashmap": {"extra": ""}}
        context = StructuredTranslationContext(
            mode="gen",
            revision="R1",
            writable_sources=("hashmap",),
            known_sources=("hashmap",),
            units=(
                StructuredUnit(
                    unit_id="F1",
                    owner="hashmap",
                    kind="function",
                    name="r#match",
                    allow=("add",),
                    code="",
                    storage_key="match",
                ),
            ),
            target_unit_id="F1",
        )
        response = """<response v="1" rev="R1">
  <unit ref="F1" action="add"><![CDATA[pub fn r#match(value: i32) -> bool { value == 1 }]]></unit>
</response>"""

        candidate, error = builder._apply_response_to_archive(
            response,
            "match",
            "hashmap",
            ["hashmap"],
            archive,
            structured_context=context,
        )

        self.assertEqual(error, "")
        self.assertIn("match", candidate["hashmap"])
        self.assertNotIn("r#match", candidate["hashmap"])
        self.assertIn("pub fn r#match", candidate["hashmap"]["match"])

    def test_legacy_function_response_stores_raw_identifier_under_source_name(self):
        result, error = _archive_builder()._apply_response_to_archive(
            response_code="pub fn r#match(value: i32) -> bool { value == 1 }",
            func_name="match",
            source_name="hashmap",
            include_files=["hashmap"],
            base_archive={},
            allowed_function_names={"match"},
        )

        self.assertEqual(error, "")
        self.assertIn("pub fn r#match", result["hashmap"]["match"])

    def test_extract_rust_function_name_preserves_raw_prefix(self):
        self.assertEqual(
            RustArchiveBuilder._extract_rust_function_name_from_code(
                "pub fn r#match() -> bool { true }"
            ),
            "r#match",
        )

    def test_structured_function_rejects_unrelated_name(self):
        builder = _archive_builder()
        archive = {"raytrace": {"extra": ""}}
        context = StructuredTranslationContext(
            mode="gen",
            revision="R1",
            writable_sources=("raytrace",),
            known_sources=("raytrace",),
            units=(
                StructuredUnit(
                    unit_id="F1", owner="raytrace", kind="function",
                    name="renderThread", allow=("add",), code="",
                ),
            ),
            target_unit_id="F1",
        )
        response = """<response v="1" rev="R1">
  <unit ref="F1" action="add"><![CDATA[pub fn unrelated() {}]]></unit>
</response>"""

        candidate, error = builder._apply_response_to_archive(
            response,
            "renderThread",
            "raytrace",
            ["raytrace"],
            archive,
            structured_context=context,
        )

        self.assertIsNone(candidate)
        self.assertIn("expected exactly one renderThread", error)

    def test_structured_module_add_rejects_function_overwrite_transactionally(self):
        builder = _archive_builder()
        archive = {
            "calculator": {
                "extra": "",
                "unrequested_helper": "pub fn unrequested_helper() {}\n",
            }
        }
        context = StructuredTranslationContext(
            mode="gen",
            revision="R1",
            writable_sources=("calculator",),
            known_sources=("calculator",),
            units=(
                StructuredUnit(
                    unit_id="F1", owner="calculator", kind="function",
                    name="calculate", allow=("add",), code="",
                ),
                StructuredUnit(
                    unit_id="A1", owner="calculator", kind="module_items",
                    name="new_non_function_items", allow=("add",), code="",
                ),
            ),
            target_unit_id="F1",
        )
        response = """<response v="1" rev="R1">
  <unit ref="F1" action="add"><![CDATA[pub fn calculate() -> i32 { 42 }]]></unit>
  <unit ref="A1" action="add"><![CDATA[
use std::io::Read;
pub fn unrequested_helper() {}
  ]]></unit>
</response>"""

        candidate, error = builder._apply_response_to_archive(
            response,
            "calculate",
            "calculator",
            ["calculator"],
            archive,
            allowed_function_names={"calculate"},
            enforce_forbidden_tokens=True,
            structured_context=context,
        )

        self.assertIsNone(candidate)
        self.assertIn("A1", error)
        self.assertIn("unrequested_helper", error)
        self.assertIn("cannot overwrite existing function", error)
        self.assertEqual(archive["calculator"]["extra"], "")

    def test_structured_function_replace_preserves_archive_storage_key(self):
        builder = _archive_builder()
        archive = {
            "colour": {
                "extra": "",
                "colourMul": "pub fn colour_mul() -> i32 { 1 }",
            }
        }
        context = StructuredTranslationContext(
            mode="repair",
            revision="R1",
            writable_sources=("colour",),
            known_sources=("colour",),
            units=(
                StructuredUnit(
                    unit_id="F1",
                    owner="colour",
                    kind="function",
                    name="colour_mul",
                    allow=("replace",),
                    code=archive["colour"]["colourMul"],
                    storage_key="colourMul",
                ),
            ),
            target_unit_id="F1",
        )
        response = """<response v="1" rev="R1">
  <unit ref="F1" action="replace"><![CDATA[pub fn colour_mul() -> i32 { 2 }]]></unit>
</response>"""

        candidate, error = builder._apply_response_to_archive(
            response,
            "colourMul",
            "colour",
            ["colour"],
            archive,
            structured_context=context,
        )

        self.assertEqual(error, "")
        self.assertIn("{ 2 }", candidate["colour"]["colourMul"])
        self.assertNotIn("colour_mul", candidate["colour"])

    def test_function_alias_replacement_uses_cfg_identity_not_all_attributes(self):
        existing = "#[cfg(unix)]\n#[allow(dead_code)]\npub fn platform() {}\n"
        same_cfg_update = "#[cfg(unix)]\n#[inline]\npub fn platform() {}\n"
        other_cfg_variant = "#[cfg(windows)]\npub fn platform() {}\n"

        self.assertTrue(
            RustArchiveBuilder._should_replace_same_rust_fn_alias(
                existing,
                same_cfg_update,
            )
        )
        self.assertFalse(
            RustArchiveBuilder._should_replace_same_rust_fn_alias(
                existing,
                other_cfg_variant,
            )
        )

    def test_trim_to_function_definition_preserves_semantic_outer_attributes(self):
        code = "\n".join(
            [
                "use crate::support::Helper;",
                "#[cfg(test)]",
                "#[test]",
                "pub fn verifies_helper() { assert!(true); }",
            ]
        )

        trimmed = RustArchiveBuilder._trim_to_function_definition(code)

        self.assertNotIn("use crate::support::Helper", trimmed)
        self.assertIn("#[cfg(test)]", trimmed)
        self.assertIn("#[test]", trimmed)
        self.assertIn("pub fn verifies_helper()", trimmed)

    def setUp(self):
        apply_pipeline_stats(PipelineStats())

    def tearDown(self):
        apply_pipeline_stats(PipelineStats())

    def test_build_module_sources_uses_injected_renderer_seam(self):
        class Renderer:
            def build_module_sources(self, archive, include_files):
                return {"custom": "pub fn rendered() {}\n"}, {"custom": include_files[0]}

        builder = RustArchiveBuilder(module_source_renderer=Renderer())

        module_sources, module_to_source = builder._build_module_sources(
            {"src/foo": {"helper": "fn helper() {}"}},
            ["src/foo"],
        )

        self.assertEqual(module_sources, {"custom": "pub fn rendered() {}\n"})
        self.assertEqual(module_to_source, {"custom": "src/foo"})

    def test_merge_extra_replaces_same_symbol_declaration(self):
        existing = "pub type Item = i32;\n\npub struct Node { pub value: i32 }\n"
        incoming = "pub type Item = usize;\n"

        merged = RustArchiveBuilder._merge_extra(existing, incoming)

        self.assertIn("pub type Item = usize;", merged)
        self.assertNotIn("pub type Item = i32;", merged)
        self.assertIn("pub struct Node", merged)

    def test_merge_extra_replaces_same_struct_when_derive_attributes_change(self):
        existing = "\n".join(
            [
                "pub struct SimpleStack {",
                "    pub pos: i32,",
                "    pub data: [i64; 100],",
                "}",
                "",
                "impl Clone for SimpleStack {",
                "    fn clone(&self) -> Self { Self { pos: self.pos, data: self.data } }",
                "}",
            ]
        )
        incoming = "\n".join(
            [
                "#[derive(Clone)]",
                "pub struct SimpleStack {",
                "    pub pos: i32,",
                "    pub data: [i64; 100],",
                "}",
            ]
        )

        with_derive = RustArchiveBuilder._merge_extra(existing, incoming)
        repaired = RustArchiveBuilder._merge_extra(
            with_derive,
            "pub struct SimpleStack { pub pos: i32, pub data: [i64; 100] }",
        )

        self.assertEqual(with_derive.count("pub struct SimpleStack"), 1)
        self.assertIn("#[derive(Clone)]", with_derive)
        self.assertEqual(repaired.count("pub struct SimpleStack"), 1)
        self.assertNotIn("#[derive(Clone)]", repaired)
        self.assertIn("impl Clone for SimpleStack", repaired)

    def test_dedupe_use_statements_groups_imports(self):
        source = "\n".join(
            [
                "use crate::arraylist::ArrayList;",
                "use crate::arraylist::arraylist_new;",
                "use crate::arraylist::{ArrayList};",
                "pub fn test_case() {}",
            ]
        )

        deduped = RustArchiveBuilder._dedupe_use_statements(source)

        self.assertEqual(deduped.count("use crate::arraylist::"), 1)
        self.assertIn("ArrayList", deduped)
        self.assertIn("arraylist_new", deduped)
        self.assertIn("pub fn test_case() {}", deduped)

    def test_dedupe_use_statements_merges_multiline_grouped_imports(self):
        source = "\n".join(
            [
                "use crate::alloc_testing::{",
                "    alloc_test_free,",
                "    alloc_test_malloc,",
                "};",
                "use crate::alloc_testing::{alloc_test_calloc, alloc_test_free};",
                "use crate::alloc_testing::alloc_test_set_limit;",
                "pub fn test_case() {}",
            ]
        )

        deduped = RustArchiveBuilder._dedupe_use_statements(source)

        self.assertEqual(deduped.count("use crate::alloc_testing::"), 1)
        self.assertEqual(deduped.count("alloc_test_free"), 1)
        self.assertIn("alloc_test_calloc", deduped)
        self.assertIn("alloc_test_malloc", deduped)
        self.assertIn("alloc_test_set_limit", deduped)

    def test_dedupe_use_statements_preserves_grouped_self_import(self):
        source = "\n".join(
            [
                "use crate::ast::{self, UnitAst};",
                "use crate::ast::dump_unit_ast_to_xml_file;",
                "use crate::bytecode_generator::{self, Bytecode};",
                "pub fn test_case() {}",
            ]
        )

        deduped = RustArchiveBuilder._dedupe_use_statements(source)

        self.assertIn("use crate::ast::{UnitAst, dump_unit_ast_to_xml_file, self};", deduped)
        self.assertIn("use crate::bytecode_generator::{Bytecode, self};", deduped)
        self.assertNotIn("crate::ast::{UnitAst, ast", deduped)
        self.assertNotIn("crate::ast::ast", deduped)
        self.assertNotIn("bytecode_generator::bytecode_generator", deduped)

    def test_dedupe_use_statements_preserves_multiline_grouped_self_import(self):
        source = "\n".join(
            [
                "use crate::ast::{",
                "    self,",
                "    UnitAst,",
                "};",
                "use crate::ast::dump_unit_ast_to_xml_file;",
            ]
        )

        deduped = RustArchiveBuilder._dedupe_use_statements(source)

        self.assertIn("use crate::ast::{UnitAst, dump_unit_ast_to_xml_file, self};", deduped)
        self.assertNotIn("crate::ast::ast", deduped)

    def test_dedupe_use_statements_merges_direct_module_with_grouped_self(self):
        source = "\n".join(
            [
                "use std::io::{Read, Seek, SeekFrom, self};",
                "use std::io;",
                "pub fn load() -> io::Result<()> { Ok(()) }",
            ]
        )

        deduped = RustArchiveBuilder._dedupe_use_statements(source)

        self.assertEqual(deduped.count("self"), 1)
        self.assertEqual(deduped.count("use std::io"), 1)
        self.assertIn("Read", deduped)
        self.assertIn("Seek", deduped)
        self.assertIn("SeekFrom", deduped)
        self.assertIn("pub fn load()", deduped)

    def test_dedupe_use_statements_preserves_cfg_bound_use_items(self):
        source = "\n".join(
            [
                "#[cfg(unix)]",
                "use crate::os::File;",
                "#[cfg(windows)]",
                "use crate::os::File;",
                "use crate::plain::Thing;",
                "use crate::plain::Other;",
            ]
        )

        deduped = RustArchiveBuilder._dedupe_use_statements(source)

        self.assertIn("#[cfg(unix)]\nuse crate::os::File;", deduped)
        self.assertIn("#[cfg(windows)]\nuse crate::os::File;", deduped)
        self.assertEqual(deduped.count("use crate::os::File;"), 2)
        self.assertIn("use crate::plain::{Other, Thing};", deduped)

    def test_dedupe_use_statements_merges_alias_and_plain_import_leaves(self):
        source = "\n".join(
            [
                "use crate::sphere::{Ray, Sphere, collideRaySphere};",
                "use crate::sphere::{Ray as SphereRay, Sphere, collideRaySphere};",
                "pub fn raytrace() {}",
            ]
        )

        deduped = RustArchiveBuilder._dedupe_use_statements(source)

        self.assertEqual(deduped.count("use crate::sphere::"), 1)
        self.assertEqual(deduped.count("Sphere,"), 1)
        self.assertEqual(deduped.count("collideRaySphere"), 1)
        self.assertIn("Ray as SphereRay", deduped)
        self.assertIn("Ray", deduped)

    def test_dedupe_use_statements_prefers_explicit_alias_for_same_local_binding(self):
        source = "\n".join(
            [
                "use crate::colour::{Colour, colourCoefMul};",
                "use crate::colour::{colour_coef_mul as colourCoefMul, colourMul};",
            ]
        )

        deduped = RustArchiveBuilder._dedupe_use_statements(source)

        self.assertEqual(deduped.count("colourCoefMul"), 1)
        self.assertIn("colour_coef_mul as colourCoefMul", deduped)
        self.assertNotIn("{Colour, colourCoefMul", deduped)

    def test_merge_extra_dedupes_multiline_grouped_imports(self):
        existing = "\n".join(
            [
                "use crate::alloc_testing::{",
                "    alloc_test_free,",
                "    alloc_test_malloc,",
                "};",
            ]
        )
        incoming = "use crate::alloc_testing::{alloc_test_calloc, alloc_test_free};\n"

        merged = RustArchiveBuilder._merge_extra(existing, incoming)

        self.assertEqual(merged.count("use crate::alloc_testing::"), 1)
        self.assertEqual(merged.count("alloc_test_free"), 1)
        self.assertIn("alloc_test_calloc", merged)
        self.assertIn("alloc_test_malloc", merged)

    def test_merge_extra_preserves_cfg_variants_of_same_named_item(self):
        existing = "\n".join(
            [
                "#[cfg(unix)]",
                "pub struct Platform {",
                "    pub path: String,",
                "}",
            ]
        )
        incoming = "\n".join(
            [
                "#[cfg(windows)]",
                "pub struct Platform {",
                "    pub wide_path: Vec<u16>,",
                "}",
            ]
        )

        merged = RustArchiveBuilder._merge_extra(existing, incoming)

        self.assertIn("#[cfg(unix)]", merged)
        self.assertIn("pub path: String", merged)
        self.assertIn("#[cfg(windows)]", merged)
        self.assertIn("pub wide_path: Vec<u16>", merged)
        self.assertEqual(merged.count("pub struct Platform"), 2)

    def test_merge_extra_replaces_cfg_attr_declaration_of_same_symbol(self):
        existing = "\n".join(
            [
                "/// unix platform data",
                "#[cfg_attr(unix, derive(Clone))]",
                "pub struct Platform {",
                "    pub path: String,",
                "}",
            ]
        )
        incoming = "\n".join(
            [
                "/// windows platform data",
                "#[cfg_attr(windows, derive(Debug))]",
                "pub struct Platform {",
                "    pub wide_path: Vec<u16>,",
                "}",
            ]
        )

        merged = RustArchiveBuilder._merge_extra(existing, incoming)

        self.assertIn("/// windows platform data", merged)
        self.assertIn("#[cfg_attr(windows, derive(Debug))]", merged)
        self.assertIn("pub wide_path: Vec<u16>", merged)
        self.assertNotIn("/// unix platform data", merged)
        self.assertNotIn("pub path: String", merged)
        self.assertEqual(merged.count("pub struct Platform"), 1)

    def test_merge_extra_preserves_multiple_impl_blocks_for_same_type(self):
        existing = "\n".join(
            [
                "pub struct Foo;",
                "",
                "impl Foo {",
                "    pub fn a(&self) -> i32 { 1 }",
                "}",
            ]
        )
        incoming = "\n".join(
            [
                "impl Foo {",
                "    pub fn b(&self) -> i32 { 2 }",
                "}",
            ]
        )

        merged = RustArchiveBuilder._merge_extra(existing, incoming)

        self.assertIn("pub struct Foo;", merged)
        self.assertIn("pub fn a(&self) -> i32 { 1 }", merged)
        self.assertIn("pub fn b(&self) -> i32 { 2 }", merged)
        self.assertEqual(merged.count("impl Foo"), 2)

    def test_merge_extra_preserves_multiple_trait_impl_blocks_for_same_type(self):
        existing = "\n".join(
            [
                "pub struct Foo;",
                "",
                "impl std::fmt::Debug for Foo {",
                "    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {",
                "        f.write_str(\"Foo\")",
                "    }",
                "}",
            ]
        )
        incoming = "\n".join(
            [
                "impl Clone for Foo {",
                "    fn clone(&self) -> Self { Foo }",
                "}",
            ]
        )

        merged = RustArchiveBuilder._merge_extra(existing, incoming)

        self.assertIn("pub struct Foo;", merged)
        self.assertIn("impl std::fmt::Debug for Foo", merged)
        self.assertIn("impl Clone for Foo", merged)
        self.assertEqual(merged.count("impl "), 2)

    def test_merge_extra_replaces_same_trait_impl_even_when_body_changes(self):
        existing = "\n".join(
            [
                "pub struct Light { pub power: i32 }",
                "",
                "impl Clone for Light {",
                "    fn clone(&self) -> Self { Self { power: self.power } }",
                "}",
            ]
        )
        incoming = "\n".join(
            [
                "impl Clone for Light {",
                "    fn clone(&self) -> Light { Light { power: self.power.max(0) } }",
                "}",
            ]
        )

        merged = RustArchiveBuilder._merge_extra(existing, incoming)

        self.assertEqual(merged.count("impl Clone for Light"), 1)
        self.assertIn("self.power.max(0)", merged)
        self.assertNotIn("Self { power: self.power }", merged)

    def test_merge_extra_filters_use_import_shadowed_by_local_decl(self):
        existing = "use crate::sphere::{Ray, Sphere, collideRaySphere};\n\npub struct Triangle;\n"
        incoming = "\n".join(
            [
                "#[derive(Clone, Copy)]",
                "pub struct Ray {",
                "    pub start: i32,",
                "}",
            ]
        )

        merged = RustArchiveBuilder._merge_extra(existing, incoming)

        self.assertIn("pub struct Ray", merged)
        self.assertIn("use crate::sphere::{Sphere, collideRaySphere};", merged)
        self.assertNotIn("use crate::sphere::{Ray", merged)

    def test_sanitize_non_function_content_preserves_multiline_grouped_use(self):
        source = "\n".join(
            [
                "use crate::alloc_testing::{",
                "    alloc_test_free,",
                "    alloc_test_malloc,",
                "};",
            ]
        )

        sanitized = RustArchiveBuilder._sanitize_non_function_content(source)

        self.assertIn("alloc_test_free", sanitized)
        self.assertIn("alloc_test_malloc", sanitized)
        self.assertNotEqual(sanitized, "use crate::alloc_testing::{\n};")

    def test_ensure_public_function_promotes_plain_function(self):
        promoted = RustArchiveBuilder._ensure_public_function("fn helper() {}\n")

        self.assertEqual(promoted, "pub fn helper() {}\n")

    def test_collect_response_local_helpers_follows_identifier_references(self):
        helpers = RustArchiveBuilder._collect_response_local_helpers(
            "root",
            {
                "root": "pub fn root() { child(); }",
                "child": "pub fn child() { leaf(); }",
                "leaf": "pub fn leaf() {}",
                "unused": "pub fn unused() {}",
            },
        )

        self.assertEqual(helpers, {"child", "leaf"})

    def test_apply_response_to_archive_accepts_balanced_target_function(self):
        result, error = _archive_builder()._apply_response_to_archive(
            response_code="pub fn foo() -> i32 { 1 }",
            func_name="foo",
            source_name="src/foo",
            include_files=["src/foo"],
            base_archive={},
        )

        self.assertEqual(error, "")
        self.assertIn("foo", result["src/foo"])
        self.assertIn("pub fn foo() -> i32", result["src/foo"]["foo"])

    def test_structured_function_add_slot_accepts_new_top_level_helper(self):
        builder = _archive_builder()
        archive = {
            "vectors": {
                "extra": "",
                "root": "pub fn root() -> i32 { helper() }\n",
            }
        }
        context = StructuredTranslationContext(
            mode="gen",
            revision="R1",
            writable_sources=("vectors",),
            known_sources=("vectors",),
            units=(
                StructuredUnit(
                    unit_id="F1",
                    owner="vectors",
                    kind="function",
                    name="root",
                    allow=("replace",),
                    code=archive["vectors"]["root"],
                    storage_key="root",
                ),
                StructuredUnit(
                    unit_id="F2",
                    owner="vectors",
                    kind="function_add",
                    name="new_helper_1",
                    allow=("add",),
                    code="",
                ),
            ),
            target_unit_id="F1",
            require_referenced_changes=True,
        )
        response = """<response v="1" rev="R1">
  <unit ref="F1" action="replace"><![CDATA[pub fn root() -> i32 { helper() }]]></unit>
  <unit ref="F2" action="add"><![CDATA[pub fn helper() -> i32 { 7 }]]></unit>
</response>"""

        result, error = builder._apply_response_to_archive(
            response,
            "root",
            "vectors",
            ["vectors"],
            archive,
            structured_context=context,
        )

        self.assertEqual(error, "")
        self.assertIn("helper", result["vectors"])
        self.assertIn("pub fn helper()", result["vectors"]["helper"])

    def test_structured_repeatable_function_add_accepts_multiple_helpers(self):
        builder = _archive_builder()
        archive = {
            "vectors": {
                "extra": "",
                "root": "pub fn root() -> i32 { helper_one() + helper_two() }\n",
            }
        }
        context = StructuredTranslationContext(
            mode="gen",
            revision="R1",
            writable_sources=("vectors",),
            known_sources=("vectors",),
            units=(
                StructuredUnit(
                    unit_id="F1",
                    owner="vectors",
                    kind="function",
                    name="root",
                    allow=("replace",),
                    code=archive["vectors"]["root"],
                    storage_key="root",
                ),
                StructuredUnit(
                    unit_id="F2",
                    owner="vectors",
                    kind="function_add",
                    name="new_helper",
                    allow=("add",),
                    code="",
                    repeatable=True,
                ),
            ),
            target_unit_id="F1",
            require_referenced_changes=True,
        )
        response = """<response v="1" rev="R1">
  <unit ref="F1" action="replace"><![CDATA[
pub fn root() -> i32 { helper_one() + helper_two() }
]]></unit>
  <unit ref="F2" action="add"><![CDATA[
pub fn helper_one() -> i32 { 3 }
]]></unit>
  <unit ref="F2" action="add"><![CDATA[
pub fn helper_two() -> i32 { 4 }
]]></unit>
</response>"""

        result, error = builder._apply_response_to_archive(
            response,
            "root",
            "vectors",
            ["vectors"],
            archive,
            structured_context=context,
        )

        self.assertEqual(error, "")
        self.assertIn("pub fn helper_one()", result["vectors"]["helper_one"])
        self.assertIn("pub fn helper_two()", result["vectors"]["helper_two"])

    def test_structured_module_items_add_accepts_helpers_and_non_function_items(self):
        builder = _archive_builder()
        archive = {
            "vectors": {
                "extra": "",
                "root": (
                    "pub fn root() -> usize { "
                    "default_allocate(4).len() + allocation_bias() }\n"
                ),
            }
        }
        context = StructuredTranslationContext(
            mode="gen",
            revision="R1",
            writable_sources=("vectors",),
            known_sources=("vectors",),
            units=(
                StructuredUnit(
                    unit_id="F1",
                    owner="vectors",
                    kind="function",
                    name="root",
                    allow=("replace",),
                    code=archive["vectors"]["root"],
                    storage_key="root",
                ),
                StructuredUnit(
                    unit_id="A1",
                    owner="vectors",
                    kind="module_items",
                    name="new_module_items",
                    allow=("add",),
                    code="",
                ),
            ),
            target_unit_id="F1",
            require_referenced_changes=True,
        )
        response = """<response v="1" rev="R1">
  <unit ref="F1" action="replace"><![CDATA[
pub fn root() -> usize { default_allocate(4).len() + allocation_bias() }
]]></unit>
  <unit ref="A1" action="add"><![CDATA[
const DEFAULT_BIAS: usize = 2;

fn default_allocate(size: usize) -> Vec<u8> { vec![0; size] }

fn allocation_bias() -> usize { DEFAULT_BIAS }
]]></unit>
</response>"""

        result, error = builder._apply_response_to_archive(
            response,
            "root",
            "vectors",
            ["vectors"],
            archive,
            structured_context=context,
        )

        self.assertEqual(error, "")
        self.assertIn("pub fn default_allocate", result["vectors"]["default_allocate"])
        self.assertIn("pub fn allocation_bias", result["vectors"]["allocation_bias"])
        self.assertIn("const DEFAULT_BIAS", result["vectors"]["extra"])
        self.assertNotIn("fn default_allocate", result["vectors"]["extra"])

    def test_structured_module_items_add_rejects_existing_function_name(self):
        builder = _archive_builder()
        archive = {
            "vectors": {
                "extra": "",
                "root": "pub fn root() -> i32 { 1 }\n",
            }
        }
        context = StructuredTranslationContext(
            mode="gen",
            revision="R1",
            writable_sources=("vectors",),
            known_sources=("vectors",),
            units=(
                StructuredUnit(
                    unit_id="A1",
                    owner="vectors",
                    kind="module_items",
                    name="new_module_items",
                    allow=("add",),
                    code="",
                ),
            ),
            require_referenced_changes=True,
        )
        response = """<response v="1" rev="R1">
  <unit ref="A1" action="add"><![CDATA[
pub fn root() -> i32 { 2 }
]]></unit>
</response>"""

        result, error = builder._apply_response_to_archive(
            response,
            "root",
            "vectors",
            ["vectors"],
            archive,
            structured_context=context,
        )

        self.assertIsNone(result)
        self.assertIn("cannot overwrite existing function vectors::root", error)

    def test_structured_function_add_slot_rejects_existing_function_name(self):
        builder = _archive_builder()
        archive = {
            "vectors": {
                "extra": "",
                "root": "pub fn root() -> i32 { helper() }\n",
                "helper": "pub fn helper() -> i32 { 1 }\n",
            }
        }
        context = StructuredTranslationContext(
            mode="gen",
            revision="R1",
            writable_sources=("vectors",),
            known_sources=("vectors",),
            units=(
                StructuredUnit(
                    unit_id="F2",
                    owner="vectors",
                    kind="function_add",
                    name="new_helper_1",
                    allow=("add",),
                    code="",
                ),
            ),
            require_referenced_changes=True,
        )
        response = """<response v="1" rev="R1">
  <unit ref="F2" action="add"><![CDATA[pub fn helper() -> i32 { 7 }]]></unit>
</response>"""

        result, error = builder._apply_response_to_archive(
            response,
            "root",
            "vectors",
            ["vectors"],
            archive,
            structured_context=context,
        )

        self.assertIsNone(result)
        self.assertIn("cannot overwrite existing function vectors::helper", error)

    def test_apply_response_to_archive_converges_after_duplicate_type_fix(self):
        builder = _archive_builder()
        base_archive = {
            "calculator": {
                "extra": "\n".join(
                    [
                        "pub type Byte8 = i64;",
                        "pub struct SimpleStack { pub pos: i32, pub data: [Byte8; 100] }",
                        "pub struct SimpleQueue { pub front: i32, pub back: i32 }",
                        "impl Clone for SimpleStack {",
                        "    fn clone(&self) -> Self { Self { pos: self.pos, data: self.data } }",
                        "}",
                    ]
                ),
            }
        }
        initial_response = "\n".join(
            [
                "#[derive(Clone)]",
                "pub struct SimpleStack { pub pos: i32, pub data: [Byte8; 100] }",
                "pub struct SimpleQueue { pub front: i32, pub back: i32, pub data: [Byte8; 100] }",
                "pub fn queue_enqueue(data: Byte8, q: &mut SimpleQueue) {",
                "    q.back += 1;",
                "    q.data[q.back as usize] = data;",
                "}",
            ]
        )
        fix_response = initial_response.replace("#[derive(Clone)]\n", "")

        first, first_error = builder._apply_response_to_archive(
            initial_response,
            "queue_enqueue",
            "calculator",
            ["calculator"],
            base_archive,
        )
        repaired, repair_error = builder._apply_response_to_archive(
            fix_response,
            "queue_enqueue",
            "calculator",
            ["calculator"],
            first,
        )

        self.assertEqual(first_error, "")
        self.assertEqual(repair_error, "")
        self.assertEqual(first["calculator"]["extra"].count("pub struct SimpleStack"), 1)
        self.assertEqual(repaired["calculator"]["extra"].count("pub struct SimpleStack"), 1)
        self.assertNotIn("#[derive(Clone)]", repaired["calculator"]["extra"])
        self.assertIn("impl Clone for SimpleStack", repaired["calculator"]["extra"])

    def test_apply_response_to_archive_accepts_delete_only_module_repair(self):
        extra = "\n".join(
            [
                "#[derive(Clone)]",
                "pub struct SimpleStack { pub pos: i32 }",
                "",
                "impl Clone for SimpleStack {",
                "    fn clone(&self) -> Self { Self { pos: self.pos } }",
                "}",
            ]
        )
        target = "pub fn stack_pop(s: &mut SimpleStack) { s.pos -= 1; }"
        archive = {"calculator": {"extra": extra, "stack_pop": target}}
        module_text = extra + "\n\n" + target
        diagnostic = type(
            "Diagnostic",
            (),
            {
                "level": "error",
                "related_spans": [
                    type("Span", (), {"module": "calculator", "line": 1})(),
                    type("Span", (), {"module": "calculator", "line": 4})(),
                ],
            },
        )()
        context = ModuleItemRepairProtocol().build_context(
            archive=archive,
            module_sources={"calculator": module_text},
            module_to_source={"calculator": "calculator"},
            diagnostics=[diagnostic],
        )

        result, error = _archive_builder()._apply_response_to_archive(
            response_code="// ast_delete: M2",
            func_name="stack_pop",
            source_name="calculator",
            include_files=["calculator"],
            base_archive=archive,
            module_repair_context=context,
        )

        self.assertEqual(error, "")
        self.assertEqual(result["calculator"]["stack_pop"], target)
        self.assertNotIn("impl Clone for SimpleStack", result["calculator"]["extra"])
        self.assertIn("#[derive(Clone)]", result["calculator"]["extra"])

    def test_apply_response_to_archive_accepts_add_only_module_repair(self):
        target = "pub fn main() { render(); }"
        archive = {"raytrace": {"extra": "", "main": target}}
        context = ModuleRepairContext(items=[], default_source_name="raytrace")
        builder = _archive_builder()
        logger = _CapturingLogger()
        builder.logger = logger

        result, error = builder._apply_response_to_archive(
            response_code="// ast_add\nuse std::sync::atomic::AtomicU64;",
            func_name="main",
            source_name="raytrace",
            include_files=["raytrace"],
            base_archive=archive,
            module_repair_context=context,
        )

        self.assertEqual(error, "")
        self.assertEqual(result["raytrace"]["main"], target)
        self.assertIn(
            "use std::sync::atomic::AtomicU64;",
            result["raytrace"]["extra"],
        )
        self.assertTrue(
            any("[PATCH-MODE] raytrace:main" in message for message in logger.messages),
            logger.messages,
        )

    def test_apply_response_to_archive_applies_ast_replace_before_function_merge(self):
        old_static = (
            "pub static MY_NOISE: once_cell::sync::Lazy<()> = "
            "once_cell::sync::Lazy::new(|| ());"
        )
        new_static = (
            "pub static MY_NOISE: std::sync::LazyLock<()> = "
            "std::sync::LazyLock::new(|| ());"
        )
        target = "pub fn raytrace() { let _ = &*MY_NOISE; }"
        archive = {
            "raytrace": {
                "extra": old_static,
                "raytrace": target,
            }
        }
        module_text = old_static + "\n\n" + target
        diagnostic = type(
            "Diagnostic",
            (),
            {
                "level": "error",
                "related_spans": [
                    type("Span", (), {"module": "raytrace", "line": 1})(),
                ],
            },
        )()
        context = ModuleItemRepairProtocol().build_context(
            archive=archive,
            module_sources={"raytrace": module_text},
            module_to_source={"raytrace": "raytrace"},
            diagnostics=[diagnostic],
        )
        builder = _archive_builder()
        logger = _CapturingLogger()
        builder.logger = logger

        result, error = builder._apply_response_to_archive(
            response_code="\n".join(
                [
                    "// ast_replace: M1",
                    new_static,
                    "",
                    target,
                ]
            ),
            func_name="raytrace",
            source_name="raytrace",
            include_files=["raytrace"],
            base_archive=archive,
            module_repair_context=context,
        )

        self.assertEqual(error, "")
        self.assertNotIn("once_cell", result["raytrace"]["extra"])
        self.assertEqual(result["raytrace"]["extra"].count("pub static MY_NOISE"), 1)
        self.assertTrue(
            any(
                "[MODULE-AST-OPS]" in message and "replace:M1" in message
                for message in logger.messages
            ),
            logger.messages,
        )

    def test_apply_response_to_archive_drops_helper_owned_by_existing_rust_fn_name(self):
        builder = _archive_builder()
        builder.logger = _Logger()
        base_archive = {
            "colour": {
                "colourAdd": "pub fn colour_add(a: i32, b: i32) -> i32 { a + b }\n",
            },
            "raytrace": {
                "render": "pub fn render() -> i32 { colour_add(1, 2) }\n",
            },
        }
        response = "\n\n".join(
            [
                "pub fn render() -> i32 { colour_add(1, 2) }",
                "pub fn colour_add(a: i32, b: i32) -> i32 { a - b }",
            ]
        )

        result, error = builder._apply_response_to_archive(
            response_code=response,
            func_name="render",
            source_name="raytrace",
            include_files=["colour", "raytrace"],
            base_archive=base_archive,
        )

        self.assertEqual(error, "")
        self.assertIn("render", result["raytrace"])
        self.assertNotIn("colour_add", result["raytrace"])
        self.assertEqual(
            result["colour"]["colourAdd"],
            "pub fn colour_add(a: i32, b: i32) -> i32 { a + b }\n",
        )

    def test_apply_response_to_archive_replaces_alias_with_same_rust_fn_name(self):
        base_archive = {
            "colour": {
                "extra": "pub struct Colour { pub red: u8 }\n",
                "colour_coef_mul": (
                    "pub fn colour_coef_mul(coef: f64, c: &Colour) -> Colour {\n"
                    "    Colour { red: ((c.red as f64) * coef) as u8 }\n"
                    "}\n"
                ),
                "colourMul": "pub fn colourMul(c1: &Colour, _c2: &Colour) -> Colour { *c1 }\n",
            }
        }

        result, error = _archive_builder()._apply_response_to_archive(
            response_code=(
                "pub fn colour_coef_mul(coef: f64, c: &Colour) -> Colour {\n"
                "    Colour { red: (coef * c.red as f64).clamp(0.0, 255.0) as u8 }\n"
                "}\n"
            ),
            func_name="colourCoefMul",
            source_name="colour",
            include_files=["colour"],
            base_archive=base_archive,
        )

        self.assertEqual(error, "")
        self.assertIn("colourCoefMul", result["colour"])
        self.assertNotIn("colour_coef_mul", result["colour"])
        emitted_names = [
            RustArchiveBuilder._extract_rust_function_name_from_code(code)
            for key, code in result["colour"].items()
            if key != "extra"
        ]
        self.assertEqual(emitted_names.count("colour_coef_mul"), 1)

    def test_apply_response_to_archive_prunes_stale_cross_module_rust_fn_alias(self):
        class MappingDataManager(_DataManager):
            def get_source_name_by_func_name(self, name, respect_scope=False):
                return {"colourCoefMul": "colour"}.get(name, "")

        builder = _archive_builder()
        builder.data_manager = MappingDataManager()
        builder.source_names = ["colour", "raytrace"]
        base_archive = {
            "colour": {
                "extra": "pub struct Colour { pub red: f64 }\n",
                "colourCoefMul": (
                    "pub fn colour_coef_mul(coef: f64, c: &Colour) -> Colour {\n"
                    "    Colour { red: coef * c.red }\n"
                    "}\n"
                ),
            },
            "raytrace": {
                "extra": "pub struct Scene;\n",
                "colour_coef_mul": (
                    "pub fn colour_coef_mul(coef: f64, c: &Colour) -> Colour {\n"
                    "    Colour { red: coef * c.red }\n"
                    "}\n"
                ),
            },
        }

        result, error = builder._apply_response_to_archive(
            response_code="pub fn main() { let _ = 1; }\n",
            func_name="main",
            source_name="raytrace",
            include_files=["colour", "raytrace"],
            base_archive=base_archive,
        )

        self.assertEqual(error, "")
        self.assertIn("colourCoefMul", result["colour"])
        self.assertNotIn("colour_coef_mul", result["raytrace"])
        self.assertIn("main", result["raytrace"])

    def test_sync_archive_preserves_distinct_same_named_cross_module_functions(self):
        class MappingDataManager(_DataManager):
            def get_source_name_by_func_name(self, name, respect_scope=False):
                return {"builtin_alloca": "codegen"}.get(name, "")

        builder = _archive_builder()
        builder.data_manager = MappingDataManager()
        builder.source_names = ["codegen", "parse"]
        archive = {
            "codegen": {
                "builtin_alloca": (
                    "pub fn builtin_alloca() { println!(\"allocate stack\"); }\n"
                ),
            },
            "parse": {
                "builtin_alloca": (
                    "pub fn builtin_alloca() -> Option<usize> { Some(1) }\n"
                ),
            },
        }

        builder.sync_archive_imports(
            archive,
            include_files=["codegen", "parse"],
        )

        self.assertIn("builtin_alloca", archive["codegen"])
        self.assertIn("builtin_alloca", archive["parse"])
        self.assertIn("Option<usize>", archive["parse"]["builtin_alloca"])

    def test_apply_response_to_archive_preserves_multiline_test_import_extra(self):
        response = "\n".join(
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

        result, error = _archive_builder()._apply_response_to_archive(
            response_code=response,
            func_name="test_malloc_free",
            source_name="test-alloc-testing",
            include_files=["alloc-testing", "test-alloc-testing"],
            base_archive={},
        )

        self.assertEqual(error, "")
        self.assertIn("alloc_test_malloc", result["test-alloc-testing"]["extra"])
        self.assertIn("alloc_test_free", result["test-alloc-testing"]["extra"])
        self.assertNotIn("use crate::alloc_testing::{\n};", result["test-alloc-testing"]["extra"])

    def test_build_module_sources_promotes_functions_and_maps_module_names(self):
        archive = {
            "src/foo-bar": {
                "extra": "pub struct Item { pub value: i32 }",
                "helper": "fn helper() -> i32 { 1 }",
            }
        }

        module_sources, module_to_source = _archive_builder()._build_module_sources(
            archive,
            ["src/foo-bar"],
        )

        self.assertEqual(module_to_source, {"src_foo_bar": "src/foo-bar"})
        self.assertIn("pub struct Item", module_sources["src_foo_bar"])
        self.assertIn("pub fn helper() -> i32", module_sources["src_foo_bar"])

    def test_build_module_sources_cleans_test_modules(self):
        archive = {
            "tests/foo_test": {
                "extra": "\n".join(
                    [
                        "use crate::foo::helper;",
                        "random prose that should not become Rust",
                        "pub const LIMIT: usize = 3;",
                    ]
                ),
                "test_case": "fn test_case() { assert_eq!(LIMIT, 3); }",
                "helper": "fn helper() {}",
            }
        }

        module_sources, _ = _archive_builder()._build_module_sources(
            archive,
            ["tests/foo_test"],
        )
        rendered = module_sources["tests_foo_test"]

        self.assertIn("pub const LIMIT", rendered)
        self.assertIn("pub fn test_case()", rendered)
        self.assertNotIn("random prose", rendered)
        self.assertIn("fn helper()", rendered)
        self.assertNotIn("pub fn helper()", rendered)

    def test_build_module_sources_keeps_local_type_when_dependency_imports_other_symbol(self):
        builder = _archive_builder()
        builder.source_names = ["dep", "consumer"]
        builder._collect_source_dependency_sources = (
            lambda source_name, _include_file_set: ["dep"] if source_name == "consumer" else []
        )
        archive = {
            "dep": {
                "extra": "\n".join(
                    [
                        "pub struct Scene;",
                        "pub struct Material { pub value: i32 }",
                    ]
                )
            },
            "consumer": {
                "extra": "\n".join(
                    [
                        "use crate::dep::{self, Scene as DepScene};",
                        "#[derive(Clone)]",
                        "pub struct Material { pub label: String }",
                    ]
                ),
                "build": "fn build() -> Material { Material { label: String::new() } }",
            },
        }

        module_sources, _ = builder._build_module_sources(archive, ["dep", "consumer"])

        rendered = module_sources["consumer"]
        self.assertIn("pub struct Material { pub label: String }", rendered)
        self.assertEqual(rendered.count("use crate::dep::"), 1)
        self.assertIn("Scene as DepScene", rendered)
        self.assertIn("self", rendered)

    def test_build_module_sources_keeps_structurally_different_local_type(self):
        builder = _archive_builder()
        builder.source_names = ["dep", "consumer"]
        builder._collect_source_dependency_sources = (
            lambda source_name, _include_file_set: ["dep"] if source_name == "consumer" else []
        )
        archive = {
            "dep": {
                "extra": "pub struct Material { pub value: i32 }",
            },
            "consumer": {
                "extra": "\n".join(
                    [
                        "use crate::dep::Material;",
                        "pub struct Material { pub label: String }",
                    ]
                ),
                "build": "fn build() -> Material { Material { label: String::new() } }",
            },
        }

        module_sources, _ = builder._build_module_sources(archive, ["dep", "consumer"])

        rendered = module_sources["consumer"]
        self.assertIn("pub struct Material { pub label: String }", rendered)
        self.assertNotIn("use crate::dep::Material;", rendered)

    def test_build_module_sources_reuses_one_explicit_ast_equivalent_provider(self):
        builder = _archive_builder()
        builder.source_names = ["dep", "consumer"]
        builder._collect_source_dependency_sources = (
            lambda source_name, _include_file_set: ["dep"] if source_name == "consumer" else []
        )
        archive = {
            "dep": {
                "extra": "pub struct Material { pub value: i32 }",
            },
            "consumer": {
                "extra": "\n".join(
                    [
                        "use crate::dep::Material;",
                        "pub struct Material {",
                        "    pub value: i32,",
                        "}",
                    ]
                ),
                "read": "fn read(value: &Material) -> i32 { value.value }",
            },
        }

        module_sources, _ = builder._build_module_sources(archive, ["dep", "consumer"])

        rendered = module_sources["consumer"]
        self.assertIn("use crate::dep::Material;", rendered)
        self.assertNotIn("pub struct Material", rendered)

    def test_import_sync_is_idempotent_and_preserves_rendered_modules(self):
        builder = _archive_builder()
        builder.source_names = ["dep", "consumer"]
        builder._collect_source_dependency_sources = (
            lambda source_name, _include_file_set: ["dep"] if source_name == "consumer" else []
        )
        archive = {
            "dep": {
                "extra": "pub struct Material { pub value: i32 }",
            },
            "consumer": {
                "extra": "\n".join(
                    [
                        "use crate::dep::Material;",
                        "pub struct Material { pub value: i32 }",
                    ]
                ),
                "read": "fn read(value: &Material) -> i32 { value.value }",
            },
        }

        rendered_before, _ = builder._build_module_sources(archive, ["dep", "consumer"])
        builder.sync_archive_imports(archive, include_files=["dep", "consumer"])
        first_sync = archive["consumer"]["extra"]
        rendered_after, _ = builder._build_module_sources(archive, ["dep", "consumer"])
        builder.sync_archive_imports(archive, include_files=["dep", "consumer"])

        self.assertEqual(archive["consumer"]["extra"], first_sync)
        self.assertEqual(rendered_after, rendered_before)

    def test_prune_shadowed_extra_keeps_declarations_without_provider_fingerprints(self):
        extra = "\n".join(
            [
                "use crate::dep::{Node, Size};",
                "#[derive(Clone)]",
                "pub struct Node { pub value: i32 }",
                "pub type Size = usize;",
                "pub const LOCAL: usize = 1;",
            ]
        )

        cleaned, removed = RustArchiveBuilder._prune_shadowed_extra(
            extra,
            {"dep": {"Node", "Size"}},
        )

        self.assertEqual(removed, [])
        self.assertIn("pub const LOCAL", cleaned)
        self.assertIn("pub struct Node", cleaned)
        self.assertIn("pub type Size", cleaned)
        self.assertIn("#[derive(Clone)]", cleaned)
        self.assertNotIn("use crate::dep::{Node, Size};", cleaned)

    def test_drop_self_module_use_imports_only_removes_current_module_imports(self):
        module_text = "\n".join(
            [
                "use crate::src_foo::helper;",
                "use crate::other::value;",
                "pub fn target() {}",
            ]
        )

        cleaned = RustArchiveBuilder._drop_self_module_use_imports(module_text, "src_foo")

        self.assertNotIn("use crate::src_foo::helper;", cleaned)
        self.assertIn("use crate::other::value;", cleaned)
        self.assertIn("pub fn target() {}", cleaned)

    def test_collect_response_local_helpers_for_multiple_roots(self):
        helpers = RustArchiveBuilder._collect_response_local_helpers_for_roots(
            ["root_a", "root_b"],
            {
                "root_a": "pub fn root_a() { shared(); only_a(); }",
                "root_b": "pub fn root_b() { shared(); }",
                "shared": "pub fn shared() {}",
                "only_a": "pub fn only_a() {}",
                "unused": "pub fn unused() {}",
            },
        )

        self.assertEqual(helpers, {"shared", "only_a"})


    def test_structured_retire_preserves_function_identity_with_system_placeholder(self):
        builder = _archive_builder()
        archive = {"memory": {"release": "pub fn release(state: &mut State) {}\n"}}
        context = StructuredTranslationContext(
            mode="repair",
            revision="R1",
            writable_sources=("memory",),
            known_sources=("memory",),
            units=(
                StructuredUnit(
                    unit_id="F1",
                    owner="memory",
                    kind="function",
                    name="release",
                    allow=("replace", "retire"),
                    code=archive["memory"]["release"],
                ),
            ),
            target_unit_id="F1",
        )
        response = """<response v="1" rev="R1">
  <unit ref="F1" action="retire">
    <reason>State owns its resources.</reason>
    <caller_action>Remove the call and rely on Drop.</caller_action>
  </unit>
</response>"""

        candidate, error = builder._apply_response_to_archive(
            response,
            "release",
            "memory",
            ["memory"],
            archive,
            structured_context=context,
        )

        self.assertEqual(error, "")
        self.assertIn("pub fn release", candidate["memory"]["release"])
        self.assertIn("translation-retired", candidate["memory"]["release"])
        self.assertIn("unimplemented!", candidate["memory"]["release"])

    def test_structured_retire_rejects_program_entrypoint(self):
        builder = _archive_builder()
        archive = {"raytrace": {"main": "pub fn main() -> i32 { 0 }\n"}}
        context = StructuredTranslationContext(
            mode="repair",
            revision="R1",
            writable_sources=("raytrace",),
            known_sources=("raytrace",),
            units=(
                StructuredUnit(
                    unit_id="F1",
                    owner="raytrace",
                    kind="function",
                    name="main",
                    allow=("replace", "retire"),
                    code=archive["raytrace"]["main"],
                ),
            ),
            target_unit_id="F1",
        )
        response = """<response v="1" rev="R1">
  <unit ref="F1" action="retire">
    <reason>Unsafe legacy entrypoint.</reason>
    <caller_action>Use a replacement driver.</caller_action>
  </unit>
</response>"""

        candidate, error = builder._apply_response_to_archive(
            response,
            "main",
            "raytrace",
            ["raytrace"],
            archive,
            structured_context=context,
        )

        self.assertIsNone(candidate)
        self.assertIn("entrypoint function main cannot be retired", error)


if __name__ == "__main__":
    unittest.main()
