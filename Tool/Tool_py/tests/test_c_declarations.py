import sys
import tempfile
import unittest
import json
from pathlib import Path


TOOL_PY_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOL_PY_ROOT))
sys.path.insert(0, str(TOOL_PY_ROOT / "src"))

from pipeline.c_declarations import extract_declaration_sidecar
from data_manager import DataManager
from AST_test import content_extract


class CDeclarationSidecarTest(unittest.TestCase):
    def test_function_body_diagnostic_does_not_reject_complete_global_declarations(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "body_error.c"
            source.write_text(
                "static const int values[] = {1, 2};\n"
                "int read_value(void) { return undeclared_helper(values[0]); }\n",
                encoding="utf-8",
            )

            sidecar = extract_declaration_sidecar(
                source,
                owner="body_error",
                clang_args=("-std=c99",),
            )

            self.assertEqual(sidecar["status"], "pass")
            self.assertEqual(sidecar["declarations"][0]["code"], "static const int values[] = {1, 2};")
            self.assertTrue(sidecar["diagnostics"])
            self.assertTrue(all(not item["blocking"] for item in sidecar["diagnostics"]))

    def test_top_level_declaration_diagnostic_remains_blocking(self):
        from pipeline.c_declarations import DeclarationExtractionError

        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "broken_declaration.c"
            source.write_text(
                "static int values[ = {1, 2};\n"
                "int read_value(void) { return 0; }\n",
                encoding="utf-8",
            )

            with self.assertRaises(DeclarationExtractionError) as caught:
                extract_declaration_sidecar(source, owner="broken_declaration")

            self.assertEqual(caught.exception.code, "declaration_extraction.clang_diagnostics")
            self.assertTrue(caught.exception.details["diagnostics"])

    def test_content_extract_writes_partial_sidecar_without_invalid_declaration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_root = root / "src"
            source_root.mkdir()
            source = source_root / "broken.c"
            source.write_text(
                "static int broken[ = {1};\n"
                "static int valid = 2;\n"
                "int read_value(void) { return valid; }\n",
                encoding="utf-8",
            )
            function_inventory = root / "functions.json"
            function_inventory.write_text(
                json.dumps([{"broken": ["read_value"]}]),
                encoding="utf-8",
            )

            content_extract(
                str(function_inventory),
                str(source_root),
                str(root / "src_json"),
            )

            sidecar = json.loads((root / "decl_json/broken.json").read_text(encoding="utf-8"))
            self.assertEqual(sidecar["status"], "partial")
            codes = [item["code"] for item in sidecar["declarations"]]
            self.assertIn("static int valid = 2;", codes)
            self.assertNotIn("static int broken[ = {1};", codes)
            self.assertTrue(sidecar["blocking_diagnostics"])

    def test_content_extract_writes_function_json_and_declaration_sidecar(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_root = root / "src"
            source_root.mkdir()
            source = source_root / "sample.c"
            source.write_text(
                "typedef int Value;\n"
                "static Value values[] = {1, 2};\n"
                "int read_value(void) { return values[0]; }\n",
                encoding="utf-8",
            )
            function_inventory = root / "functions.json"
            function_inventory.write_text(
                json.dumps([{"sample": ["read_value"]}]),
                encoding="utf-8",
            )
            src_json = root / "src_json"

            content_extract(str(function_inventory), str(source_root), str(src_json))

            extracted = json.loads((src_json / "sample.json").read_text(encoding="utf-8"))
            sidecar = json.loads((root / "decl_json/sample.json").read_text(encoding="utf-8"))
            self.assertIn("read_value", extracted)
            self.assertEqual(sidecar["status"], "pass")
            self.assertIn("read_value", sidecar["function_dependencies"])
            declaration_codes = [item["code"] for item in sidecar["declarations"]]
            self.assertIn("static Value values[] = {1, 2};", declaration_codes)

    def test_large_global_is_complete_and_function_dependencies_are_precise(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "vectors.c"
            initializer = ",".join(str(index % 251) for index in range(12000))
            source.write_text(
                "typedef unsigned char byte;\n"
                f"static const byte vectors[] = {{{initializer}}};\n"
                "static const int unrelated = 7;\n"
                "int vector_value(void) { return vectors[11999]; }\n",
                encoding="utf-8",
            )

            sidecar = extract_declaration_sidecar(source, owner="vectors")

            vector_decl = next(
                declaration
                for declaration in sidecar["declarations"]
                if "vectors" in declaration["names"]
            )
            unrelated_decl = next(
                declaration
                for declaration in sidecar["declarations"]
                if "unrelated" in declaration["names"]
            )
            self.assertGreater(len(vector_decl["code"]), 35000)
            self.assertTrue(vector_decl["code"].rstrip().endswith(";"))
            self.assertNotIn("truncated", vector_decl["code"])
            dependencies = sidecar["function_dependencies"]["vector_value"]
            self.assertIn(vector_decl["id"], dependencies)
            self.assertNotIn(unrelated_decl["id"], dependencies)

    def test_one_c_declaration_item_is_not_split_between_multiple_declarators(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "grouped.c"
            source.write_text(
                "int first = 1, second = 2;\n"
                "int read_second(void) { return second; }\n",
                encoding="utf-8",
            )

            sidecar = extract_declaration_sidecar(source, owner="grouped")

            self.assertEqual(len(sidecar["declarations"]), 1)
            declaration = sidecar["declarations"][0]
            self.assertEqual(declaration["names"], ["first", "second"])
            self.assertEqual(declaration["code"], "int first = 1, second = 2;")
            self.assertEqual(
                sidecar["function_dependencies"]["read_second"],
                [declaration["id"]],
            )

    def test_data_manager_returns_transitive_declaration_closure_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_json = root / "src_json"
            decl_json = root / "decl_json"
            src_json.mkdir()
            decl_json.mkdir()
            (src_json / "sample.json").write_text(
                json.dumps({"read_value": "int read_value(void) { return values[0]; }", "extra": "legacy"}),
                encoding="utf-8",
            )
            (decl_json / "sample.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "status": "pass",
                        "owner": "sample",
                        "translation_unit": str(root / "sample.c"),
                        "declarations": [
                            {"id": "sample::type", "owner": "sample", "names": ["Value"], "code": "typedef int Value;", "dependencies": []},
                            {"id": "sample::values", "owner": "sample", "names": ["values"], "code": "static Value values[] = {1};", "dependencies": ["sample::type"]},
                            {"id": "sample::unused", "owner": "sample", "names": ["unused"], "code": "static int unused;", "dependencies": []},
                        ],
                        "function_dependencies": {"read_value": ["sample::values"]},
                    }
                ),
                encoding="utf-8",
            )
            manager = DataManager(
                [str(src_json / "sample.json")],
                include_dict={"sample": []},
                all_pointer_funcs=[],
                include_dict_without_fn_pointer={"sample": []},
                has_test=False,
            )
            manager.get_include_indices("sample")

            declarations = manager.get_related_c_declarations(["read_value"], preferred_source="sample")

            self.assertEqual([item["id"] for item in declarations], ["sample::type", "sample::values"])
            self.assertNotIn("sample::unused", {item["id"] for item in declarations})

    def test_forward_decl_dependency_closure_includes_complete_tag_definition(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "node.c"
            source.write_text(
                "typedef struct Node Node;\n"
                "struct Node { int value; Node *next; };\n"
                "static Node *head;\n"
                "int read_value(void) { return head ? head->value : 0; }\n",
                encoding="utf-8",
            )
            src_json = root / "src_json"
            decl_json = root / "decl_json"
            src_json.mkdir()
            decl_json.mkdir()
            (src_json / "node.json").write_text(
                json.dumps(
                    {
                        "read_value": (
                            "int read_value(void) { return head ? head->value : 0; }"
                        ),
                        "extra": "",
                    }
                ),
                encoding="utf-8",
            )
            sidecar = extract_declaration_sidecar(source, owner="node")
            (decl_json / "node.json").write_text(
                json.dumps(sidecar),
                encoding="utf-8",
            )
            manager = DataManager(
                [str(src_json / "node.json")],
                include_dict={"node": []},
                all_pointer_funcs=[],
                include_dict_without_fn_pointer={"node": []},
                has_test=False,
            )
            manager.get_include_indices("node")

            declarations = manager.get_related_c_declarations(
                ["read_value"],
                preferred_source="node",
            )

            codes = [item["code"] for item in declarations]
            self.assertIn("typedef struct Node Node;", codes)
            self.assertIn("struct Node { int value; Node *next; };", codes)
            self.assertIn("static Node *head;", codes)


if __name__ == "__main__":
    unittest.main()
