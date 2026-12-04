import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path


SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC_ROOT))

from pipeline.project_discovery import (
    ProjectDiscoverySubmissionTool,
    ProjectDiscoveryValidationTool,
    _ProjectDiscoveryValidationState,
    compact_project_discovery,
    discover_candidate_test_assets,
    discover_project_assets,
    discover_project_with_cc_mini,
    infer_project_root,
    load_cached_project_discovery,
    normalize_project_discovery_candidate,
    normalize_project_discovery_runtime_assets,
    prepare_discovery_workspace,
    replay_discovery_commands,
    validate_project_discovery,
    _build_discovery_prompt,
    _discovery_run_target_environment,
    _evaluate_discovery_content_assertion,
    attach_host_acceptance_evidence,
)


class SequenceAgent:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.discovery_restrictions = []
        self.registered_tools = []

    def register_tools(self, tools):
        self.registered_tools.extend(tools)

    def restrict_to_workspace_for_discovery(
        self,
        workspace_root,
        *,
        allow_dependency_install=False,
    ):
        self.discovery_restrictions.append(
            (str(workspace_root), bool(allow_dependency_install))
        )

    def run_task(self, task, acceptance_criteria=None, extra_notes=""):
        self.calls.append(task)
        return {"final_response": self.responses.pop(0), "error": ""}


class ValidateOnlyAgent:
    def __init__(self, candidate):
        self.candidate = candidate
        self.calls = []
        self.registered_tools = []

    def register_tools(self, tools):
        self.registered_tools.extend(tools)

    def restrict_to_workspace_for_discovery(
        self,
        workspace_root,
        *,
        allow_dependency_install=False,
    ):
        self.workspace_root = Path(workspace_root)

    def run_task(self, task, acceptance_criteria=None, extra_notes=""):
        self.calls.append(task)
        validate = next(
            tool for tool in self.registered_tools if tool.name == "ValidateProjectDiscovery"
        )
        result = validate.execute(discovery=self.candidate)
        assert json.loads(result.content)["status"] == "pass", result.content
        return {"final_response": "validation passed", "error": ""}


def _discovery_candidate(*, status="complete"):
    return {
        "schema_version": 1,
        "status": status,
        "project_kinds": ["command"],
        "analysis": "A deterministic command-line program.",
        "build_targets": [],
        "run_targets": [],
        "existing_tests": [],
        "capabilities": [],
        "dependencies": [],
        "test_points": [
            {
                "id": "prints_version",
                "category": "output",
                "description": "prints a stable version",
                "priority": "required",
                "evidence": ["main.c:1"],
            }
        ],
        "verification_commands": [
            {
                "id": "verify_version_fixture",
                "purpose": "probe",
                "assertion_kind": "returncode_semantics",
                "argv": ["/usr/bin/test", "-f", "README.md"],
                "cwd": ".",
                "env": {},
                "timeout_seconds": 10,
                "repeat": 1,
                "expected_returncodes": [0],
                "test_point_ids": ["prints_version"],
                "replay": True,
            }
        ],
        "blockers": [],
    }


def test_project_discovery_submission_tool_persists_structured_object():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "discovery.json"
        tool = ProjectDiscoverySubmissionTool(path)

        result = tool.execute(discovery={"status": "partial"})

        assert not result.is_error
        assert json.loads(path.read_text(encoding="utf-8")) == {"status": "partial"}


def test_project_discovery_validation_tool_runs_production_clean_replay():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project = root / "project"
        workspace = root / "workspace"
        project.mkdir()
        workspace.mkdir()
        (project / "README.md").write_text("fixture", encoding="utf-8")
        candidate = _discovery_candidate()
        tool = ProjectDiscoveryValidationTool(
            project_root=project,
            source_root=project,
            workspace_root=workspace,
            validation_root=root / "validation",
            allowed_capability_profiles={"loopback"},
            acceptance_entry_source="",
        )

        result = tool.execute(discovery=candidate)

        payload = json.loads(result.content)
        assert not result.is_error
        assert payload["status"] == "pass"
        assert payload["verification_results"][0]["ok"] is True


def test_host_acceptance_evidence_allows_semantic_discovery_without_duplicate_replay():
    candidate = _discovery_candidate()
    candidate["test_points"] = []
    candidate["verification_commands"] = []
    evidence = {
        "schema_version": 1,
        "source": "upstream",
        "project_kind": "library",
        "fingerprint": "sha256:test",
        "cases": [
            {
                "id": "vector_one",
                "disposition": "required",
                "evidence": ["test_vectors/one.json"],
                "input": {"lib_state_in": {"value": 1}, "stdin": ""},
                "expected": {
                    "lib_state_out": {"returns": 2},
                    "stdout": {"pattern": "", "is_regex": False},
                    "stderr": {"pattern": "", "is_regex": False},
                },
            }
        ],
    }

    assert validate_project_discovery(candidate) == (
        "complete discovery requires at least one verification command"
    )
    assert validate_project_discovery(
        candidate,
        configured_project_kind="library",
        host_acceptance_evidence=evidence,
    ) == ""


def test_host_acceptance_evidence_is_the_required_basis_and_not_a_runtime_asset():
    candidate = _discovery_candidate()
    candidate["verification_results"] = [
        {
            "id": "agent_probe",
            "ok": True,
            "verified_test_point_ids": ["prints_version"],
        }
    ]
    candidate["run_targets"] = [
        {
            "id": "program",
            "argv": ["build/program"],
            "cwd": ".",
            "kind": "command",
            "lifecycle": "one_shot",
            "required_assets": ["test_vectors/one.json", "input.txt"],
            "expected_returncodes": [0],
        }
    ]
    evidence = {
        "schema_version": 1,
        "source": "upstream",
        "project_kind": "executable",
        "cases": [
            {
                "id": "one",
                "disposition": "required",
                "evidence": ["test_vectors/one.json"],
                "input": {"argv": [], "stdin": ""},
                "expected": {
                    "rc": 0,
                    "stdout": {"pattern": "ok", "is_regex": False},
                    "stderr": {"pattern": "", "is_regex": False},
                },
            }
        ],
    }

    attached = attach_host_acceptance_evidence(candidate, evidence)

    priorities = {
        point["id"]: point["priority"] for point in attached["test_points"]
    }
    assert priorities == {
        "prints_version": "recommended",
        "host_acceptance:one": "required",
    }
    assert attached["run_targets"][0]["required_assets"] == ["input.txt"]


def test_project_discovery_tool_replay_preserves_project_root_identity():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project = root / "case"
        source = project / "test_case"
        discovery_root = root / "discovery"
        workspace = discovery_root / "workspace"
        source.mkdir(parents=True)
        workspace.mkdir(parents=True)
        candidate = _discovery_candidate()
        candidate["build_targets"] = [
            {
                "id": "build_path_named_library",
                "argv": [
                    "python3",
                    "-c",
                    (
                        "from pathlib import Path; "
                        "p=Path('build') / ('lib' + Path.cwd().parent.name + '.so'); "
                        "p.parent.mkdir(); p.touch()"
                    ),
                ],
                "cwd": "test_case",
                "artifacts": ["test_case/build/libworkspace.so"],
            }
        ]
        candidate["verification_commands"][0]["cwd"] = "test_case"
        (source / "README.md").write_text("fixture", encoding="utf-8")
        tool = ProjectDiscoveryValidationTool(
            project_root=project,
            source_root=source,
            workspace_root=workspace,
            validation_root=discovery_root / "tool-validation",
            allowed_capability_profiles={"loopback"},
            acceptance_entry_source="",
        )

        result = tool.execute(discovery=candidate)

        payload = json.loads(result.content)
        assert not result.is_error, payload
        assert payload["status"] == "pass"
        assert (discovery_root / "tool-validation-call-0001").is_dir()


def test_json_tolerance_compares_nested_numeric_values_without_weakening_json_eq():
    assertion = {
        "type": "json_tolerance",
        "expected": {"rgb": [0.3329443, 6.811047e37], "mode": "protanopia"},
        "actual": {
            "rgb": [0.3329443037509918, 6.811047124327549e37],
            "mode": "protanopia",
        },
        "absolute_tolerance": 1e-7,
        "relative_tolerance": 1e-6,
    }

    matched, error = _evaluate_discovery_content_assertion(assertion)
    exact_matched, _ = _evaluate_discovery_content_assertion(
        {
            "type": "json_eq",
            "expected": assertion["expected"],
            "actual": assertion["actual"],
        }
    )

    assert matched, error
    assert not exact_matched


