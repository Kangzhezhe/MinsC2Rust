import sys
import unittest
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path


SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC_ROOT))

from pipeline.structured_translation import (
    StructuredDiagnostic,
    StructuredModuleName,
    StructuredTranslationContext,
    StructuredTranslationProtocol,
    StructuredUnit,
)


class StructuredTranslationProtocolTest(unittest.TestCase):
    def _context(self):
        return StructuredTranslationContext(
            mode="repair",
            revision="R17",
            writable_sources=("raytrace", "sphere"),
            known_sources=("raytrace", "sphere", "vectors"),
            units=(
                StructuredUnit(
                    unit_id="F1",
                    owner="raytrace",
                    kind="function",
                    name="raytrace",
                    allow=("replace",),
                    code="pub fn raytrace() {}",
                ),
                StructuredUnit(
                    unit_id="I1",
                    owner="sphere",
                    kind="Struct",
                    name="Ray",
                    allow=("replace", "delete"),
                    code="pub struct Ray { pub distance: f64 }",
                ),
                StructuredUnit(
                    unit_id="R1",
                    owner="vectors",
                    kind="Struct",
                    name="Vector",
                    allow=("read",),
                    code="pub struct Vector { pub x: f64 }",
                ),
            ),
            diagnostics=(
                StructuredDiagnostic(
                    code="E0308",
                    owner="raytrace",
                    line=12,
                    message="expected sphere::Ray, found triangle::Ray",
                ),
            ),
            instruction="Return complete changed Rust units only.",
            target_unit_id="F1",
        )

    def test_request_is_flat_xml_with_cdata_and_owner_permissions(self):
        context = self._context()

        request = context.render_request()
        root = ET.fromstring(request)

        self.assertEqual(root.tag, "request")
        self.assertEqual(root.attrib["writable"], "raytrace,sphere")
        self.assertEqual([child.tag for child in root], [
            "instruction", "unit", "unit", "unit", "error"
        ])
        self.assertIn("pub struct Ray", request)
        self.assertIn("<![CDATA[", request)
        self.assertNotIn("<editable>", request)
        self.assertNotIn("<module>", request)

    def test_request_exposes_source_to_rust_module_mapping(self):
        context = replace(
            self._context(),
            module_names=(
                StructuredModuleName(source="raytrace", rust_module="raytrace"),
                StructuredModuleName(source="3dsloader", rust_module="m_3dsloader"),
            ),
        )

        request = context.render_request()
        root = ET.fromstring(request)
        modules = root.findall("module")

        self.assertEqual(len(modules), 2)
        self.assertEqual(modules[1].attrib["source"], "3dsloader")
        self.assertEqual(modules[1].attrib["rust"], "m_3dsloader")
        self.assertEqual(modules[1].attrib["import"], "crate::m_3dsloader")

    def test_response_rejects_unknown_crate_module_with_canonical_suggestion(self):
        base = self._context()
        context = replace(
            base,
            units=base.units + (
                StructuredUnit(
                    unit_id="A1",
                    owner="raytrace",
                    kind="module_items",
                    name="new_non_function_items",
                    allow=("add",),
                    code="",
                ),
            ),
            module_names=(
                StructuredModuleName(source="raytrace", rust_module="raytrace"),
                StructuredModuleName(source="3dsloader", rust_module="m_3dsloader"),
            ),
            require_referenced_changes=True,
        )

        parsed = StructuredTranslationProtocol().parse_response(
            '<response v="1" rev="R17"><unit ref="A1" action="add"><![CDATA['
            'use crate::3dsloader::{Load3DS, ObjType};'
            ']]></unit></response>',
            context,
        )

        self.assertIn("unknown crate module", parsed.error)
        self.assertIn("crate::m_3dsloader", parsed.error)
        self.assertEqual(parsed.changes, ())

    def test_response_accepts_canonical_crate_module_path(self):
        base = self._context()
        context = replace(
            base,
            units=base.units + (
                StructuredUnit(
                    unit_id="A1",
                    owner="raytrace",
                    kind="module_items",
                    name="new_non_function_items",
                    allow=("add",),
                    code="",
                ),
            ),
            module_names=(
                StructuredModuleName(source="raytrace", rust_module="raytrace"),
                StructuredModuleName(source="3dsloader", rust_module="m_3dsloader"),
            ),
            require_referenced_changes=True,
        )

        parsed = StructuredTranslationProtocol().parse_response(
            '<response v="1" rev="R17"><unit ref="A1" action="add"><![CDATA['
            'use crate::m_3dsloader::{Load3DS, ObjType};'
            ']]></unit></response>',
            context,
        )

        self.assertEqual(parsed.error, "")
        self.assertEqual(parsed.changes[0].owner, "raytrace")

    def test_response_accepts_readonly_owner_function_scope_expansion(self):
        base = self._context()
        context = replace(
            base,
            units=base.units
            + (
                StructuredUnit(
                    unit_id="X1",
                    owner="vectors",
                    kind="function_summary",
                    name="vector_add",
                    allow=("expand",),
                    code=(
                        "pub fn vector_add(left: &Vector, right: &Vector) -> Vector;\n"
                        "module symbols: Vector"
                    ),
                ),
            ),
        )

        parsed = StructuredTranslationProtocol().parse_response(
            '<response v="1" rev="R17">'
            '<unit ref="X1" action="expand" />'
            "</response>",
            context,
        )

        self.assertEqual(parsed.error, "")
        self.assertEqual(len(parsed.changes), 1)
        self.assertEqual(parsed.changes[0].action, "expand")
        self.assertEqual(parsed.changes[0].owner, "vectors")
        self.assertEqual(parsed.changes[0].code, "")

    def test_response_rejects_scope_expansion_mixed_with_code_change(self):
        base = self._context()
        context = replace(
            base,
            units=base.units
            + (
                StructuredUnit(
                    unit_id="X1",
                    owner="vectors",
                    kind="function_summary",
                    name="vector_add",
                    allow=("expand",),
                    code="pub fn vector_add() -> Vector;",
                ),
            ),
        )

        parsed = StructuredTranslationProtocol().parse_response(
            """<response v="1" rev="R17">
  <unit ref="X1" action="expand" />
  <unit ref="F1" action="replace"><![CDATA[pub fn raytrace() {}]]></unit>
</response>""",
            context,
        )

        self.assertIn("scope expansion must be returned alone", parsed.error)

    def test_response_rejects_code_inside_scope_expansion(self):
        base = self._context()
        context = replace(
            base,
            units=base.units
            + (
                StructuredUnit(
                    unit_id="X1",
                    owner="vectors",
                    kind="function_summary",
                    name="vector_add",
                    allow=("expand",),
                    code="pub fn vector_add() -> Vector;",
                ),
            ),
        )

        parsed = StructuredTranslationProtocol().parse_response(
            '<response v="1" rev="R17">'
            '<unit ref="X1" action="expand">pub fn vector_add() {}</unit>'
            "</response>",
            context,
        )

        self.assertIn("must not contain Rust code", parsed.error)

    def test_response_supports_cross_module_changes(self):
        response = """<response v="1" rev="R17">
  <unit ref="F1" action="replace"><![CDATA[pub fn raytrace() { shade(); }]]></unit>
  <unit ref="I1" action="delete" />
  <unit owner="sphere" action="add"><![CDATA[use crate::raytrace::Ray;]]></unit>
</response>"""

        parsed = StructuredTranslationProtocol().parse_response(
            response,
            self._context(),
        )

        self.assertEqual(parsed.error, "")
        self.assertTrue(parsed.is_structured)
        self.assertEqual(
            [(change.action, change.owner, change.ref) for change in parsed.changes],
            [
                ("replace", "raytrace", "F1"),
                ("delete", "sphere", "I1"),
                ("add", "sphere", ""),
            ],
        )

    def test_response_accepts_structured_function_retirement(self):
        context = replace(
            self._context(),
            units=(replace(self._context().units[0], allow=("replace", "retire")),),
            writable_sources=("raytrace",),
            known_sources=("raytrace",),
        )
        parsed = StructuredTranslationProtocol().parse_response(
            """<response v="1" rev="R17">
  <unit ref="F1" action="retire">
    <reason><![CDATA[The ownership API supersedes this compatibility hook.]]></reason>
    <caller_action><![CDATA[Remove the call and rely on scope-based cleanup.]]></caller_action>
  </unit>
</response>""",
            context,
        )

        self.assertEqual(parsed.error, "")
        self.assertEqual(parsed.changes[0].action, "retire")
        self.assertIn("ownership API", parsed.changes[0].reason)
        self.assertIn("scope-based", parsed.changes[0].caller_action)

    def test_response_requires_signature_when_retiring_new_function(self):
        context = replace(
            self._context(),
            units=(
                StructuredUnit(
                    unit_id="F1",
                    owner="raytrace",
                    kind="function",
                    name="raytrace",
                    allow=("add", "retire"),
                    code="",
                ),
            ),
            writable_sources=("raytrace",),
            known_sources=("raytrace",),
        )
        parsed = StructuredTranslationProtocol().parse_response(
            """<response v="1" rev="R17">
  <unit ref="F1" action="retire">
    <reason><![CDATA[No longer required.]]></reason>
    <caller_action><![CDATA[Use State directly.]]></caller_action>
  </unit>
</response>""",
            context,
        )

        self.assertIn("requires a complete signature", parsed.error)

    def test_response_rejects_function_only_repair_for_missing_type(self):
        base = self._context()
        context = replace(
            base,
            units=base.units + (
                StructuredUnit(
                    unit_id="A1",
                    owner="raytrace",
                    kind="module_items",
                    name="new_non_function_items",
                    allow=("add",),
                    code="",
                ),
            ),
            diagnostics=(
                StructuredDiagnostic(
                    code="E0425",
                    owner="raytrace",
                    line=2,
                    message="cannot find type `ArrayList` in this scope",
                ),
            ),
            require_referenced_changes=True,
        )

        parsed = StructuredTranslationProtocol().parse_response(
            """<response v="1" rev="R17">
  <unit ref="F1" action="replace"><![CDATA[
pub fn raytrace(value: &ArrayList) {}
]]></unit>
</response>""",
            context,
        )

        self.assertIn("missing declaration closure", parsed.error)
        self.assertIn("ArrayList", parsed.error)

    def test_response_accepts_missing_type_repair_with_same_response_declaration(self):
        base = self._context()
        context = replace(
            base,
            units=base.units + (
                StructuredUnit(
                    unit_id="A1",
                    owner="raytrace",
                    kind="module_items",
                    name="new_non_function_items",
                    allow=("add",),
                    code="",
                ),
            ),
            diagnostics=(
                StructuredDiagnostic(
                    code="E0425",
                    owner="raytrace",
                    line=2,
                    message="cannot find type `ArrayList` in this scope",
                ),
            ),
            require_referenced_changes=True,
        )

        parsed = StructuredTranslationProtocol().parse_response(
            """<response v="1" rev="R17">
  <unit ref="F1" action="replace"><![CDATA[
pub fn raytrace(value: &ArrayList) {}
]]></unit>
  <unit ref="A1" action="add"><![CDATA[
pub struct ArrayList { pub length: usize }
]]></unit>
</response>""",
            context,
        )

        self.assertEqual(parsed.error, "")

    def test_response_accepts_missing_function_defined_by_function_add_unit(self):
        base = self._context()
        context = replace(
            base,
            units=base.units + (
                StructuredUnit(
                    unit_id="F2",
                    owner="raytrace",
                    kind="function_add",
                    name="new_helper_1",
                    allow=("add",),
                    code="",
                ),
            ),
            diagnostics=(
                StructuredDiagnostic(
                    code="E0425",
                    owner="raytrace",
                    line=2,
                    message="cannot find function `vectorAdd` in this scope",
                ),
            ),
            require_referenced_changes=True,
        )

        parsed = StructuredTranslationProtocol().parse_response(
            """<response v="1" rev="R17">
  <unit ref="F1" action="replace"><![CDATA[
pub fn raytrace() { vectorAdd(); }
]]></unit>
  <unit ref="F2" action="add"><![CDATA[
pub fn vectorAdd() {}
]]></unit>
</response>""",
            context,
        )

        self.assertEqual(parsed.error, "")

    def test_response_accepts_missing_function_defined_by_module_items_unit(self):
        base = self._context()
        context = replace(
            base,
            units=base.units + (
                StructuredUnit(
                    unit_id="A1",
                    owner="raytrace",
                    kind="module_items",
                    name="new_module_items",
                    allow=("add",),
                    code="",
                ),
            ),
            diagnostics=(
                StructuredDiagnostic(
                    code="E0425",
                    owner="raytrace",
                    line=2,
                    message="cannot find function `vectorAdd` in this scope",
                ),
            ),
            require_referenced_changes=True,
        )

        parsed = StructuredTranslationProtocol().parse_response(
            """<response v="1" rev="R17">
  <unit ref="F1" action="replace"><![CDATA[
pub fn raytrace() { vectorAdd(); }
]]></unit>
  <unit ref="A1" action="add"><![CDATA[
pub fn vectorAdd() {}
]]></unit>
</response>""",
            context,
        )

        self.assertEqual(parsed.error, "")

    def test_response_accepts_repeated_function_add_capability(self):
        base = self._context()
        context = replace(
            base,
            units=base.units + (
                StructuredUnit(
                    unit_id="F2",
                    owner="raytrace",
                    kind="function_add",
                    name="new_helper",
                    allow=("add",),
                    code="",
                    repeatable=True,
                ),
            ),
            require_referenced_changes=True,
        )

        parsed = StructuredTranslationProtocol().parse_response(
            """<response v="1" rev="R17">
  <unit ref="F2" action="add"><![CDATA[
pub fn helper_one() {}
]]></unit>
  <unit ref="F2" action="add"><![CDATA[
pub fn helper_two() {}
]]></unit>
</response>""",
            context,
        )

        self.assertEqual(parsed.error, "")
        self.assertEqual(
            [change.code for change in parsed.changes],
            ["pub fn helper_one() {}", "pub fn helper_two() {}"],
        )

    def test_response_rejects_repeated_non_repeatable_function_add_ref(self):
        base = self._context()
        context = replace(
            base,
            units=base.units + (
                StructuredUnit(
                    unit_id="F2",
                    owner="raytrace",
                    kind="function_add",
                    name="new_helper",
                    allow=("add",),
                    code="",
                ),
            ),
            require_referenced_changes=True,
        )

        parsed = StructuredTranslationProtocol().parse_response(
            """<response v="1" rev="R17">
  <unit ref="F2" action="add"><![CDATA[pub fn helper_one() {}]]></unit>
  <unit ref="F2" action="add"><![CDATA[pub fn helper_two() {}]]></unit>
</response>""",
            context,
        )

        self.assertEqual(parsed.error, "unit ref changed more than once: F2")

    def test_response_accepts_referenced_cargo_dependency_patch(self):
        base = self._context()
        context = replace(
            base,
            writable_sources=base.writable_sources + ("Cargo.toml",),
            known_sources=base.known_sources + ("Cargo.toml",),
            units=base.units + (
                StructuredUnit(
                    unit_id="P1",
                    owner="Cargo.toml",
                    kind="cargo_dependencies",
                    name="dependencies",
                    allow=("add",),
                    code="[dependencies]\n",
                    language="toml",
                ),
            ),
            require_referenced_changes=True,
        )

        parsed = StructuredTranslationProtocol().parse_response(
            '<response v="1" rev="R17">'
            '<unit ref="P1" action="add"><![CDATA[[dependencies]\nfastrand = "2"]]></unit>'
            '</response>',
            context,
        )

        self.assertEqual(parsed.error, "")
        self.assertEqual(parsed.changes[0].owner, "Cargo.toml")
        self.assertEqual(parsed.changes[0].kind, "cargo_dependencies")
        self.assertIn('fastrand = "2"', parsed.changes[0].code)

    def test_strict_isomorphic_context_requires_add_slot_ref(self):
        base = self._context()
        context = replace(
            base,
            units=base.units + (
                StructuredUnit(
                    unit_id="A1",
                    owner="sphere",
                    kind="module_items",
                    name="new_non_function_items",
                    allow=("add",),
                    code="",
                ),
            ),
            require_referenced_changes=True,
        )

        accepted = StructuredTranslationProtocol().parse_response(
            '<response v="1" rev="R17"><unit ref="A1" action="add"><![CDATA[use crate::raytrace::Ray;]]></unit></response>',
            context,
        )
        rejected = StructuredTranslationProtocol().parse_response(
            '<response v="1" rev="R17"><unit owner="sphere" action="add"><![CDATA[use crate::raytrace::Ray;]]></unit></response>',
            context,
        )

        self.assertEqual(accepted.error, "")
        self.assertEqual(accepted.changes[0].owner, "sphere")
        self.assertEqual(accepted.changes[0].ref, "A1")
        self.assertIn("requires a unit ref", rejected.error)

    def test_unknown_owner_cannot_create_a_new_module(self):
        response = """<response v="1" rev="R17">
  <unit owner="new_types" action="add"><![CDATA[pub struct Ray;]]></unit>
</response>"""

        parsed = StructuredTranslationProtocol().parse_response(
            response,
            self._context(),
        )

        self.assertIn("unknown owner", parsed.error)
        self.assertEqual(parsed.changes, ())

    def test_stale_revision_is_rejected(self):
        parsed = StructuredTranslationProtocol().parse_response(
            '<response v="1" rev="R16" />',
            self._context(),
        )

        self.assertIn("stale response revision", parsed.error)

    def test_sufficiently_long_revision_prefix_is_recovered(self):
        context = replace(self._context(), revision="R44136fa355b3678a")

        parsed = StructuredTranslationProtocol().parse_response(
            '<response v="1" rev="R44136fa355b3678"><unit ref="F1" action="replace"><![CDATA[pub fn raytrace() {}]]></unit></response>',
            context,
        )

        self.assertEqual(parsed.error, "")
        self.assertEqual(parsed.changes[0].ref, "F1")

    def test_missing_revision_and_attribute_order_are_tolerated(self):
        parsed = StructuredTranslationProtocol().parse_response(
            '<response><unit action="replace" ref="F1"><![CDATA[pub fn raytrace() {}]]></unit></response>',
            self._context(),
        )

        self.assertEqual(parsed.error, "")
        self.assertEqual(parsed.changes[0].ref, "F1")

    def test_missing_response_opening_token_is_recovered_when_closing_root_exists(self):
        parsed = StructuredTranslationProtocol().parse_response(
            'v="1" rev="R17">\n<unit ref="F1" action="replace"><![CDATA[pub fn raytrace() {}]]></unit>\n</response>',
            self._context(),
        )

        self.assertTrue(parsed.is_structured)
        self.assertEqual(parsed.error, "")
        self.assertEqual(parsed.changes[0].ref, "F1")

    def test_missing_response_opening_token_and_tag_terminator_are_recovered(self):
        parsed = StructuredTranslationProtocol().parse_response(
            'v="1" rev="R17"\n<unit ref="F1" action="replace"><![CDATA[pub fn raytrace() {}]]></unit>\n</response>',
            self._context(),
        )

        self.assertTrue(parsed.is_structured)
        self.assertEqual(parsed.error, "")
        self.assertEqual(parsed.changes[0].ref, "F1")

    def test_missing_both_response_root_tags_are_recovered(self):
        parsed = StructuredTranslationProtocol().parse_response(
            'v="1" rev="R17"\n<unit ref="F1" action="replace"><![CDATA[pub fn raytrace() {}]]></unit>',
            self._context(),
        )

        self.assertEqual(parsed.error, "")
        self.assertEqual(parsed.changes[0].ref, "F1")

    def test_hallucinated_cdata_closing_element_is_normalized(self):
        parsed = StructuredTranslationProtocol().parse_response(
            '<response v="1" rev="R17">'
            '<unit ref="F1" action="replace"><![CDATA[pub fn raytrace() {}]]>'
            '</CDATA></unit></response>',
            self._context(),
        )

        self.assertEqual(parsed.error, "")
        self.assertEqual(parsed.changes[0].code, "pub fn raytrace() {}")

    def test_revision_with_long_common_prefix_is_recovered(self):
        context = replace(self._context(), revision="R8ac12e743a8ed25a")
        parsed = StructuredTranslationProtocol().parse_response(
            '<response v="1" rev="R8ac12e743a8ed25rev">'
            '<unit ref="F1" action="replace"><![CDATA[pub fn raytrace() {}]]></unit>'
            '</response>',
            context,
        )

        self.assertEqual(parsed.error, "")
        self.assertEqual(parsed.changes[0].ref, "F1")

    def test_empty_module_add_slot_echo_is_ignored(self):
        context = self._context()
        context = replace(
            context,
            units=context.units + (
                StructuredUnit(
                    unit_id="A1",
                    owner="raytrace",
                    kind="module_items",
                    name="new_non_function_items",
                    allow=("add",),
                    code="",
                ),
            ),
        )

        parsed = StructuredTranslationProtocol().parse_response(
            '<response v="1" rev="R17">'
            '<unit ref="F1" action="replace"><![CDATA[pub fn raytrace() {}]]></unit>'
            '<unit ref="A1" action="add"><![CDATA[]]></unit>'
            '</response>',
            context,
        )

        self.assertEqual(parsed.error, "")
        self.assertEqual([change.ref for change in parsed.changes], ["F1"])

    def test_attempted_readonly_change_is_ignored(self):
        parsed = StructuredTranslationProtocol().parse_response(
            '<response v="1" rev="R17">'
            '<unit ref="F1" action="replace"><![CDATA[pub fn raytrace() {}]]></unit>'
            '<unit ref="R1" action="replace"><![CDATA[pub struct Vector { pub x: f64 }]]></unit>'
            '</response>',
            self._context(),
        )

        self.assertEqual(parsed.error, "")
        self.assertEqual([change.ref for change in parsed.changes], ["F1"])

    def test_unwrapped_rust_unit_body_is_escaped_and_recovered(self):
        parsed = StructuredTranslationProtocol().parse_response(
            '<response v="1" rev="R17"><unit ref="F1" action="replace">pub fn raytrace() -> bool { 1 < 2 && 3 > 2 }</unit></response>',
            self._context(),
        )

        self.assertEqual(parsed.error, "")
        self.assertEqual(
            parsed.changes[0].code,
            "pub fn raytrace() -> bool { 1 < 2 && 3 > 2 }",
        )

    def test_unwrapped_rust_reference_is_not_treated_as_named_xml_entity(self):
        parsed = StructuredTranslationProtocol().parse_response(
            '<response v="1" rev="R17"><unit ref="F1" action="replace">'
            'pub fn raytrace() { let alias = &copy; drop(alias); }'
            '</unit></response>',
            self._context(),
        )

        self.assertEqual(parsed.error, "")
        self.assertIn("let alias = &copy;", parsed.changes[0].code)

    def test_unwrapped_rust_handoff_body_is_escaped_and_recovered(self):
        parsed = StructuredTranslationProtocol().parse_response(
            'v="1" rev="R17">'
            '<handoff>Cannot replace Option<Box<ListEntry>> safely; use &T.</handoff>'
            '</response>',
            self._context(),
        )

        self.assertEqual(parsed.error, "")
        self.assertEqual(
            parsed.handoff,
            "Cannot replace Option<Box<ListEntry>> safely; use &T.",
        )

    def test_recover_rejected_unit_draft_from_unclosed_cdata(self):
        context = self._context()
        response = """<response v="1" rev="R17">
  <unit ref="F1" action="replace"><![CDATA[pub fn raytrace(input: &str) -> bool {
    input == "expected"
  }</unit>
</response>"""

        drafts = StructuredTranslationProtocol().recover_rejected_unit_drafts(
            response,
            context,
        )

        self.assertEqual(len(drafts), 1)
        self.assertEqual(drafts[0].ref, "F1")
        self.assertEqual(drafts[0].owner, "raytrace")
        self.assertEqual(drafts[0].name, "raytrace")
        self.assertIn("pub fn raytrace(input: &str)", drafts[0].code)
        self.assertTrue(drafts[0].code.rstrip().endswith("}"))

    def test_legacy_plain_rust_response_remains_available(self):
        parsed = StructuredTranslationProtocol().parse_response(
            "pub fn raytrace() {}",
            self._context(),
        )

        self.assertFalse(parsed.is_structured)
        self.assertEqual(parsed.error, "")
        self.assertEqual(parsed.legacy_response, "pub fn raytrace() {}")

    def test_strict_context_rejects_plain_rust_response(self):
        base = self._context()
        context = StructuredTranslationContext(
            mode=base.mode,
            revision=base.revision,
            writable_sources=base.writable_sources,
            known_sources=base.known_sources,
            units=base.units,
            diagnostics=base.diagnostics,
            instruction=base.instruction,
            target_unit_id=base.target_unit_id,
            allow_legacy_response=False,
        )

        parsed = StructuredTranslationProtocol().parse_response(
            "pub fn raytrace() {}",
            context,
        )

        self.assertTrue(parsed.is_structured)
        self.assertIn("must be XML", parsed.error)

    def test_handoff_is_structured_without_code_changes(self):
        parsed = StructuredTranslationProtocol().parse_response(
            '<response v="1" rev="R17"><handoff>canonical owner required</handoff></response>',
            self._context(),
        )

        self.assertEqual(parsed.error, "")
        self.assertEqual(parsed.handoff, "canonical owner required")
        self.assertEqual(parsed.changes, ())


if __name__ == "__main__":
    unittest.main()
