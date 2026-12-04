import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC_ROOT))

from pipeline.module_integration import (  # noqa: E402
    ModuleIntegrationValidationTool,
    bind_integration_cases,
    build_integration_groups,
    materialize_discovery_evidence,
    verified_discovery_cases,
    verified_discovery_test_points,
)


class ModuleIntegrationDerivationTest(unittest.TestCase):
    def test_materialize_discovery_evidence_copies_only_referenced_harness_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            replay = root / "replay"
            harness = replay / "_discovery/check.py"
            harness.parent.mkdir(parents=True)
            harness.write_text("print('check')\n", encoding="utf-8")
            (replay / "liblarge.so").write_bytes(b"binary")
            workspace = root / "rust"
            workspace.mkdir()
            discovery = {
                "test_points": [{"id": "tp", "evidence": ["_discovery/check.py"]}],
                "verification_commands": [
                    {
                        "id": "self_check",
                        "evidence": ["_discovery/check.py", "liblarge.so"],
                    }
                ],
                "verification_results": [
                    {
                        "id": "self_check",
                        "ok": True,
                        "cwd": str(replay),
                        "verified_test_point_ids": ["tp"],
                    }
                ],
            }

            copied = materialize_discovery_evidence(discovery, workspace)

            self.assertEqual(copied, ["_discovery/check.py"])
            evidence = workspace / "c_evidence/discovery"
            self.assertTrue((evidence / "discovery.json").is_file())
            self.assertEqual(
                (evidence / "_discovery/check.py").read_text(encoding="utf-8"),
                "print('check')\n",
            )
            self.assertFalse((evidence / "liblarge.so").exists())

    def test_verified_discovery_test_points_use_successful_c_replay_evidence(self):
        discovery = {
            "test_points": [
                {"id": "core", "priority": "required", "description": "core API"},
                {"id": "edge", "priority": "recommended", "description": "edge API"},
                {"id": "unverified", "priority": "required", "description": "guess"},
            ],
            "verification_results": [
                {
                    "ok": True,
                    "verified_test_point_ids": ["core", "edge"],
                },
                {
                    "ok": False,
                    "verified_test_point_ids": ["unverified"],
                },
            ],
        }

        points = verified_discovery_test_points(discovery)

        self.assertEqual([point["id"] for point in points], ["core", "edge"])

    def test_verified_discovery_observations_are_kept_in_cases_not_points(self):
        discovery = {
            "test_points": [
                {
                    "id": "tp_value",
                    "description": "returns the observed value",
                    "priority": "required",
                }
            ],
            "verification_results": [
                {
                    "ok": True,
                    "verified_test_point_ids": ["tp_value"],
                    "runs": [
                        {
                            "assertion_report": {
                                "report": {
                                    "assertions": [
                                        {
                                            "name": "value",
                                            "test_point_ids": ["tp_value"],
                                            "expected": 7,
                                            "actual": 7,
                                        }
                                    ]
                                }
                            }
                        }
                    ],
                }
            ],
        }

        points = verified_discovery_test_points(discovery)
        cases = verified_discovery_cases(discovery)

        self.assertNotIn("observed_assertions", points[0])
        self.assertEqual(cases[0]["assertions"][0]["expected"], 7)

    def test_host_acceptance_evidence_exposes_only_required_cases(self):
        discovery = {
            "test_points": [],
            "verification_results": [],
            "acceptance_evidence": {
                "schema_version": 1,
                "source": "upstream",
                "project_kind": "library",
                "fingerprint": "sha256:test",
                "cases": [
                    {
                        "id": "good",
                        "disposition": "required",
                        "evidence": ["test_vectors/good.json"],
                        "input": {"lib_state_in": {"x": 1}, "stdin": ""},
                        "expected": {"lib_state_out": {"returns": 2}},
                    },
                    {
                        "id": "ub",
                        "disposition": "skip",
                        "skip_reason": "undefined behavior",
                        "evidence": ["test_vectors/ub.json"],
                        "input": {"lib_state_in": {"x": 0}, "stdin": ""},
                        "expected": {},
                    },
                ],
            },
        }

        points = verified_discovery_test_points(discovery)
        cases = verified_discovery_cases(discovery)

        self.assertEqual([point["id"] for point in points], ["host_acceptance:good"])
        self.assertEqual([case["command_id"] for case in cases], ["host_acceptance:good"])
        self.assertEqual(cases[0]["input"]["lib_state_in"], {"x": 1})
        self.assertEqual(cases[0]["expected"]["lib_state_out"], {"returns": 2})

    def test_verified_cases_keep_grouped_assertions_once(self):
        discovery = {
            "verification_results": [
                {
                    "id": "api_probe",
                    "ok": True,
                    "verified_test_point_ids": ["core", "edge"],
                    "runs": [
                        {
                            "assertion_report": {
                                "path": "/tmp/report.json",
                                "report": {
                                    "assertions": [
                                        {
                                            "name": "vector_1",
                                            "type": "json_eq",
                                            "expected": 7,
                                            "actual": 7,
                                        }
                                    ]
                                },
                            }
                        }
                    ],
                }
            ]
        }

        cases = verified_discovery_cases(discovery)

        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0]["test_point_ids"], ["core", "edge"])
        self.assertEqual(cases[0]["assertions"][0]["expected"], 7)

    def test_materialize_discovery_evidence_copies_verified_inputs_and_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            replay = root / "replay"
            (replay / "_discovery").mkdir(parents=True)
            (replay / "_discovery" / "check.py").write_text("print('ok')\n")
            (replay / "test_vectors").mkdir()
            (replay / "test_vectors" / "case.json").write_text('{"x": 7}\n')
            report = replay / "_discovery" / "reports" / "result.json"
            report.parent.mkdir()
            report.write_text('{"assertions": []}\n')
            workspace = root / "rust"
            workspace.mkdir()
            discovery = {
                "test_points": [
                    {"id": "tp", "evidence": ["test_vectors/*.json"]},
                ],
                "verification_commands": [
                    {
                        "id": "probe",
                        "argv": ["python3", "_discovery/check.py"],
                    }
                ],
                "verification_results": [
                    {
                        "id": "probe",
                        "ok": True,
                        "cwd": str(replay),
                        "verified_test_point_ids": ["tp"],
                        "runs": [
                            {
                                "assertion_report": {
                                    "path": str(report),
                                    "report": {"assertions": []},
                                }
                            }
                        ],
                    }
                ],
            }

            copied = materialize_discovery_evidence(discovery, workspace)

            evidence = workspace / "c_evidence" / "discovery"
            self.assertIn("_discovery/check.py", copied)
            self.assertIn("test_vectors/case.json", copied)
            self.assertTrue((evidence / "reports" / "probe-1.json").is_file())
            self.assertTrue((evidence / "verified_cases.json").is_file())

    def test_library_uses_one_project_scope_group_for_crate_tests(self):
        inventory = {
            "modules": [
                {"source": "api", "functions": ["fnref:api#parse"]},
                {"source": "codec", "functions": ["fnref:codec#encode"]},
            ],
            "call_edges": [],
        }

        groups = build_integration_groups(
            inventory,
            translation_context={
                "module_summaries": [
                    {"source": "api", "invariants": ["valid input"], "evidence": ["api.c"]},
                    {"source": "codec", "invariants": [], "evidence": ["codec.c"]},
                ],
                "key_functions": [],
            },
            project_kind="library",
        )

        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["source"], "project")
        self.assertEqual(
            groups[0]["members"],
            ["fnref:api#parse", "fnref:codec#encode"],
        )

    def test_partial_context_keeps_key_function_source_in_executable_groups(self):
        inventory = {
            "modules": [
                {"source": "app", "functions": ["fnref:app#main"]},
            ],
            "call_edges": [],
        }

        groups = build_integration_groups(
            inventory,
            translation_context={
                "module_summaries": [],
                "key_functions": [
                    {"source": "app", "function": "main"},
                ],
            },
            project_kind="executable",
            entry_source="app",
        )

        self.assertEqual([group["source"] for group in groups], ["app"])

    def test_groups_are_deterministic_and_use_graph_evidence(self):
        inventory = {
            "modules": [
                {"source": "app", "functions": ["fnref:app#main", "fnref:app#run", "fnref:app#helper"]},
                {"source": "io", "functions": ["fnref:io#read"]},
            ],
            "call_edges": [
                {"caller": "fnref:app#main", "callee": "fnref:app#run"},
                {"caller": "fnref:app#run", "callee": "fnref:io#read"},
            ],
        }
        context = {
            "module_summaries": [
                {"source": "app", "role": "runtime", "invariants": ["state"], "evidence": ["app.c"]},
                {"source": "io", "role": "io", "invariants": [], "evidence": ["io.c"]},
            ],
            "key_functions": [
                {"source": "app", "function": "main", "role": "entry", "evidence": ["app.c:1"]},
            ],
        }

        first = build_integration_groups(
            inventory,
            translation_context=context,
            project_kind="executable",
            entry_source="app",
        )
        second = build_integration_groups(
            inventory,
            translation_context=context,
            project_kind="executable",
            entry_source="app",
        )

        self.assertEqual(first, second)
        app = next(group for group in first if group["source"] == "app")
        self.assertIn("fnref:app#main", app["entry_points"])
        self.assertIn("fnref:app#run", app["members"])
        self.assertIn("fnref:io#read", app["dependencies"])
        self.assertNotIn("project_name", json.dumps(first))

    def test_case_binding_prefers_explicit_function_refs_and_has_entry_fallback(self):
        groups = [
            {
                "id": "g-app",
                "source": "app",
                "members": ["fnref:app#main", "fnref:app#run"],
                "entry_points": ["fnref:app#main"],
                "test_points": [],
                "case_names": [],
            },
            {
                "id": "g-io",
                "source": "io",
                "members": ["fnref:io#read"],
                "entry_points": [],
                "test_points": [],
                "case_names": [],
            },
        ]
        plan = {
            "cases": [
                {"name": "io_case", "covers": ["tp_io"]},
                {"name": "entry_case", "covers": ["tp_entry"]},
            ],
            "project_discovery": {
                "test_points": [
                    {"id": "tp_io", "function_refs": ["fnref:io#read"]},
                    {"id": "tp_entry", "function_refs": []},
                ],
                "run_targets": [{"id": "app_target", "entry_source": "app"}],
            },
        }

        bound = bind_integration_cases(groups, plan, entry_source="app")

        app = next(group for group in bound if group["id"] == "g-app")
        io = next(group for group in bound if group["id"] == "g-io")
        self.assertEqual(io["case_names"], ["io_case"])
        self.assertEqual(app["case_names"], ["entry_case"])