def test_project_discovery_submission_requires_same_session_validation():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project = root / "project"
        workspace = root / "workspace"
        project.mkdir()
        workspace.mkdir()
        (project / "README.md").write_text("fixture", encoding="utf-8")
        state = _ProjectDiscoveryValidationState()
        submit = ProjectDiscoverySubmissionTool(
            workspace / "discovery.json",
            validation_state=state,
        )
        validate = ProjectDiscoveryValidationTool(
            project_root=project,
            source_root=project,
            workspace_root=workspace,
            validation_root=root / "tool-validation",
            allowed_capability_profiles={"loopback"},
            acceptance_entry_source="",
            validation_state=state,
        )
        candidate = _discovery_candidate()

        before_validation = submit.execute(discovery=candidate)
        validation = validate.execute(discovery=candidate)
        changed_candidate = json.loads(json.dumps(candidate))
        changed_candidate["analysis"] = "changed after validation"
        changed_submission = submit.execute(discovery=changed_candidate)
        accepted_submission = submit.execute(discovery=candidate)

        assert before_validation.is_error
        assert "ValidateProjectDiscovery" in before_validation.content
        assert not validation.is_error
        assert changed_submission.is_error
        assert "changed" in changed_submission.content
        assert not accepted_submission.is_error


def test_build_artifacts_are_metadata_not_a_second_acceptance_contract():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project = root / "project"
        workspace = root / "workspace"
        project.mkdir()
        workspace.mkdir()
        candidate = _discovery_candidate()
        candidate["build_targets"] = [
            {
                "id": "configure",
                "argv": [
                    "python3",
                    "-c",
                    "from pathlib import Path; Path('build').mkdir(); Path('build/configured').touch()",
                ],
                "artifacts": ["build/program"],
            },
            {
                "id": "build",
                "argv": [
                    "python3",
                    "-c",
                    "from pathlib import Path; Path('build/program').touch(); "
                    "Path('README.md').touch()",
                ],
                "artifacts": ["build/program"],
            },
        ]

        results, error = replay_discovery_commands(
            candidate,
            project_root=project,
            source_root=project,
            agent_workspace=workspace,
            replay_root=root / "replay",
        )

        assert results[0]["ok"] is True
        assert error == ""


def test_build_command_failure_stops_verification_replay():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project = root / "project"
        workspace = root / "workspace"
        project.mkdir()
        workspace.mkdir()
        candidate = _discovery_candidate()
        candidate["build_targets"] = [
            {
                "id": "build",
                "argv": ["python3", "-c", "raise SystemExit(2)"],
            }
        ]

        results, error = replay_discovery_commands(
            candidate,
            project_root=project,
            source_root=project,
            agent_workspace=workspace,
            replay_root=root / "replay",
        )

        assert results == []
        assert "build target build failed" in error


def test_replay_removes_copied_cmake_build_state_before_building():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project = root / "project"
        workspace = root / "workspace"
        (project / "build-translate" / "CMakeFiles").mkdir(parents=True)
        (project / "build-translate" / "CMakeCache.txt").write_text(
            f"CMAKE_HOME_DIRECTORY:INTERNAL={project}\n",
            encoding="utf-8",
        )
        (project / "build-translate" / "CMakeFiles" / "stale").touch()
        workspace.mkdir()
        candidate = _discovery_candidate()
        candidate["build_targets"] = [
            {
                "id": "clean_build",
                "argv": [
                    "python3",
                    "-c",
                    "from pathlib import Path; "
                    "assert not Path('build-translate/CMakeCache.txt').exists(); "
                    "Path('fixture.txt').write_text('version: 7\\n'); "
                    "Path('README.md').write_text('ready\\n')",
                ],
                "artifacts": ["fixture.txt"],
            }
        ]

        results, error = replay_discovery_commands(
            candidate,
            project_root=project,
            source_root=project,
            agent_workspace=workspace,
            replay_root=root / "replay",
        )

        assert error == ""
        assert results[0]["ok"] is True


