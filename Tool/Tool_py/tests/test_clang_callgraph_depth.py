import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


TOOL_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOL_ROOT))

import clang_callgraph


class ClangCallgraphDepthTest(unittest.TestCase):
    def test_source_enumeration_ignores_excluded_names_above_source_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            source_root = Path(tmp) / "Output" / "run" / "translation-input" / "test_case"
            source_dir = source_root / "src"
            source_dir.mkdir(parents=True)
            source = source_dir / "lib.c"
            source.write_text("int answer(void) { return 42; }\n", encoding="utf-8")
            generated_dir = source_root / "build"
            generated_dir.mkdir()
            generated = generated_dir / "generated.c"
            generated.write_text("int generated(void) { return 0; }\n", encoding="utf-8")

            paths = clang_callgraph.get_c_filepaths(str(source_root))

            self.assertIn(str(source), paths)
            self.assertNotIn(str(generated), paths)

    def test_structured_compile_arguments_preserve_separate_option_values(self):
        entry = {
            "file": "/project/main.c",
            "arguments": [
                "/usr/bin/cc",
                "-std=gnu99",
                "-D",
                "FEATURE=1",
                "-I",
                "/project/include",
                "-isystem",
                "/sdk/include",
                "-c",
                "/project/main.c",
                "-o",
                "main.o",
            ],
        }

        args = clang_callgraph.extract_clang_parse_arguments(entry)

        self.assertEqual(
            args,
            [
                "-std=gnu99",
                "-D",
                "FEATURE=1",
                "-I",
                "/project/include",
                "-isystem",
                "/sdk/include",
            ],
        )

    def setUp(self):
        clang_callgraph.CALLGRAPH.clear()

    def tearDown(self):
        clang_callgraph.CALLGRAPH.clear()

    def test_get_func_depth_does_not_silently_truncate_deep_call_chain(self):
        for index in range(20):
            clang_callgraph.CALLGRAPH[f"f{index}()"] = [f"f{index + 1}()"]
        clang_callgraph.CALLGRAPH["f20()"] = []

        funcs_depth = {"f0()": 0}

        clang_callgraph.get_func_depth("f0()", [], funcs_depth=funcs_depth)

        self.assertIn("f20()", funcs_depth)
        self.assertEqual(funcs_depth["f20()"], 20)

    def test_clang_callgraph_reads_supplied_processed_json_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            processed_dir = Path(tmp)
            (processed_dir / "new_test_processed.json").write_text(
                json.dumps([{"test-local": ["test_main"]}]),
                encoding="utf-8",
            )
            (processed_dir / "new_src_processed.json").write_text(
                json.dumps([{"src-local": ["helper"]}]),
                encoding="utf-8",
            )

            captured = {}

            def fake_process(data, data_src, include_dirs, all_file_paths):
                captured["data"] = data
                captured["data_src"] = data_src
                return {}, {}, set(), include_dirs

            with patch.object(clang_callgraph, "load_config_file"), patch.object(
                clang_callgraph, "analyze_source_files"
            ), patch.object(clang_callgraph, "canonicalize_callgraph_edges"), patch.object(
                clang_callgraph,
                "process_test_and_uncovered_functions",
                side_effect=fake_process,
            ), patch.object(
                clang_callgraph,
                "build_module_dependencies_from_callgraph",
                side_effect=lambda include_dirs: include_dirs,
            ):
                clang_callgraph.clang_callgraph(
                    "compile_commands.json",
                    include_dirs={},
                    all_file_paths=[],
                    has_test=True,
                    processed_json_dir=str(processed_dir),
                )

            self.assertEqual(captured["data"], {"test-local": ["test_main"]})
            self.assertEqual(captured["data_src"], {"src-local": ["helper"]})


if __name__ == "__main__":
    unittest.main()