class ModuleIntegrationValidationTest(unittest.TestCase):
    @staticmethod
    def _write_library_project(root: Path, source: str) -> Path:
        project = root / "rust"
        (project / "src").mkdir(parents=True)
        (project / "Cargo.toml").write_text(
            "[package]\n"
            'name = "delivery_probe"\n'
            'version = "0.1.0"\n'
            'edition = "2021"\n'
            "\n[lib]\n"
            'path = "src/lib.rs"\n',
            encoding="utf-8",
        )
        (project / "src/lib.rs").write_text(source, encoding="utf-8")
        return project

    def test_library_delivery_contract_rejects_missing_dynamic_symbol(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = self._write_library_project(
                root,
                "pub fn convert(value: i32) -> i32 { value }\n",
            )
            tool = ModuleIntegrationValidationTool(
                plan={"rust_project_root": str(project), "cases": []},
                group={"id": "g", "case_names": []},
                blackbox_root=root / "blackbox",
                validation_root=root / "integration",
                project_kind="library",
                delivery_contract={
                    "artifact_kind": "cdylib",
                    "required_exports": [{"symbol": "convert"}],
                },
            )

            result = json.loads(tool.execute().content)

            self.assertEqual(result["status"], "fail")
            self.assertEqual(result["code"], "missing_delivery_symbols")
            self.assertEqual(result["missing_symbols"], ["convert"])

    def test_library_delivery_contract_accepts_unmangled_c_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = self._write_library_project(
                root,
                "#[no_mangle]\n"
                "pub unsafe extern \"C\" fn convert(value: i32) -> i32 { value }\n",
            )
            tool = ModuleIntegrationValidationTool(
                plan={"rust_project_root": str(project), "cases": []},
                group={"id": "g", "case_names": []},
                blackbox_root=root / "blackbox",
                validation_root=root / "integration",
                project_kind="library",
                delivery_contract={
                    "artifact_kind": "cdylib",
                    "required_exports": [{"symbol": "convert"}],
                },
            )

            result = json.loads(tool.execute().content)

            self.assertEqual(result["status"], "pass", result)
            self.assertEqual(
                result["report"]["delivery_contract"]["exported_symbols"],
                ["convert"],
            )

    def test_validation_reports_protected_manifest_edit_before_running_cases(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = self._write_library_project(
                root,
                "pub fn convert(value: i32) -> i32 { value }\n",
            )
            tool = ModuleIntegrationValidationTool(
                plan={"rust_project_root": str(project), "cases": []},
                group={"id": "g", "case_names": []},
                blackbox_root=root / "blackbox",
                validation_root=root / "integration",
                project_kind="library",
            )
            (project / "Cargo.toml").write_text(
                "[package]\n"
                'name = "delivery_probe"\n'
                'version = "0.1.0"\n'
                'edition = "2021"\n'
                "\n[lib]\n"
                'path = "src/lib.rs"\n'
                'crate-type = ["cdylib", "lib"]\n',
                encoding="utf-8",
            )

            with patch("pipeline.module_integration.run_managed_argv") as run:
                result = json.loads(tool.execute().content)

            self.assertEqual(result["status"], "fail")
            self.assertEqual(result["semantic_status"], "incomplete")
            self.assertEqual(result["code"], "protected_manifest_edit")
            self.assertIn("protected sections: lib", result["message"])
            run.assert_not_called()

            (project / "Cargo.toml").write_text(
                "[package]\n"
                'name = "delivery_probe"\n'
                'version = "0.1.0"\n'
                'edition = "2021"\n'
                "\n[lib]\n"
                'path = "src/lib.rs"\n',
                encoding="utf-8",
            )
            with patch(
                "pipeline.module_integration.run_managed_argv",
                return_value=SimpleNamespace(
                    timed_out=False,
                    returncode=0,
                    stdout="",
                    stderr="",
                ),
            ) as run:
                recovered = json.loads(tool.execute().content)

            self.assertEqual(recovered["status"], "pass", recovered)
            run.assert_called_once()

    def test_library_delivery_contract_reloads_rebuilt_cdylib_between_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = self._write_library_project(
                root,
                "pub fn convert(value: i32) -> i32 { value }\n",
            )
            tool = ModuleIntegrationValidationTool(
                plan={"rust_project_root": str(project), "cases": []},
                group={"id": "g", "case_names": []},
                blackbox_root=root / "blackbox",
                validation_root=root / "integration",
                project_kind="library",
                delivery_contract={
                    "artifact_kind": "cdylib",
                    "required_exports": [{"symbol": "convert"}],
                },
            )

            first = json.loads(tool.execute().content)
            (project / "src/lib.rs").write_text(
                "#[no_mangle]\n"
                'pub unsafe extern "C" fn convert(value: i32) -> i32 { value }\n',
                encoding="utf-8",
            )
            second = json.loads(tool.execute().content)

            self.assertEqual(first["code"], "missing_delivery_symbols")
            self.assertEqual(second["status"], "pass", second)

    def test_library_integration_reports_placeholder_without_overriding_acceptance(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = self._write_library_project(
                root,
                "pub fn unfinished() { todo!(\"later\"); }\n",
            )
            tool = ModuleIntegrationValidationTool(
                plan={"rust_project_root": str(project), "cases": []},
                group={"id": "g", "case_names": []},
                blackbox_root=root / "blackbox",
                validation_root=root / "integration",
                project_kind="library",
            )

            result = json.loads(tool.execute().content)

            self.assertEqual(result["status"], "pass")
            self.assertEqual(
                {item["kind"] for item in result["report"]["delivery_completeness"]["violations"]},
                {"placeholder_macro"},
            )

    def test_library_generated_regression_mode_requires_a_nonempty_test_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "rust"
            project.mkdir()
            tool = ModuleIntegrationValidationTool(
                plan={"rust_project_root": str(project), "cases": []},
                group={"id": "g", "case_names": []},
                blackbox_root=root / "blackbox",
                validation_root=root / "integration",
                project_kind="library",
                require_integration_tests=True,
            )

            result = json.loads(tool.execute().content)

            self.assertEqual(result["status"], "fail")
            self.assertEqual(result["code"], "no_integration_tests")

    def test_library_generated_regression_mode_rejects_comment_only_scaffolding(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "rust"
            tests_dir = project / "tests"
            tests_dir.mkdir(parents=True)
            (tests_dir / "placeholder.rs").write_text(
                "// empty module\n",
                encoding="utf-8",
            )
            tool = ModuleIntegrationValidationTool(
                plan={"rust_project_root": str(project), "cases": []},
                group={"id": "g", "case_names": []},
                blackbox_root=root / "blackbox",
                validation_root=root / "integration",
                project_kind="library",
                require_integration_tests=True,
            )

            result = json.loads(tool.execute().content)

            self.assertEqual(result["status"], "fail")
            self.assertEqual(result["code"], "no_integration_tests")

    def test_library_generated_regression_mode_allows_repair_to_edit_tests(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "rust"
            tests_dir = project / "tests"
            tests_dir.mkdir(parents=True)
            test_path = tests_dir / "discovery_regression.rs"
            test_path.write_text("#[test]\nfn first_version() {}\n", encoding="utf-8")
            tool = ModuleIntegrationValidationTool(
                plan={"rust_project_root": str(project), "cases": []},
                group={"id": "g", "case_names": []},
                blackbox_root=root / "blackbox",
                validation_root=root / "integration",
                project_kind="library",
                require_integration_tests=True,
            )
            test_path.write_text("#[test]\nfn repaired_version() {}\n", encoding="utf-8")

            with patch(
                "pipeline.module_integration.run_managed_argv",
                return_value=SimpleNamespace(
                    timed_out=False,
                    returncode=0,
                    stdout="ok",
                    stderr="",
                ),
            ):
                result = json.loads(tool.execute().content)

            self.assertEqual(result["status"], "pass")
            self.assertIn("repaired_version", test_path.read_text(encoding="utf-8"))

    def test_library_host_acceptance_command_replaces_generated_test_requirement(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = self._write_library_project(
                root,
                "pub fn value() -> i32 { 7 }\n",
            )
            tool = ModuleIntegrationValidationTool(
                plan={"rust_project_root": str(project), "cases": []},
                group={"id": "g", "case_names": []},
                blackbox_root=root / "blackbox",
                validation_root=root / "integration",
                project_kind="library",
                host_validation={
                    "argv": [
                        sys.executable,
                        "-c",
                        (
                            "import pathlib,sys; "
                            "root=pathlib.Path(sys.argv[1]); "
                            "sys.exit(0 if (root/'Cargo.toml').is_file() else 3)"
                        ),
                        "{rust_project_root}",
                    ],
                    "cwd": "{validation_root}",
                    "timeout_seconds": 30,
                },
            )

            result = json.loads(tool.execute().content)

            self.assertEqual(result["status"], "pass", result)
            self.assertEqual(result["report"]["host_acceptance"]["returncode"], 0)

    def test_library_host_acceptance_failure_is_returned_verbatim(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = self._write_library_project(
                root,
                "pub fn value() -> i32 { 7 }\n",
            )
            tool = ModuleIntegrationValidationTool(
                plan={"rust_project_root": str(project), "cases": []},
                group={"id": "g", "case_names": []},
                blackbox_root=root / "blackbox",
                validation_root=root / "integration",
                project_kind="library",
                host_validation={
                    "argv": [
                        sys.executable,
                        "-c",
                        "import sys; print('vector mismatch', file=sys.stderr); sys.exit(4)",
                    ],
                    "timeout_seconds": 30,
                },
            )

            result = json.loads(tool.execute().content)

            self.assertEqual(result["status"], "fail")
            self.assertEqual(result["code"], "host_acceptance_failed")
            self.assertIn("vector mismatch", result["report"]["stderr"])

    def test_explicit_weak_oracle_policy_is_respected_by_module_integration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = {
                "rust_project_root": str(root / "rust"),
                "acceptance_policy": {"allow_weak_oracle_pass": True},
                "oracle_trust": {"level": "T1_agent_inferred"},
                "cases": [{"name": "case"}],
            }
            tool = ModuleIntegrationValidationTool(
                plan=plan,
                group={"id": "g", "case_names": ["case"]},
                blackbox_root=root / "blackbox",
                validation_root=root / "integration",
                project_kind="executable",
                runner=lambda *_args, **_kwargs: {
                    "status": "pass",
                    "semantic_status": "pass",
                    "cases": [{"name": "case", "status": "pass"}],
                },
            )

            result = tool.execute()

            self.assertEqual(json.loads(result.content)["status"], "pass")

    def test_weak_oracle_without_policy_is_incomplete(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = {
                "rust_project_root": str(root / "rust"),
                "acceptance_policy": {"allow_weak_oracle_pass": False},
                "oracle_trust": {"level": "T1_agent_inferred"},
                "cases": [{"name": "case"}],
            }
            tool = ModuleIntegrationValidationTool(
                plan=plan,
                group={"id": "g", "case_names": ["case"]},
                blackbox_root=root / "blackbox",
                validation_root=root / "integration",
                project_kind="executable",
                runner=lambda *_args, **_kwargs: {
                    "status": "pass",
                    "semantic_status": "pass",
                    "cases": [{"name": "case", "status": "pass"}],
                },
            )

            result = json.loads(tool.execute().content)

            self.assertEqual(result["status"], "incomplete")
            self.assertIn("oracle", result["message"])

    def test_validation_budget_is_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tool = ModuleIntegrationValidationTool(
                plan={"cases": [{"name": "case"}]},
                group={"id": "g", "case_names": ["case"]},
                blackbox_root=root / "blackbox",
                validation_root=root / "integration",
                project_kind="executable",
                max_calls=1,
                runner=lambda *_args, **_kwargs: {
                    "status": "fail",
                    "semantic_status": "fail",
                    "cases": [],
                },
            )

            tool.execute()
            second = json.loads(tool.execute().content)

            self.assertEqual(second["status"], "incomplete")
            self.assertEqual(second["code"], "validation_budget_exhausted")

    def test_host_final_validation_has_a_reserved_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outcomes = iter(["fail", "pass"])
            tool = ModuleIntegrationValidationTool(
                plan={"cases": [{"name": "case"}]},
                group={"id": "g", "case_names": ["case"]},
                blackbox_root=root / "blackbox",
                validation_root=root / "integration",
                project_kind="executable",
                max_calls=1,
                runner=lambda *_args, **_kwargs: {
                    "status": (status := next(outcomes)),
                    "semantic_status": status,
                    "oracle_trust": {"level": "T3_c_differential"},
                    "cases": [],
                },
            )

            tool.execute()
            final = json.loads(tool.execute_final().content)

            self.assertEqual(final["status"], "pass")
            self.assertEqual(final["calls"], 2)


if __name__ == "__main__":
    unittest.main()
