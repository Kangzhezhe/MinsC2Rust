import json
import sys
import tempfile
import unittest
from pathlib import Path


TOOL_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = TOOL_ROOT / "src"
sys.path.insert(0, str(TOOL_ROOT))
sys.path.insert(0, str(SRC_ROOT))

import clang_callgraph
from data_manager import DataManager
from merge_c_h import _build_source_id_map
from pipeline.function_identity import (
    canonical_rust_identifier,
    function_ref_name,
    function_ref_owner,
    make_function_ref,
    parse_function_ref,
    rust_identifier_spelling,
    rust_identifiers_equal,
)


class FunctionIdentityTest(unittest.TestCase):
    def tearDown(self):
        clang_callgraph._clear_callgraph_state()
        clang_callgraph.SOURCE_ID_BY_PATH.clear()

    def test_function_ref_round_trips_owner_and_name(self):
        encoded = make_function_ref("src/lib one", "helper")

        self.assertEqual(function_ref_owner(encoded), "src/lib one")
        self.assertEqual(function_ref_name(encoded), "helper")
        self.assertEqual(parse_function_ref(encoded).encode(), encoded)

    def test_rust_raw_identifier_preserves_source_function_identity(self):
        self.assertEqual(rust_identifier_spelling("match"), "r#match")
        self.assertEqual(canonical_rust_identifier("r#match"), "match")
        self.assertTrue(rust_identifiers_equal("match", "r#match"))
        self.assertEqual(rust_identifier_spelling("helper"), "helper")

    def test_data_manager_rejects_ambiguous_bare_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = root / "first.json"
            second = root / "second.json"
            first.write_text(
                json.dumps({"helper": "first helper", "extra": ""}),
                encoding="utf-8",
            )
            second.write_text(
                json.dumps({"helper": "second helper", "extra": ""}),
                encoding="utf-8",
            )
            manager = DataManager(
                [str(first), str(second)],
                include_dict={"first": ["second"], "second": []},
                all_pointer_funcs=set(),
                include_dict_without_fn_pointer={},
            )
            manager.get_include_indices("first")

            self.assertEqual(manager.get_content("helper"), ("", "", -1))
            self.assertEqual(manager.get_source_name_by_func_name("helper"), "")

            first_ref = make_function_ref("first", "helper")
            second_ref = make_function_ref("second", "helper")
            self.assertEqual(manager.get_content(first_ref)[0], "first helper")
            self.assertEqual(manager.get_content(second_ref)[0], "second helper")
            self.assertEqual(manager.get_source_name_by_func_name(second_ref), "second")

            manager.include_files_indices = [0]
            self.assertEqual(manager.get_content(second_ref), ("", "", -1))
            self.assertEqual(manager.get_source_name_by_func_name(second_ref), "")

    def test_duplicate_source_basenames_receive_distinct_stable_ids(self):
        commands = [
            {"file": "/project/left/util.c"},
            {"file": "/project/right/util.c"},
            {"file": "/project/main.c"},
        ]

        first = _build_source_id_map(commands)
        second = _build_source_id_map(list(reversed(commands)))

        self.assertNotEqual(first["/project/left/util.c"], first["/project/right/util.c"])
        self.assertEqual(first["/project/left/util.c"], second["/project/left/util.c"])
        self.assertEqual(first["/project/right/util.c"], second["/project/right/util.c"])
        self.assertEqual(first["/project/main.c"], "main")
        repeated = _build_source_id_map(
            [{"file": "/project/main.c"}, {"file": "/project/main.c"}]
        )
        self.assertEqual(repeated["/project/main.c"], "main")

    def test_callgraph_keeps_same_named_static_functions_separate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            left = root / "left" / "util.c"
            right = root / "right" / "util.c"
            left.parent.mkdir()
            right.parent.mkdir()
            left.write_text(
                "static int helper(void) { return 1; }\n"
                "int alpha(void) { return helper(); }\n",
                encoding="utf-8",
            )
            right.write_text(
                "static int helper(void) { return 2; }\n"
                "int beta(void) { return helper(); }\n",
                encoding="utf-8",
            )

            source_ids = _build_source_id_map(
                [{"file": str(left)}, {"file": str(right)}]
            )
            clang_callgraph.SOURCE_ID_BY_PATH.update(source_ids)
            for path in (left, right):
                translation_unit = clang_callgraph.Index.create().parse(str(path), ["-std=c11"])
                clang_callgraph.show_info(
                    translation_unit.cursor,
                    [],
                    [],
                    translation_unit_path=str(path),
                )
            clang_callgraph.canonicalize_callgraph_edges()
            qualified = clang_callgraph.qualify_signature_graph(clang_callgraph.CALLGRAPH)

            left_helper = make_function_ref(source_ids[str(left)], "helper")
            right_helper = make_function_ref(source_ids[str(right)], "helper")
            alpha = make_function_ref(source_ids[str(left)], "alpha")
            beta = make_function_ref(source_ids[str(right)], "beta")

            self.assertNotEqual(left_helper, right_helper)
            self.assertEqual(qualified[alpha], [left_helper])
            self.assertEqual(qualified[beta], [right_helper])

    def test_clang_usr_links_cross_unit_declaration_to_definition(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            caller_file = root / "caller.c"
            provider_file = root / "provider.c"
            caller_file.write_text(
                "int shared(void);\nint caller(void) { return shared(); }\n",
                encoding="utf-8",
            )
            provider_file.write_text(
                "int shared(void) { return 7; }\n",
                encoding="utf-8",
            )
            source_ids = _build_source_id_map(
                [{"file": str(caller_file)}, {"file": str(provider_file)}]
            )
            clang_callgraph.SOURCE_ID_BY_PATH.update(source_ids)
            for path in (caller_file, provider_file):
                translation_unit = clang_callgraph.Index.create().parse(str(path), ["-std=c11"])
                clang_callgraph.show_info(
                    translation_unit.cursor,
                    [],
                    [],
                    translation_unit_path=str(path),
                )
            clang_callgraph.canonicalize_callgraph_edges()
            qualified = clang_callgraph.qualify_signature_graph(clang_callgraph.CALLGRAPH)

            caller_ref = make_function_ref(source_ids[str(caller_file)], "caller")
            shared_ref = make_function_ref(source_ids[str(provider_file)], "shared")
            self.assertEqual(qualified[caller_ref], [shared_ref])

    def test_ambiguous_entity_resolution_never_selects_first_definition(self):
        declaration = "/project/include/common.h::helper()"
        left_definition = "/project/left/util.c::helper()"
        right_definition = "/project/right/util.c::helper()"
        entity = "usr:helper"
        clang_callgraph.SIGNATURE_ENTITY_KEYS[declaration].add(entity)
        clang_callgraph.ENTITY_DEFINITIONS[entity].update(
            {left_definition, right_definition}
        )
        clang_callgraph.DEFINED_SIGNATURES.update(
            {left_definition, right_definition}
        )

        self.assertEqual(
            clang_callgraph._resolve_to_definition_signature(declaration),
            declaration,
        )

    def test_coverage_does_not_leak_between_same_named_functions(self):
        test_path = "/project/tests/test_main.c"
        left_path = "/project/left/util.c"
        right_path = "/project/right/util.c"
        clang_callgraph.SOURCE_ID_BY_PATH.update(
            {
                test_path: "testmod",
                left_path: "left_util",
                right_path: "right_util",
            }
        )
        test_signature = f"{test_path}::test_main()"
        left_signature = f"{left_path}::helper()"
        right_signature = f"{right_path}::helper()"
        clang_callgraph.FULLNAMES["test_main"].add(test_signature)
        clang_callgraph.FULLNAMES["helper"].update(
            {left_signature, right_signature}
        )
        clang_callgraph.CALLGRAPH[test_signature] = [left_signature]
        clang_callgraph.CALLGRAPH[left_signature] = []
        clang_callgraph.CALLGRAPH[right_signature] = []

        depths, _, _, _ = clang_callgraph.process_test_and_uncovered_functions(
            {"testmod": ["test_main"]},
            {"left_util": ["helper"], "right_util": ["helper"]},
            {
                "testmod": ["left_util"],
                "left_util": [],
                "right_util": [],
            },
            [],
        )

        self.assertNotIn("test-uncovered_left_util", depths)
        self.assertIn("test-uncovered_right_util", depths)
        self.assertIn(
            make_function_ref("right_util", "helper"),
            depths["test-uncovered_right_util"],
        )

    def test_module_dependency_uses_exact_callee_owner(self):
        caller_path = "/project/caller.c"
        left_path = "/project/left/util.c"
        right_path = "/project/right/util.c"
        clang_callgraph.SOURCE_ID_BY_PATH.update(
            {
                caller_path: "caller",
                left_path: "left_util",
                right_path: "right_util",
            }
        )
        clang_callgraph.CALLGRAPH[f"{caller_path}::run()"] = [
            f"{right_path}::helper()"
        ]

        dependencies = clang_callgraph.build_module_dependencies_from_callgraph(
            {"caller": [], "left_util": [], "right_util": []}
        )

        self.assertEqual(dependencies["caller"], ["right_util"])


if __name__ == "__main__":
    unittest.main()