class ProjectDiscoveryTest(unittest.TestCase):
    def test_run_target_rejects_unresolvable_executable_before_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "src" / "raytrace").write_text("#!/bin/sh\n", encoding="utf-8")
            (root / "src" / "raytrace").chmod(0o755)

            environment, error = _discovery_run_target_environment(
                {
                    "argv": ["src/raytrace"],
                    "cwd": "src",
                },
                replay_root=root,
                replay_source=root / "src",
            )

            self.assertEqual(environment, {})
            self.assertIn("does not exist or is not executable", error)

    def test_minimal_discovery_candidate_receives_pipeline_defaults(self):
        candidate = {
            "status": "complete",
            "project_kinds": ["command"],
            "analysis": "A deterministic command-line program.",
            "test_points": [
                {
                    "id": "runs",
                    "description": "The program exits successfully.",
                    "priority": "required",
                    "evidence": ["main.c:1"],
                }
            ],
            "verification_commands": [
                {
                    "id": "verify_runs",
                    "assertion_kind": "returncode_semantics",
                    "argv": ["/usr/bin/true"],
                    "test_point_ids": ["runs"],
                }
            ],
        }

        normalized = normalize_project_discovery_candidate(candidate)

        self.assertEqual(validate_project_discovery(candidate), "")
        self.assertNotIn("schema_version", candidate)
        self.assertEqual(normalized["schema_version"], 1)
        self.assertEqual(normalized["build_targets"], [])
        self.assertEqual(normalized["run_targets"], [])
        self.assertEqual(normalized["verification_commands"][0]["cwd"], ".")
        self.assertEqual(normalized["verification_commands"][0]["env"], {})
        self.assertEqual(
            normalized["verification_commands"][0]["expected_returncodes"],
            [0],
        )
        self.assertTrue(normalized["verification_commands"][0]["replay"])

    def test_runtime_assets_exclude_build_outputs_and_run_executable(self):
        discovery = _discovery_candidate()
        discovery["build_targets"] = [
            {
                "id": "build",
                "argv": ["cc", "-o", "_discovery/program", "main.c"],
                "cwd": ".",
                "artifacts": ["_discovery/program"],
            }
        ]
        discovery["run_targets"] = [
            {
                "id": "main",
                "argv": ["_discovery/program", "--check"],
                "cwd": ".",
                "kind": "command",
                "lifecycle": "short_lived",
                "required_assets": [
                    "_discovery/program",
                    "./_discovery/program",
                    "fixtures/input.txt",
                    "fixtures/input.txt",
                ],
            }
        ]

        normalized = normalize_project_discovery_runtime_assets(discovery)
        compact = compact_project_discovery(discovery)

        self.assertEqual(
            normalized["run_targets"][0]["required_assets"],
            ["fixtures/input.txt"],
        )
        self.assertEqual(
            compact["run_targets"][0]["required_assets"],
            ["fixtures/input.txt"],
        )

    def test_optional_function_refs_are_validated_and_preserved_for_later_binding(self):
        discovery = _discovery_candidate()
        discovery["test_points"][0]["function_refs"] = ["fnref:main#main"]

        self.assertEqual(validate_project_discovery(discovery), "")
        compact = compact_project_discovery(discovery)

        self.assertEqual(
            compact["test_points"][0]["function_refs"],
            ["fnref:main#main"],
        )

    def test_discovery_prompt_requires_structured_external_state_observations(self):
        prompt = _build_discovery_prompt(
            workspace_root=Path("/tmp/discovery-workspace"),
            workspace_source_root=Path("/tmp/discovery-workspace/src"),
            candidate_path=Path("/tmp/discovery-workspace/_discovery/discovery.json"),
            inventory={"assets": []},
            allow_dependency_install=False,
            allowed_capability_profiles={"loopback"},
        )

        self.assertIn("外部状态", prompt)
        self.assertIn("结构化值", prompt)
        self.assertIn("json_eq", prompt)
        self.assertIn("expected", prompt)
        self.assertIn("actual", prompt)
        self.assertIn("进程存活", prompt)
        self.assertIn("function_refs", prompt)
        self.assertIn("test_vectors", prompt)
        self.assertIn("比较精度", prompt)
        self.assertIn("不得自行放宽", prompt)

    def test_library_discovery_prompt_avoids_fake_process_targets(self):
        prompt = _build_discovery_prompt(
            workspace_root=Path("/tmp/discovery-workspace"),
            workspace_source_root=Path("/tmp/discovery-workspace/src"),
            candidate_path=Path("/tmp/discovery-workspace/_discovery/discovery.json"),
            inventory={"assets": []},
            allow_dependency_install=False,
            allowed_capability_profiles={"loopback"},
            configured_project_kind="library",
        )

        self.assertIn("run_targets 通常应为空", prompt)
        self.assertIn("build_only 必须省略 run_target_id", prompt)

    def test_runtime_asset_that_is_also_build_artifact_is_preserved(self):
        discovery = _discovery_candidate()
        discovery["build_targets"] = [
            {
                "id": "build",
                "argv": ["make"],
                "cwd": ".",
                "artifacts": ["server/cpkthttp", "server/index.html"],
            }
        ]
        discovery["run_targets"] = [
            {
                "id": "server",
                "argv": ["./cpkthttp"],
                "cwd": "server",
                "kind": "service",
                "lifecycle": "long_running",
                "required_assets": ["index.html"],
                "interaction_contract": {
                    "transport": "tcp",
                    "observed_sequence": ["client_connect", "server_send"],
                    "client_input_before_first_output": False,
                    "evidence": ["harness.py"],
                },
            }
        ]

        normalized = normalize_project_discovery_runtime_assets(discovery)

        self.assertEqual(normalized["run_targets"][0]["required_assets"], ["index.html"])

    def test_infers_parent_for_conventional_src_but_keeps_project_style_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            source = project / "src"
            source.mkdir(parents=True)
            (project / "Makefile").write_text("all:\n\ttrue\n", encoding="utf-8")
            (project / "README.md").write_text("project", encoding="utf-8")
            (source / "main.c").write_text("int main(void) { return 0; }", encoding="utf-8")

            self.assertEqual(infer_project_root(source), project.resolve())
            self.assertEqual(infer_project_root(project), project.resolve())

    def test_recursive_inventory_finds_arbitrarily_named_test_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            unusual = project / "qa" / "nested" / "verify_behavior.py"
            unusual.parent.mkdir(parents=True)
            unusual.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            (project / "tmp").mkdir()
            (project / "tmp" / "fixture.bin").write_bytes(b"fixture")
            pipeline_output = project / "Output" / "Output"
            pipeline_output.mkdir(parents=True)
            (pipeline_output / "app.log").write_text("generated", encoding="utf-8")
            (project / "main.c").write_text("int main(void) { return 0; }", encoding="utf-8")

            inventory = discover_project_assets(project)
            candidates = discover_candidate_test_assets(inventory)

            self.assertIn(unusual.resolve(), candidates)
            self.assertIn("tmp/fixture.bin", {item["path"] for item in inventory["assets"]})
            self.assertNotIn("Output/Output/app.log", {item["path"] for item in inventory["assets"]})

    def test_inventory_treats_public_test_vectors_as_reusable_tests(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            vectors = project / "test_vectors"
            vectors.mkdir()
            vector = vectors / "1.json"
            vector.write_text('{"input": 1, "output": 2}\n', encoding="utf-8")
            runner = project / "runner" / "src"
            runner.mkdir(parents=True)
            (runner / "main.rs").write_text("fn main() {}\n", encoding="utf-8")
            source = project / "test_case" / "src"
            source.mkdir(parents=True)
            (source / "main.c").write_text("int value(void) { return 2; }\n", encoding="utf-8")

            inventory = discover_project_assets(project, source_root=project / "test_case")
            candidates = discover_candidate_test_assets(inventory)

            self.assertIn(vector.resolve(), candidates)
            roles = {item["path"]: item["role"] for item in inventory["assets"]}
            self.assertEqual(roles["test_vectors/1.json"], "test")

    def test_workspace_rebuild_removes_stale_tool_validation_replays(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            discovery_root = root / "discovery"
            project.mkdir()
            (project / "main.c").write_text(
                "int main(void) { return 0; }\n",
                encoding="utf-8",
            )
            stale = discovery_root / "tool-validation" / "call-0001"
            stale.mkdir(parents=True)
            (stale / "result.json").write_text("{}", encoding="utf-8")

            prepare_discovery_workspace(project, discovery_root)

            self.assertFalse((discovery_root / "tool-validation").exists())

    def test_inventory_reuses_selected_compile_target_and_fingerprints_its_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            source = project / "main.c"
            source.write_text("int main(void) { return 0; }\n", encoding="utf-8")
            base_manifest = {
                "schema_version": 1,
                "status": "pass",
                "target": "app",
                "selection_method": "cmake_file_api",
                "artifact": str(project / "build/app"),
                "compile_database_sha256": "db-one",
                "source_files": [str(source)],
                "build_metadata": {"kind": "cmake_file_api", "sha256": "build-one"},
                "compile_entries": [{"file": str(source), "semantic_environment": {}}],
            }

            first = discover_project_assets(project, target_manifest=base_manifest)
            changed_manifest = dict(base_manifest, target="alternate")
            second = discover_project_assets(project, target_manifest=changed_manifest)

            self.assertEqual(first["target_manifest"]["target"], "app")
            self.assertEqual(first["target_manifest"]["source_files"], [str(source)])
            self.assertNotIn("compile_entries", first["target_manifest"])
            self.assertNotEqual(first["fingerprint"], second["fingerprint"])

    def test_complete_discovery_requires_replay_evidence_for_required_points(self):
        candidate = _discovery_candidate()
        candidate["verification_commands"][0]["test_point_ids"] = []

        error = validate_project_discovery(candidate)

        self.assertIn("without replay evidence", error)

    def test_non_blocked_discovery_cannot_downgrade_every_point_to_recommended(self):
        candidate = _discovery_candidate()
        candidate["test_points"][0]["priority"] = "recommended"

        error = validate_project_discovery(candidate)

        self.assertIn("at least one required", error)

    def test_service_discovery_requires_and_preserves_observed_interaction_contract(self):
        candidate = _discovery_candidate()
        candidate["run_targets"] = [
            {
                "id": "server",
                "kind": "service",
                "argv": ["./server"],
                "cwd": ".",
                "lifecycle": "long_running",
            }
        ]

        missing = validate_project_discovery(candidate)
        self.assertIn("interaction_contract", missing)

        contract = {
            "transport": "tcp",
            "observed_sequence": ["client_connect", "server_send", "client_read"],
            "client_input_before_first_output": False,
            "evidence": ["_discovery/harness.py"],
        }
        candidate["run_targets"][0]["interaction_contract"] = contract
        valid = validate_project_discovery(candidate)
        self.assertEqual(valid, "")
        compact = compact_project_discovery(candidate)
        self.assertEqual(compact["run_targets"][0]["interaction_contract"], contract)

    def test_compact_discovery_retains_replayable_build_targets(self):
        candidate = _discovery_candidate()
        candidate["build_targets"] = [
            {
                "id": "main",
                "argv": ["cc", "main.c", "-o", "program"],
                "cwd": "src",
                "artifacts": ["src/program"],
                "evidence": ["Makefile"],
            }
        ]

        compact = compact_project_discovery(candidate)

        self.assertEqual(
            compact["build_targets"],
            [
                {
                    "id": "main",
                    "argv": ["cc", "main.c", "-o", "program"],
                    "cwd": "src",
                    "artifacts": ["src/program"],
                    "env": {},
                    "timeout_seconds": 300,
                }
            ],
        )

    def test_dependency_install_is_not_a_verification_command(self):
        candidate = _discovery_candidate()
        candidate["verification_commands"][0]["argv"] = ["apt-get", "install", "make"]

        error = validate_project_discovery(candidate)

        self.assertIn("dependencies", error)

    def test_privileged_replay_requires_explicit_capability_profile(self):
        candidate = _discovery_candidate()
        candidate["verification_commands"][0]["argv"] = ["mount", "-a"]

        denied = validate_project_discovery(candidate)
        allowed = validate_project_discovery(candidate, allowed_capability_profiles={"mount"})

        self.assertIn("disabled capability profile", denied)
        self.assertEqual(allowed, "")

    def test_replays_commands_in_a_clean_project_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            workspace = root / "agent"
            project.mkdir()
            workspace.mkdir()
            (workspace / "_discovery").mkdir()
            (project / "README.md").write_text("fixture", encoding="utf-8")

            results, error = replay_discovery_commands(
                _discovery_candidate(),
                project_root=project,
                source_root=project,
                agent_workspace=workspace,
                replay_root=root / "replay",
            )

            self.assertEqual(error, "")
            self.assertTrue(results[0]["ok"])
            self.assertTrue((root / "replay" / "agent" / "README.md").is_file())

    def test_discovery_workspace_contains_managed_process_helper(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            (project / "main.c").write_text("int main(void) { return 0; }\n", encoding="utf-8")

            from pipeline.project_discovery import prepare_discovery_workspace

            workspace = prepare_discovery_workspace(project, root / "discovery")
            helper = workspace / "_discovery" / "managed_process.py"
            self.assertTrue(helper.is_file())
            self.assertIn("class ManagedProcess", helper.read_text(encoding="utf-8"))

    def test_self_check_requires_structured_assertion_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            workspace = root / "agent"
            project.mkdir()
            workspace.mkdir()
            (workspace / "_discovery").mkdir()
            candidate = _discovery_candidate()
            candidate["verification_commands"][0]["assertion_kind"] = "self_check"

            results, error = replay_discovery_commands(
                candidate,
                project_root=project,
                source_root=project,
                agent_workspace=workspace,
                replay_root=root / "replay",
            )

            self.assertFalse(results[0]["ok"])
            self.assertEqual(results[0]["verified_test_point_ids"], [])
            self.assertIn("assertion report is missing", error)

    def test_self_check_requires_content_assertions_for_every_linked_test_point(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            workspace = root / "agent"
            project.mkdir()
            generated = workspace / "_discovery"
            generated.mkdir(parents=True)
            (generated / "check.py").write_text(
                "import json, os, pathlib\n"
                "report = {\n"
                "  'status': 'pass',\n"
                "  'assertions': [{\n"
                "    'name': 'version_text',\n"
                "    'type': 'stdout_contains',\n"
                "    'ok': True,\n"
                "    'test_point_ids': ['prints_version'],\n"
                "    'expected': 'version: 7',\n"
                "    'actual': 'version: 7',\n"
                "  }],\n"
                "}\n"
                "pathlib.Path(os.environ['BLACKBOX_REPORT_JSON']).write_text(json.dumps(report))\n",
                encoding="utf-8",
            )
            candidate = _discovery_candidate()
            candidate["test_points"].append(
                {
                    "id": "prints_help",
                    "category": "output",
                    "description": "prints stable help",
                    "priority": "required",
                    "evidence": ["main.c:2"],
                }
            )
            command = candidate["verification_commands"][0]
            command["assertion_kind"] = "self_check"
            command["argv"] = ["python3", "{project_root}/_discovery/check.py"]
            command["test_point_ids"] = ["prints_version", "prints_help"]

            results, error = replay_discovery_commands(
                candidate,
                project_root=project,
                source_root=project,
                agent_workspace=workspace,
                replay_root=root / "replay",
            )

            self.assertFalse(results[0]["ok"])
            self.assertEqual(
                results[0]["verified_test_point_ids"],
                ["prints_version"],
            )
            self.assertIn("prints_help", error)
            self.assertIn("no passing content assertion", error)

    def test_self_check_uses_command_level_test_points_when_assertions_omit_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            workspace = root / "agent"
            project.mkdir()
            generated = workspace / "_discovery"
            generated.mkdir(parents=True)
            (generated / "check.py").write_text(
                "import json, os, pathlib\n"
                "report = {'assertions': [\n"
                "  {'name': 'vector_1', 'expected': 1, 'actual': 1},\n"
                "  {'name': 'vector_2', 'expected': 2, 'actual': 2},\n"
                "]}\n"
                "pathlib.Path(os.environ['BLACKBOX_REPORT_JSON']).write_text(json.dumps(report))\n",
                encoding="utf-8",
            )
            candidate = _discovery_candidate()
            candidate["test_points"].append(
                {
                    "id": "prints_help",
                    "description": "prints stable help",
                    "priority": "required",
                    "evidence": ["main.c:2"],
                }
            )
            command = candidate["verification_commands"][0]
            command["assertion_kind"] = "self_check"
            command["argv"] = ["python3", "{project_root}/_discovery/check.py"]
            command["test_point_ids"] = ["prints_version", "prints_help"]

            results, error = replay_discovery_commands(
                candidate,
                project_root=project,
                source_root=project,
                agent_workspace=workspace,
                replay_root=root / "replay",
            )

            self.assertEqual(error, "")
            self.assertTrue(results[0]["ok"])
            self.assertEqual(
                results[0]["verified_test_point_ids"],
                ["prints_help", "prints_version"],
            )

    def test_self_check_does_not_infer_links_from_assertion_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            workspace = root / "agent"
            project.mkdir()
            generated = workspace / "_discovery"
            generated.mkdir(parents=True)
            (generated / "check.py").write_text(
                "import json, os, pathlib\n"
                "report = {'assertions': [\n"
                "  {'name': 'prints_version', 'expected': 1, 'actual': 1},\n"
                "  {'name': 'another_vector', 'expected': 2, 'actual': 2},\n"
                "]}\n"
                "pathlib.Path(os.environ['BLACKBOX_REPORT_JSON']).write_text(json.dumps(report))\n",
                encoding="utf-8",
            )
            candidate = _discovery_candidate()
            candidate["test_points"].append(
                {
                    "id": "prints_help",
                    "description": "prints stable help",
                    "priority": "required",
                    "evidence": ["main.c:2"],
                }
            )
            command = candidate["verification_commands"][0]
            command["assertion_kind"] = "self_check"
            command["argv"] = ["python3", "{project_root}/_discovery/check.py"]
            command["test_point_ids"] = ["prints_version", "prints_help"]

            results, error = replay_discovery_commands(
                candidate,
                project_root=project,
                source_root=project,
                agent_workspace=workspace,
                replay_root=root / "replay",
            )

            self.assertEqual(error, "")
            self.assertTrue(results[0]["ok"])
            self.assertEqual(
                results[0]["verified_test_point_ids"],
                ["prints_help", "prints_version"],
            )

    def test_self_check_report_controls_compact_verified_test_points(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            workspace = root / "agent"
            project.mkdir()
            generated = workspace / "_discovery"
            generated.mkdir(parents=True)
            (generated / "check.py").write_text(
                "import json, os, pathlib\n"
                "report = {\n"
                "  'status': 'pass',\n"
                "  'assertions': [{\n"
                "    'name': 'version_text',\n"
                "    'type': 'stdout_contains',\n"
                "    'ok': True,\n"
                "    'test_point_ids': ['prints_version'],\n"
                "    'expected': 'version: 7',\n"
                "    'actual': 'version: 7',\n"
                "  }],\n"
                "}\n"
                "pathlib.Path(os.environ['BLACKBOX_REPORT_JSON']).write_text(json.dumps(report))\n",
                encoding="utf-8",
            )
            candidate = _discovery_candidate()
            candidate["verification_commands"][0]["assertion_kind"] = "self_check"
            candidate["verification_commands"][0]["argv"] = [
                "python3",
                "{project_root}/_discovery/check.py",
            ]

            results, error = replay_discovery_commands(
                candidate,
                project_root=project,
                source_root=project,
                agent_workspace=workspace,
                replay_root=root / "replay",
            )
            candidate["verification_results"] = results
            compact = compact_project_discovery(candidate)

            self.assertEqual(error, "")
            self.assertTrue(results[0]["ok"])
            self.assertEqual(
                results[0]["verified_test_point_ids"],
                ["prints_version"],
            )
            self.assertTrue(compact["test_points"][0]["verified_on_c"])

    def test_self_check_recomputes_content_assertion_instead_of_trusting_ok(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            workspace = root / "agent"
            project.mkdir()
            generated = workspace / "_discovery"
            generated.mkdir(parents=True)
            (generated / "check.py").write_text(
                "import json, os, pathlib\n"
                "report = {'status': 'pass', 'assertions': [{\n"
                "  'name': 'version_text', 'type': 'stdout_contains', 'ok': True,\n"
                "  'test_point_ids': ['prints_version'],\n"
                "  'expected': 'version: 7', 'actual': 'present',\n"
                "}]}\n"
                "pathlib.Path(os.environ['BLACKBOX_REPORT_JSON']).write_text(json.dumps(report))\n",
                encoding="utf-8",
            )
            candidate = _discovery_candidate()
            command = candidate["verification_commands"][0]
            command["assertion_kind"] = "self_check"
            command["argv"] = ["python3", "{project_root}/_discovery/check.py"]

            results, error = replay_discovery_commands(
                candidate,
                project_root=project,
                source_root=project,
                agent_workspace=workspace,
                replay_root=root / "replay",
            )

            self.assertFalse(results[0]["ok"])
            self.assertEqual(results[0]["verified_test_point_ids"], [])
            self.assertIn("content assertion version_text failed", error)
            self.assertIn("expected value is not contained in actual", error)

    def test_self_check_accepts_minimal_scalar_assertion_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            workspace = root / "agent"
            project.mkdir()
            generated = workspace / "_discovery"
            generated.mkdir(parents=True)
            (generated / "check.py").write_text(
                "import json, os, pathlib\n"
                "report = {'assertions': [{\n"
                "  'name': 'prints_version',\n"
                "  'expected': 'PASS', 'actual': 'PASS',\n"
                "}]}\n"
                "pathlib.Path(os.environ['BLACKBOX_REPORT_JSON']).write_text(json.dumps(report))\n",
                encoding="utf-8",
            )
            candidate = _discovery_candidate()
            command = candidate["verification_commands"][0]
            command["assertion_kind"] = "self_check"
            command["argv"] = ["python3", "{project_root}/_discovery/check.py"]

            results, error = replay_discovery_commands(
                candidate,
                project_root=project,
                source_root=project,
                agent_workspace=workspace,
                replay_root=root / "replay",
            )

            self.assertEqual(error, "")
            self.assertTrue(results[0]["ok"])
            self.assertEqual(results[0]["verified_test_point_ids"], ["prints_version"])

    def test_self_check_accepts_exact_structural_artifact_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            workspace = root / "agent"
            project.mkdir()
            generated = workspace / "_discovery"
            generated.mkdir(parents=True)
            (generated / "check.py").write_text(
                "import json, os, pathlib\n"
                "report = {'assertions': [{\n"
                "  'name': 'prints_version', 'type': 'artifact_properties',\n"
                "  'expected': {'width': 16, 'height': 16},\n"
                "  'actual': {'width': 16, 'height': 16},\n"
                "}]}\n"
                "pathlib.Path(os.environ['BLACKBOX_REPORT_JSON']).write_text(json.dumps(report))\n",
                encoding="utf-8",
            )
            candidate = _discovery_candidate()
            command = candidate["verification_commands"][0]
            command["assertion_kind"] = "self_check"
            command["argv"] = ["python3", "{project_root}/_discovery/check.py"]

            results, error = replay_discovery_commands(
                candidate,
                project_root=project,
                source_root=project,
                agent_workspace=workspace,
                replay_root=root / "replay",
            )

            self.assertEqual(error, "")
            self.assertTrue(results[0]["ok"])

    def test_self_check_accepts_exact_artifact_properties(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            workspace = root / "agent"
            project.mkdir()
            generated = workspace / "_discovery"
            generated.mkdir(parents=True)
            (generated / "check.py").write_text(
                "import json, os, pathlib\n"
                "report = {'status': 'pass', 'assertions': [{\n"
                "  'name': 'artifact_shape', 'type': 'artifact_properties', 'ok': True,\n"
                "  'test_point_ids': ['prints_version'],\n"
                "  'expected': {'width': 16, 'height': 16},\n"
                "  'actual': {'width': 16, 'height': 16},\n"
                "}]}\n"
                "pathlib.Path(os.environ['BLACKBOX_REPORT_JSON']).write_text(json.dumps(report))\n",
                encoding="utf-8",
            )
            candidate = _discovery_candidate()
            command = candidate["verification_commands"][0]
            command["assertion_kind"] = "self_check"
            command["argv"] = ["python3", "{project_root}/_discovery/check.py"]

            results, error = replay_discovery_commands(
                candidate,
                project_root=project,
                source_root=project,
                agent_workspace=workspace,
                replay_root=root / "replay",
            )

            self.assertTrue(results[0]["ok"])
            self.assertEqual(results[0]["verified_test_point_ids"], ["prints_version"])
            self.assertEqual(error, "")

    def test_self_check_accepts_artifact_content_metric_threshold(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            workspace = root / "agent"
            project.mkdir()
            generated = workspace / "_discovery"
            generated.mkdir(parents=True)
            (generated / "check.py").write_text(
                "import json, os, pathlib\n"
                "report = {'status': 'pass', 'assertions': [{\n"
                "  'name': 'artifact_content', 'type': 'artifact_properties', 'ok': True,\n"
                "  'test_point_ids': ['prints_version'],\n"
                "  'expected': {'min_unique_bytes': 2, 'max_byte_frequency_ratio': 0.9},\n"
                "  'actual': {'unique_bytes': 7, 'byte_frequency_ratio': 0.4},\n"
                "}]}\n"
                "pathlib.Path(os.environ['BLACKBOX_REPORT_JSON']).write_text(json.dumps(report))\n",
                encoding="utf-8",
            )
            candidate = _discovery_candidate()
            command = candidate["verification_commands"][0]
            command["assertion_kind"] = "self_check"
            command["argv"] = ["python3", "{project_root}/_discovery/check.py"]

            results, error = replay_discovery_commands(
                candidate,
                project_root=project,
                source_root=project,
                agent_workspace=workspace,
                replay_root=root / "replay",
            )

            self.assertEqual(error, "")
            self.assertTrue(results[0]["ok"])
            self.assertEqual(results[0]["verified_test_point_ids"], ["prints_version"])

    def test_self_check_receives_structured_run_target_environment(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            workspace = root / "agent"
            project.mkdir()
            generated = workspace / "_discovery"
            generated.mkdir(parents=True)
            program = project / "program"
            program.write_text(
                "#!/usr/bin/env bash\nprintf 'version: 7\\n'\n",
                encoding="utf-8",
            )
            program.chmod(0o755)
            (generated / "check.py").write_text(
                "import json, os, pathlib, subprocess\n"
                "argv = json.loads(os.environ['BLACKBOX_TARGET_ARGV_JSON'])\n"
                "result = subprocess.run(argv, cwd=os.environ['BLACKBOX_TARGET_CWD'], "
                "capture_output=True, text=True)\n"
                "ok = result.returncode == 0 and 'version: 7' in result.stdout\n"
                "report = {'status': 'pass' if ok else 'fail', 'assertions': [{\n"
                "  'name': 'version_text', 'type': 'stdout_contains', 'ok': ok,\n"
                "  'test_point_ids': ['prints_version'],\n"
                "  'expected': 'version: 7', 'actual': result.stdout,\n"
                "}]}\n"
                "pathlib.Path(os.environ['BLACKBOX_REPORT_JSON']).write_text(json.dumps(report))\n",
                encoding="utf-8",
            )
            candidate = _discovery_candidate()
            candidate["run_targets"] = [
                {
                    "id": "main",
                    "argv": ["./program"],
                    "cwd": ".",
                    "kind": "command",
                    "lifecycle": "one_shot",
                }
            ]
            command = candidate["verification_commands"][0]
            command["assertion_kind"] = "self_check"
            command["run_target_id"] = "main"
            command["argv"] = ["python3", "{project_root}/_discovery/check.py"]

            self.assertEqual(validate_project_discovery(candidate), "")
            results, error = replay_discovery_commands(
                candidate,
                project_root=project,
                source_root=project,
                agent_workspace=workspace,
                replay_root=root / "replay",
            )

            self.assertEqual(error, "")
            self.assertTrue(results[0]["ok"])
            self.assertEqual(
                results[0]["verified_test_point_ids"],
                ["prints_version"],
            )
            self.assertEqual(len(results[0]["runs"][0]["target_invocations"]), 1)
            self.assertEqual(
                results[0]["runs"][0]["target_invocations"][0]["returncode"],
                0,
            )

    def test_self_check_with_test_points_requires_run_target(self):
        candidate = _discovery_candidate()
        candidate["verification_commands"][0]["assertion_kind"] = "self_check"

        error = validate_project_discovery(candidate)

        self.assertIn("requires run_target_id", error)

    def test_library_self_check_does_not_require_executable_run_target(self):
        candidate = _discovery_candidate()
        candidate["project_kinds"] = ["library"]
        candidate["verification_commands"][0]["assertion_kind"] = "self_check"

        library_error = validate_project_discovery(
            candidate,
            configured_project_kind="library",
        )
        executable_error = validate_project_discovery(
            candidate,
            configured_project_kind="executable",
        )

        self.assertEqual(library_error, "")
        self.assertIn("requires run_target_id", executable_error)

    def test_verification_command_accepts_optional_source_evidence(self):
        candidate = _discovery_candidate()
        candidate["verification_commands"][0]["evidence"] = [
            "Makefile: build target",
            "tests/check.c: semantic assertion",
        ]

        error = validate_project_discovery(candidate)

        self.assertEqual(error, "")

    def test_library_self_check_clean_replay_loads_built_shared_library_without_launcher(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            workspace = root / "agent"
            generated = workspace / "_discovery"
            project.mkdir()
            generated.mkdir(parents=True)
            (project / "lib.c").write_text(
                "int answer(void) { return 42; }\n",
                encoding="utf-8",
            )
            (generated / "check.py").write_text(
                "import ctypes, json, os, pathlib\n"
                "root = pathlib.Path(__file__).resolve().parents[1]\n"
                "library = ctypes.CDLL(str(root / 'libanswer.so'))\n"
                "library.answer.restype = ctypes.c_int\n"
                "actual = library.answer()\n"
                "report = {'status': 'pass' if actual == 42 else 'fail', 'assertions': [{\n"
                "  'name': 'answer', 'type': 'json_eq', 'ok': actual == 42,\n"
                "  'test_point_ids': ['library_answer'], 'expected': 42, 'actual': actual,\n"
                "}]}\n"
                "pathlib.Path(os.environ['BLACKBOX_REPORT_JSON']).write_text(json.dumps(report))\n",
                encoding="utf-8",
            )
            candidate = _discovery_candidate()
            candidate["project_kinds"] = ["library"]
            candidate["build_targets"] = [
                {
                    "id": "build_library",
                    "argv": ["cc", "-shared", "-fPIC", "-o", "libanswer.so", "lib.c"],
                    "cwd": ".",
                    "artifacts": ["libanswer.so"],
                }
            ]
            candidate["test_points"] = [
                {
                    "id": "library_answer",
                    "description": "The exported API returns its result.",
                    "priority": "required",
                    "evidence": ["lib.c:1"],
                }
            ]
            candidate["verification_commands"] = [
                {
                    "id": "check_library",
                    "assertion_kind": "self_check",
                    "argv": ["python3", "{project_root}/_discovery/check.py"],
                    "test_point_ids": ["library_answer"],
                }
            ]

            validation_error = validate_project_discovery(
                candidate,
                configured_project_kind="library",
            )
            results, replay_error = replay_discovery_commands(
                candidate,
                project_root=project,
                source_root=project,
                agent_workspace=workspace,
                replay_root=root / "replay",
            )

            self.assertEqual(validation_error, "")
            self.assertEqual(replay_error, "")
            self.assertTrue(results[0]["ok"])
            self.assertEqual(results[0]["verified_test_point_ids"], ["library_answer"])
            self.assertNotIn("target_invocations", results[0]["runs"][0])

    def test_library_api_target_binding_does_not_require_process_launcher(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            workspace = root / "agent"
            generated = workspace / "_discovery"
            project.mkdir()
            generated.mkdir(parents=True)
            (generated / "check.py").write_text(
                "import json, os, pathlib\n"
                "report = {'status': 'pass', 'assertions': [{\n"
                "  'name': 'answer', 'type': 'json_eq', 'ok': True,\n"
                "  'test_point_ids': ['library_answer'], 'expected': 42, 'actual': 42,\n"
                "}]}\n"
                "pathlib.Path(os.environ['BLACKBOX_REPORT_JSON']).write_text(json.dumps(report))\n",
                encoding="utf-8",
            )
            candidate = _discovery_candidate()
            candidate["project_kinds"] = ["library"]
            candidate["run_targets"] = [
                {
                    "id": "library_api",
                    "kind": "library",
                    "lifecycle": "api",
                    "argv": ["/bin/true"],
                }
            ]
            candidate["test_points"] = [
                {
                    "id": "library_answer",
                    "description": "The library API returns its result.",
                    "priority": "required",
                    "evidence": ["lib.c:1"],
                }
            ]
            candidate["verification_commands"] = [
                {
                    "id": "check_library",
                    "assertion_kind": "self_check",
                    "argv": ["python3", "{project_root}/_discovery/check.py"],
                    "test_point_ids": ["library_answer"],
                    "run_target_id": "library_api",
                }
            ]

            normalized = normalize_project_discovery_candidate(candidate)
            results, error = replay_discovery_commands(
                normalized,
                project_root=project,
                source_root=project,
                agent_workspace=workspace,
                replay_root=root / "replay",
            )

            self.assertNotIn("run_target_id", normalized["verification_commands"][0])
            self.assertEqual(error, "")
            self.assertTrue(results[0]["ok"])

    def test_build_only_binding_is_normalized_without_target_launcher(self):
        candidate = _discovery_candidate()
        candidate["run_targets"] = [
            {
                "id": "main",
                "kind": "command",
                "lifecycle": "one_shot",
                "argv": ["./program"],
            }
        ]
        candidate["verification_commands"][0].update(
            {
                "assertion_kind": "build_only",
                "test_point_ids": [],
                "run_target_id": "main",
            }
        )

        normalized = normalize_project_discovery_candidate(candidate)

        self.assertNotIn("run_target_id", normalized["verification_commands"][0])

    def test_self_check_must_invoke_pipeline_target_launcher(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            workspace = root / "agent"
            project.mkdir()
            generated = workspace / "_discovery"
            generated.mkdir(parents=True)
            program = project / "program"
            program.write_text("#!/bin/sh\nprintf 'version: 7\\n'\n", encoding="utf-8")
            program.chmod(0o755)
            (generated / "check.py").write_text(
                "import json, os, pathlib\n"
                "report = {'status': 'pass', 'assertions': [{\n"
                "  'name': 'version_text', 'type': 'stdout_contains', 'ok': True,\n"
                "  'test_point_ids': ['prints_version'],\n"
                "  'expected': 'version: 7', 'actual': 'version: 7',\n"
                "}]}\n"
                "pathlib.Path(os.environ['BLACKBOX_REPORT_JSON']).write_text(json.dumps(report))\n",
                encoding="utf-8",
            )
            candidate = _discovery_candidate()
            candidate["run_targets"] = [
                {
                    "id": "main",
                    "argv": ["./program"],
                    "cwd": ".",
                    "kind": "command",
                    "lifecycle": "one_shot",
                }
            ]
            command = candidate["verification_commands"][0]
            command["assertion_kind"] = "self_check"
            command["run_target_id"] = "main"
            command["argv"] = ["python3", "{project_root}/_discovery/check.py"]

            results, error = replay_discovery_commands(
                candidate,
                project_root=project,
                source_root=project,
                agent_workspace=workspace,
                replay_root=root / "replay",
            )

            self.assertFalse(results[0]["ok"])
            self.assertEqual(results[0]["runs"][0]["target_invocations"], [])
            self.assertIn("did not invoke the pipeline target launcher", error)
            self.assertEqual(results[0]["returncode"], 0)
            self.assertTrue(
                any(
                    "did not invoke the pipeline target launcher" in detail
                    for detail in results[0]["failure_details"]
                ),
                results[0]["failure_details"],
            )
            self.assertIn("BLACKBOX_TARGET_ARGV_JSON", results[0]["repair_hints"][0])

    def test_self_check_rejects_target_failure_even_when_harness_reports_stale_artifact_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            workspace = root / "agent"
            project.mkdir()
            generated = workspace / "_discovery"
            generated.mkdir(parents=True)
            program = project / "program"
            program.write_text("#!/bin/sh\nexit 7\n", encoding="utf-8")
            program.chmod(0o755)
            (generated / "check.py").write_text(
                "import json, os, pathlib, subprocess\n"
                "argv = json.loads(os.environ['BLACKBOX_TARGET_ARGV_JSON'])\n"
                "subprocess.run(argv, cwd=os.environ['BLACKBOX_TARGET_CWD'])\n"
                "report = {'status': 'pass', 'assertions': [{\n"
                "  'name': 'stale_artifact', 'type': 'artifact_properties', 'ok': True,\n"
                "  'test_point_ids': ['prints_version'],\n"
                "  'expected': {'min_nonzero_bytes': 1},\n"
                "  'actual': {'nonzero_bytes': 1},\n"
                "}]}\n"
                "pathlib.Path(os.environ['BLACKBOX_REPORT_JSON']).write_text(json.dumps(report))\n",
                encoding="utf-8",
            )
            candidate = _discovery_candidate()
            candidate["run_targets"] = [
                {
                    "id": "main",
                    "argv": ["./program"],
                    "cwd": ".",
                    "kind": "command",
                    "lifecycle": "one_shot",
                }
            ]
            command = candidate["verification_commands"][0]
            command["assertion_kind"] = "self_check"
            command["run_target_id"] = "main"
            command["argv"] = ["python3", "{project_root}/_discovery/check.py"]

            results, error = replay_discovery_commands(
                candidate,
                project_root=project,
                source_root=project,
                agent_workspace=workspace,
                replay_root=root / "replay",
            )

            self.assertFalse(results[0]["ok"])
            invocation = results[0]["runs"][0]["target_invocations"][0]
            self.assertEqual(invocation["returncode"], 7)
            self.assertIn("returned 7, expected [0]", error)

    def test_self_check_runs_relative_target_argv_from_declared_target_cwd(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            workspace = root / "agent"
            source = project / "src"
            generated = workspace / "_discovery"
            source.mkdir(parents=True)
            generated.mkdir(parents=True)
            program = source / "program"
            program.write_text("#!/bin/sh\nprintf 'from-source-cwd\\n'\n", encoding="utf-8")
            program.chmod(0o755)
            (generated / "check.py").write_text(
                "import json, os, pathlib, subprocess\n"
                "argv = json.loads(os.environ['BLACKBOX_TARGET_ARGV_JSON'])\n"
                "result = subprocess.run(argv, cwd=os.environ['BLACKBOX_TARGET_CWD'], "
                "capture_output=True, text=True)\n"
                "ok = result.returncode == 0 and 'from-source-cwd' in result.stdout\n"
                "report = {'status': 'pass' if ok else 'fail', 'assertions': [{\n"
                "  'name': 'source_cwd', 'type': 'stdout_contains', 'ok': ok,\n"
                "  'test_point_ids': ['prints_version'],\n"
                "  'expected': 'from-source-cwd', 'actual': result.stdout,\n"
                "}]}\n"
                "pathlib.Path(os.environ['BLACKBOX_REPORT_JSON']).write_text(json.dumps(report))\n",
                encoding="utf-8",
            )
            candidate = _discovery_candidate()
            candidate["run_targets"] = [
                {
                    "id": "main",
                    "argv": ["./program"],
                    "cwd": "src",
                    "kind": "command",
                    "lifecycle": "one_shot",
                }
            ]
            command = candidate["verification_commands"][0]
            command["assertion_kind"] = "self_check"
            command["run_target_id"] = "main"
            command["argv"] = ["python3", "{project_root}/_discovery/check.py"]

            results, error = replay_discovery_commands(
                candidate,
                project_root=project,
                source_root=source,
                agent_workspace=workspace,
                replay_root=root / "replay",
            )

            self.assertEqual(error, "")
            self.assertTrue(results[0]["ok"])
            invocation = results[0]["runs"][0]["target_invocations"][0]
            self.assertEqual(invocation["returncode"], 0)
            self.assertEqual(invocation["argv"], [])

    def test_run_target_expected_returncodes_can_cover_observed_error_path(self):
        candidate = _discovery_candidate()
        candidate["run_targets"] = [
            {
                "id": "main",
                "argv": ["./program"],
                "cwd": ".",
                "kind": "command",
                "lifecycle": "one_shot",
                "expected_returncodes": [255],
            }
        ]
        self.assertEqual(validate_project_discovery(candidate), "")
        compact = compact_project_discovery(candidate)
        self.assertEqual(compact["run_targets"][0]["expected_returncodes"], [255])

    def test_direct_verification_command_uses_bound_run_target_launcher(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            workspace = root / "agent"
            project.mkdir()
            workspace.mkdir()
            program = project / "program"
            program.write_text(
                "#!/bin/sh\n"
                "test \"$1\" = --version || exit 2\n"
                "printf 'version: 7\\n'\n",
                encoding="utf-8",
            )
            program.chmod(0o755)
            candidate = _discovery_candidate()
            candidate["run_targets"] = [
                {
                    "id": "main",
                    "argv": ["./program"],
                    "cwd": ".",
                    "kind": "command",
                    "lifecycle": "one_shot",
                }
            ]
            command = candidate["verification_commands"][0]
            command["run_target_id"] = "main"
            command["argv"] = ["./program", "--version"]

            results, error = replay_discovery_commands(
                candidate,
                project_root=project,
                source_root=project,
                agent_workspace=workspace,
                replay_root=root / "replay",
            )

            self.assertEqual(error, "")
            self.assertTrue(results[0]["ok"])
            self.assertEqual(
                results[0]["runs"][0]["target_invocations"][0]["argv"],
                ["--version"],
            )

    def test_replay_builds_declared_targets_before_running_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            workspace = root / "agent"
            project.mkdir()
            generated = workspace / "_discovery"
            generated.mkdir(parents=True)
            template = project / "program.in"
            template.write_text(
                "#!/bin/sh\nprintf 'version: 7\\n'\n",
                encoding="utf-8",
            )
            template.chmod(0o755)
            (generated / "check.py").write_text(
                "import json, os, pathlib, subprocess\n"
                "argv = json.loads(os.environ['BLACKBOX_TARGET_ARGV_JSON'])\n"
                "result = subprocess.run(argv, cwd=os.environ['BLACKBOX_TARGET_CWD'], "
                "capture_output=True, text=True)\n"
                "ok = result.returncode == 0 and 'version: 7' in result.stdout\n"
                "report = {'status': 'pass' if ok else 'fail', 'assertions': [{\n"
                "  'name': 'version_text', 'type': 'stdout_contains', 'ok': ok,\n"
                "  'test_point_ids': ['prints_version'],\n"
                "  'expected': 'version: 7', 'actual': result.stdout,\n"
                "}]}\n"
                "pathlib.Path(os.environ['BLACKBOX_REPORT_JSON']).write_text(json.dumps(report))\n",
                encoding="utf-8",
            )
            candidate = _discovery_candidate()
            candidate["build_targets"] = [
                {
                    "id": "build-main",
                    "argv": ["cp", "program.in", "program"],
                    "cwd": ".",
                    "artifacts": ["program"],
                    "timeout_seconds": 30,
                }
            ]
            candidate["run_targets"] = [
                {
                    "id": "main",
                    "argv": ["./program"],
                    "cwd": ".",
                    "kind": "command",
                    "lifecycle": "one_shot",
                }
            ]
            command = candidate["verification_commands"][0]
            command["assertion_kind"] = "self_check"
            command["run_target_id"] = "main"
            command["argv"] = ["python3", "{project_root}/_discovery/check.py"]

            results, error = replay_discovery_commands(
                candidate,
                project_root=project,
                source_root=project,
                agent_workspace=workspace,
                replay_root=root / "replay",
            )

            self.assertEqual(error, "")
            self.assertTrue((root / "replay" / "agent" / "program").is_file())
            self.assertTrue(results[0]["ok"])
            self.assertEqual(
                results[0]["verified_test_point_ids"],
                ["prints_version"],
            )

    def test_verification_command_rejects_unknown_run_target(self):
        candidate = _discovery_candidate()
        candidate["verification_commands"][0]["run_target_id"] = "missing"

        error = validate_project_discovery(candidate)

        self.assertIn("unknown run target", error)

    def test_discovery_scope_rejects_run_target_for_other_entry_source(self):
        candidate = _discovery_candidate()
        candidate["run_targets"] = [
            {
                "id": "other",
                "argv": ["./other"],
                "entry_source": "other",
                "kind": "command",
                "lifecycle": "one_shot",
            }
        ]
        command = candidate["verification_commands"][0]
        command["run_target_id"] = "other"

        error = validate_project_discovery(
            candidate,
            acceptance_entry_source="main",
        )

        self.assertIn("acceptance entry source main", error)

    def test_discovery_scope_rejects_required_points_split_across_executable_variants(self):
        candidate = _discovery_candidate()
        candidate["test_points"].append(
            {
                "id": "dump_mode",
                "category": "output",
                "description": "prints the compile-time dump representation",
                "priority": "required",
                "evidence": ["main.c:20"],
            }
        )
        candidate["run_targets"] = [
            {
                "id": "normal",
                "argv": ["./program", "64"],
                "entry_source": "main",
                "kind": "command",
                "lifecycle": "one_shot",
            },
            {
                "id": "dump",
                "argv": ["./program-dump", "64"],
                "entry_source": "main",
                "kind": "command",
                "lifecycle": "one_shot",
            },
        ]
        candidate["verification_commands"][0]["run_target_id"] = "normal"
        candidate["verification_commands"].append(
            {
                "id": "verify_dump",
                "purpose": "probe",
                "assertion_kind": "returncode_semantics",
                "argv": ["./program-dump", "64"],
                "cwd": ".",
                "env": {},
                "timeout_seconds": 10,
                "repeat": 1,
                "expected_returncodes": [0],
                "test_point_ids": ["dump_mode"],
                "run_target_id": "dump",
                "replay": True,
            }
        )

        error = validate_project_discovery(
            candidate,
            acceptance_entry_source="main",
        )

        self.assertIn("cannot be covered by one executable variant", error)
        self.assertIn("prints_version -> program", error)
        self.assertIn("dump_mode -> program-dump", error)
        self.assertIn("recommended", error)

    def test_discovery_scope_allows_required_points_across_argument_variants(self):
        candidate = _discovery_candidate()
        candidate["test_points"].append(
            {
                "id": "error_mode",
                "category": "error",
                "description": "rejects invalid input",
                "priority": "required",
                "evidence": ["main.c:20"],
            }
        )
        candidate["run_targets"] = [
            {
                "id": "normal",
                "argv": ["./program", "64"],
                "entry_source": "main",
                "kind": "command",
                "lifecycle": "one_shot",
            },
            {
                "id": "error",
                "argv": ["./program", "invalid"],
                "entry_source": "main",
                "kind": "command",
                "lifecycle": "one_shot",
            },
        ]
        candidate["verification_commands"][0]["run_target_id"] = "normal"
        candidate["verification_commands"].append(
            {
                "id": "verify_error",
                "purpose": "probe",
                "assertion_kind": "returncode_semantics",
                "argv": ["./program", "invalid"],
                "cwd": ".",
                "env": {},
                "timeout_seconds": 10,
                "repeat": 1,
                "expected_returncodes": [1],
                "test_point_ids": ["error_mode"],
                "run_target_id": "error",
                "replay": True,
            }
        )

        error = validate_project_discovery(
            candidate,
            acceptance_entry_source="main",
        )

        self.assertEqual(error, "")

    def test_replay_rejects_cwd_escape(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            workspace = root / "agent"
            project.mkdir()
            workspace.mkdir()
            candidate = _discovery_candidate()
            candidate["verification_commands"][0]["cwd"] = "../outside"

            _, error = replay_discovery_commands(
                candidate,
                project_root=project,
                source_root=project,
                agent_workspace=workspace,
                replay_root=root / "replay",
            )

            self.assertIn("escapes replay workspace", error)

    @unittest.skipUnless(shutil.which("bwrap"), "bubblewrap is required")
    def test_replay_harness_cannot_write_outside_fresh_project_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            workspace = root / "agent"
            outside = root / "outside.txt"
            project.mkdir()
            generated = workspace / "_discovery"
            generated.mkdir(parents=True)
            (generated / "escape.py").write_text(
                "from pathlib import Path\n"
                f"outside = Path({str(outside)!r})\n"
                "try:\n"
                "    outside.write_text('escaped', encoding='utf-8')\n"
                "except OSError:\n"
                "    pass\n",
                encoding="utf-8",
            )
            candidate = _discovery_candidate()
            candidate["verification_commands"][0]["argv"] = [
                "python3",
                "{project_root}/_discovery/escape.py",
            ]

            results, error = replay_discovery_commands(
                candidate,
                project_root=project,
                source_root=project,
                agent_workspace=workspace,
                replay_root=root / "replay",
            )

            self.assertEqual(error, "")
            self.assertTrue(results[0]["ok"])
            self.assertFalse(outside.exists())

    def test_replay_rejects_and_cleans_background_processes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            workspace = root / "agent"
            project.mkdir()
            generated = workspace / "_discovery"
            generated.mkdir(parents=True)
            (generated / "leak.py").write_text(
                "import subprocess\n"
                "subprocess.Popen(['sleep', '30'], stdin=subprocess.DEVNULL, "
                "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n",
                encoding="utf-8",
            )
            candidate = _discovery_candidate()
            candidate["verification_commands"][0]["argv"] = [
                "python3",
                "{project_root}/_discovery/leak.py",
            ]

            results, error = replay_discovery_commands(
                candidate,
                project_root=project,
                source_root=project,
                agent_workspace=workspace,
                replay_root=root / "replay",
            )

            self.assertFalse(results[0]["ok"])
            self.assertIn("leaked background processes", error)

    def test_invalid_discovery_is_repaired_then_cached_by_fingerprint(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            (project / "README.md").write_text("fixture", encoding="utf-8")
            discovery_root = root / "discovery"
            workspace = prepare_discovery_workspace(project, discovery_root)
            inventory = discover_project_assets(
                project,
                target_manifest={
                    "schema_version": 1,
                    "status": "pass",
                    "target": "program",
                    "selection_method": "exact_compile_output",
                    "artifact": str(project / "program"),
                    "compile_database_path": str(project / "compile_commands.json"),
                    "compile_database_sha256": "db",
                    "source_root": str(project),
                    "source_files": [str(project / "main.c")],
                    "compile_entry_count": 1,
                    "build_metadata": {"kind": "", "sha256": ""},
                },
            )
            agent = SequenceAgent(["{}", json.dumps(_discovery_candidate())])

            accepted, error = discover_project_with_cc_mini(
                agent,
                project_root=project,
                source_root=project,
                workspace_root=workspace,
                discovery_root=discovery_root,
                inventory=inventory,
                max_repair_attempts=5,
            )
            cached, cache_error = load_cached_project_discovery(
                discovery_root,
                inventory_fingerprint=inventory["fingerprint"],
            )

            self.assertEqual(error, "")
            self.assertEqual(len(agent.calls), 2)
            self.assertEqual(
                agent.discovery_restrictions,
                [(str(workspace), True)],
            )
            self.assertIn('"project_discovery_candidate"', agent.calls[0])
            self.assertIn('"additionalProperties": false', agent.calls[0])
            self.assertIn("错误或边界路径必须被专门触发", agent.calls[0])
            self.assertIn("优先复用项目已有的测试", agent.calls[0])
            self.assertIn("harness 必须最小且可移植", agent.calls[0])
            self.assertIn("先用小型命令验证", agent.calls[0])
            self.assertIn("ValidateProjectDiscovery", agent.calls[0])
            self.assertIn("SubmitProjectDiscovery", agent.calls[0])
            self.assertEqual(
                [tool.name for tool in agent.registered_tools],
                ["SubmitProjectDiscovery", "ValidateProjectDiscovery"],
            )
            self.assertNotIn(str(project), agent.calls[0])
            self.assertIn(str(workspace / "compile_commands.json"), agent.calls[0])
            self.assertEqual(cache_error, "")
            self.assertEqual(cached["inventory_fingerprint"], inventory["fingerprint"])
            compact = compact_project_discovery(accepted)
            self.assertTrue(compact["test_points"][0]["verified_on_c"])
            self.assertEqual(compact["target_manifest"]["target"], "program")
            accepted["run_targets"] = [
                {
                    "id": "main",
                    "argv": ["./program", "--mode", "check"],
                    "cwd": "bin",
                    "kind": "command",
                    "lifecycle": "one_shot",
                    "required_assets": ["input.txt"],
                }
            ]
            compact = compact_project_discovery(accepted)
            self.assertEqual(compact["run_targets"][0]["argv"], ["./program", "--mode", "check"])

    def test_validated_candidate_is_reused_when_agent_does_not_submit_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            (project / "README.md").write_text("fixture", encoding="utf-8")
            discovery_root = root / "discovery"
            workspace = prepare_discovery_workspace(project, discovery_root)
            generated = workspace / "_discovery"
            (generated / "check.py").write_text(
                "import json, os, pathlib\n"
                "report = {'status': 'pass', 'assertions': [{\n"
                "  'name': 'answer', 'type': 'json_eq', 'ok': True,\n"
                "  'test_point_ids': ['library_answer'], 'expected': 42, 'actual': 42,\n"
                "}]}\n"
                "pathlib.Path(os.environ['BLACKBOX_REPORT_JSON']).write_text(json.dumps(report))\n",
                encoding="utf-8",
            )
            candidate = _discovery_candidate()
            candidate["project_kinds"] = ["library"]
            candidate["run_targets"] = [
                {
                    "id": "library_api",
                    "kind": "library",
                    "lifecycle": "api",
                    "argv": ["/bin/true"],
                }
            ]
            candidate["test_points"] = [
                {
                    "id": "library_answer",
                    "description": "The library API returns its result.",
                    "priority": "required",
                    "evidence": ["lib.c:1"],
                }
            ]
            candidate["verification_commands"] = [
                {
                    "id": "check_library",
                    "assertion_kind": "self_check",
                    "argv": ["python3", "{project_root}/_discovery/check.py"],
                    "test_point_ids": ["library_answer"],
                    "run_target_id": "library_api",
                }
            ]
            inventory = discover_project_assets(project)
            agent = ValidateOnlyAgent(candidate)

            accepted, error = discover_project_with_cc_mini(
                agent,
                project_root=project,
                source_root=project,
                workspace_root=workspace,
                discovery_root=discovery_root,
                inventory=inventory,
                max_repair_attempts=0,
                configured_project_kind="library",
            )

            self.assertEqual(error, "")
            self.assertIsNotNone(accepted)
            self.assertEqual(len(agent.calls), 1)
            self.assertTrue(accepted["verification_results"][0]["ok"])

    def test_cached_discovery_without_current_pipeline_contract_is_invalidated(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            discovery_root = root / "discovery"
            discovery_root.mkdir()
            candidate = _discovery_candidate()
            candidate["inventory_fingerprint"] = "sha256:test"
            candidate["verification_results"] = [
                {
                    "id": candidate["verification_commands"][0]["id"],
                    "ok": True,
                    "test_point_ids": candidate["verification_commands"][0][
                        "test_point_ids"
                    ],
                }
            ]
            (discovery_root / "discovery.json").write_text(
                json.dumps(candidate),
                encoding="utf-8",
            )

            cached, error = load_cached_project_discovery(
                discovery_root,
                inventory_fingerprint="sha256:test",
            )

            self.assertIsNone(cached)
            self.assertIn("pipeline contract version changed", error)


if __name__ == "__main__":
    unittest.main()
