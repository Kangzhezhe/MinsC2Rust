import sys
import unittest
from pathlib import Path


SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC_ROOT))

from pipeline.prompt_builder import PromptBuilder, PromptContext
from pipeline.translation_context import TranslationContextView
from pipeline.rust_archive import RustArchiveBuilder


class MinimalPromptDataManager:
    all_pointer_funcs = []
    include_dict = {}
    all_include_files = []

    def __init__(self):
        self.data = [{"extra": "typedef int Item;\nstruct ArrayList;"}]

    def get_direct_child_functions(self, _func_name, _funcs_child):
        return []

    def get_content(self, func_name, **_kwargs):
        return f"int {func_name}(void) {{ return 1; }}", "", 0

    def get_source_name_by_func_name(self, _func_name, **_kwargs):
        return "arraylist"


class CompleteDeclarationPromptDataManager:
    all_pointer_funcs = []
    include_dict = {}
    all_include_files = []

    raw_declarations = """extract_info: [typedef struct{
    double red, green, blue;
} colour;

colour colourMul(colour *left, colour *right);]"""

    def __init__(self):
        self.data = [
            {
                "extra": (
                    "{'colour': '}colour;'} "
                    + self.raw_declarations
                )
            }
        ]

    def get_direct_child_functions(self, _func_name, _funcs_child):
        return []

    def get_source_name_by_func_name(self, _func_name, **_kwargs):
        return "colour"

    def get_content(self, _func_name, **_kwargs):
        return (
            "colour colourMul(colour *left, colour *right) { return *left; }",
            self.data[0]["extra"],
            0,
        )

    def get_child_context_c(self, *_args, **_kwargs):
        return self.get_content("colourMul")[0], "colourMul,", ""

    def get_child_context(self, *_args, **_kwargs):
        return "", ""

    def get_details(self, _func_names, return_raw=False, **_kwargs):
        if return_raw:
            return ["colour"], "{'colour': '}colour;'}", self.raw_declarations
        return ["colour"], "{'colour': '}colour;'}"

    def get_related_c_declarations(self, _func_names, **_kwargs):
        return [
            {
                "id": "colour::decl:colour",
                "owner": "colour",
                "names": ["colour"],
                "kinds": ["TYPEDEF_DECL"],
                "code": "typedef struct { double red, green, blue; } colour;",
            },
            {
                "id": "colour::decl:palette",
                "owner": "colour",
                "names": ["palette"],
                "kinds": ["VAR_DECL"],
                "code": "static const colour palette[] = {{1.0, 0.0, 0.0}};",
            },
        ]


