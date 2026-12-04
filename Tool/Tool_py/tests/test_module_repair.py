import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace


SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC_ROOT))

from cargo_verifier import CargoVerifier
from pipeline.module_repair import ModuleItemRepairProtocol, ModuleRepairContext
from pipeline.module_revision import ModuleSourceRepository


class ModuleItemRepairProtocolTest(unittest.TestCase):
    @staticmethod
    def _context_for(module_text, archive):
        diagnostics = [
            SimpleNamespace(
                level="error",
                related_spans=[
                    SimpleNamespace(module="calculator", line=1),
                    SimpleNamespace(module="calculator", line=4),
                ],
            )
        ]
        return ModuleItemRepairProtocol().build_context(
            archive=archive,
            module_sources={"calculator": module_text},
            module_to_source={"calculator": "calculator"},
            diagnostics=diagnostics,
        )

    def test_compiler_spans_become_small_human_readable_item_handles(self):
        module_text = "\n".join(
            [
                "#[derive(Clone)]",
                "pub struct SimpleStack { pub pos: i32 }",
                "",
                "impl Clone for SimpleStack {",
                "    fn clone(&self) -> Self { Self { pos: self.pos } }",
                "}",
                "",
                "pub fn stack_pop(s: &mut SimpleStack) { s.pos -= 1; }",
            ]
        )
        archive = {"calculator": {"extra": module_text.rsplit("\npub fn", 1)[0]}}

        with tempfile.TemporaryDirectory() as tmp:
            result = CargoVerifier(tmp, verify_cache_enabled=False).verify_modules(
                {"calculator": module_text},
                crate_name="module_repair_span_test",
            )

        self.assertFalse(result.success)
        context = ModuleItemRepairProtocol().build_context(
            archive=archive,
            module_sources={"calculator": module_text},
            module_to_source={"calculator": "calculator"},
            diagnostics=result.diagnostics,
        )

        self.assertEqual(
            [(item.handle, item.item_type, item.name) for item in context.items],
            [
                ("M1", "Struct", "SimpleStack"),
                ("M2", "Impl", "Clone for SimpleStack"),
            ],
        )
        prompt = context.render_prompt()
        self.assertIn("[M1] calculator::SimpleStack (Struct)", prompt)
        self.assertIn("[M2] calculator::Clone for SimpleStack (Impl)", prompt)
        self.assertIn(
            "本轮有效句柄：M1 = calculator::SimpleStack (Struct), "
            "M2 = calculator::Clone for SimpleStack (Impl)",
            prompt,
        )
        self.assertIn("// ast_delete: M2", prompt)
        self.assertIn("// ast_replace: M1", prompt)
        self.assertIn("// ast_add: M1", prompt)
        self.assertNotIn("// delete_item:", prompt)
        self.assertNotIn("canonical_hash", prompt)

    def test_diagnostic_type_reference_offers_declaration_handle(self):
        extra = "\n".join(
            [
                "pub struct Scene {",
                "    pub spheres: Vec<u32>,",
                "}",
            ]
        )
        function = "pub fn AutoExposure(scene: &Scene) -> f64 { scene.width as f64 }"
        module_text = extra + "\n\n" + function
        archive = {"raytrace": {"extra": extra, "AutoExposure": function}}
        diagnostic = SimpleNamespace(
            level="error",
            code="E0609",
            message="no field `width` on type `&raytrace::Scene`",
            rendered="",
            module="raytrace",
            line=5,
            related_spans=[SimpleNamespace(module="raytrace", line=5)],
        )

        context = ModuleItemRepairProtocol().build_context(
            archive=archive,
            module_sources={"raytrace": module_text},
            module_to_source={"raytrace": "raytrace"},
            diagnostics=[diagnostic],
            default_source_name="raytrace",
        )

        self.assertEqual(
            [(item.handle, item.item_type, item.name) for item in context.items],
            [("M1", "Struct", "Scene")],
        )
        self.assertIn("// ast_replace: M1", context.render_prompt())

    def test_qualified_diagnostic_type_reference_offers_cross_module_handle(self):
        sphere_extra = "\n".join(
            [
                "pub struct Sphere {",
                "    pub radius: f64,",
                "}",
            ]
        )
        raytrace_function = (
            "pub fn shade(sphere: &crate::sphere::Sphere) -> i32 { "
            "sphere.material }"
        )
        diagnostic = SimpleNamespace(
            level="error",
            code="E0609",
            message="no field `material` on type `&sphere::Sphere`",
            rendered="",
            module="raytrace",
            line=1,
            related_spans=[SimpleNamespace(module="raytrace", line=1)],
        )

        context = ModuleItemRepairProtocol().build_context(
            archive={
                "sphere": {"extra": sphere_extra},
                "raytrace": {"shade": raytrace_function},
            },
            module_sources={
                "sphere": sphere_extra,
                "raytrace": raytrace_function,
            },
            module_to_source={"sphere": "sphere", "raytrace": "raytrace"},
            diagnostics=[diagnostic],
            default_source_name="raytrace",
        )

        self.assertEqual(
            [
                (item.handle, item.source_name, item.item_type, item.name)
                for item in context.items
            ],
            [("M1", "sphere", "Struct", "Sphere")],
        )
        prompt = context.render_prompt()
        self.assertIn("M1 = sphere::Sphere (Struct)", prompt)
        self.assertIn("[M1] sphere::Sphere (Struct)", prompt)
        self.assertNotIn("[M1] Struct Sphere", prompt)

    def test_primary_diagnostic_span_is_kept_with_related_spans(self):
        raytrace_extra = "use crate::vectors::{vectorDot, Vector};"
        rendered_raytrace_extra = "use crate::vectors::{Vector, vectorDot};"
        sphere_extra = "pub struct Ray { pub start: crate::vectors::Vector }"
        diagnostic = SimpleNamespace(
            level="error",
            code="E0432",
            message="unresolved import `crate::vectors::vectorDot`",
            rendered="",
            module="raytrace",
            line=1,
            related_spans=[SimpleNamespace(module="sphere", line=1)],
        )

        context = ModuleItemRepairProtocol().build_context(
            archive={
                "raytrace": {"extra": raytrace_extra},
                "sphere": {"extra": sphere_extra},
            },
            module_sources={
                "raytrace": rendered_raytrace_extra + "\n\npub fn render() {}",
                "sphere": sphere_extra,
            },
            module_to_source={"raytrace": "raytrace", "sphere": "sphere"},
            diagnostics=[diagnostic],
            default_source_name="raytrace",
        )

        self.assertEqual(
            [
                (item.source_name, item.item_type, item.name)
                for item in context.items
            ],
            [
                ("raytrace", "Use", "use crate :: vectors :: { vectorDot , Vector } ;"),
                ("sphere", "Struct", "Ray"),
            ],
        )

    def test_single_item_prompt_uses_valid_handle_and_explains_replacement(self):
        module_text = (
            "pub static MY_NOISE: std::sync::LazyLock<()> = "
            "std::sync::LazyLock::new(|| ());"
        )
        archive = {"calculator": {"extra": module_text}}
        context = self._context_for(module_text, archive)

        prompt = context.render_prompt()

        self.assertIn("[M1] calculator::MY_NOISE (Static)", prompt)
        self.assertIn("本轮有效句柄：M1", prompt)
        self.assertIn("精确对应下面展示的一个现有模块级 AST 项", prompt)
        self.assertIn("先删除该旧项，再合并本轮返回的 Rust 代码", prompt)
        self.assertIn("替换旧项", prompt)
        self.assertIn("// ast_delete: M1", prompt)
        self.assertIn("// ast_replace: M1", prompt)
        self.assertIn("// ast_add: M1", prompt)
        self.assertNotIn("// ast_delete: M2", prompt)
        self.assertNotIn("只有编译器明确报告重复/冲突", prompt)
        self.assertNotIn("缺少依赖或 import、或者仍被代码引用时，不要删除", prompt)
        self.assertIn("同名类型不兼容", prompt)
        self.assertIn("不能证明任一声明冗余", prompt)

    def test_delete_directive_removes_exact_item_and_keeps_plain_rust_response(self):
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
        function = "pub fn stack_pop(s: &mut SimpleStack) { s.pos -= 1; }"
        module_text = extra + "\n\n" + function
        archive = {"calculator": {"extra": extra, "stack_pop": function}}
        protocol = ModuleItemRepairProtocol()
        context = self._context_for(module_text, archive)

        application = protocol.apply_directives(
            response="// ast_delete: M2\n" + function,
            archive=archive,
            context=context,
        )

        self.assertEqual(application.error, "")
        self.assertTrue(application.changed)
        self.assertEqual(application.deleted_handles, ["M2"])
        self.assertNotIn("impl Clone for SimpleStack", application.archive["calculator"]["extra"])
        self.assertIn("#[derive(Clone)]", application.archive["calculator"]["extra"])
        self.assertEqual(application.cleaned_response.strip(), function)

    def test_replace_directive_atomically_replaces_item_and_returns_only_function(self):
        old_static = (
            "pub static MY_NOISE: once_cell::sync::Lazy<()> = "
            "once_cell::sync::Lazy::new(|| ());"
        )
        new_static = (
            "pub static MY_NOISE: std::sync::LazyLock<()> = "
            "std::sync::LazyLock::new(|| ());"
        )
        function = "pub fn raytrace() { let _ = &*MY_NOISE; }"
        archive = {
            "calculator": {
                "extra": old_static,
                "raytrace": function,
            }
        }
        context = self._context_for(old_static, archive)

        application = ModuleItemRepairProtocol().apply_directives(
            response="\n".join(
                [
                    "// ast_replace: M1",
                    new_static,
                    "",
                    function,
                ]
            ),
            archive=archive,
            context=context,
        )

        self.assertEqual(application.error, "")
        self.assertTrue(application.changed)
        self.assertEqual(application.deleted_handles, ["M1"])
        self.assertNotIn("once_cell", application.archive["calculator"]["extra"])
        self.assertIn("std::sync::LazyLock", application.archive["calculator"]["extra"])
        self.assertEqual(application.cleaned_response.strip(), function)

    def test_add_directive_adds_item_to_module_and_returns_only_function(self):
        old_static = "pub static MY_NOISE: std::sync::LazyLock<()> = std::sync::LazyLock::new(|| ());"
        added_import = "use std::sync::LazyLock;"
        function = "pub fn raytrace() { let _ = &*MY_NOISE; }"
        archive = {
            "calculator": {
                "extra": old_static,
                "raytrace": function,
            }
        }
        context = self._context_for(old_static, archive)

        application = ModuleItemRepairProtocol().apply_directives(
            response="\n".join(
                [
                    "// ast_add: M1",
                    added_import,
                    "",
                    function,
                ]
            ),
            archive=archive,
            context=context,
        )

        self.assertEqual(application.error, "")
        self.assertTrue(application.changed)
        self.assertEqual(application.deleted_handles, [])
        self.assertIn(added_import, application.archive["calculator"]["extra"])
        self.assertIn(old_static, application.archive["calculator"]["extra"])
        self.assertEqual(application.cleaned_response.strip(), function)

    def test_structured_module_ops_add_and_functions_are_backward_compatible(self):
        function = "pub fn load() {}"
        archive = {"loader": {"extra": "", "load": function}}
        context = ModuleRepairContext(items=[], default_source_name="loader")

        application = ModuleItemRepairProtocol().apply_directives(
            response="\n".join(
                [
                    "<module_ops>",
                    "<add>",
                    "use std::io::Read;",
                    "</add>",
                    "</module_ops>",
                    "<functions>",
                    function,
                    "</functions>",
                ]
            ),
            archive=archive,
            context=context,
        )

        self.assertEqual(application.error, "")
        self.assertIn("use std::io::Read;", application.archive["loader"]["extra"])
        self.assertEqual(application.cleaned_response.strip(), function)

    def test_structured_delete_uses_owner_qualified_handle(self):
        extra = "pub struct OldType { pub value: i32 }"
        function = "pub fn target() {}"
        archive = {"loader": {"extra": extra, "target": function}}
        context = ModuleItemRepairProtocol().build_context(
            archive=archive,
            module_sources={"loader": extra + "\n\n" + function},
            module_to_source={"loader": "loader"},
            diagnostics=[
                SimpleNamespace(
                    level="error",
                    module="loader",
                    line=1,
                    related_spans=[],
                    message="conflicting declaration OldType",
                    rendered="",
                )
            ],
            default_source_name="loader",
        )
        self.assertEqual([item.handle for item in context.items], ["M1"])

        application = ModuleItemRepairProtocol().apply_directives(
            response="\n".join(
                [
                    "<module_ops>",
                    '<delete handle="M1" />',
                    "</module_ops>",
                    "<functions>",
                    function,
                    "</functions>",
                ]
            ),
            archive=archive,
            context=context,
        )

        self.assertEqual(application.error, "")
        self.assertNotIn("OldType", application.archive["loader"]["extra"])
        self.assertEqual(application.cleaned_response.strip(), function)

    def test_functions_wrapper_is_optional_and_permissive(self):
        function = "pub fn target() {}"
        archive = {"loader": {"extra": "", "target": function}}
        context = ModuleRepairContext(items=[], default_source_name="loader")

        application = ModuleItemRepairProtocol().apply_directives(
            response="<functions>\n" + function + "\n</functions>",
            archive=archive,
            context=context,
        )

        self.assertEqual(application.error, "")
        self.assertEqual(application.cleaned_response.strip(), function)

    def test_prompt_recommends_structured_response_but_keeps_legacy_syntax(self):
        context = ModuleRepairContext(items=[], default_source_name="loader")

        prompt = context.render_prompt()

        self.assertIn("<module_ops>", prompt)
        self.assertIn("<functions>", prompt)
        self.assertIn("原有 `// ast_add`", prompt)

    def test_one_add_directive_applies_to_contiguous_non_function_items(self):
        function = "pub fn render() -> Pixel { Pixel::default() }"
        archive = {"image": {"extra": ""}}
        context = ModuleRepairContext(items=[], default_source_name="image")

        application = ModuleItemRepairProtocol().apply_directives(
            response="\n".join(
                [
                    "// ast_add",
                    "use std::io::Write;",
                    "#[derive(Default)]",
                    "pub struct Pixel { pub value: u8 }",
                    "impl Pixel { pub fn clear(&mut self) { self.value = 0; } }",
                    "",
                    function,
                ]
            ),
            archive=archive,
            context=context,
        )

        self.assertEqual(application.error, "")
        extra = application.archive["image"]["extra"]
        self.assertIn("use std::io::Write;", extra)
        self.assertIn("pub struct Pixel", extra)
        self.assertIn("impl Pixel", extra)
        self.assertEqual(application.cleaned_response.strip(), function)

    def test_bare_non_function_item_is_rejected_during_module_repair(self):
        old_static = "pub static MY_NOISE: std::sync::LazyLock<()> = std::sync::LazyLock::new(|| ());"
        function = "pub fn raytrace() {}"
        archive = {
            "calculator": {
                "extra": old_static,
                "raytrace": function,
            }
        }
        context = self._context_for(old_static, archive)

        application = ModuleItemRepairProtocol().apply_directives(
            response="use std::sync::Mutex;\n\n" + function,
            archive=archive,
            context=context,
        )

        self.assertIn("requires ast_add or ast_replace", application.error)
        self.assertFalse(application.changed)
        self.assertEqual(application.archive, archive)

    def test_identical_bare_existing_item_is_stripped_as_read_only_context(self):
        existing_import = "use crate::colour::{Colour, colourAdd};"
        function = "pub fn raytrace() { let _ = colourAdd; }"
        archive = {
            "raytrace": {
                "extra": existing_import,
                "raytrace": function,
            }
        }
        context = ModuleRepairContext(items=[], default_source_name="raytrace")

        application = ModuleItemRepairProtocol().apply_directives(
            response=existing_import + "\n\n" + function,
            archive=archive,
            context=context,
        )

        self.assertEqual(application.error, "")
        self.assertFalse(application.changed)
        self.assertEqual(application.archive, archive)
        self.assertEqual(application.cleaned_response.strip(), function)
        self.assertTrue(
            any(
                operation.startswith("existing-noop:raytrace:Use:")
                for operation in application.operations
            ),
            application.operations,
        )

    def test_bare_item_existing_only_in_dependency_is_not_silently_stripped(self):
        dependency_import = "use crate::vectors::Vector;"
        function = "pub fn raytrace() {}"
        archive = {
            "vectors": {"extra": dependency_import},
            "raytrace": {"extra": "", "raytrace": function},
        }
        context = ModuleRepairContext(items=[], default_source_name="raytrace")

        application = ModuleItemRepairProtocol().apply_directives(
            response=dependency_import + "\n\n" + function,
            archive=archive,
            context=context,
        )

        self.assertIn("requires ast_add or ast_replace", application.error)
        self.assertEqual(application.archive, archive)

    def test_add_rejects_duplicate_trait_impl_identity_atomically(self):
        extra = "\n".join(
            [
                "pub struct Light { pub power: i32 }",
                "",
                "impl Clone for Light {",
                "    fn clone(&self) -> Self { Self { power: self.power } }",
                "}",
            ]
        )
        function = "pub fn raytrace() {}"
        archive = {
            "calculator": {
                "extra": extra,
                "raytrace": function,
            }
        }
        context = self._context_for(extra, archive)

        application = ModuleItemRepairProtocol().apply_directives(
            response="\n".join(
                [
                    "// ast_add: M1",
                    "impl Clone for Light {",
                    "    fn clone(&self) -> Light { Light { power: self.power.max(0) } }",
                    "}",
                    "",
                    function,
                ]
            ),
            archive=archive,
            context=context,
        )

        self.assertIn("duplicate trait impl identity", application.error)
        self.assertFalse(application.changed)
        self.assertEqual(application.archive, archive)

    def test_add_of_identical_existing_item_is_idempotent(self):
        extra = "pub struct Colour { pub red: f64, pub green: f64, pub blue: f64 }"
        function = (
            "pub fn colourAdd(c1: &Colour, c2: &Colour) -> Colour { "
            "Colour { red: c1.red + c2.red, green: c1.green + c2.green, "
            "blue: c1.blue + c2.blue } }"
        )
        archive = {"colour": {"extra": extra}}
        context = ModuleRepairContext(items=[], default_source_name="colour")

        application = ModuleItemRepairProtocol().apply_directives(
            response="\n".join(["// ast_add", extra, "", function]),
            archive=archive,
            context=context,
        )

        self.assertEqual(application.error, "")
        self.assertEqual(
            application.archive["colour"]["extra"].count("pub struct Colour"),
            1,
        )
        self.assertEqual(application.cleaned_response.strip(), function)
        self.assertIn("add-idempotent:colour:Struct:Colour", application.operations)

    def test_replace_use_authorizes_removed_bindings_for_revision_commit(self):
        old_use = "use crate::colour::{Colour, colourCoefMul};"
        new_use = (
            "use crate::colour::{Colour, "
            "colour_coef_mul as colourCoefMul};"
        )
        function = "pub fn shade() { let _ = colourCoefMul; }"
        archive = {
            "calculator": {
                "extra": old_use,
                "shade": function,
            }
        }
        old_module = old_use + "\n\n" + function
        context = self._context_for(old_module, archive)
        protocol = ModuleItemRepairProtocol()

        application = protocol.apply_directives(
            response="\n".join(
                [
                    "// ast_replace: M1",
                    new_use,
                    "",
                    function,
                ]
            ),
            archive=archive,
            context=context,
        )
        authorizations = protocol.deletion_authorizations(
            context,
            application.deleted_handles,
        )
        repository = ModuleSourceRepository()
        repository.initialize_from_rendered({"calculator": old_module})
        new_module = application.archive["calculator"]["extra"] + "\n" + function

        result = repository.commit_candidate(
            {"calculator": new_module},
            allowed_item_deletions=authorizations,
            origin="translation",
        )

        self.assertEqual(application.error, "")
        self.assertTrue(
            any(
                record["item_type"] == "UseBinding"
                and "path=crate::colour::colourCoefMul" in record["name"]
                for record in authorizations["calculator"]
            ),
            authorizations,
        )
        self.assertTrue(result.ok, result.message)

    def test_add_rejects_cross_kind_duplicate_type_namespace_identity(self):
        extra = "pub struct Item { pub value: i32 }"
        function = "pub fn read(item: &Item) -> i32 { item.value }"
        archive = {
            "calculator": {
                "extra": extra,
                "read": function,
            }
        }
        context = self._context_for(extra, archive)

        application = ModuleItemRepairProtocol().apply_directives(
            response="\n".join(
                [
                    "// ast_add: M1",
                    "pub type Item = i32;",
                    "",
                    function,
                ]
            ),
            archive=archive,
            context=context,
        )

        self.assertIn("duplicate type namespace identity", application.error)
        self.assertFalse(application.changed)
        self.assertEqual(application.archive, archive)

    def test_add_without_existing_item_uses_default_module_anchor(self):
        function = "pub fn load() {}"
        archive = {"loader": {"extra": "", "load": function}}
        context = ModuleRepairContext(items=[], default_source_name="loader")
        protocol = ModuleItemRepairProtocol()

        application = protocol.apply_directives(
            response="\n".join(
                [
                    "// ast_add",
                    "use std::io::Read;",
                    "",
                    function,
                ]
            ),
            archive=archive,
            context=context,
        )

        self.assertEqual(application.error, "")
        self.assertIn("use std::io::Read;", application.archive["loader"]["extra"])
        self.assertEqual(application.cleaned_response.strip(), function)
        self.assertIn("// ast_add", context.render_prompt())
        self.assertNotIn("// ast_delete:", context.render_prompt())
        self.assertIn("已经存在并已提交", context.render_prompt())
        self.assertIn("一个或多个连续", context.render_prompt())

    def test_default_module_context_rejects_bare_non_function_item(self):
        function = "pub fn load() {}"
        archive = {"loader": {"extra": "", "load": function}}
        context = ModuleRepairContext(items=[], default_source_name="loader")

        application = ModuleItemRepairProtocol().apply_directives(
            response="use std::io::Read;\n\n" + function,
            archive=archive,
            context=context,
        )

        self.assertIn("requires ast_add or ast_replace", application.error)
        self.assertEqual(application.archive, archive)

    def test_add_can_create_missing_default_module_bucket(self):
        context = ModuleRepairContext(items=[], default_source_name="loader")

        application = ModuleItemRepairProtocol().apply_directives(
            response="// ast_add\npub struct Loader;\n\npub fn load() {}",
            archive={},
            context=context,
        )

        self.assertEqual(application.error, "")
        self.assertIn("pub struct Loader;", application.archive["loader"]["extra"])
        self.assertEqual(application.cleaned_response.strip(), "pub fn load() {}")

    def test_empty_add_before_function_is_a_noop(self):
        function = "pub fn lerp(a: f64, b: f64, x: f64) -> f64 { a + x * (b - a) }"
        archive = {"noise": {"extra": ""}}
        context = ModuleRepairContext(items=[], default_source_name="noise")

        application = ModuleItemRepairProtocol().apply_directives(
            response="// ast_add\n" + function,
            archive=archive,
            context=context,
        )

        self.assertEqual(application.error, "")
        self.assertEqual(application.archive, archive)
        self.assertEqual(application.cleaned_response.strip(), function)
        self.assertIn("add-empty:noise", application.operations)

    def test_unknown_delete_handle_is_rejected_without_mutating_archive(self):
        extra = "pub struct SimpleStack { pub pos: i32 }"
        archive = {"calculator": {"extra": extra}}
        context = self._context_for(extra, archive)

        application = ModuleItemRepairProtocol().apply_directives(
            response="// delete_item: M99",
            archive=archive,
            context=context,
        )

        self.assertIn("unknown module repair handle", application.error)
        self.assertFalse(application.changed)
        self.assertEqual(application.archive, archive)

    def test_noop_detection_only_applies_when_module_handles_were_offered(self):
        archive = {"calculator": {"stack_pop": "pub fn stack_pop() {}"}}
        nonempty_context = type("Context", (), {"items": [object()]})()
        empty_context = type("Context", (), {"items": []})()

        self.assertTrue(
            ModuleItemRepairProtocol.is_noop_repair(
                context=nonempty_context,
                before=archive,
                after=archive,
            )
        )
        self.assertFalse(
            ModuleItemRepairProtocol.is_noop_repair(
                context=empty_context,
                before=archive,
                after=archive,
            )
        )
        self.assertFalse(
            ModuleItemRepairProtocol.is_noop_repair(
                context=nonempty_context,
                before=archive,
                after={"calculator": {"stack_pop": "pub fn stack_pop() { changed(); }"}},
            )
        )


if __name__ == "__main__":
    unittest.main()
