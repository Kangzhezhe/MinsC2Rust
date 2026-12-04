import json
import sys
import tempfile
import unittest
from pathlib import Path


TOOL_PY_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOL_PY_ROOT))

from preflight import discover_config_paths, run_preflight


class PreflightTest(unittest.TestCase):
    def test_run_preflight_writes_pass_report_for_standard_benchmark_layout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = self._write_project(
                root,
                compile_entries=[
                    {
                        "directory": str(root),
                        "command": "cc -Ibenchmarks/demo/src -c benchmarks/demo/src/demo.c",
                        "file": str(root / "benchmarks/demo/src/demo.c"),
                    },
                    {
                        "directory": str(root),
                        "command": "cc -Ibenchmarks/demo/test -c benchmarks/demo/test/test-demo.c",
                        "file": str(root / "benchmarks/demo/test/test-demo.c"),
                    },
                ],
            )

            report = run_preflight(
                config_path,
                repo_root=root,
                command_resolver=lambda name: f"/usr/bin/{name}",
                module_checker=lambda name: True,
            )

            self.assertEqual(report["status"], "pass")
            self.assertEqual(report["counts"]["source_c_files"], 1)
            self.assertEqual(report["counts"]["test_c_files"], 1)
            self.assertEqual(report["test_discovery"]["test_function_count"], 1)
            report_json = root / "Output/demo/Output/preflight_report.json"
            report_md = root / "Output/demo/Output/preflight_report.md"
            self.assertTrue(report_json.exists())
            self.assertTrue(report_md.exists())
            self.assertEqual(json.loads(report_json.read_text(encoding="utf-8"))["status"], "pass")

    def test_optional_yaml_and_graphviz_modules_are_not_reported_as_warnings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = self._write_project(
                root,
                compile_entries=[
                    {
                        "directory": str(root),
                        "command": "cc -c benchmarks/demo/src/demo.c",
                        "file": str(root / "benchmarks/demo/src/demo.c"),
                    },
                    {
                        "directory": str(root),
                        "command": "cc -c benchmarks/demo/test/test-demo.c",
                        "file": str(root / "benchmarks/demo/test/test-demo.c"),
                    },
                ],
            )

            report = run_preflight(
                config_path,
                repo_root=root,
                command_resolver=lambda name: f"/usr/bin/{name}",
                module_checker=lambda name: name not in {"yaml", "graphviz"},
            )

            check_ids = {check["id"] for check in report["checks"]}
            self.assertNotIn("toolchain.python_module.yaml", check_ids)
            self.assertNotIn("toolchain.python_module.graphviz", check_ids)

    def test_supported_c_feature_signals_are_informational_not_warnings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = self._write_project(
                root,
                compile_entries=[
                    {
                        "directory": str(root),
                        "command": "cc -DDEMO_FEATURE -c benchmarks/demo/src/demo.c",
                        "file": str(root / "benchmarks/demo/src/demo.c"),
                    },
                    {
                        "directory": str(root),
                        "command": "cc -c benchmarks/demo/test/test-demo.c",
                        "file": str(root / "benchmarks/demo/test/test-demo.c"),
                    },
                ],
            )
            (root / "benchmarks/demo/src/demo.c").write_text(
                """
#define DEMO_MAX(a, b) ((a) > (b) ? (a) : (b))
#ifdef DEMO_FEATURE
int demo_add(int a, int b) { return DEMO_MAX(a, b); }
#else
int demo_add(int a, int b) { return a + b; }
#endif
""".lstrip(),
                encoding="utf-8",
            )

            report = run_preflight(
                config_path,
                repo_root=root,
                command_resolver=lambda name: f"/usr/bin/{name}",
                module_checker=lambda name: True,
            )

            self.assertEqual(report["status"], "pass")
            failing_warning_ids = {
                check["id"]
                for check in report["checks"]
                if check["status"] == "fail" and check["severity"] == "warning"
            }
            self.assertFalse(any(check_id.startswith("features.") for check_id in failing_warning_ids))
            self.assertGreater(report["complex_features"]["conditional_compilation"]["count"], 0)
            self.assertGreater(report["complex_features"]["function_like_macro"]["count"], 0)

    def test_run_preflight_fails_when_compile_commands_is_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = self._write_project(root, compile_entries=None)

            report = run_preflight(
                config_path,
                repo_root=root,
                command_resolver=lambda name: f"/usr/bin/{name}",
                module_checker=lambda name: True,
            )

            self.assertEqual(report["status"], "fail")
            failing_ids = {check["id"] for check in report["checks"] if check["status"] == "fail"}
            self.assertIn("compile_commands.exists", failing_ids)

    def test_run_preflight_normalizes_app_paths_against_repo_root_for_coverage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = self._write_project(
                root,
                compile_entries=[
                    {
                        "directory": "/app",
                        "command": "cc -I/app/benchmarks/demo/src -c /app/benchmarks/demo/src/demo.c",
                        "file": "/app/benchmarks/demo/src/demo.c",
                    },
                    {
                        "directory": "/app",
                        "command": "cc -I/app/benchmarks/demo/test -c /app/benchmarks/demo/test/test-demo.c",
                        "file": "/app/benchmarks/demo/test/test-demo.c",
                    },
                ],
            )

            report = run_preflight(
                config_path,
                repo_root=root,
                command_resolver=lambda name: f"/usr/bin/{name}",
                module_checker=lambda name: True,
            )

            coverage = report["compile_commands"]["coverage"]
            self.assertEqual(coverage["missing_source_files"], [])
            self.assertEqual(coverage["covered_source_files"], ["benchmarks/demo/src/demo.c"])
            self.assertEqual(report["compile_commands"]["missing_entry_files"], [])
            self.assertEqual(report["compile_commands"]["foreign_entry_files"], [])

    def test_run_preflight_reports_stale_absolute_compile_command_roots(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = self._write_project(
                root,
                compile_entries=[
                    {
                        "directory": "/old/worktree/benchmarks/demo",
                        "command": "cc -c /old/worktree/benchmarks/demo/src/demo.c",
                        "file": "/old/worktree/benchmarks/demo/src/demo.c",
                    }
                ],
            )

            report = run_preflight(
                config_path,
                repo_root=root,
                command_resolver=lambda name: f"/usr/bin/{name}",
                module_checker=lambda name: True,
            )

            self.assertEqual(report["status"], "fail")
            failing_ids = {check["id"] for check in report["checks"] if check["status"] == "fail"}
            self.assertIn("compile_commands.entry_files_exist", failing_ids)
            self.assertIn("compile_commands.entry_files_under_repo", failing_ids)
            self.assertEqual(
                report["compile_commands"]["missing_entry_files"],
                ["/old/worktree/benchmarks/demo/src/demo.c"],
            )
            self.assertEqual(
                report["compile_commands"]["foreign_entry_files"],
                ["/old/worktree/benchmarks/demo/src/demo.c"],
            )

    def test_run_preflight_relocates_contest_master_compile_commands_to_contest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_dir = root / "benchmarks/contest/intermediary/demo/src"
            test_dir = root / "benchmarks/demo/test"
            build_dir = root / "benchmarks/demo/build"
            config_dir = root / "configs"
            src_dir.mkdir(parents=True)
            test_dir.mkdir(parents=True)
            build_dir.mkdir(parents=True)
            config_dir.mkdir()
            (root / "Tool/func_result").mkdir(parents=True)
            (root / ".cc-mini.toml").write_text("[model]\n", encoding="utf-8")
            (src_dir / "demo.c").write_text("int main(void) { return 0; }\n", encoding="utf-8")
            (test_dir / "test-demo.c").write_text("void test_demo(void) {}\n", encoding="utf-8")
            stale_dir = root / "benchmarks/contest-master/intermediary/demo/src"
            (build_dir / "compile_commands.json").write_text(
                json.dumps(
                    [
                        {
                            "directory": str(stale_dir),
                            "arguments": ["/usr/bin/gcc", "demo.c", "-o", "demo"],
                            "file": "demo.c",
                        },
                        {
                            "directory": str(root),
                            "command": "cc -c benchmarks/demo/test/test-demo.c",
                            "file": str(test_dir / "test-demo.c"),
                        },
                    ]
                ),
                encoding="utf-8",
            )
            config_path = config_dir / "demo.ini"
            config_path.write_text(
                """
[Paths]
func_result_dir = ../Tool/func_result
src_dir = ../benchmarks/contest/intermediary/demo/src
test_dir = ../benchmarks/demo/test
tmp_dir = ../Output/demo/tmp
output_dir = ../Output/demo/Output
output_project_name = test_project
compile_commands_path = ../benchmarks/demo/build/compile_commands.json

[Settings]
model = openai
enable_english_prompt = false
enable_multi_models = false

[LLM_API_Keys]
openai_url = https://example.test/v1
openai_api_key = test-key
openai_model = test-model

[ExcludeFiles]
files =

[Params]
max_retries = 1
""".lstrip(),
                encoding="utf-8",
            )

            report = run_preflight(
                config_path,
                repo_root=root,
                command_resolver=lambda name: f"/usr/bin/{name}",
                module_checker=lambda name: True,
            )

            self.assertEqual(report["status"], "pass")
            self.assertEqual(report["compile_commands"]["missing_entry_files"], [])
            self.assertEqual(report["compile_commands"]["foreign_entry_files"], [])
            self.assertEqual(
                report["compile_commands"]["coverage"]["covered_source_files"],
                ["benchmarks/contest/intermediary/demo/src/demo.c"],
            )

    def test_empty_src_dir_uses_compile_commands_fallback_as_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = self._write_project(
                root,
                src_dir_config="",
                compile_entries=[
                    {
                        "directory": str(root),
                        "command": "cc -c benchmarks/demo/src/demo.c",
                        "file": str(root / "benchmarks/demo/src/demo.c"),
                    },
                    {
                        "directory": str(root),
                        "command": "cc -c benchmarks/demo/test/test-demo.c",
                        "file": str(root / "benchmarks/demo/test/test-demo.c"),
                    },
                ],
            )

            report = run_preflight(
                config_path,
                repo_root=root,
                command_resolver=lambda name: f"/usr/bin/{name}",
                module_checker=lambda name: True,
            )

            self.assertEqual(report["status"], "warn")
            failing_fatal_ids = {
                check["id"]
                for check in report["checks"]
                if check["status"] == "fail" and check["severity"] == "fatal"
            }
            failing_warning_ids = {
                check["id"]
                for check in report["checks"]
                if check["status"] == "fail" and check["severity"] == "warning"
            }
            self.assertNotIn("paths.src_dir.configured", failing_fatal_ids)
            self.assertNotIn("paths.src_dir.exists", failing_fatal_ids)
            self.assertNotIn("sources.c_files.present", failing_fatal_ids)
            self.assertIn("paths.src_dir.compile_commands_fallback", failing_warning_ids)

    def test_empty_src_dir_with_invalid_compile_commands_is_fatal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = self._write_project(root, src_dir_config="", compile_entries=None)

            report = run_preflight(
                config_path,
                repo_root=root,
                command_resolver=lambda name: f"/usr/bin/{name}",
                module_checker=lambda name: True,
            )

            self.assertEqual(report["status"], "fail")
            failing_fatal_ids = {
                check["id"]
                for check in report["checks"]
                if check["status"] == "fail" and check["severity"] == "fatal"
            }
            self.assertIn("compile_commands.exists", failing_fatal_ids)
            self.assertNotIn("paths.src_dir.configured", failing_fatal_ids)

    def test_non_empty_missing_src_dir_is_fatal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = self._write_project(
                root,
                src_dir_config="../benchmarks/demo/missing-src",
                compile_entries=[
                    {
                        "directory": str(root),
                        "command": "cc -c benchmarks/demo/src/demo.c",
                        "file": str(root / "benchmarks/demo/src/demo.c"),
                    }
                ],
            )

            report = run_preflight(
                config_path,
                repo_root=root,
                command_resolver=lambda name: f"/usr/bin/{name}",
                module_checker=lambda name: True,
            )

            self.assertEqual(report["status"], "fail")
            failing_fatal_ids = {
                check["id"]
                for check in report["checks"]
                if check["status"] == "fail" and check["severity"] == "fatal"
            }
            self.assertIn("paths.src_dir.exists", failing_fatal_ids)

    def test_source_coverage_uses_resolved_compile_target_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_dir = root / "benchmarks/demo/src"
            config_path = self._write_project(
                root,
                compile_entries=[
                    {
                        "directory": str(root),
                        "command": "cc -c benchmarks/demo/src/demo.c",
                        "file": str(root / "benchmarks/demo/src/demo.c"),
                    },
                    {
                        "directory": str(root),
                        "command": "cc -c benchmarks/demo/test/test-demo.c",
                        "file": str(root / "benchmarks/demo/test/test-demo.c"),
                    },
                ],
            )
            (src_dir / "extra.c").write_text("int extra(void) { return 1; }\n", encoding="utf-8")

            report = run_preflight(
                config_path,
                repo_root=root,
                command_resolver=lambda name: f"/usr/bin/{name}",
                module_checker=lambda name: True,
            )

            self.assertEqual(report["status"], "pass")
            failing_fatal_ids = {
                check["id"]
                for check in report["checks"]
                if check["status"] == "fail" and check["severity"] == "fatal"
            }
            failing_warning_ids = {
                check["id"]
                for check in report["checks"]
                if check["status"] == "fail" and check["severity"] == "warning"
            }
            self.assertNotIn("compile_commands.source_coverage", failing_fatal_ids)
            self.assertNotIn("compile_commands.source_coverage", failing_warning_ids)
            self.assertEqual(report["compile_commands"]["coverage"]["missing_source_files"], [])
            self.assertEqual(report["counts"]["source_c_files"], 1)

    def test_executable_project_accepts_empty_test_dir_with_unique_main(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = self._write_executable_project(
                root,
                {
                    "main.c": "int main(void) { return 0; }\n",
                    "helper.c": "int helper(void) { return 1; }\n",
                },
            )

            report = run_preflight(
                config_path,
                repo_root=root,
                command_resolver=lambda name: f"/usr/bin/{name}",
                module_checker=lambda name: True,
            )

            self.assertEqual(report["status"], "pass")
            self.assertEqual(report["project"]["kind"], "executable")
            failed_ids = {check["id"] for check in report["checks"] if check["status"] == "fail"}
            self.assertNotIn("tests.test_dir.configured", failed_ids)
            self.assertNotIn("executable.main.unique", failed_ids)

    def test_executable_project_reports_multiple_main_as_fatal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = self._write_executable_project(
                root,
                {
                    "main.c": "int main(void) { return 0; }\n",
                    "other.c": "int main(int argc, char **argv) { return argc > 0; }\n",
                },
            )

            report = run_preflight(
                config_path,
                repo_root=root,
                command_resolver=lambda name: f"/usr/bin/{name}",
                module_checker=lambda name: True,
            )

            self.assertEqual(report["status"], "fail")
            failing_fatal_ids = {
                check["id"]
                for check in report["checks"]
                if check["status"] == "fail" and check["severity"] == "fatal"
            }
            self.assertIn("executable.main.unique", failing_fatal_ids)

    def test_executable_project_ignores_main_in_inactive_test_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = self._write_executable_project(
                root,
                {
                    "app.c": "int main(void) { return 0; }\n",
                    "getopt.c": "#ifdef TEST\nint main(void) { return 0; }\n#endif\n",
                },
            )

            report = run_preflight(
                config_path,
                repo_root=root,
                command_resolver=lambda name: f"/usr/bin/{name}",
                module_checker=lambda name: True,
            )

            self.assertEqual(report["status"], "pass")
            self.assertEqual(report["test_discovery"]["main_function_count"], 1)
            self.assertEqual(report["test_discovery"]["main_files"], ["app.c"])

    def test_executable_project_ignores_excluded_second_main(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = self._write_executable_project(
                root,
                {
                    "interpreter.c": "int main(int argc, char **argv) { return argc > 0; }\n",
                    "tests.c": "int main(int argc, char **argv) { return 0; }\n",
                },
                excluded_files="tests",
            )

            report = run_preflight(
                config_path,
                repo_root=root,
                command_resolver=lambda name: f"/usr/bin/{name}",
                module_checker=lambda name: True,
            )

            self.assertEqual(report["status"], "pass")
            self.assertEqual(report["test_discovery"]["main_function_count"], 1)
            self.assertEqual(report["test_discovery"]["main_files"], ["interpreter.c"])

    def test_executable_project_detects_main_with_calling_convention_macro(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = self._write_executable_project(
                root,
                {
                    "test.c": "#define CJSON_CDECL __cdecl\nint CJSON_CDECL main(void) { return 0; }\n",
                },
            )

            report = run_preflight(
                config_path,
                repo_root=root,
                command_resolver=lambda name: f"/usr/bin/{name}",
                module_checker=lambda name: True,
            )

            self.assertEqual(report["status"], "pass")
            self.assertEqual(report["test_discovery"]["main_function_count"], 1)
            self.assertEqual(report["test_discovery"]["main_files"], ["test.c"])

    def test_executable_project_reports_missing_main_as_fatal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = self._write_executable_project(
                root,
                {
                    "helper.c": "int helper(void) { return 1; }\n",
                },
            )

            report = run_preflight(
                config_path,
                repo_root=root,
                command_resolver=lambda name: f"/usr/bin/{name}",
                module_checker=lambda name: True,
            )

            self.assertEqual(report["status"], "fail")
            failing_fatal_ids = {
                check["id"]
                for check in report["checks"]
                if check["status"] == "fail" and check["severity"] == "fatal"
            }
            self.assertIn("executable.main.present", failing_fatal_ids)

    def test_discover_config_paths_excludes_examples_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            configs = root / "configs"
            (configs / "exp").mkdir(parents=True)
            (configs / "config.ini").write_text("[Paths]\n", encoding="utf-8")
            (configs / "config.example.ini").write_text("[Paths]\n", encoding="utf-8")
            (configs / "exp/case.ini").write_text("[Paths]\n", encoding="utf-8")

            discovered = [path.relative_to(configs).as_posix() for path in discover_config_paths(configs)]

            self.assertEqual(discovered, ["config.ini", "exp/case.ini"])

    def test_conflicting_compile_variants_require_an_explicit_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = self._write_executable_project(
                root,
                {"main.c": "int main(void) { return 0; }\n"},
                compile_variants={
                    "main.c": [
                        ("test", []),
                        ("debug", ["-DDEBUG_BUILD"]),
                    ]
                },
            )

            report = run_preflight(
                config_path,
                repo_root=root,
                command_resolver=lambda name: f"/usr/bin/{name}",
                module_checker=lambda name: True,
            )

            failures = {check["id"]: check for check in report["checks"] if check["status"] == "fail"}
            self.assertIn("target_resolution.target_required", failures)
            self.assertEqual(failures["target_resolution.target_required"]["details"]["conflict_count"], 1)
            self.assertIn("DEBUG_BUILD", json.dumps(failures["target_resolution.target_required"]["details"]))

    def test_invalid_compile_target_reports_available_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = self._write_executable_project(
                root,
                {"main.c": "int main(void) { return 0; }\n"},
                target="missing",
                compile_variants={"main.c": [("actual", [])]},
            )

            report = run_preflight(
                config_path,
                repo_root=root,
                command_resolver=lambda name: f"/usr/bin/{name}",
                module_checker=lambda name: True,
            )

            failures = {check["id"]: check for check in report["checks"] if check["status"] == "fail"}
            check = failures["target_resolution.target_not_found"]
            self.assertEqual(check["details"]["target"], "missing")
            self.assertEqual(check["details"]["available_outputs"], ["actual"])

    def test_selected_target_scopes_main_discovery_and_source_coverage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = self._write_executable_project(
                root,
                {
                    "httpd.c": "int main(void) { return 0; }\n",
                    "simpleclient.c": "int main(void) { return 0; }\n",
                },
                target="httpd",
                compile_variants={
                    "httpd.c": [("httpd", [])],
                    "simpleclient.c": [("simpleclient", [])],
                },
            )

            report = run_preflight(
                config_path,
                repo_root=root,
                command_resolver=lambda name: f"/usr/bin/{name}",
                module_checker=lambda name: True,
            )

            self.assertEqual(report["status"], "pass")
            self.assertEqual(report["counts"]["source_c_files"], 1)
            self.assertEqual(report["test_discovery"]["main_function_count"], 1)
            self.assertEqual(report["compile_commands"]["coverage"]["missing_source_files"], [])
            self.assertEqual(report["target"]["name"], "httpd")
            normalized = root / "Output/exe/tmp/compile_commands.normalized.json"
            manifest = root / "Output/exe/tmp/target_manifest.json"
            self.assertEqual(len(json.loads(normalized.read_text(encoding="utf-8"))), 1)
            self.assertEqual(json.loads(manifest.read_text(encoding="utf-8"))["target"], "httpd")

    def _write_project(self, root: Path, compile_entries, src_dir_config="../benchmarks/demo/src"):
        config_dir = root / "configs"
        src_dir = root / "benchmarks/demo/src"
        test_dir = root / "benchmarks/demo/test"
        build_dir = root / "benchmarks/demo/build"
        output_dir = root / "Output/demo/Output"
        tmp_dir = root / "Output/demo/tmp"
        config_dir.mkdir(parents=True)
        src_dir.mkdir(parents=True)
        test_dir.mkdir(parents=True)
        build_dir.mkdir(parents=True)
        (root / "Tool/func_result").mkdir(parents=True)
        (root / ".cc-mini.toml").write_text("[model]\n", encoding="utf-8")
        (src_dir / "demo.c").write_text("int demo_add(int a, int b) { return a + b; }\n", encoding="utf-8")
        (src_dir / "demo.h").write_text("int demo_add(int a, int b);\n", encoding="utf-8")
        (test_dir / "test-demo.c").write_text(
            "void test_demo_add(void) { (void)demo_add(1, 2); }\n",
            encoding="utf-8",
        )
        compile_commands = build_dir / "compile_commands.json"
        if compile_entries is not None:
            compile_commands.write_text(json.dumps(compile_entries), encoding="utf-8")

        config_path = config_dir / "demo.ini"
        config_path.write_text(
            f"""
[Paths]
func_result_dir = ../Tool/func_result
src_dir = {src_dir_config}
test_dir = ../benchmarks/demo/test
tmp_dir = ../Output/demo/tmp
output_dir = ../Output/demo/Output
output_project_name = test_project
compile_commands_path = ../benchmarks/demo/build/compile_commands.json

[Settings]
model = openai
enable_english_prompt = false
enable_multi_models = false

[LLM_API_Keys]
openai_url = https://example.test/v1
openai_api_key = test-key
openai_model = test-model

[ExcludeFiles]
files =

[Params]
max_retries = 1
test_runtime_check_enabled = 1
test_runtime_check_mode = source_complete
""".lstrip(),
            encoding="utf-8",
        )
        return config_path

    def _write_executable_project(
        self,
        root: Path,
        source_files: dict[str, str],
        excluded_files: str = "",
        *,
        target: str = "",
        compile_variants: dict[str, list[tuple[str, list[str]]]] | None = None,
    ):
        config_dir = root / "configs"
        src_dir = root / "benchmarks/exe/src"
        build_dir = root / "benchmarks/exe/build"
        config_dir.mkdir(parents=True)
        src_dir.mkdir(parents=True)
        build_dir.mkdir(parents=True)
        (root / "Tool/func_result").mkdir(parents=True)
        (root / ".cc-mini.toml").write_text("[model]\n", encoding="utf-8")

        entries = []
        for name, text in source_files.items():
            path = src_dir / name
            path.write_text(text, encoding="utf-8")
            variants = (compile_variants or {}).get(name, [("", [])])
            for output, extra_args in variants:
                arguments = ["cc", *extra_args, "-c", name]
                if output:
                    arguments.extend(["-o", output])
                entry = {
                    "directory": str(src_dir),
                    "arguments": arguments,
                    "command": " ".join(arguments),
                    "file": str(path),
                }
                if output:
                    entry["output"] = output
                entries.append(entry)
        (build_dir / "compile_commands.json").write_text(json.dumps(entries), encoding="utf-8")

        config_path = config_dir / "exe.ini"
        config_path.write_text(
            """
[Project]
kind = executable

[Compile]
target = %s

[Paths]
func_result_dir = ../Tool/func_result
src_dir = ../benchmarks/exe/src
test_dir =
tmp_dir = ../Output/exe/tmp
output_dir = ../Output/exe/Output
output_project_name = verify_project
compile_commands_path = ../benchmarks/exe/build/compile_commands.json

[Settings]
model = openai
enable_english_prompt = false
enable_multi_models = false

[LLM_API_Keys]
openai_url = https://example.test/v1
openai_api_key = test-key
openai_model = test-model

[ExcludeFiles]
files = %s

[Params]
max_retries = 1
""".lstrip() % (target, excluded_files),
            encoding="utf-8",
        )
        return config_path


if __name__ == "__main__":
    unittest.main()