class PromptBuilderTest(unittest.TestCase):
    def test_initial_and_repair_prompts_include_relevant_translation_guidance(self):
        builder = PromptBuilder()
        builder.data_manager = CompleteDeclarationPromptDataManager()
        builder.source_names = ["colour"]
        builder.ablation_no_context = False
        builder.ablation_no_constraints = False
        builder.params = {}
        builder.ownership_suggestions = {}
        builder._is_excluded_source_name = lambda _source_name: False
        builder._clip_text = lambda text, limit: str(text or "")[:limit]
        builder._is_test_source = lambda _source_name: False
        builder.translation_context_view = TranslationContextView(
            {
                "project_summary": "A reusable collection library.",
                "module_summaries": [
                    {
                        "source": "colour",
                        "role": "Owns capacity and element ordering.",
                        "invariants": ["length never exceeds capacity"],
                        "evidence": ["arraylist.c"],
                    }
                ],
                "key_functions": [
                    {
                        "source": "colour",
                        "function": "colourMul",
                        "role": "Create an empty collection.",
                        "side_effects": [],
                        "invariants": ["initial length is zero"],
                        "external_interface_ids": [],
                        "evidence": ["arraylist.c:arraylist_new"],
                    }
                ],
                "external_interfaces": [],
                "dependency_decisions": [],
            }
        )

        context = builder._build_initial_prompt_context(
            "colourMul",
            "colour",
            results={},
            funcs_child={},
        )
        repair = builder._build_fix_prompt(
            template_code="pub fn colourMul() {}",
            compile_feedback="error[E0308]: mismatch",
            prompt_ctx=context,
        )

        self.assertIn("[项目级转译目标]", context.prompt)
        self.assertIn("length never exceeds capacity", context.prompt)
        self.assertIn("initial length is zero", context.prompt)
        self.assertIn("[项目级转译目标]", repair)
        self.assertEqual(context.semantic_guidance.count("A reusable collection library"), 1)

    def test_fix_prompt_appends_minimal_module_repair_instructions(self):
        builder = PromptBuilder()
        builder.ablation_no_constraints = True
        context = PromptContext(
            prompt="initial",
            source_name="calculator",
            child_context="",
            names_list=[],
            before_details="",
            pointer_functions=[],
        )

        prompt = builder._build_fix_prompt(
            template_code="pub fn stack_pop() {}",
            compile_feedback="E0119 conflicting implementations",
            prompt_ctx=context,
            module_repair_prompt="[M1] Struct SimpleStack\n// ast_delete: M2",
        )

        self.assertIn("pub fn stack_pop() {}", prompt)
        self.assertIn("[M1] Struct SimpleStack", prompt)
        self.assertIn("// ast_delete: M2", prompt)

    def test_render_prompt_code_block_skips_empty_content(self):
        self.assertEqual(PromptBuilder._render_prompt_code_block("rust", "  "), "")
        self.assertEqual(
            PromptBuilder._render_prompt_code_block("rust", "fn main() {}"),
            "```rust\nfn main() {}\n```",
        )

    def test_extract_error_codes_from_text_deduplicates_codes(self):
        codes = PromptBuilder._extract_error_codes_from_text("error E0425; then E0425 and E0308")

        self.assertEqual(codes, {"E0425", "E0308"})

    def test_prompt_context_defaults_optional_hints(self):
        ctx = PromptContext(
            prompt="p",
            source_name="s",
            child_context="c",
            names_list=[],
            before_details="",
            pointer_functions=[],
        )

        self.assertEqual(ctx.bootstrap_decls, "")
        self.assertEqual(ctx.dependency_rust_hints, "")

    def test_initial_prompt_no_context_golden(self):
        builder = PromptBuilder()
        builder.data_manager = MinimalPromptDataManager()
        builder.source_names = ["arraylist"]
        builder.ablation_no_context = True
        builder.ablation_no_constraints = True
        builder.params = {}
        builder.ownership_suggestions = {}
        builder._is_excluded_source_name = lambda _source_name: False
        expected = (
            Path(__file__).resolve().parent
            / "fixtures"
            / "prompt_golden"
            / "initial_no_context_prompt.txt"
        ).read_text(encoding="utf-8")

        ctx = builder._build_initial_prompt_context(
            "arraylist_new",
            "arraylist",
            results={},
            funcs_child={},
        )

        self.assertIsNotNone(ctx)
        self.assertEqual(ctx.prompt, expected)
        self.assertIn("typedef int Item;", ctx.bootstrap_decls)

    def test_extract_complete_c_declarations_preserves_whole_extract_info_body(self):
        declarations = PromptBuilder._extract_complete_c_declarations(
            CompleteDeclarationPromptDataManager.raw_declarations,
            max_chars=4000,
        )

        self.assertIn("double red, green, blue;", declarations)
        self.assertIn("colour colourMul", declarations)
        self.assertNotIn("extract_info:", declarations)
        self.assertFalse(declarations.startswith("["))
        self.assertFalse(declarations.endswith("]"))

    def test_initial_structured_context_uses_complete_c_declarations(self):
        builder = PromptBuilder()
        builder.data_manager = CompleteDeclarationPromptDataManager()
        builder.source_names = ["colour"]
        builder.ablation_no_context = False
        builder.ablation_no_constraints = True
        builder.params = {}
        builder.ownership_suggestions = {}
        builder._is_excluded_source_name = lambda _source_name: False

        ctx = builder._build_initial_prompt_context(
            "colourMul",
            "colour",
            results={},
            funcs_child={},
        )

        declaration_units = [
            unit for unit in ctx.structured_units if unit.kind == "c_declaration"
        ]
        self.assertEqual(len(declaration_units), 2)
        self.assertIn("double red, green, blue;", declaration_units[0].code)
        self.assertTrue(all(unit.code.rstrip().endswith(";") for unit in declaration_units))

    def test_initial_structured_context_selects_matching_ast_from_whole_archive(self):
        builder = PromptBuilder()
        builder.data_manager = CompleteDeclarationPromptDataManager()
        builder.source_names = ["colour"]
        builder.ablation_no_context = False
        builder.ablation_no_constraints = True
        builder.params = {}
        builder.ownership_suggestions = {}
        builder._is_excluded_source_name = lambda _source_name: False
        results = {
            "fileformat": {
                "extra": "pub struct Colour { pub red: f64, pub green: f64, pub blue: f64 }"
            },
            "unrelated": {
                "extra": "pub struct Unrelated { pub value: i32 }"
            },
        }

        ctx = builder._build_initial_prompt_context(
            "colourMul",
            "colour",
            results=results,
            funcs_child={},
        )

        rust_units = [unit for unit in ctx.structured_units if unit.language == "rust"]
        self.assertTrue(
            any(unit.owner == "fileformat" and unit.name == "Colour" for unit in rust_units)
        )
        self.assertFalse(any(unit.name == "Unrelated" for unit in rust_units))

    def test_extract_editable_function_directives_removes_control_comments(self):
        code, add_names, remove_names = PromptBuilder._extract_editable_function_directives(
            "\n".join(
                [
                    "// editable_functions_add: helper, helper, invalid-name",
                    "// editable_functions_remove: old_helper; another_old",
                    "pub fn target() {}",
                ]
            )
        )

        self.assertEqual(code, "pub fn target() {}\n")
        self.assertEqual(add_names, ["helper"])
        self.assertEqual(remove_names, ["old_helper", "another_old"])

    def test_extract_swe_handoff_directive_keeps_code_and_returns_reason(self):
        code, reason = PromptBuilder._extract_swe_handoff_directive(
            "// handoff_to_swe: needs coordinated signature change\npub fn target() {}\n"
        )

        self.assertEqual(code, "pub fn target() {}\n")
        self.assertEqual(reason, "needs coordinated signature change")

    def test_extract_function_signature_from_multiline_function(self):
        signature = PromptBuilder._extract_function_signature(
            "pub fn add(a: i32, b: i32) -> i32 {\n    a + b\n}\n"
        )

        self.assertEqual(signature, "pub fn add(a: i32, b: i32) -> i32;")

    def test_build_prompt_non_function_snippet_deduplicates_imports(self):
        builder = PromptBuilder()
        builder._split_extra_blocks = RustArchiveBuilder._split_extra_blocks
        builder._extract_decl_symbol_from_block = RustArchiveBuilder._extract_decl_symbol_from_block

        snippet = builder._build_prompt_non_function_snippet(
            "use crate::arraylist::ArrayList;\nuse crate::arraylist::ArrayList;\npub const LIMIT: usize = 2;"
        )

        self.assertEqual(snippet.count("ArrayList"), 1)
        self.assertIn("pub const LIMIT", snippet)

    def test_dependency_hints_render_complete_non_function_ast_items(self):
        builder = PromptBuilder()
        extra = "\n\n".join(
            [
                "use crate::vectors::Vector;",
                "#[derive(Clone, Copy)]\npub struct Ray {\n    pub start: Vector,\n    pub dir: Vector,\n}",
                "impl Ray {\n    pub fn at(&self, t: f64) -> Vector {\n        Vector { x: self.start.x + t * self.dir.x, y: 0.0, z: 0.0 }\n    }\n}",
            ]
        )
        results = {
            "triangle": {
                "extra": extra,
                "collide": "pub fn collide(ray: &Ray) -> bool { ray.start.x > 0.0 }",
            }
        }

        hints = builder._build_dependency_rust_hints(
            source_name="raytrace",
            dep_sources=["triangle"],
            results=results,
            max_chars=4000,
        )

        self.assertIn("[triangle] (triangle) [只读依赖模块]", hints)
        self.assertIn("#[derive(Clone, Copy)]", hints)
        self.assertIn("pub start: Vector", hints)
        self.assertIn("pub dir: Vector", hints)
        self.assertIn("pub fn at(&self, t: f64) -> Vector", hints)
        self.assertIn("use crate::vectors::Vector;", hints)
        self.assertIn("pub fn collide(ray: &Ray) -> bool;", hints)
        self.assertNotIn("pub struct Ray {\n```", hints)

    def test_dependency_hints_never_truncate_an_ast_item_at_char_budget(self):
        builder = PromptBuilder()
        complete = "pub struct Large {\n    pub first: i64,\n    pub second: i64,\n}"
        results = {"types": {"extra": complete}}

        hints = builder._build_dependency_rust_hints(
            source_name="consumer",
            dep_sources=["types"],
            results=results,
            max_chars=30,
        )

        self.assertEqual(hints, "")

    def test_dependency_hints_rank_modules_and_items_by_current_focus(self):
        results = {
            "unrelated": {
                "extra": "pub struct Unrelated { pub value: i32 }",
                "helper": "pub fn unrelated_helper() {}",
            },
            "sphere": {
                "extra": (
                    "use crate::vectors::Vector;\n\n"
                    "pub struct Ray { pub start: Vector, pub dir: Vector }\n\n"
                    "pub struct Sphere { pub pos: Vector, pub size: f64 }"
                ),
                "collideRaySphere": (
                    "pub fn collideRaySphere(ray: &Ray, sphere: &Sphere) -> bool { true }"
                ),
            },
            "triangle": {
                "extra": (
                    "use crate::vectors::Vector;\n\n"
                    "pub struct Ray { pub start: Vector, pub dir: Vector }\n\n"
                    "pub struct Triangle { pub v1: Vector, pub v2: Vector, pub v3: Vector }"
                ),
                "collideRayTriangle": (
                    "pub fn collideRayTriangle(ray: &Ray, triangle: &Triangle) -> bool { true }"
                ),
            },
            "vectors": {"extra": "pub struct Vector { pub x: f64, pub y: f64, pub z: f64 }"},
        }

        hints = PromptBuilder()._build_dependency_rust_hints(
            source_name="raytrace",
            dep_sources=["unrelated", "vectors", "sphere", "triangle"],
            results=results,
            max_modules=2,
            max_chars=5000,
            focus_text=(
                "error: expected sphere::Ray, found triangle::Ray\n"
                "pub fn raytrace(view: &mut triangle::Ray);"
            ),
        )

        self.assertIn("[sphere] (sphere)", hints)
        self.assertIn("[triangle] (triangle)", hints)
        self.assertNotIn("[unrelated]", hints)
        self.assertNotIn("pub struct Unrelated", hints)
        self.assertLess(hints.index("[triangle]"), hints.index("[sphere]"))

    def test_fix_prompt_uses_ast_add_instead_of_conflicting_extra_instruction(self):
        builder = PromptBuilder()
        builder.ablation_no_constraints = False
        builder.ablation_no_context = False
        builder.params = {}
        builder.fix_editable_function_limit = 4
        builder._is_test_source = lambda _source_name: False
        builder._clip_text = lambda text, limit: str(text or "")[:limit]
        context = PromptContext(
            prompt="initial",
            source_name="raytrace",
            child_context="",
            names_list=[],
            before_details="",
            pointer_functions=[],
            dependency_rust_hints=(
                "依赖模块已有 Rust 定义（完整 AST 项，按预算选取；全部只读）：\n"
                "[vectors] (vectors) [只读依赖模块]"
            ),
        )

        prompt = builder._build_fix_prompt(
            template_code="pub fn raytrace() {}",
            compile_feedback="error[E0433]: unresolved Vector",
            prompt_ctx=context,
            diagnostic_codes={"E0433"},
            module_repair_prompt="模块级 Rust AST 操作：\n// ast_add",
        )

        self.assertIn("需要新增 `use` 时，使用末尾模块级 AST 协议的 `// ast_add`", prompt)
        self.assertNotIn("优先在 non_function_content（extra）补充或修正", prompt)

    def test_fix_prompt_does_not_character_truncate_complete_dependency_items(self):
        builder = PromptBuilder()
        builder.ablation_no_constraints = False
        builder.ablation_no_context = False
        builder.params = {}
        builder.fix_editable_function_limit = 4
        builder._is_test_source = lambda _source_name: False
        builder._clip_text = lambda text, limit: str(text or "")[:limit]
        fields = "\n".join(
            f"    pub field_{index}: i64," for index in range(90)
        )
        dependency_hints = (
            "[types] (types) [只读依赖模块]\n"
            "```rust\npub struct Complete {\n"
            + fields
            + "\n} // END_OF_COMPLETE_ITEM\n```"
        )
        context = PromptContext(
            prompt="initial",
            source_name="consumer",
            child_context="",
            names_list=[],
            before_details="",
            pointer_functions=[],
            dependency_rust_hints=dependency_hints,
        )

        prompt = builder._build_fix_prompt(
            template_code="pub fn consume() {}",
            compile_feedback="error[E0609]: missing field",
            prompt_ctx=context,
            diagnostic_codes={"E0609"},
            module_repair_prompt="模块级 Rust AST 操作：\n// ast_add",
        )

        self.assertGreater(len(dependency_hints), 1200)
        self.assertIn("END_OF_COMPLETE_ITEM", prompt)

    def test_fix_prompt_rebuilds_dependency_hints_from_current_diagnostics(self):
        builder = PromptBuilder()
        builder.ablation_no_constraints = False
        builder.ablation_no_context = False
        builder.params = {}
        builder.fix_editable_function_limit = 4
        builder._is_test_source = lambda _source_name: False
        builder._clip_text = lambda text, limit: str(text or "")[:limit]
        catalog = {
            "unrelated": {"extra": "pub struct Unrelated { pub value: i32 }"},
            "sphere": {"extra": "pub struct Ray { pub distance: f64 }"},
        }
        context = PromptContext(
            prompt="initial",
            source_name="raytrace",
            child_context="",
            names_list=[],
            before_details="",
            pointer_functions=[],
            dependency_rust_hints="stale initial dependency hints",
            dependency_rust_sources=["unrelated", "sphere"],
            dependency_rust_catalog=catalog,
        )

        prompt = builder._build_fix_prompt(
            template_code="pub fn raytrace(ray: &sphere::Ray) {}",
            compile_feedback="expected sphere::Ray",
            prompt_ctx=context,
            diagnostic_codes={"E0308"},
            module_repair_prompt="模块级 Rust AST 操作：",
        )

        self.assertIn("pub struct Ray { pub distance: f64 }", prompt)
        self.assertNotIn("pub struct Unrelated", prompt)
        self.assertNotIn("stale initial dependency hints", prompt)

    def test_diagnostics_require_type_bodies_for_field_and_borrow_errors(self):
        self.assertTrue(PromptBuilder._diagnostics_require_type_bodies({"E0560"}))
        self.assertTrue(PromptBuilder._diagnostics_require_type_bodies({"E0507"}))
        self.assertFalse(PromptBuilder._diagnostics_require_type_bodies({"E0425"}))

    def test_normalize_feedback_signature_removes_source_locations(self):
        sig = PromptBuilder._normalize_feedback_signature(
            "foo:12:3 error[E0425] bar:7 cannot find value"
        )

        self.assertEqual(sig, "<loc> error[E0425] <loc> cannot find value")

    def test_extract_missing_named_entities_deduplicates_valid_identifiers(self):
        names = PromptBuilder._extract_missing_named_entities(
            "cannot find value `limit` in this scope; cannot find value `bad-name`; cannot find value `limit`",
            "value",
        )

        self.assertEqual(names, ["limit"])

    def test_extract_hint_lines_for_symbols_groups_by_source_and_case_variants(self):
        hints = "\n".join(
            [
                "[C 声明 file=a.c source=a]",
                "int LIMIT_VALUE;",
                "int unrelated;",
                "[C 声明 file=b.c source=b]",
                "struct Node;",
            ]
        )

        selected = PromptBuilder._extract_hint_lines_for_symbols(
            hints,
            ["limit-value", "Node"],
        )

        self.assertIn("[C 声明 file=a.c source=a]\n- int LIMIT_VALUE;", selected)
        self.assertIn("[C 声明 file=b.c source=b]\n- struct Node;", selected)
        self.assertNotIn("unrelated", selected)

    def test_build_module_function_spans_and_find_function_for_line(self):
        spans = PromptBuilder._build_module_function_spans(
            "\n".join(
                [
                    "pub fn first() {",
                    "    let x = 1;",
                    "}",
                    "",
                    "fn second() {",
                    "}",
                ]
            )
        )

        self.assertEqual([name for name, _, _ in spans], ["first", "second"])
        self.assertEqual(PromptBuilder._find_function_for_line(spans, 2), "first")
        self.assertEqual(PromptBuilder._find_function_for_line(spans, 5), "second")
        self.assertEqual(PromptBuilder._find_function_for_line(spans, 99), "")


if __name__ == "__main__":
    unittest.main()
