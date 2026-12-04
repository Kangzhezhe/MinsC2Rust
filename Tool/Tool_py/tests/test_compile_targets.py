import json
import configparser
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


TOOL_PY_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOL_PY_ROOT))
sys.path.insert(0, str(TOOL_PY_ROOT / "src"))

from pipeline.compile_targets import (
    CompileTargetError,
    _capture_and_resolve_make_target,
    _fingerprint_files,
    prepare_compile_target,
    resolve_compile_target,
    resolve_cmake_file_api_target,
)


class CompileTargetResolutionTest(unittest.TestCase):
    def test_unambiguous_database_keeps_all_unique_translation_units(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            main = root / "main.c"
            helper = root / "helper.c"
            main.write_text("int main(void) { return 0; }\n", encoding="utf-8")
            helper.write_text("int helper(void) { return 1; }\n", encoding="utf-8")
            entries = [
                self._entry(root, main, ["cc", "-c", "main.c", "-o", "main.o"], "main.o"),
                self._entry(root, helper, ["cc", "-c", "helper.c", "-o", "helper.o"], "helper.o"),
            ]

            result = resolve_compile_target(entries, source_root=root)

            self.assertEqual(result.selection_method, "unambiguous_compile_database")
            self.assertEqual(result.source_files, (str(helper), str(main)))
            self.assertEqual(len(result.entries), 2)

    def test_compile_target_excludes_structured_cxx_translation_units(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            c_source = root / "main.c"
            cxx_source = root / "helper.cpp"
            c_source.write_text("int main(void) { return 0; }\n", encoding="utf-8")
            cxx_source.write_text("int helper() { return 1; }\n", encoding="utf-8")
            entries = [
                self._entry(root, c_source, ["cc", "-c", "main.c"], "main.o"),
                self._entry(root, cxx_source, ["c++", "-c", "helper.cpp"], "helper.o"),
            ]

            result = resolve_compile_target(entries, source_root=root)

            self.assertEqual(result.source_files, (str(c_source),))
            self.assertEqual(len(result.entries), 1)

    def test_exact_output_target_selects_one_complete_variant(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sources = []
            for name in ("siphash.c", "halfsiphash.c", "test.c", "testmain.c"):
                source = root / name
                source.write_text("int value(void) { return 0; }\n", encoding="utf-8")
                sources.append(source)
            entries = []
            for output, define in (("test", ""), ("debug", "DEBUG_SIPHASH"), ("vectors", "GETVECTORS")):
                for source in sources:
                    args = ["cc", "-c", source.name, "-o", output]
                    if define:
                        args.append(f"-D{define}")
                    entries.append(self._entry(root, source, args, output))

            result = resolve_compile_target(entries, source_root=root, target="test")

            self.assertEqual(result.target, "test")
            self.assertEqual(result.selection_method, "exact_compile_output")
            self.assertEqual(len(result.entries), 4)
            self.assertTrue(all(entry["output"] == "test" for entry in result.entries))

    def test_conflicting_variants_without_target_fail_with_complete_details(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "sds.c"
            source.write_text("int value(void) { return 0; }\n", encoding="utf-8")
            entries = [
                self._entry(root, source, ["cc", "-c", "sds.c", "-o", "sds.o"], "sds.o"),
                self._entry(
                    root,
                    source,
                    ["cc", "-DSDS_TEST_MAIN", "-c", "sds.c", "-o", "sds-test.o"],
                    "sds-test.o",
                ),
            ]

            with self.assertRaises(CompileTargetError) as caught:
                resolve_compile_target(entries, source_root=root)

            error = caught.exception
            self.assertEqual(error.code, "target_resolution.target_required")
            self.assertEqual(error.details["conflict_count"], 1)
            variants = error.details["conflicts"][0]["variants"]
            self.assertEqual({variant["output"] for variant in variants}, {"sds.o", "sds-test.o"})
            self.assertIn("SDS_TEST_MAIN", json.dumps(variants))

    def test_selected_compile_scope_does_not_include_unrelated_second_main(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            httpd = root / "httpd.c"
            client = root / "simpleclient.c"
            httpd.write_text("int main(void) { return 0; }\n", encoding="utf-8")
            client.write_text("int main(void) { return 0; }\n", encoding="utf-8")
            entries = [self._entry(root, httpd, ["cc", "httpd.c", "-o", "httpd"], "httpd")]

            result = resolve_compile_target(entries, source_root=root, target="httpd")

            self.assertEqual(result.source_files, (str(httpd),))
            self.assertNotIn(str(client), result.source_files)

    def test_prepare_reuses_manifest_and_invalidates_it_when_database_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "main.c"
            source.write_text("int main(void) { return 0; }\n", encoding="utf-8")
            database = root / "compile_commands.json"
            tmp_dir = root / "tmp"
            config = configparser.ConfigParser()
            config.read_dict(
                {
                    "Paths": {
                        "src_dir": str(root),
                        "tmp_dir": str(tmp_dir),
                        "compile_commands_path": str(database),
                    },
                    "Compile": {"target": "test"},
                }
            )
            database.write_text(
                json.dumps([self._entry(root, source, ["cc", "main.c", "-o", "test"], "test")]),
                encoding="utf-8",
            )

            first = prepare_compile_target(config, repo_root=root)
            manifest_path = tmp_dir / "target_manifest.json"
            first_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            second = prepare_compile_target(config, repo_root=root)

            self.assertEqual(first, second)
            self.assertEqual(first_manifest, json.loads(manifest_path.read_text(encoding="utf-8")))

            database.write_text(
                json.dumps([self._entry(root, source, ["cc", "-DCHANGED", "main.c", "-o", "test"], "test")]),
                encoding="utf-8",
            )
            changed = prepare_compile_target(config, repo_root=root)
            self.assertNotEqual(changed.compile_database_sha256, first.compile_database_sha256)
            self.assertIn("CHANGED", json.dumps(changed.to_manifest()))

    def test_exact_target_cache_includes_standard_build_tree_fingerprint(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "main.c"
            makefile = root / "Makefile"
            source.write_text("int main(void) { return 0; }\n", encoding="utf-8")
            makefile.write_text("test: main.c\n\t$(CC) main.c -o test\n", encoding="utf-8")
            database = root / "compile_commands.json"
            database.write_text(
                json.dumps([self._entry(root, source, ["cc", "main.c", "-o", "test"], "test")]),
                encoding="utf-8",
            )
            config = self._config(root, database, target="test")

            first = prepare_compile_target(config, repo_root=root)
            cached = prepare_compile_target(config, repo_root=root)
            makefile.write_text("test: main.c\n\t$(CC) -DCHANGED main.c -o test\n", encoding="utf-8")
            changed = prepare_compile_target(config, repo_root=root)

            self.assertEqual(first, cached)
            self.assertEqual(first.build_metadata_kind, "source_tree")
            self.assertNotEqual(first.build_metadata_sha256, changed.build_metadata_sha256)

    def test_prepare_uses_cmake_file_api_when_compile_database_is_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "main.c"
            source.write_text("int main(void) { return 0; }\n", encoding="utf-8")
            (root / "CMakeLists.txt").write_text(
                "add_executable(app main.c)\n",
                encoding="utf-8",
            )
            database = root / "compile_commands.json"
            database.write_text("[]\n", encoding="utf-8")
            config = self._config(root, database, target="app")
            selected = self._resolution_with_metadata(
                root,
                source,
                root / "CMakeLists.txt",
                digest=_fingerprint_files((root / "CMakeLists.txt",)),
            )

            with mock.patch(
                "pipeline.compile_targets._configure_and_resolve_cmake_target",
                return_value=selected,
            ) as configure:
                result = prepare_compile_target(config, repo_root=root)

            configure.assert_called_once()
            self.assertEqual(result.target, "app")
            self.assertEqual(result.source_files, (str(source),))

    def test_prepare_invalidates_cached_cmake_resolution_when_file_api_input_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "main.c"
            build_input = root / "CMakeLists.txt"
            source.write_text("int main(void) { return 0; }\n", encoding="utf-8")
            build_input.write_text("add_executable(app main.c)\n", encoding="utf-8")
            database = root / "compile_commands.json"
            database.write_text(
                json.dumps([self._entry(root, source, ["cc", "-c", "main.c"], "main.o")]),
                encoding="utf-8",
            )
            config = self._config(root, database, target="app")
            produced_digests = []

            def configure_resolution(**_kwargs):
                digest = _fingerprint_files((build_input,))
                produced_digests.append(digest)
                return self._resolution_with_metadata(
                    root,
                    source,
                    build_input,
                    digest=digest,
                )

            with mock.patch(
                "pipeline.compile_targets._configure_and_resolve_cmake_target",
                side_effect=configure_resolution,
            ) as configure:
                prepare_compile_target(config, repo_root=root)
                prepare_compile_target(config, repo_root=root)
                build_input.write_text("add_executable(app main.c helper.c)\n", encoding="utf-8")
                changed = prepare_compile_target(config, repo_root=root)

            self.assertEqual(configure.call_count, 2)
            self.assertEqual(changed.build_metadata_sha256, produced_digests[-1])
            self.assertNotEqual(produced_digests[0], produced_digests[-1])

    def test_prepare_invalidates_cached_make_resolution_when_source_tree_changes(self):
        from pipeline.compile_targets import _fingerprint_source_tree

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "main.c"
            source.write_text("int main(void) { return 0; }\n", encoding="utf-8")
            (root / "Makefile").write_text("app: main.c\n\t$(CC) main.c -o app\n", encoding="utf-8")
            database = root / "compile_commands.json"
            database.write_text(
                json.dumps([self._entry(root, source, ["cc", "-c", "main.c"], "main.o")]),
                encoding="utf-8",
            )
            config = self._config(root, database, target="app")
            produced_digests = []

            def capture_resolution(**_kwargs):
                digest = _fingerprint_source_tree(root, excluded_roots=(root / "tmp",))
                produced_digests.append(digest)
                entry = self._entry(root, source, ["cc", "main.c", "-o", "app"], "app")
                from pipeline.compile_targets import CompileTargetResolution

                return CompileTargetResolution(
                    target="app",
                    selection_method="make_bear_capture",
                    entries=(entry,),
                    source_files=(str(source),),
                    artifact=str(root / "app"),
                    source_root=str(root),
                    build_metadata_kind="source_tree",
                    build_metadata_root=str(root),
                    build_metadata_sha256=digest,
                )

            with mock.patch(
                "pipeline.compile_targets._capture_and_resolve_make_target",
                side_effect=capture_resolution,
            ) as capture:
                prepare_compile_target(config, repo_root=root)
                prepare_compile_target(config, repo_root=root)
                source.write_text("int main(void) { return 1; }\n", encoding="utf-8")
                changed = prepare_compile_target(config, repo_root=root)

            self.assertEqual(capture.call_count, 2)
            self.assertEqual(changed.build_metadata_sha256, produced_digests[-1])
            self.assertNotEqual(produced_digests[0], produced_digests[-1])

    @unittest.skipUnless(Path("/usr/bin/make").is_file(), "make is required")
    def test_make_bear_adapter_captures_target_in_isolated_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_root = root / "project"
            bin_dir = root / "bin"
            output_dir = root / "output"
            source_root.mkdir()
            bin_dir.mkdir()
            (source_root / "main.c").write_text(
                "int main(void) { return 0; }\n",
                encoding="utf-8",
            )
            (source_root / "Makefile").write_text(
                "app: main.c\n\t$(CC) main.c -o app\n",
                encoding="utf-8",
            )
            fake_bear = bin_dir / "bear"
            fake_bear.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, pathlib, subprocess, sys\n"
                "out = pathlib.Path(sys.argv[sys.argv.index('--output') + 1])\n"
                "split = sys.argv.index('--')\n"
                "result = subprocess.run(sys.argv[split + 1:])\n"
                "cwd = pathlib.Path.cwd()\n"
                "out.parent.mkdir(parents=True, exist_ok=True)\n"
                "out.write_text(json.dumps([{\n"
                "  'directory': str(cwd), 'file': str(cwd / 'main.c'),\n"
                "  'arguments': ['cc', str(cwd / 'main.c'), '-o', str(cwd / 'app')],\n"
                "  'output': str(cwd / 'app')\n"
                "}]))\n"
                "raise SystemExit(result.returncode)\n",
                encoding="utf-8",
            )
            fake_bear.chmod(0o755)

            with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
                result = _capture_and_resolve_make_target(
                    source_root=source_root,
                    tmp_dir=output_dir,
                    target="app",
                )

            self.assertEqual(result.selection_method, "make_bear_capture")
            self.assertEqual(result.source_files, (str(source_root / "main.c"),))
            self.assertEqual(result.build_metadata_kind, "source_tree")
            self.assertEqual(result.build_metadata_root, str(source_root))
            self.assertTrue(result.build_metadata_sha256.startswith("sha256:"))
            self.assertTrue(Path(result.artifact).is_file())

    def test_cmake_file_api_selects_target_and_recursive_library_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_root = root / "src"
            reply = root / "build/.cmake/api/v1/reply"
            source_root.mkdir()
            reply.mkdir(parents=True)
            main = source_root / "main.c"
            helper = source_root / "helper.c"
            main.write_text("int main(void) { return 0; }\n", encoding="utf-8")
            helper.write_text("int helper(void) { return 1; }\n", encoding="utf-8")
            self._write_json(
                reply / "index.json",
                {
                    "reply": {
                        "codemodel-v2": {"jsonFile": "codemodel.json"},
                        "toolchains-v1": {"jsonFile": "toolchains.json"},
                        "cmakeFiles-v1": {"jsonFile": "cmake-files.json"},
                    }
                },
            )
            self._write_json(
                reply / "codemodel.json",
                {
                    "paths": {"source": str(source_root), "build": str(root / "build")},
                    "configurations": [
                        {
                            "targets": [
                                {"id": "app-id", "name": "app", "jsonFile": "target-app.json"},
                                {"id": "lib-id", "name": "support", "jsonFile": "target-lib.json"},
                            ]
                        }
                    ]
                },
            )
            self._write_json(
                reply / "toolchains.json",
                {"toolchains": [{"language": "C", "compiler": {"path": "/usr/bin/cc"}}]},
            )
            cmake_input = source_root / "CMakeLists.txt"
            cmake_input.write_text("add_executable(app main.c)\n", encoding="utf-8")
            self._write_json(
                reply / "cmake-files.json",
                {
                    "paths": {"source": str(source_root), "build": str(root / "build")},
                    "inputs": [{"path": "CMakeLists.txt", "isGenerated": False}],
                },
            )
            self._write_json(
                reply / "target-app.json",
                {
                    "id": "app-id",
                    "name": "app",
                    "type": "EXECUTABLE",
                    "paths": {"source": ".", "build": "."},
                    "artifacts": [{"path": "app"}],
                    "dependencies": [{"id": "lib-id"}],
                    "compileGroups": [{"language": "C", "defines": [{"define": "APP=1"}]}],
                    "sources": [{"path": "main.c", "compileGroupIndex": 0}],
                },
            )
            self._write_json(
                reply / "target-lib.json",
                {
                    "id": "lib-id",
                    "name": "support",
                    "type": "STATIC_LIBRARY",
                    "paths": {"source": ".", "build": "."},
                    "compileGroups": [{"language": "C", "includes": [{"path": str(source_root)}]}],
                    "sources": [{"path": "helper.c", "compileGroupIndex": 0}],
                },
            )

            result = resolve_cmake_file_api_target(reply, target="app")

            self.assertEqual(result.selection_method, "cmake_file_api")
            self.assertEqual(set(result.source_files), {str(main), str(helper)})
            self.assertTrue(result.artifact.endswith("/build/app"))
            self.assertIn("APP=1", json.dumps(result.to_manifest()))
            self.assertEqual(result.build_metadata_kind, "cmake_file_api")
            self.assertEqual(result.build_metadata_files, (str(cmake_input),))
            self.assertTrue(result.build_metadata_sha256.startswith("sha256:"))

    @staticmethod
    def _config(root: Path, database: Path, *, target: str) -> configparser.ConfigParser:
        config = configparser.ConfigParser()
        config.read_dict(
            {
                "Paths": {
                    "src_dir": str(root),
                    "tmp_dir": str(root / "tmp"),
                    "compile_commands_path": str(database),
                },
                "Compile": {"target": target},
            }
        )
        return config

    @staticmethod
    def _resolution_with_metadata(
        root: Path,
        source: Path,
        build_input: Path,
        *,
        digest: str,
    ):
        from pipeline.compile_targets import CompileTargetResolution

        entry = CompileTargetResolutionTest._entry(
            root,
            source,
            ["cc", "main.c", "-o", "app"],
            "app",
        )
        return CompileTargetResolution(
            target="app",
            selection_method="cmake_file_api",
            entries=(entry,),
            source_files=(str(source),),
            artifact=str(root / "app"),
            source_root=str(root),
            build_metadata_kind="cmake_file_api",
            build_metadata_files=(str(build_input),),
            build_metadata_sha256=digest,
        )

    @staticmethod
    def _write_json(path: Path, value: object) -> None:
        path.write_text(json.dumps(value), encoding="utf-8")

    @staticmethod
    def _entry(directory: Path, source: Path, arguments: list[str], output: str) -> dict:
        return {
            "directory": str(directory),
            "file": str(source),
            "arguments": arguments,
            "command": " ".join(arguments),
            "output": output,
        }


if __name__ == "__main__":
    unittest.main()
