import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


TOOL_PY_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOL_PY_ROOT))

from merge_c_h import process_compile_commands, process_files


class MergeCompileCommandsTest(unittest.TestCase):
    def test_process_compile_commands_relocates_contest_master_paths(self):
        repo_root = TOOL_PY_ROOT.parents[1]
        current_file = repo_root / "benchmarks/contest/intermediary/translate_calculator/src/main.c"
        if not current_file.exists():
            self.skipTest(f"contest benchmark not available: {current_file}")
        stale_dir = repo_root / "benchmarks/contest-master/intermediary/translate_calculator/src"

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "compile_commands.json"
            path.write_text(
                json.dumps(
                    [
                        {
                            "directory": str(stale_dir),
                            "arguments": ["/usr/bin/gcc", "main.c", "-o", "calc"],
                            "file": "main.c",
                        }
                    ]
                ),
                encoding="utf-8",
            )

            commands = process_compile_commands(str(path), write_back=False)

            self.assertEqual(commands[0]["directory"], str(current_file.parent))
            self.assertEqual(commands[0]["file"], str(current_file))
            self.assertNotIn("contest-master", commands[0]["directory"])
            self.assertNotIn("contest-master", commands[0]["file"])

    def test_process_files_discovers_only_project_owned_standalone_headers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            source_dir = project / "src"
            project_include = project / "include"
            system_include = root / "system-include"
            output_dir = root / "output"
            source_dir.mkdir(parents=True)
            project_include.mkdir()
            system_include.mkdir()
            source = source_dir / "main.c"
            source.write_text("int main(void) { return 0; }\n", encoding="utf-8")
            (project_include / "owned.h").write_text(
                "int owned(void);\n",
                encoding="utf-8",
            )
            (system_include / "external.h").write_text(
                "int external(void);\n",
                encoding="utf-8",
            )
            compile_commands = root / "compile_commands.json"
            compile_commands.write_text(
                json.dumps(
                    [
                        {
                            "directory": str(project),
                            "arguments": [
                                "cc",
                                f"-I{project_include}",
                                f"-I{system_include}",
                                "-c",
                                str(source),
                            ],
                            "file": str(source),
                        }
                    ]
                ),
                encoding="utf-8",
            )

            with mock.patch("merge_c_h.merge_files", return_value=[]):
                include_dict, all_file_paths = process_files(
                    str(compile_commands),
                    str(output_dir),
                    source_root=str(project),
                )

            self.assertIn("owned", include_dict)
            self.assertNotIn("external", include_dict)
            self.assertIn(str(output_dir / "src" / "owned.c"), all_file_paths)
            self.assertNotIn(str(output_dir / "src" / "external.c"), all_file_paths)

    def test_process_files_treats_selected_translation_unit_directories_as_owned(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            source_dir = project / "src"
            test_dir = project / "test"
            output_dir = root / "output"
            source_dir.mkdir(parents=True)
            test_dir.mkdir()
            source = source_dir / "main.c"
            test_source = test_dir / "test-main.c"
            source.write_text("int main(void) { return 0; }\n", encoding="utf-8")
            test_source.write_text("int test_main(void) { return 0; }\n", encoding="utf-8")
            (test_dir / "test-support.h").write_text(
                "int test_support(void);\n",
                encoding="utf-8",
            )
            compile_commands = root / "compile_commands.json"
            compile_commands.write_text(
                json.dumps(
                    [
                        {
                            "directory": str(project),
                            "arguments": ["cc", "-c", str(source)],
                            "file": str(source),
                        },
                        {
                            "directory": str(project),
                            "arguments": ["cc", f"-I{test_dir}", "-c", str(test_source)],
                            "file": str(test_source),
                        },
                    ]
                ),
                encoding="utf-8",
            )

            with mock.patch("merge_c_h.merge_files", return_value=[]):
                include_dict, all_file_paths = process_files(
                    str(compile_commands),
                    str(output_dir),
                    source_root=str(source_dir),
                )

            self.assertIn("test-support", include_dict)
            self.assertIn(
                str(output_dir / "test" / "test-support.c"),
                all_file_paths,
            )


if __name__ == "__main__":
    unittest.main()
