import copy
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC_ROOT))

from pipeline.executable_acceptance import (
    BlackboxRepairFinishGate,
    BlackboxRepairRestoreTool,
    BlackboxRepairSnapshotStore,
    BlackboxRepairValidationTool,
    BlackboxPlanValidationTool,
    _apply_promoted_harness_execution_contract,
    _complete_generated_plan_analysis,
    _plan_agent_purity_error,
    _promote_original_c_replay_trust,
    _collect_promoted_harness_binding_errors,
    _prepare_discovery_harness_seeds,
    _replay_generated_plan_against_discovered_c,
    _validate_promoted_discovery_assets,
    _validate_generated_plan_assets,
    build_existing_script_plan,
    discover_candidate_scripts,
    extract_acceptance_plan_json,
    generate_plan_with_cc_mini,
    materialize_generated_plan,
    materialize_host_acceptance_plan,
    register_blackbox_repair_validation_tool,
)
from pipeline.executable_blackbox import (
    snapshot_generated_oracle_assets,
    validate_generated_oracle_assets,
)
from pipeline.executable_blackbox import validate_acceptance_plan


class FakeAgent:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def run_task(self, task_description, acceptance_criteria=None, extra_notes=""):
        self.calls.append(
            {
                "task": task_description,
                "acceptance": acceptance_criteria,
                "notes": extra_notes,
            }
        )
        return {"final_response": self.response, "error": ""}


class GeneratedPlanNormalizationTest(unittest.TestCase):
    def test_successful_original_c_replay_promotes_pipeline_owned_oracle_trust(self):
        plan = {
            "oracle": {
                "kind": "agent_inferred",
                "trust_level": "T1_agent_inferred",
                "build_command": "",
                "binary_path": "",
                "timeout_seconds": 120,
            }
        }

        promoted = _promote_original_c_replay_trust(plan)

        self.assertEqual(plan["oracle"]["trust_level"], "T1_agent_inferred")
        self.assertEqual(promoted["oracle"]["kind"], "discovery_c_replay")
        self.assertEqual(
            promoted["oracle"]["trust_level"],
            "T2_generated_c_validated",
        )

    def test_host_acceptance_plan_uses_required_vectors_without_agent_reauthoring(self):
        evidence = {
            "schema_version": 1,
            "source": "upstream_test_vectors",
            "project_kind": "executable",
            "fingerprint": "sha256:test",
            "cases": [
                {
                    "id": "echo",
                    "disposition": "required",
                    "evidence": ["test_vectors/echo.json"],
                    "input": {"argv": ["arg"], "stdin": "hello"},
                    "expected": {
                        "rc": 3,
                        "stdout": {"pattern": "hello", "is_regex": False},
                        "stderr": {"pattern": "", "is_regex": False},
                    },
                },
                {
                    "id": "ub",
                    "disposition": "skip",
                    "skip_reason": "undefined behavior",
                    "evidence": ["test_vectors/ub.json"],
                    "input": {"argv": [], "stdin": ""},
                    "expected": {},
                },
            ],
        }
        discovery = {
            "schema_version": 1,
            "status": "complete",
            "inventory_fingerprint": "sha256:inventory",
            "acceptance_entry_source": "main",
            "build_targets": [],
            "run_targets": [
                {
                    "id": "program",
                    "argv": ["build/program"],
                    "cwd": ".",
                    "kind": "command",
                    "lifecycle": "process",
                    "required_assets": [],
                    "expected_returncodes": [0],
                    "entry_source": "main",
                }
            ],
            "test_points": [
                {
                    "id": "host_acceptance:echo",
                    "description": "host case",
                    "priority": "required",
                    "verified_on_c": True,
                }
            ],
            "blockers": [],
        }

        plan, error = materialize_host_acceptance_plan(
            evidence,
            project_root="/tmp/project",
            source_root="/tmp/project/src",
            rust_project_root="/tmp/rust",
            project_discovery=discovery,
        )

        self.assertEqual(error, "")
        self.assertIsNotNone(plan)
        self.assertEqual([case["name"] for case in plan["cases"]], ["host_echo"])
        case = plan["cases"][0]
        self.assertEqual(case["stdin"], "hello")
        self.assertEqual(case["pass"]["type"], "process_eq")
        self.assertEqual(case["covers"], ["host_acceptance:echo"])
        self.assertEqual(plan["oracle"]["trust_level"], "T4_upstream_trusted")

    def test_host_acceptance_plan_stages_discovery_required_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "project"
            (project / "app" / "data").mkdir(parents=True)
            (project / "app" / "config").write_text("cfg\n", encoding="utf-8")
            (project / "app" / "data" / "input.txt").write_text(
                "input\n", encoding="utf-8"
            )
            evidence = {
                "schema_version": 1,
                "project_kind": "executable",
                "cases": [
                    {
                        "id": "stdin_case",
                        "disposition": "required",
                        "input": {"argv": [], "stdin": "input\n"},
                        "expected": {
                            "rc": 0,
                            "stdout": {"pattern": "ok\n", "is_regex": False},
                            "stderr": {"pattern": "", "is_regex": False},
                        },
                    }
                ],
            }
            discovery = {
                "schema_version": 1,
                "status": "complete",
                "inventory_fingerprint": "sha256:inventory",
                "acceptance_entry_source": "main",
                "build_targets": [],
                "run_targets": [
                    {
                        "id": "program",
                        "argv": ["./program"],
                        "cwd": "app",
                        "kind": "command",
                        "lifecycle": "process",
                        "required_assets": ["config", "data/input.txt"],
                        "expected_returncodes": [0],
                        "entry_source": "main",
                    }
                ],
                "test_points": [
                    {
                        "id": "host_acceptance:stdin_case",
                        "description": "host case",
                        "priority": "required",
                        "verified_on_c": True,
                    }
                ],
                "blockers": [],
            }

            plan, error = materialize_host_acceptance_plan(
                evidence,
                project_root=project,
                source_root=project,
                rust_project_root=Path(tmp) / "rust",
                project_discovery=discovery,
            )

            self.assertEqual(error, "")
            self.assertIsNotNone(plan)
            self.assertEqual(
                plan["cases"][0]["fixtures"],
                [
                    {
                        "source": "{project_root}/app/config",
                        "destination": "config",
                    },
                    {
                        "source": "{project_root}/app/data/input.txt",
                        "destination": "data/input.txt",
                    },
                ],
            )

    def test_host_acceptance_drops_build_artifacts_even_when_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "project"
            (project / "fixtures").mkdir(parents=True)
            (project / "fixtures" / "input.txt").write_text(
                "input\n", encoding="utf-8"
            )
            (project / "build").mkdir()
            (project / "build" / "runtime-library").write_text(
                "c build output\n", encoding="utf-8"
            )
            evidence = {
                "schema_version": 1,
                "project_kind": "executable",
                "cases": [
                    {
                        "id": "run",
                        "disposition": "required",
                        "input": {"argv": [], "stdin": ""},
                        "expected": {
                            "rc": 0,
                            "stdout": {"pattern": "ok\n", "is_regex": False},
                            "stderr": {"pattern": "", "is_regex": False},
                        },
                    }
                ],
            }
            discovery = {
                "schema_version": 1,
                "status": "complete",
                "inventory_fingerprint": "sha256:inventory",
                "acceptance_entry_source": "main",
                "build_targets": [
                    {
                        "id": "build",
                        "argv": ["make"],
                        "cwd": ".",
                        "artifacts": ["build/program", "build/runtime-library"],
                    }
                ],
                "run_targets": [
                    {
                        "id": "program",
                        "argv": ["build/program"],
                        "cwd": ".",
                        "kind": "command",
                        "lifecycle": "short_lived",
                        "required_assets": [
                            "build/runtime-library",
                            "fixtures/input.txt",
                        ],
                        "expected_returncodes": [0],
                        "entry_source": "main",
                    }
                ],
                "test_points": [
                    {
                        "id": "host_acceptance:run",
                        "description": "host case",
                        "priority": "required",
                        "verified_on_c": True,
                    }
                ],
                "blockers": [],
            }

            plan, error = materialize_host_acceptance_plan(
                evidence,
                project_root=project,
                source_root=project,
                rust_project_root=Path(tmp) / "rust",
                project_discovery=discovery,
            )

            self.assertEqual(error, "")
            self.assertIsNotNone(plan)
            self.assertEqual(
                plan["cases"][0]["fixtures"],
                [
                    {
                        "source": "{project_root}/fixtures/input.txt",
                        "destination": "fixtures/input.txt",
                    }
                ],
            )

    def test_host_acceptance_drops_missing_assets_not_listed_as_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "project"
            (project / "fixtures").mkdir(parents=True)
            (project / "fixtures" / "input.txt").write_text(
                "input\n", encoding="utf-8"
            )
            evidence = {
                "schema_version": 1,
                "project_kind": "executable",
                "cases": [
                    {
                        "id": "run",
                        "disposition": "required",
                        "input": {"argv": [], "stdin": ""},
                        "expected": {
                            "rc": 0,
                            "stdout": {"pattern": "ok\n", "is_regex": False},
                            "stderr": {"pattern": "", "is_regex": False},
                        },
                    }
                ],
            }
            discovery = {
                "schema_version": 1,
                "status": "complete",
                "inventory_fingerprint": "sha256:inventory",
                "acceptance_entry_source": "main",
                "build_targets": [
                    {
                        "id": "build",
                        "argv": ["make"],
                        "cwd": ".",
                        "artifacts": ["build/program"],
                    }
                ],
                "run_targets": [
                    {
                        "id": "program",
                        "argv": ["build/program"],
                        "cwd": ".",
                        "kind": "command",
                        "lifecycle": "short_lived",
                        "required_assets": [
                            "build/runtime-library",
                            "fixtures/input.txt",
                        ],
                        "expected_returncodes": [0],
                        "entry_source": "main",
                    }
                ],
                "test_points": [
                    {
                        "id": "host_acceptance:run",
                        "description": "host case",
                        "priority": "required",
                        "verified_on_c": True,
                    }
                ],
                "blockers": [],
            }

            plan, error = materialize_host_acceptance_plan(
                evidence,
                project_root=project,
                source_root=project,
                rust_project_root=Path(tmp) / "rust",
                project_discovery=discovery,
            )

            self.assertEqual(error, "")
            self.assertEqual(
                plan["cases"][0]["fixtures"],
                [
                    {
                        "source": "{project_root}/fixtures/input.txt",
                        "destination": "fixtures/input.txt",
                    }
                ],
            )
            validation = validate_acceptance_plan(
                plan, blackbox_root=Path(tmp) / "blackbox"
            )
            self.assertTrue(validation.ok, validation.message)

    def test_materialize_generated_plan_scrubs_invalid_project_root_fixtures(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "project"
            (project / "fixtures").mkdir(parents=True)
            (project / "fixtures" / "input.txt").write_text(
                "input\n", encoding="utf-8"
            )
            (project / "build-ninja").mkdir()
            (project / "build-ninja" / "libcore.so").write_text(
                "c lib\n", encoding="utf-8"
            )
            discovery = {
                "schema_version": 1,
                "status": "complete",
                "inventory_fingerprint": "sha256:inventory",
                "build_targets": [
                    {
                        "id": "build",
                        "argv": ["ninja"],
                        "cwd": ".",
                        "artifacts": ["build-ninja/libcore.so"],
                    }
                ],
                "run_targets": [
                    {
                        "id": "program",
                        "argv": ["build-ninja/driver"],
                        "cwd": ".",
                        "kind": "command",
                        "lifecycle": "one_shot",
                        "required_assets": [],
                    }
                ],
                "test_points": [
                    {
                        "id": "tp",
                        "description": "host case",
                        "priority": "required",
                        "verified_on_c": True,
                    }
                ],
                "blockers": [],
            }
            candidate = {
                "strategy": "existing_scripts",
                "cases": [
                    {
                        "name": "host_test",
                        "run_target_id": "program",
                        "args": [],
                        "covers": ["tp"],
                        "fixtures": [
                            {
                                "source": "{project_root}/build-ninja/libcore.so",
                                "destination": "build-ninja/libcore.so",
                            },
                            {
                                "source": "{project_root}/build-ninja/missing.so",
                                "destination": "build-ninja/missing.so",
                            },
                            {
                                "source": "{project_root}/fixtures/input.txt",
                                "destination": "fixtures/input.txt",
                            },
                        ],
                        "pass": {
                            "type": "process_eq",
                            "expected_returncode": 0,
                            "stdout": {"pattern": "", "is_regex": False},
                            "stderr": {"pattern": "", "is_regex": False},
                        },
                    }
                ],
            }

            plan = materialize_generated_plan(
                candidate,
                project_root=project,
                source_root=project,
                rust_project_root=Path(tmp) / "rust",
                project_discovery=discovery,
            )

            self.assertEqual(
                plan["cases"][0]["fixtures"],
                [
                    {
                        "source": "{project_root}/fixtures/input.txt",
                        "destination": "fixtures/input.txt",
                    }
                ],
            )
            validation = validate_acceptance_plan(
                plan, blackbox_root=Path(tmp) / "blackbox"
            )
            self.assertTrue(validation.ok, validation.message)

    def test_pipeline_derives_discovery_coverage_from_case_covers(self):
        candidate = {
            "strategy": "inline",
            "cases": [
                {
                    "name": "version",
                    "run_target_id": "main",
                    "args": ["--version"],
                    "covers": ["tp_version"],
                    "pass": {
                        "type": "stdout_contains_all",
                        "contains": ["version"],
                    },
                }
            ],
        }
        discovery = {
            "test_points": [
                {
                    "id": "tp_version",
                    "description": "Prints the version.",
                    "priority": "required",
                    "verified_on_c": True,
                },
                {
                    "id": "tp_help",
                    "description": "Prints help.",
                    "priority": "recommended",
                    "verified_on_c": True,
                },
            ]
        }

        completed = _complete_generated_plan_analysis(
            candidate,
            project_discovery=discovery,
            candidate_scripts_count=3,
        )

        self.assertNotIn("plan_analysis", candidate)
        analysis = completed["plan_analysis"]
        self.assertEqual(
            analysis["coverage_assessment"]["candidate_scripts_count"],
            3,
        )
        self.assertEqual(
            analysis["coverage_assessment"]["integration_coverage"],
            "sufficient",
        )
        self.assertEqual(
            analysis["test_point_coverage"],
            [
                {
                    "test_point_id": "tp_version",
                    "status": "covered",
                    "case_names": ["version"],
                    "rationale": (
                        "Derived from verified discovery evidence and case.covers."
                    ),
                },
                {
                    "test_point_id": "tp_help",
                    "status": "unverified",
                    "case_names": [],
                    "rationale": (
                        "No acceptance case declares this discovery test point."
                    ),
                },
            ],
        )

    def test_discovery_promotes_required_runtime_asset_and_binds_fixture_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            validation_root = root / "blackbox"
            discovery_root = root / "discovery"
            workspace = discovery_root / "workspace"
            generated = workspace / "_discovery"
            generated.mkdir(parents=True)
            (workspace / "input.txt").write_text("original C input\n", encoding="utf-8")
            (generated / "check.py").write_text("# verified harness\n", encoding="utf-8")
            discovery = {
                "run_targets": [
                    {
                        "id": "main",
                        "argv": ["app", "input.txt"],
                        "cwd": ".",
                        "required_assets": ["input.txt"],
                    }
                ],
                "verification_commands": [
                    {
                        "id": "check",
                        "argv": ["python3", "_discovery/check.py"],
                        "cwd": ".",
                        "assertion_kind": "self_check",
                        "run_target_id": "main",
                    }
                ],
                "verification_results": [
                    {
                        "id": "check",
                        "ok": True,
                        "verified_test_point_ids": ["render"],
                        "runs": [
                            {
                                "target_invocations": [{"argv": ["input.txt"]}],
                                "assertion_report": {
                                    "report": {
                                        "assertions": [
                                            {
                                                "name": "output",
                                                "type": "stdout_contains",
                                                "test_point_ids": ["render"],
                                                "expected": "ok",
                                            }
                                        ]
                                    }
                                },
                            }
                        ],
                    }
                ],
            }

            manifest = _prepare_discovery_harness_seeds(
                discovery,
                validation_root=validation_root,
                discovery_root=discovery_root,
            )

            entry = manifest["entrypoints"][0]
            runtime = entry["runtime_assets"][0]
            promoted = validation_root / runtime["generated_path"]
            self.assertEqual(promoted.read_text(encoding="utf-8"), "original C input\n")
            self.assertEqual(
                runtime["sha256"],
                "sha256:" + hashlib.sha256(b"original C input\n").hexdigest(),
            )
            baseline = json.loads(
                (validation_root / entry["oracle_baseline_path"]).read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(baseline["fixture_provenance"][0]["destination"], "input.txt")

            candidate = {
                "cases": [
                    {
                        "name": "render",
                        "run_target_id": "main",
                        "command": "python3",
                        "args": [
                            "{blackbox_root}/generated_oracles/discovery_verified/check.py"
                        ],
                        "fixtures": [
                            {
                                "source": "{blackbox_root}/generated_oracles/agent-input.txt",
                                "destination": "input.txt",
                            }
                        ],
                    }
                ]
            }
            materialized = _apply_promoted_harness_execution_contract(
                candidate,
                validation_root=validation_root,
                manifest=manifest,
            )
            self.assertEqual(
                materialized["cases"][0]["fixtures"][0]["source"],
                "{blackbox_root}/" + runtime["generated_path"],
            )

    def test_discovery_does_not_promote_build_artifact_required_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            validation_root = root / "blackbox"
            discovery_root = root / "discovery"
            workspace = discovery_root / "workspace"
            generated = workspace / "_discovery"
            (workspace / "build-ninja").mkdir(parents=True)
            generated.mkdir(parents=True)
            (workspace / "build-ninja" / "libcore.so").write_text(
                "c lib\n", encoding="utf-8"
            )
            (workspace / "fixtures").mkdir()
            (workspace / "fixtures" / "input.txt").write_text(
                "vector\n", encoding="utf-8"
            )
            (generated / "check.py").write_text("# verified harness\n", encoding="utf-8")
            discovery = {
                "build_targets": [
                    {
                        "id": "build",
                        "argv": ["ninja"],
                        "cwd": ".",
                        "artifacts": ["build-ninja/libcore.so"],
                    }
                ],
                "run_targets": [
                    {
                        "id": "main",
                        "argv": ["app"],
                        "cwd": ".",
                        "required_assets": [
                            "build-ninja/libcore.so",
                            "fixtures/input.txt",
                        ],
                    }
                ],
                "verification_commands": [
                    {
                        "id": "check",
                        "argv": ["python3", "_discovery/check.py"],
                        "cwd": ".",
                        "assertion_kind": "self_check",
                        "run_target_id": "main",
                    }
                ],
                "verification_results": [
                    {
                        "id": "check",
                        "ok": True,
                        "verified_test_point_ids": ["render"],
                        "runs": [
                            {
                                "target_invocations": [{"argv": []}],
                                "assertion_report": {
                                    "report": {
                                        "assertions": [
                                            {
                                                "name": "output",
                                                "type": "stdout_contains",
                                                "test_point_ids": ["render"],
                                                "expected": "ok",
                                            }
                                        ]
                                    }
                                },
                            }
                        ],
                    }
                ],
            }

            manifest = _prepare_discovery_harness_seeds(
                discovery,
                validation_root=validation_root,
                discovery_root=discovery_root,
            )

            destinations = [
                asset["destination"]
                for asset in manifest["entrypoints"][0]["runtime_assets"]
            ]
            self.assertEqual(destinations, ["fixtures/input.txt"])
            self.assertFalse(
                any("libcore.so" in path for path in destinations)
            )

    def test_discovery_promotes_existing_assets_observed_in_verified_invocations(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            validation_root = root / "blackbox"
            discovery_root = root / "discovery"
            workspace = discovery_root / "workspace"
            generated = workspace / "_discovery"
            probes = generated / "probes"
            probes.mkdir(parents=True)
            (generated / "check.py").write_text("# verified harness\n", encoding="utf-8")
            (probes / "input.js").write_bytes(b"let value = 1;\n")
            discovery = {
                "run_targets": [
                    {
                        "id": "main",
                        "argv": ["app"],
                        "cwd": ".",
                        "required_assets": [],
                    }
                ],
                "verification_commands": [
                    {
                        "id": "check",
                        "argv": ["python3", "_discovery/check.py"],
                        "cwd": ".",
                        "assertion_kind": "self_check",
                        "run_target_id": "main",
                    }
                ],
                "verification_results": [
                    {
                        "id": "check",
                        "ok": True,
                        "verified_test_point_ids": ["execute"],
                        "runs": [
                            {
                                "target_invocations": [
                                    {"argv": ["-i", "_discovery/probes/input.js"]},
                                    {"argv": ["-i", "_discovery/probes/missing.js"]},
                                ],
                                "assertion_report": {
                                    "report": {
                                        "assertions": [
                                            {
                                                "name": "execute",
                                                "type": "stdout_contains",
                                                "test_point_ids": ["execute"],
                                                "expected": "ok",
                                            }
                                        ]
                                    }
                                },
                            }
                        ],
                    }
                ],
            }

            manifest = _prepare_discovery_harness_seeds(
                discovery,
                validation_root=validation_root,
                discovery_root=discovery_root,
            )

            runtime_assets = manifest["entrypoints"][0]["runtime_assets"]
            self.assertEqual(
                [asset["destination"] for asset in runtime_assets],
                ["_discovery/probes/input.js"],
            )
            promoted = validation_root / runtime_assets[0]["generated_path"]
            self.assertEqual(promoted.read_bytes(), b"let value = 1;\n")


class SequenceAgent(FakeAgent):
    def __init__(self, responses):
        super().__init__("")
        self.responses = list(responses)

    def run_task(self, task_description, acceptance_criteria=None, extra_notes=""):
        self.response = self.responses.pop(0)
        return super().run_task(task_description, acceptance_criteria, extra_notes)


class ExecutableAcceptancePlanTest(unittest.TestCase):
    def test_discovery_directory_runtime_asset_is_lockable_after_contract_injection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            validation_root = root / "blackbox"
            discovery_root = root / "discovery"
            workspace = discovery_root / "workspace"
            generated = workspace / "_discovery"
            include = workspace / "include"
            generated.mkdir(parents=True)
            include.mkdir()
            (generated / "check.py").write_text("# verified harness\n", encoding="utf-8")
            (include / "api.h").write_text("#define API 1\n", encoding="utf-8")
            discovery = {
                "run_targets": [
                    {
                        "id": "main",
                        "argv": ["app"],
                        "cwd": ".",
                        "required_assets": ["include"],
                    }
                ],
                "verification_commands": [
                    {
                        "id": "check",
                        "argv": ["python3", "_discovery/check.py"],
                        "cwd": ".",
                        "assertion_kind": "self_check",
                        "run_target_id": "main",
                    }
                ],
                "verification_results": [
                    {
                        "id": "check",
                        "ok": True,
                        "verified_test_point_ids": ["compile"],
                        "runs": [
                            {
                                "target_invocations": [{"argv": []}],
                                "assertion_report": {
                                    "report": {
                                        "assertions": [
                                            {
                                                "name": "compile",
                                                "type": "stdout_contains",
                                                "test_point_ids": ["compile"],
                                                "expected": "ok",
                                            }
                                        ]
                                    }
                                },
                            }
                        ],
                    }
                ],
            }
            manifest = _prepare_discovery_harness_seeds(
                discovery,
                validation_root=validation_root,
                discovery_root=discovery_root,
            )
            candidate = {
                "cases": [
                    {
                        "name": "compile",
                        "run_target_id": "main",
                        "command": "{rust_binary}",
                    }
                ]
            }
            materialized = _apply_promoted_harness_execution_contract(
                candidate,
                validation_root=validation_root,
                manifest=manifest,
            )
            runtime = manifest["entrypoints"][0]["runtime_assets"][0]
            source = materialized["cases"][0]["fixtures"][0]["source"]
            self.assertEqual(source, "{blackbox_root}/" + runtime["generated_path"])

            assets = snapshot_generated_oracle_assets(
                validation_root,
                plan=materialized,
            )
            directory = next(
                entry for entry in assets if entry["path"] == runtime["generated_path"]
            )
            self.assertEqual(directory["kind"], "directory")
            locked = copy.deepcopy(materialized)
            locked["generated_oracle_assets"] = assets
            self.assertTrue(
                validate_generated_oracle_assets(
                    locked,
                    blackbox_root=validation_root,
                    require_manifest=True,
                ).ok
            )

    @staticmethod
    def _write_repair_plan(
        path: Path,
        rust_root: Path,
        *,
        binary: str = "/bin/true",
        build_command: str = "true",
    ):
        plan = {
            "schema_version": 1,
            "project_kind": "executable",
            "strategy": "inline",
            "rust_project_root": str(rust_root),
            "rust_binary": {
                "build_command": build_command,
                "path": binary,
                "timeout_seconds": 30,
            },
            "oracle": {
                "kind": "smoke_only",
                "trust_level": "T0_unverified",
            },
            "acceptance_policy": {"allow_weak_oracle_pass": True},
            "constraints": {"capability_profiles": []},
            "cases": [
                {
                    "name": "case",
                    "kind": "command",
                    "command": "{rust_binary}",
                    "cwd": "{work_dir}",
                    "args": [],
                    "timeout_seconds": 30,
                    "pass": {"type": "returncode", "expected": 0},
                }
            ],
        }
        path.write_text(json.dumps(plan), encoding="utf-8")

    def test_repair_snapshot_restores_one_file_or_the_complete_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "verify_project"
            snapshots = root / "repair_snapshots" / "attempt-0001"
            (workspace / "src").mkdir(parents=True)
            (workspace / "tests").mkdir()
            (workspace / "target").mkdir()
            source = workspace / "src" / "lib.rs"
            source.write_text("baseline\n", encoding="utf-8")
            (workspace / "Cargo.toml").write_text("[package]\n", encoding="utf-8")
            (workspace / "cc-mini-llm.log").write_text(
                "agent log\n",
                encoding="utf-8",
            )
            (workspace / "cc-mini-llm-raw.txt").write_text(
                "agent transcript\n",
                encoding="utf-8",
            )
            target_artifact = workspace / "target" / "keep"
            target_artifact.write_text("cached\n", encoding="utf-8")

            store = BlackboxRepairSnapshotStore(
                workspace_root=workspace,
                snapshot_root=snapshots,
            )
            baseline = store.capture("baseline")

            self.assertEqual(baseline["status"], "pass")
            self.assertFalse(
                (snapshots / "baseline" / "workspace" / "cc-mini-llm.log").exists()
            )
            self.assertFalse(
                (snapshots / "baseline" / "workspace" / "cc-mini-llm-raw.txt").exists()
            )
            source.write_text("broken\n", encoding="utf-8")
            generated = workspace / "tests" / "blackbox_repair_temp.rs"
            generated.write_text("temporary\n", encoding="utf-8")

            partial = store.restore("baseline", paths=["src/lib.rs"])

            self.assertEqual(partial["status"], "pass")
            self.assertEqual(source.read_text(encoding="utf-8"), "baseline\n")
            self.assertTrue(generated.exists())

            source.write_text("broken again\n", encoding="utf-8")
            full = store.restore("baseline")

            self.assertEqual(full["status"], "pass")
            self.assertEqual(source.read_text(encoding="utf-8"), "baseline\n")
            self.assertFalse(generated.exists())
            self.assertEqual(target_artifact.read_text(encoding="utf-8"), "cached\n")

    def test_restoring_invalid_sources_invalidates_cargo_cache(self):
        for paths in (None, ["src/lib.rs"]):
            with self.subTest(paths=paths), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                workspace = root / "project"
                (workspace / "src").mkdir(parents=True)
                (workspace / "Cargo.toml").write_text(
                    '[package]\nname="restore_regression"\nversion="0.1.0"\nedition="2021"\n'
                )
                source = workspace / "src/lib.rs"
                source.write_text("pub fn value() -> u8 { missing() }\n")
                os.utime(source, (1_000_000_000, 1_000_000_000))
                store = BlackboxRepairSnapshotStore(
                    workspace_root=workspace, snapshot_root=root / "snapshots"
                )
                self.assertEqual(store.capture("baseline")["status"], "pass")
                source.write_text("pub fn value() -> u8 { 7 }\n")
                env = dict(os.environ, CARGO_TARGET_DIR=str(root / "target"))
                def build():
                    return subprocess.run(
                        ["cargo", "build", "--offline", "--quiet"],
                        cwd=workspace, env=env, capture_output=True, text=True, timeout=60,
                    )
                self.assertEqual(build().returncode, 0)
                self.assertEqual(store.restore("baseline", paths=paths)["status"], "pass")
                rebuilt = build()
                self.assertNotEqual(rebuilt.returncode, 0, "Cargo reused a stale successful build")
                self.assertIn("missing", rebuilt.stderr)

    def test_repair_snapshot_rejects_paths_outside_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "verify_project"
            workspace.mkdir()
            (workspace / "Cargo.toml").write_text("[package]\n", encoding="utf-8")
            store = BlackboxRepairSnapshotStore(
                workspace_root=workspace,
                snapshot_root=root / "snapshots",
            )
            self.assertEqual(store.capture("baseline")["status"], "pass")

            result = store.restore("baseline", paths=["../outside.rs"])

            self.assertEqual(result["status"], "fail")
            self.assertIn("inside the Rust workspace", result["message"])

    def test_repair_snapshot_rejects_string_paths_instead_of_iterating_characters(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "verify_project"
            workspace.mkdir()
            (workspace / "Cargo.toml").write_text("[package]\n", encoding="utf-8")
            store = BlackboxRepairSnapshotStore(
                workspace_root=workspace,
                snapshot_root=root / "snapshots",
            )
            self.assertEqual(store.capture("baseline")["status"], "pass")

            result = store.restore("baseline", paths="src/lib.rs")

            self.assertEqual(result["status"], "fail")
            self.assertIn("array", result["message"])

    def test_repair_snapshot_hash_covers_file_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "verify_project"
            workspace.mkdir()
            script = workspace / "runner.sh"
            script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            script.chmod(0o755)
            snapshots = root / "snapshots"
            store = BlackboxRepairSnapshotStore(
                workspace_root=workspace,
                snapshot_root=snapshots,
            )
            self.assertEqual(store.capture("baseline")["status"], "pass")
            snapshot_script = snapshots / "baseline" / "workspace" / "runner.sh"
            snapshot_script.chmod(0o644)

            result = store.restore("baseline")

            self.assertEqual(result["status"], "fail")
            self.assertIn("content hash", result["message"])

    def test_full_repair_validation_requires_delivery_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "project"
            workspace.mkdir()
            locked = root / "acceptance_plan.lock.json"
            self._write_repair_plan(locked, workspace)
            validator = BlackboxRepairValidationTool(
                locked_plan_path=locked, blackbox_root=root,
                validation_root=root / "validation",
            )
            checked = []
            def delivery(plan, call_root):
                checked.append(call_root)
                return {"status": "fail", "semantic_status": "not_run",
                        "message": "exported project did not compile", "build": {"status": "fail"}}
            validator.delivery_validator = delivery
            focused = validator.execute(case_names=["case"])
            self.assertEqual(focused["status"], "pass")
            self.assertEqual(checked, [])
            full = validator.execute()
            self.assertEqual(full["status"], "fail")
            self.assertFalse(full["finish_eligible"])
            self.assertIn("exported project did not compile", full["message"])
            self.assertTrue(validator.finish_validation_error())
            validator.delivery_validator = lambda *_: {"status": "pass", "semantic_status": "pass"}
            accepted = validator.execute()
            self.assertTrue(accepted["finish_eligible"])
            self.assertEqual(validator.finish_validation_error(), "")

    def test_full_repair_validation_does_not_trust_stale_cargo_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "project"
            (workspace / "src").mkdir(parents=True)
            (workspace / "Cargo.toml").write_text(
                '[package]\nname="full_validation_cache"\nversion="0.1.0"\nedition="2021"\n'
            )
            source = workspace / "src/main.rs"
            source.write_text("fn main() {}\n")
            with patch.dict(os.environ, {"CARGO_TARGET_DIR": str(workspace / "target")}):
                subprocess.run(["cargo", "build", "--offline", "--quiet"], cwd=workspace,
                               check=True, capture_output=True, timeout=60)
                source.write_text("fn main() { missing(); }\n")
                os.utime(source, (1_000_000_000, 1_000_000_000))
                locked = root / "acceptance_plan.lock.json"
                self._write_repair_plan(locked, workspace, build_command="cargo build --offline --quiet",
                                        binary=str(workspace / "target/debug/full_validation_cache"))
                validator = BlackboxRepairValidationTool(
                    locked_plan_path=locked, blackbox_root=root, validation_root=root / "validation",
                )
                result = validator.execute()
            self.assertEqual(result["status"], "fail")
            self.assertFalse(result["finish_eligible"])
            self.assertIn("missing", result["build"]["result"]["stderr"])

    def test_repair_validation_saves_buildable_snapshot_and_restore_requires_revalidation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blackbox_root = root / "blackbox"
            workspace = root / "verify_project"
            blackbox_root.mkdir()
            (workspace / "src").mkdir(parents=True)
            source = workspace / "src" / "lib.rs"
            source.write_text("baseline\n", encoding="utf-8")
            locked_path = blackbox_root / "acceptance_plan.lock.json"
            self._write_repair_plan(locked_path, workspace)
            store = BlackboxRepairSnapshotStore(
                workspace_root=workspace,
                snapshot_root=blackbox_root / "repair_snapshots" / "attempt-0001",
            )
            self.assertEqual(store.capture("baseline")["status"], "pass")
            validator = BlackboxRepairValidationTool(
                locked_plan_path=locked_path,
                blackbox_root=blackbox_root,
                validation_root=blackbox_root / "repair_validation",
                snapshot_store=store,
            )
            restore = BlackboxRepairRestoreTool(store, validator)
            source.write_text("buildable repair\n", encoding="utf-8")

            accepted = validator.execute()

            self.assertEqual(accepted["status"], "pass")
            self.assertEqual(
                accepted["repair_snapshot"]["checkpoint"],
                "validated-call-0001",
            )
            source.write_text("corrupted\n", encoding="utf-8")
            restored = restore.execute(
                checkpoint="latest_validated",
                paths=["src/lib.rs"],
            )
            self.assertEqual(restored["status"], "pass")
            self.assertEqual(
                source.read_text(encoding="utf-8"),
                "buildable repair\n",
            )
            self.assertIn("validate the restored workspace again", validator.finish_validation_error())

    def test_repair_validation_snapshots_each_buildable_non_pass_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blackbox_root = root / "blackbox"
            workspace = root / "verify_project"
            blackbox_root.mkdir()
            (workspace / "src").mkdir(parents=True)
            source = workspace / "src" / "lib.rs"
            source.write_text("first repair\n", encoding="utf-8")
            locked_path = blackbox_root / "acceptance_plan.lock.json"
            self._write_repair_plan(locked_path, workspace, binary="/bin/false")
            store = BlackboxRepairSnapshotStore(
                workspace_root=workspace,
                snapshot_root=blackbox_root / "repair_snapshots" / "attempt-0001",
            )
            validator = BlackboxRepairValidationTool(
                locked_plan_path=locked_path,
                blackbox_root=blackbox_root,
                validation_root=blackbox_root / "repair_validation",
                snapshot_store=store,
            )

            first = validator.execute()
            source.write_text("second repair\n", encoding="utf-8")
            second = validator.execute()

            self.assertEqual(first["status"], "fail")
            self.assertEqual(first["build"]["status"], "pass")
            self.assertEqual(
                first["repair_snapshot"]["checkpoint"],
                "validated-call-0001",
            )
            self.assertEqual(second["status"], "fail")
            self.assertEqual(second["build"]["status"], "pass")
            self.assertEqual(
                second["repair_snapshot"]["checkpoint"],
                "validated-call-0002",
            )
            restored = store.restore("latest_validated", paths=["src/lib.rs"])
            self.assertEqual(restored["status"], "pass")
            self.assertEqual(source.read_text(encoding="utf-8"), "second repair\n")

    def test_repair_validation_does_not_snapshot_a_failed_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blackbox_root = root / "blackbox"
            workspace = root / "verify_project"
            blackbox_root.mkdir()
            workspace.mkdir()
            locked_path = blackbox_root / "acceptance_plan.lock.json"
            self._write_repair_plan(
                locked_path,
                workspace,
                build_command="false",
            )
            snapshot_root = (
                blackbox_root / "repair_snapshots" / "attempt-0001"
            )
            store = BlackboxRepairSnapshotStore(
                workspace_root=workspace,
                snapshot_root=snapshot_root,
            )
            validator = BlackboxRepairValidationTool(
                locked_plan_path=locked_path,
                blackbox_root=blackbox_root,
                validation_root=blackbox_root / "repair_validation",
                snapshot_store=store,
            )

            result = validator.execute()

            self.assertEqual(result["build"]["status"], "fail")
            self.assertNotIn("repair_snapshot", result)
            self.assertFalse(
                (snapshot_root / "validated-call-0001").exists()
            )

    def test_repair_validation_retains_latest_snapshot_after_a_later_build_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blackbox_root = root / "blackbox"
            workspace = root / "verify_project"
            blackbox_root.mkdir()
            workspace.mkdir()
            build_marker = root / "build-ok"
            build_marker.write_text("ok\n", encoding="utf-8")
            locked_path = blackbox_root / "acceptance_plan.lock.json"
            self._write_repair_plan(
                locked_path,
                workspace,
                binary="/bin/false",
                build_command=f"test -f {build_marker}",
            )
            store = BlackboxRepairSnapshotStore(
                workspace_root=workspace,
                snapshot_root=blackbox_root
                / "repair_snapshots"
                / "attempt-0001",
            )
            validator = BlackboxRepairValidationTool(
                locked_plan_path=locked_path,
                blackbox_root=blackbox_root,
                validation_root=blackbox_root / "repair_validation",
                snapshot_store=store,
            )

            first = validator.execute()
            build_marker.unlink()
            second = validator.execute()

            self.assertEqual(first["build"]["status"], "pass")
            self.assertEqual(second["build"]["status"], "fail")
            self.assertEqual(
                validator.latest_snapshot["checkpoint"],
                "validated-call-0001",
            )

    def test_repair_validator_runs_only_locked_plan_and_writes_isolated_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blackbox_root = root / "blackbox"
            rust_root = root / "verify_project"
            blackbox_root.mkdir()
            rust_root.mkdir()
            locked_path = blackbox_root / "acceptance_plan.lock.json"
            locked_plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "rust_project_root": str(rust_root),
                "rust_binary": {
                    "build_command": "true",
                    "path": "/bin/true",
                    "timeout_seconds": 30,
                },
                "oracle": {
                    "kind": "smoke_only",
                    "trust_level": "T0_unverified",
                },
                "acceptance_policy": {"allow_weak_oracle_pass": True},
                "constraints": {"capability_profiles": []},
                "cases": [
                    {
                        "name": "locked-case",
                        "kind": "command",
                        "command": "{rust_binary}",
                        "cwd": "{work_dir}",
                        "args": [],
                        "timeout_seconds": 30,
                        "pass": {"type": "returncode", "expected": 0},
                    }
                ],
            }
            locked_path.write_text(
                json.dumps(locked_plan),
                encoding="utf-8",
            )

            validator = BlackboxRepairValidationTool(
                locked_plan_path=locked_path,
                blackbox_root=blackbox_root,
                validation_root=blackbox_root / "repair_validation",
            )
            locked_path.write_text(
                json.dumps({"cases": [], "strategy": "attacker-controlled"}),
                encoding="utf-8",
            )
            result = validator.execute(plan_path=str(root / "attacker.json"))

            self.assertEqual(result["status"], "pass")
            report_path = Path(result["report_path"])
            self.assertTrue(report_path.is_file())
            self.assertIn("locked-case", result["non_pass_cases"] + result["passed_cases"])
            self.assertTrue(report_path.is_relative_to(blackbox_root / "repair_validation"))
            self.assertFalse((blackbox_root / "blackbox_report.json").exists())
            self.assertEqual(validator.calls, 1)

            class FakeFinish:
                name = "finish"
                description = "finish"
                input_schema = {"type": "object"}

                def execute(self, **kwargs):
                    return kwargs

            gate = BlackboxRepairFinishGate(FakeFinish(), validator)
            self.assertIsNone(gate.validate_finish("done"))
            (rust_root / "cc-mini-llm.log").write_text(
                "new runtime log entry\n",
                encoding="utf-8",
            )
            (rust_root / "cc-mini-llm-raw.txt").write_text(
                "new raw transcript\n",
                encoding="utf-8",
            )
            self.assertIsNone(gate.validate_finish("done"))
            (rust_root / "src.rs").write_text("changed\n", encoding="utf-8")
            rejected = gate.validate_finish("done")
            self.assertTrue(rejected.is_error)
            self.assertIn("changed after", rejected["message"])

    def test_repair_validator_can_focus_cases_but_finish_requires_full_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blackbox_root = root / "blackbox"
            rust_root = root / "verify_project"
            blackbox_root.mkdir()
            rust_root.mkdir()
            locked_path = blackbox_root / "acceptance_plan.lock.json"
            locked_plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "rust_project_root": str(rust_root),
                "rust_binary": {
                    "build_command": "true",
                    "path": "/bin/true",
                    "timeout_seconds": 30,
                },
                "oracle": {
                    "kind": "smoke_only",
                    "trust_level": "T0_unverified",
                },
                "acceptance_policy": {"allow_weak_oracle_pass": True},
                "constraints": {"capability_profiles": []},
                "cases": [
                    {
                        "name": "first",
                        "kind": "command",
                        "command": "/bin/true",
                        "cwd": "{work_dir}",
                        "args": [],
                        "timeout_seconds": 30,
                        "pass": {"type": "returncode", "expected": 0},
                    },
                    {
                        "name": "second",
                        "kind": "command",
                        "command": "/bin/true",
                        "cwd": "{work_dir}",
                        "args": [],
                        "timeout_seconds": 30,
                        "pass": {"type": "returncode", "expected": 0},
                    },
                ],
            }
            locked_path.write_text(json.dumps(locked_plan), encoding="utf-8")
            validator = BlackboxRepairValidationTool(
                locked_plan_path=locked_path,
                blackbox_root=blackbox_root,
                validation_root=blackbox_root / "repair_validation",
            )
            gate = BlackboxRepairFinishGate(None, validator)

            schema = validator.to_api_schema()["input_schema"]
            self.assertEqual(
                schema["properties"]["case_names"]["items"],
                {"type": "string"},
            )
            focused = validator.execute(case_names=["second"])

            self.assertEqual(focused["status"], "pass")
            self.assertEqual(focused["scope"], "cases")
            self.assertEqual(focused["selected_case_names"], ["second"])
            self.assertEqual(focused["passed_cases"], ["second"])
            self.assertFalse(focused["finish_eligible"])
            focused_report = json.loads(Path(focused["report_path"]).read_text())
            self.assertEqual(
                [case["name"] for case in focused_report["cases"]],
                ["second"],
            )
            rejected = gate.validate_finish("done")
            self.assertTrue(rejected.is_error)
            self.assertIn("full", rejected["message"])

            full = validator.execute()

            self.assertEqual(full["status"], "pass")
            self.assertEqual(full["scope"], "full")
            self.assertEqual(full["passed_cases"], ["first", "second"])
            self.assertTrue(full["finish_eligible"])
            self.assertIsNone(gate.validate_finish("done"))

    def test_repair_finish_can_hand_plan_candidate_to_outer_validator(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blackbox_root = root / "blackbox"
            rust_root = root / "verify_project"
            blackbox_root.mkdir()
            rust_root.mkdir()
            locked_path = blackbox_root / "acceptance_plan.lock.json"
            self._write_repair_plan(locked_path, rust_root, binary="/bin/false")
            validator = BlackboxRepairValidationTool(
                locked_plan_path=locked_path,
                blackbox_root=blackbox_root,
                validation_root=blackbox_root / "repair_validation",
            )
            candidate_path = blackbox_root / "repair_attempts" / "plan-0001.json"
            candidate_path.parent.mkdir()
            candidate_path.write_text(
                json.dumps({"strategy": "inline", "cases": [{"name": "fixed"}]}),
                encoding="utf-8",
            )
            gate = BlackboxRepairFinishGate(
                None,
                validator,
                plan_candidate_path=candidate_path,
            )

            self.assertIsNone(gate.validate_finish("plan candidate ready"))

            candidate_path.write_text("not json", encoding="utf-8")
            rejected = gate.validate_finish("broken candidate")
            self.assertTrue(rejected.is_error)
            self.assertIn("plan candidate", rejected["message"])

    def test_repair_validator_rejects_invalid_or_unknown_focused_cases(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blackbox_root = root / "blackbox"
            rust_root = root / "verify_project"
            blackbox_root.mkdir()
            rust_root.mkdir()
            locked_path = blackbox_root / "acceptance_plan.lock.json"
            self._write_repair_plan(locked_path, rust_root)
            validator = BlackboxRepairValidationTool(
                locked_plan_path=locked_path,
                blackbox_root=blackbox_root,
                validation_root=blackbox_root / "repair_validation",
            )

            invalid = validator.execute(case_names="case")
            unknown = validator.execute(case_names=["missing"])

            self.assertEqual(invalid["status"], "incomplete")
            self.assertIn("array of strings", invalid["message"])
            self.assertEqual(unknown["status"], "incomplete")
            self.assertIn("unknown case", unknown["message"])
            self.assertFalse(
                (blackbox_root / "repair_validation" / "call-0001").exists()
            )
            self.assertFalse(
                (blackbox_root / "repair_validation" / "call-0002").exists()
            )

    def test_repair_validator_returns_all_non_pass_case_diagnostics(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blackbox_root = root / "blackbox"
            rust_root = root / "verify_project"
            blackbox_root.mkdir()
            rust_root.mkdir()
            locked_path = blackbox_root / "acceptance_plan.lock.json"
            locked_plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "rust_project_root": str(rust_root),
                "rust_binary": {
                    "build_command": "true",
                    "path": "/bin/false",
                    "timeout_seconds": 30,
                },
                "oracle": {
                    "kind": "smoke_only",
                    "trust_level": "T0_unverified",
                },
                "acceptance_policy": {"allow_weak_oracle_pass": True},
                "constraints": {"capability_profiles": []},
                "cases": [
                    {
                        "name": "first-failure",
                        "kind": "command",
                        "command": "{rust_binary}",
                        "cwd": "{work_dir}",
                        "args": [],
                        "timeout_seconds": 30,
                        "pass": {"type": "returncode", "expected": 0},
                    },
                    {
                        "name": "second-failure",
                        "kind": "command",
                        "command": "{rust_binary}",
                        "cwd": "{work_dir}",
                        "args": [],
                        "timeout_seconds": 30,
                        "pass": {"type": "returncode", "expected": 0},
                    },
                ],
            }
            locked_path.write_text(json.dumps(locked_plan), encoding="utf-8")

            validator = BlackboxRepairValidationTool(
                locked_plan_path=locked_path,
                blackbox_root=blackbox_root,
                validation_root=blackbox_root / "repair_validation",
            )
            result = validator.execute()

            self.assertEqual(result["status"], "fail")
            self.assertEqual(
                [item["name"] for item in result["non_pass_cases"]],
                ["first-failure", "second-failure"],
            )
            self.assertEqual(
                result["non_pass_cases"][0]["result"]["returncode"],
                1,
            )
            self.assertTrue(result["non_pass_cases"][0]["pass_evaluation"])

    def test_repair_tool_registration_replaces_finish_with_validation_gate(self):
        class FakeFinish:
            name = "finish"
            description = "finish"
            input_schema = {"type": "object"}

            def execute(self, **kwargs):
                return kwargs

        class FakeRepairAgent:
            def __init__(self):
                self.tools = {"finish": FakeFinish()}

            def register_tools(self, tools):
                for tool in tools:
                    self.tools[tool.name] = tool

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            agent = FakeRepairAgent()
            (root / "verify_project").mkdir()

            validator = register_blackbox_repair_validation_tool(
                agent,
                locked_plan_path=root / "acceptance_plan.lock.json",
                blackbox_root=root,
                validation_root=root / "repair_validation",
                workspace_root=root / "verify_project",
                snapshot_root=root / "repair_snapshots" / "attempt-0001",
            )

            self.assertIs(agent.tools["ValidateBlackboxRepair"], validator)
            self.assertIsInstance(
                agent.tools["RestoreBlackboxRepairSnapshot"],
                BlackboxRepairRestoreTool,
            )
            self.assertEqual(
                validator.baseline_snapshot["checkpoint"],
                "baseline",
            )
            self.assertIsInstance(agent.tools["finish"], BlackboxRepairFinishGate)
            rejected = agent.tools["finish"].validate_finish("done")
            self.assertTrue(rejected.is_error)
            self.assertIn("has not been called", rejected["message"])

            agent_without_native_finish = FakeRepairAgent()
            agent_without_native_finish.tools = {}
            (root / "other_verify_project").mkdir()
            register_blackbox_repair_validation_tool(
                agent_without_native_finish,
                locked_plan_path=root / "acceptance_plan.lock.json",
                blackbox_root=root,
                validation_root=root / "other_repair_validation",
                workspace_root=root / "other_verify_project",
                snapshot_root=root / "other_repair_snapshots" / "attempt-0001",
            )
            self.assertIsInstance(
                agent_without_native_finish.tools["finish"],
                BlackboxRepairFinishGate,
            )
    def test_c_replay_feedback_preserves_flattened_case_diagnostics(self):
        replay_payload = {
            "status": "fail",
            "semantic_status": "fail",
            "message": "one or more C replay cases failed",
            "cases": [
                {
                    "name": "invalid-input",
                    "status": "fail",
                    "failure_code": "invocation_contract_mismatch",
                    "message": "script assertion report is invalid",
                    "returncode": 1,
                    "stdout": "partial output",
                    "stderr": "harness detail",
                    "target_invocations": [
                        {
                            "argv": ["--bad"],
                            "allowed_argv": [["--good"]],
                            "contract_ok": False,
                        }
                    ],
                    "mismatches": ["script_assertion_report"],
                    "schema_errors": ["assertions[0].type is unsupported"],
                    "failing_assertions": [
                        {
                            "name": "usage",
                            "type": "stderr_contains",
                            "ok": False,
                        }
                    ],
                    "assertions": [
                        {
                            "name": "usage",
                            "type": "stderr_contains",
                            "ok": False,
                            "expected": "Usage:",
                            "actual": "",
                        }
                    ],
                }
            ],
        }
        message = (
            "generated acceptance cases failed replay against verified original C: "
            + json.dumps(replay_payload)
        )

        failed_cases, replay_message = BlackboxPlanValidationTool._parse_replay_error(
            message
        )

        self.assertEqual(replay_message, replay_payload["message"])
        self.assertEqual(len(failed_cases), 1)
        failure = failed_cases[0]
        self.assertEqual(failure["message"], "script assertion report is invalid")
        self.assertEqual(failure["code"], "invocation_contract_mismatch")
        self.assertEqual(failure["actual"], "partial output")
        self.assertEqual(failure["evidence"]["status"], "fail")
        self.assertEqual(failure["evidence"]["returncode"], 1)
        self.assertEqual(failure["evidence"]["stderr"], "harness detail")
        self.assertEqual(
            failure["evidence"]["mismatches"], ["script_assertion_report"]
        )
        self.assertEqual(
            failure["evidence"]["schema_errors"],
            ["assertions[0].type is unsupported"],
        )
        self.assertEqual(
            failure["evidence"]["failing_assertions"][0]["name"], "usage"
        )
        self.assertEqual(
            failure["evidence"]["assertions"][0]["expected"], "Usage:"
        )
        self.assertEqual(
            failure["evidence"]["target_invocations"][0]["argv"],
            ["--bad"],
        )

    def test_only_assertion_verified_discovery_harnesses_are_promoted_as_plan_seeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blackbox_root = root / "blackbox"
            discovery_root = root / "discovery"
            generated = discovery_root / "workspace" / "_discovery"
            generated.mkdir(parents=True)
            (generated / "verified.py").write_text("print('verified')\n", encoding="utf-8")
            (generated / "unused.py").write_text("print('unused')\n", encoding="utf-8")
            discovery = {
                "verification_commands": [
                    {
                        "id": "verified",
                        "assertion_kind": "self_check",
                        "argv": ["python3", "_discovery/verified.py"],
                        "cwd": ".",
                        "run_target_id": "main",
                        "test_point_ids": ["response"],
                    },
                    {
                        "id": "unverified",
                        "assertion_kind": "self_check",
                        "argv": ["python3", "_discovery/unused.py"],
                        "cwd": ".",
                        "run_target_id": "main",
                        "test_point_ids": ["unused"],
                    },
                ],
                "verification_results": [
                    {
                        "id": "verified",
                        "ok": True,
                        "verified_test_point_ids": ["response"],
                        "runs": [
                            {
                                "target_invocations": [
                                    {"argv": ["--version"]},
                                    {"argv": ["input.txt", "--json"]},
                                ],
                                "assertion_report": {
                                    "report": {
                                        "status": "pass",
                                        "assertions": [
                                            {
                                                "name": "response_body",
                                                "type": "stdout_contains",
                                                "ok": True,
                                                "test_point_ids": ["response"],
                                                "expected": "verified",
                                                "actual": "verified output",
                                            }
                                        ],
                                    }
                                },
                            }
                        ],
                    },
                    {
                        "id": "unverified",
                        "ok": False,
                        "verified_test_point_ids": [],
                    },
                ],
            }

            manifest = _prepare_discovery_harness_seeds(
                discovery,
                validation_root=blackbox_root,
                discovery_root=discovery_root,
            )

            self.assertEqual(len(manifest["entrypoints"]), 1)
            self.assertEqual(manifest["entrypoints"][0]["command_id"], "verified")
            self.assertEqual(
                manifest["entrypoints"][0]["rust_arg_sets"],
                [["--version"], ["input.txt", "--json"]],
            )
            seed_path = blackbox_root / manifest["entrypoints"][0]["seed_path"]
            self.assertEqual(seed_path.read_text(encoding="utf-8"), "print('verified')\n")
            generated_path = (
                blackbox_root / manifest["entrypoints"][0]["generated_path"]
            )
            self.assertEqual(
                generated_path.read_bytes(),
                seed_path.read_bytes(),
            )
            baseline_path = (
                blackbox_root
                / manifest["entrypoints"][0]["oracle_baseline_path"]
            )
            baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
            self.assertEqual(baseline["provenance"], "original_c_replay")
            self.assertEqual(baseline["replay_count"], 1)
            self.assertEqual(
                baseline["assertions"],
                [
                    {
                        "name": "response_body",
                        "type": "stdout_contains",
                        "test_point_ids": ["response"],
                        "expected": "verified",
                    }
                ],
            )
            self.assertFalse(
                (blackbox_root / "discovery_seeds" / "_discovery" / "unused.py").exists()
            )
            self.assertFalse((blackbox_root / "discovery").exists())
            generated_path.write_text("modified\n", encoding="utf-8")

            errors = _validate_promoted_discovery_assets(blackbox_root)

            self.assertEqual(len(errors), 1)
            self.assertIn("sha256 changed", errors[0][1])

    def test_promoted_harness_inherits_verified_target_argument_sets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            harness = (
                root / "generated_oracles" / "discovery_verified" / "check.py"
            )
            harness.parent.mkdir(parents=True)
            harness.write_text("print('check')\n", encoding="utf-8")
            manifest = {
                "entrypoints": [
                    {
                        "generated_path": (
                            "generated_oracles/discovery_verified/check.py"
                        ),
                        "run_target_id": "main",
                        "rust_arg_sets": [
                            [],
                            ["--version"],
                            ["input.txt", "--json"],
                        ],
                        "oracle_baseline_path": (
                            "generated_oracles/discovery_verified/"
                            "check.py.oracle-baseline.json"
                        ),
                    }
                ]
            }
            candidate = {
                "cases": [
                    {
                        "name": "check",
                        "command": "python3",
                        "args": [
                            "{blackbox_root}/generated_oracles/"
                            "discovery_verified/check.py"
                        ],
                        "run_target_id": "main",
                        "pass": {
                            "type": "script",
                            "script": (
                                "{blackbox_root}/generated_oracles/"
                                "discovery_verified/check.py"
                            ),
                            "report": "report.json",
                        },
                    }
                ]
            }

            materialized = _apply_promoted_harness_execution_contract(
                candidate,
                validation_root=root,
                manifest=manifest,
            )

            self.assertNotIn("rust_arg_sets", candidate["cases"][0])
            self.assertEqual(
                materialized["cases"][0]["rust_arg_sets"],
                [[], ["--version"], ["input.txt", "--json"]],
            )
            self.assertEqual(
                materialized["cases"][0]["pass"]["oracle_baseline"],
                (
                    "{blackbox_root}/generated_oracles/discovery_verified/"
                    "check.py.oracle-baseline.json"
                ),
            )

    def test_promoted_harness_preserves_discovery_run_target_binding(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            harness = (
                root / "generated_oracles" / "discovery_verified" / "check.py"
            )
            harness.parent.mkdir(parents=True)
            harness.write_text("print('check')\n", encoding="utf-8")
            manifest = {
                "entrypoints": [
                    {
                        "generated_path": (
                            "generated_oracles/discovery_verified/check.py"
                        ),
                        "run_target_id": "main",
                    }
                ]
            }
            candidate = {
                "cases": [
                    {
                        "name": "check",
                        "command": (
                            "{blackbox_root}/generated_oracles/"
                            "discovery_verified/check.py"
                        ),
                        "run_target_id": "",
                    }
                ]
            }

            errors = _collect_promoted_harness_binding_errors(
                candidate,
                validation_root=root,
                manifest=manifest,
            )

            self.assertEqual(len(errors), 1)
            self.assertIn("run_target_id=main", errors[0][1])

    def test_blackbox_plan_validation_tool_returns_structured_feedback_and_accepts_repair(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_root = root / "src"
            rust_root = root / "verify_project"
            blackbox_root = root / "blackbox"
            source_root.mkdir()
            rust_root.mkdir()
            blackbox_root.mkdir()
            plan_path = blackbox_root / "plan_candidate.json"
            plan = build_existing_script_plan(
                project_root=root,
                source_root=source_root,
                rust_project_root=rust_root,
                scripts=[],
            )
            plan["strategy"] = "inline"
            plan["cases"] = [
                {
                    "name": "run",
                    "pass": {"type": "returncode", "expected": 0},
                }
            ]
            del plan["plan_analysis"]["coverage_assessment"]
            plan_path.write_text(json.dumps(plan), encoding="utf-8")
            tool = BlackboxPlanValidationTool(
                validation_root=blackbox_root,
                project_root=root,
                source_root=source_root,
                rust_project_root=rust_root,
                candidate_scripts=[],
                allow_weak_oracle_pass=True,
                project_discovery=None,
                capability_profiles=[],
                max_calls=2,
            )

            rejected = tool.execute(plan_path=str(plan_path), mode="full")

            self.assertEqual(rejected["status"], "rejected")
            self.assertEqual(rejected["stage"], "schema")
            self.assertTrue(rejected["failed_cases"][0]["location"])
            self.assertTrue(Path(rejected["report_path"]).is_file())

            plan["plan_analysis"]["coverage_assessment"] = {
                "candidate_scripts_count": 0,
                "integration_coverage": "sufficient",
                "covered_functional_areas": ["execution"],
                "missing_functional_areas": [],
                "supplemental_cases_added": ["run"],
                "reason": "The deterministic execution case covers the program.",
            }
            plan_path.write_text(json.dumps(plan), encoding="utf-8")
            accepted = tool.execute(plan_path=str(plan_path), mode="full")

            self.assertEqual(accepted["status"], "accepted")
            self.assertEqual(accepted["stage"], "full_validation")
            self.assertEqual(accepted["candidate_sha256"].startswith("sha256:"), True)
            self.assertEqual(json.loads(accepted.content)["status"], "accepted")
            self.assertFalse(accepted.is_error)
            self.assertEqual(tool.calls, 2)

    def test_blackbox_plan_validation_tool_enforces_call_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_root = root / "src"
            rust_root = root / "verify_project"
            blackbox_root = root / "blackbox"
            source_root.mkdir()
            rust_root.mkdir()
            blackbox_root.mkdir()
            plan = build_existing_script_plan(
                project_root=root,
                source_root=source_root,
                rust_project_root=rust_root,
                scripts=[],
            )
            plan["strategy"] = "inline"
            plan["cases"] = [
                {
                    "name": "run",
                    "pass": {"type": "returncode", "expected": 0},
                }
            ]
            plan_path = blackbox_root / "plan_candidate.json"
            plan_path.write_text(json.dumps(plan), encoding="utf-8")
            tool = BlackboxPlanValidationTool(
                validation_root=blackbox_root,
                project_root=root,
                source_root=source_root,
                rust_project_root=rust_root,
                candidate_scripts=[],
                allow_weak_oracle_pass=True,
                project_discovery=None,
                capability_profiles=[],
                max_calls=1,
            )

            self.assertEqual(
                tool.execute(plan_path=str(plan_path), mode="cases")["status"],
                "accepted",
            )
            exhausted = tool.execute(plan_path=str(plan_path), mode="full")

            self.assertEqual(exhausted["status"], "rejected")
            self.assertEqual(exhausted["code"], "validation_budget_exhausted")
            self.assertEqual(tool.calls, 1)

    def test_plan_validation_reports_schema_analysis_and_asset_errors_individually(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_root = root / "src"
            rust_root = root / "verify_project"
            blackbox_root = root / "blackbox"
            source_root.mkdir()
            rust_root.mkdir()
            blackbox_root.mkdir()
            plan = build_existing_script_plan(
                project_root=root,
                source_root=source_root,
                rust_project_root=rust_root,
                scripts=[],
            )
            plan["strategy"] = "inline"
            plan["cases"] = [
                {
                    "name": "missing-one",
                    "kind": "script",
                    "command": "{rust_binary}",
                    "cwd": "{work_dir}",
                    "timeout_seconds": 30,
                    "pass": {
                        "type": "script",
                        "script": "{blackbox_root}/generated_oracles/one.py",
                        "report": "{work_dir}/one.json",
                    },
                },
                {
                    "name": "missing-two",
                    "kind": "script",
                    "command": "{rust_binary}",
                    "cwd": "{work_dir}",
                    "timeout_seconds": 30,
                    "pass": {
                        "type": "script",
                        "script": "{blackbox_root}/generated_oracles/two.py",
                        "report": "{work_dir}/two.json",
                    },
                },
            ]
            del plan["plan_analysis"]["coverage_assessment"]
            plan["cases"][0]["unknown_field"] = True
            plan_path = blackbox_root / "plan_candidate.json"
            plan_path.write_text(json.dumps(plan), encoding="utf-8")
            tool = BlackboxPlanValidationTool(
                validation_root=blackbox_root,
                project_root=root,
                source_root=source_root,
                rust_project_root=rust_root,
                candidate_scripts=[],
                allow_weak_oracle_pass=True,
                project_discovery=None,
                capability_profiles=[],
                max_calls=5,
            )

            result = tool.execute(plan_path=str(plan_path), mode="full")

            self.assertEqual(result["status"], "rejected")
            failures = result["failed_cases"]
            self.assertGreaterEqual(len(failures), 4)
            locations = {failure["location"] for failure in failures}
            self.assertTrue(any(location.startswith("$.plan_analysis") for location in locations))
            self.assertTrue(any(location.endswith(".pass.script") for location in locations))
            self.assertTrue(any("unknown_field" in failure["message"] for failure in failures))
            self.assertTrue(any("one.py" in failure["message"] for failure in failures))
            self.assertTrue(any("two.py" in failure["message"] for failure in failures))

    def test_plan_validation_snapshots_generated_oracles_for_each_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_root = root / "src"
            rust_root = root / "verify_project"
            blackbox_root = root / "blackbox"
            source_root.mkdir()
            rust_root.mkdir()
            (blackbox_root / "generated_oracles").mkdir(parents=True)
            (blackbox_root / "generated_oracles" / "oracle.py").write_text(
                "print('oracle')\n",
                encoding="utf-8",
            )
            plan = build_existing_script_plan(
                project_root=root,
                source_root=source_root,
                rust_project_root=rust_root,
                scripts=[],
            )
            plan["strategy"] = "inline"
            plan["cases"] = [
                {
                    "name": "run",
                    "kind": "command",
                    "command": "{rust_binary}",
                    "cwd": "{work_dir}",
                    "timeout_seconds": 30,
                    "pass": {
                        "type": "script",
                        "script": "{blackbox_root}/generated_oracles/oracle.py",
                        "report": "{work_dir}/report.json",
                    },
                }
            ]
            plan_path = blackbox_root / "plan_candidate.json"
            plan_path.write_text(json.dumps(plan), encoding="utf-8")
            tool = BlackboxPlanValidationTool(
                validation_root=blackbox_root,
                project_root=root,
                source_root=source_root,
                rust_project_root=rust_root,
                candidate_scripts=[],
                allow_weak_oracle_pass=True,
                project_discovery=None,
                capability_profiles=[],
                max_calls=2,
            )

            result = tool.execute(plan_path=str(plan_path), mode="full")

            self.assertEqual(result["status"], "accepted")
            snapshot = Path(result["generated_oracle_snapshot_path"])
            self.assertTrue((snapshot / "generated_oracles" / "oracle.py").is_file())
            self.assertTrue(
                (blackbox_root / "plan_attempts" / "attempt-0001" / "manifest.json").is_file()
            )

    def test_generate_plan_uses_one_registered_validation_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_root = root / "src"
            rust_root = root / "verify_project"
            blackbox_root = root / "blackbox"
            source_root.mkdir()
            rust_root.mkdir()
            blackbox_root.mkdir()
            candidate = build_existing_script_plan(
                project_root=root,
                source_root=source_root,
                rust_project_root=rust_root,
                scripts=[],
            )
            candidate["strategy"] = "inline"
            candidate["cases"] = [
                {
                    "name": "run",
                    "pass": {"type": "returncode", "expected": 0},
                }
            ]

            class SessionAgent:
                def __init__(self):
                    self.tools = {}
                    self.calls = 0

                def register_tools(self, tools):
                    self.tools.update({tool.name: tool for tool in tools})

                def restrict_to_workspace_for_planning(self, workspace):
                    self.workspace = workspace

                def run_task(self, task_description, acceptance_criteria=None):
                    self.calls += 1
                    path = blackbox_root / "plan_candidate.json"
                    path.write_text(json.dumps(candidate), encoding="utf-8")
                    result = self.tools["ValidateBlackboxPlan"].execute(
                        plan_path=str(path),
                        mode="full",
                    )
                    return {
                        "final_response": json.dumps(candidate),
                        "error": "" if result["status"] == "accepted" else result["message"],
                    }

            agent = SessionAgent()
            plan, error = generate_plan_with_cc_mini(
                agent,
                project_root=root,
                source_root=source_root,
                rust_project_root=rust_root,
                candidate_scripts=[],
                output_plan_path=blackbox_root / "acceptance_plan.json",
                max_validation_calls=5,
            )

            self.assertEqual(error, "")
            self.assertIsNotNone(plan)
            self.assertEqual(agent.calls, 1)
            self.assertEqual(
                agent.tools["ValidateBlackboxPlan"].last_result["stage"],
                "full_validation",
            )

    def test_generate_plan_validates_candidate_left_by_interrupted_agent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_root = root / "src"
            rust_root = root / "verify_project"
            blackbox_root = root / "blackbox"
            source_root.mkdir()
            rust_root.mkdir()
            blackbox_root.mkdir()
            candidate = build_existing_script_plan(
                project_root=root,
                source_root=source_root,
                rust_project_root=rust_root,
                scripts=[],
            )
            candidate["strategy"] = "inline"
            candidate["cases"] = [
                {
                    "name": "run",
                    "pass": {"type": "returncode", "expected": 0},
                }
            ]

            class InterruptedAgent:
                def __init__(self):
                    self.tools = {}

                def register_tools(self, tools):
                    self.tools.update({tool.name: tool for tool in tools})

                def restrict_to_workspace_for_planning(self, workspace):
                    self.workspace = workspace

                def run_task(self, task_description, acceptance_criteria=None):
                    (blackbox_root / "plan_candidate.json").write_text(
                        json.dumps(candidate),
                        encoding="utf-8",
                    )
                    return {"final_response": "", "error": "upstream server busy"}

            agent = InterruptedAgent()
            plan, error = generate_plan_with_cc_mini(
                agent,
                project_root=root,
                source_root=source_root,
                rust_project_root=rust_root,
                candidate_scripts=[],
                output_plan_path=blackbox_root / "acceptance_plan.json",
                max_validation_calls=5,
            )

            self.assertEqual(error, "")
            self.assertIsNotNone(plan)
            self.assertEqual(agent.tools["ValidateBlackboxPlan"].calls, 1)
            self.assertEqual(
                agent.tools["ValidateBlackboxPlan"].last_result["stage"],
                "full_validation",
            )

    def test_original_c_replay_uses_the_verified_discovery_replay_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            validation_root = root / "blackbox"
            workspace = validation_root / "discovery" / "workspace" / "src"
            verified = validation_root / "discovery" / "replay-0001" / "src"
            workspace.mkdir(parents=True)
            verified.mkdir(parents=True)
            c_binary = verified / "calc"
            c_binary.write_text("#!/usr/bin/env bash\nprintf 'result: 2\\n'\n", encoding="utf-8")
            c_binary.chmod(c_binary.stat().st_mode | stat.S_IXUSR)
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root / "src"),
                "rust_project_root": str(root),
                "rust_binary": {"build_command": "true", "path": "/bin/true"},
                "oracle": {"kind": "upstream_tests", "trust_level": "T4_upstream_trusted"},
                "project_discovery": {
                    "schema_version": 1,
                    "status": "complete",
                    "inventory_fingerprint": "sha256:test",
                    "run_targets": [{"id": "main", "argv": ["./calc"], "cwd": "src"}],
                    "test_points": [
                        {
                            "id": "result",
                            "priority": "required",
                            "description": "result output",
                            "verified_on_c": True,
                        }
                    ],
                },
                "plan_analysis": {
                    "discovery_fingerprint": "sha256:test",
                    "coverage_assessment": {"integration_coverage": "sufficient"},
                    "test_point_coverage": [
                        {
                            "test_point_id": "result",
                            "status": "covered",
                            "case_names": ["result"],
                            "rationale": "Checks the verified output.",
                        }
                    ],
                },
                "cases": [
                    {
                        "name": "result",
                        "command": "{rust_binary}",
                        "args": [],
                        "run_target_id": "main",
                        "covers": ["result"],
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {
                            "type": "stdout_contains_all",
                            "contains": ["result: 2"],
                            "expected_returncode": 0,
                        },
                    }
                ],
            }

            error = _replay_generated_plan_against_discovered_c(
                plan,
                project_discovery=plan["project_discovery"],
                validation_root=validation_root,
            )

            self.assertEqual(error, "")
            self.assertFalse((workspace / "calc").exists())

    def test_original_c_replay_reads_workspace_from_external_discovery_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            source = project / "src"
            validation_root = root / "blackbox"
            discovery_root = root / "discovery"
            workspace = discovery_root / "workspace"
            source.mkdir(parents=True)
            workspace.mkdir(parents=True)
            executable = workspace / "program"
            executable.write_text(
                "#!/usr/bin/env sh\nprintf 'expected\\n'\n",
                encoding="utf-8",
            )
            executable.chmod(0o700)
            discovery = {
                "schema_version": 1,
                "status": "complete",
                "inventory_fingerprint": "sha256:test",
                "run_targets": [
                    {"id": "main", "argv": ["./program"], "cwd": "."}
                ],
                "build_targets": [],
                "test_points": [
                    {
                        "id": "output",
                        "priority": "required",
                        "description": "program output",
                        "verified_on_c": True,
                    }
                ],
            }
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(project),
                "source_root": str(source),
                "rust_project_root": str(root / "verify_project"),
                "rust_binary": {"build_command": "true", "path": "/bin/true"},
                "oracle": {
                    "kind": "agent_inferred",
                    "trust_level": "T1_agent_inferred",
                },
                "acceptance_policy": {"allow_weak_oracle_pass": True},
                "project_discovery": discovery,
                "plan_analysis": {
                    "discovery_fingerprint": "sha256:test",
                    "coverage_assessment": {"integration_coverage": "sufficient"},
                    "test_point_coverage": [
                        {
                            "test_point_id": "output",
                            "status": "covered",
                            "case_names": ["output"],
                            "rationale": "Checks the verified output.",
                        }
                    ],
                },
                "cases": [
                    {
                        "name": "output",
                        "command": "{rust_binary}",
                        "args": [],
                        "run_target_id": "main",
                        "covers": ["output"],
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {
                            "type": "stdout_contains_all",
                            "contains": ["expected"],
                            "expected_returncode": 0,
                        },
                    }
                ],
            }

            error = _replay_generated_plan_against_discovered_c(
                plan,
                project_discovery=discovery,
                validation_root=validation_root,
                discovery_root=discovery_root,
            )

            self.assertEqual(error, "")
            self.assertFalse((validation_root / "discovery").exists())

    def test_original_c_replay_rebuilds_missing_target_from_compact_build_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            source = project / "src"
            validation_root = root / "blackbox"
            discovery_workspace = validation_root / "discovery" / "workspace"
            source.mkdir(parents=True)
            (discovery_workspace / "src").mkdir(parents=True)
            template = source / "calc-template"
            template.write_text("#!/usr/bin/env bash\nprintf 'result: 3\\n'\n", encoding="utf-8")
            template.chmod(template.stat().st_mode | stat.S_IXUSR)
            workspace_template = discovery_workspace / "src" / "calc-template"
            workspace_template.write_bytes(template.read_bytes())
            workspace_template.chmod(template.stat().st_mode)
            discovery = {
                "schema_version": 1,
                "status": "complete",
                "inventory_fingerprint": "sha256:test",
                "build_targets": [
                    {
                        "id": "main",
                        "argv": ["cp", "calc-template", "calc"],
                        "cwd": "src",
                        "artifacts": ["src/calc"],
                    }
                ],
                "run_targets": [{"id": "main", "argv": ["./calc"], "cwd": "src"}],
                "test_points": [
                    {
                        "id": "result",
                        "priority": "required",
                        "description": "result output",
                        "verified_on_c": True,
                    }
                ],
            }
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(project),
                "source_root": str(source),
                "rust_project_root": str(root),
                "rust_binary": {"build_command": "true", "path": "/bin/true"},
                "oracle": {"kind": "upstream_tests", "trust_level": "T4_upstream_trusted"},
                "project_discovery": discovery,
                "plan_analysis": {
                    "discovery_fingerprint": "sha256:test",
                    "coverage_assessment": {"integration_coverage": "sufficient"},
                    "test_point_coverage": [
                        {
                            "test_point_id": "result",
                            "status": "covered",
                            "case_names": ["result"],
                            "rationale": "Checks the verified output.",
                        }
                    ],
                },
                "cases": [
                    {
                        "name": "result",
                        "command": "{rust_binary}",
                        "args": [],
                        "run_target_id": "main",
                        "covers": ["result"],
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {
                            "type": "stdout_contains_all",
                            "contains": ["result: 3"],
                            "expected_returncode": 0,
                        },
                    }
                ],
            }

            compact = materialize_generated_plan(
                plan,
                project_root=project,
                source_root=source,
                rust_project_root=root,
                project_discovery=discovery,
            )["project_discovery"]
            error = _replay_generated_plan_against_discovered_c(
                plan,
                project_discovery=compact,
                validation_root=validation_root,
            )

            self.assertEqual(error, "")
            self.assertTrue(
                (
                    validation_root
                    / "discovery"
                    / "plan-replay"
                    / "workspace"
                    / "src"
                    / "calc"
                ).is_file()
            )

    def test_original_c_replay_resolves_run_target_from_declared_build_artifact(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            source = project / "src"
            validation_root = root / "blackbox"
            discovery_workspace = validation_root / "discovery" / "workspace"
            source.mkdir(parents=True)
            discovery_workspace.mkdir(parents=True)
            template = discovery_workspace / "driver-template"
            template.write_text(
                "#!/usr/bin/env sh\nprintf 'result: 4\\n'\n",
                encoding="utf-8",
            )
            template.chmod(0o700)
            discovery = {
                "schema_version": 1,
                "status": "complete",
                "inventory_fingerprint": "sha256:test",
                "build_targets": [
                    {
                        "id": "build-driver",
                        "argv": [
                            "/bin/sh",
                            "-c",
                            "mkdir -p build && cp driver-template build/driver",
                        ],
                        "cwd": ".",
                        "artifacts": ["build/driver"],
                    }
                ],
                "run_targets": [
                    {"id": "driver", "argv": ["driver"], "cwd": "."}
                ],
                "test_points": [
                    {
                        "id": "result",
                        "priority": "required",
                        "description": "result output",
                        "verified_on_c": True,
                    }
                ],
            }
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(project),
                "source_root": str(source),
                "rust_project_root": str(root),
                "rust_binary": {"build_command": "true", "path": "/bin/true"},
                "oracle": {
                    "kind": "upstream_tests",
                    "trust_level": "T4_upstream_trusted",
                },
                "project_discovery": discovery,
                "plan_analysis": {
                    "discovery_fingerprint": "sha256:test",
                    "coverage_assessment": {"integration_coverage": "sufficient"},
                    "test_point_coverage": [
                        {
                            "test_point_id": "result",
                            "status": "covered",
                            "case_names": ["result"],
                            "rationale": "Checks the verified output.",
                        }
                    ],
                },
                "cases": [
                    {
                        "name": "result",
                        "command": "{rust_binary}",
                        "args": [],
                        "run_target_id": "driver",
                        "covers": ["result"],
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {
                            "type": "stdout_contains_all",
                            "contains": ["result: 4"],
                            "expected_returncode": 0,
                        },
                    }
                ],
            }

            error = _replay_generated_plan_against_discovered_c(
                plan,
                project_discovery=discovery,
                validation_root=validation_root,
            )

            self.assertEqual(error, "")
            self.assertTrue(
                (
                    validation_root
                    / "discovery"
                    / "plan-replay"
                    / "workspace"
                    / "build"
                    / "driver"
                ).is_file()
            )

    def test_generated_script_oracle_is_replayed_against_discovered_c(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            validation_root = root / "blackbox"
            workspace = validation_root / "discovery" / "workspace"
            generated = validation_root / "generated_oracles"
            rust_root = root / "verify_project"
            workspace.mkdir(parents=True)
            generated.mkdir(parents=True)
            rust_root.mkdir()
            c_binary = workspace / "program"
            c_binary.write_text("#!/usr/bin/env bash\nprintf 'HTTP/1.1 200 k\\n\\nbody'\n", encoding="utf-8")
            c_binary.chmod(c_binary.stat().st_mode | stat.S_IXUSR)
            harness = generated / "harness.py"

            def write_harness(separator: str) -> None:
                harness.write_text(
                    "import json, os, pathlib, subprocess, sys\n"
                    "result = subprocess.run([os.environ['BLACKBOX_RUST_BINARY']], capture_output=True)\n"
                    f"ok = {separator!r}.encode() in result.stdout\n"
                    "if not ok:\n"
                    "    print('direct harness diagnostic: separator missing', file=sys.stderr)\n"
                    "report = {'status': 'pass' if ok else 'fail', 'assertions': [\n"
                    f"    {{'name': 'separator', 'type': 'stdout_contains', 'target': 'separator', 'expected': {separator!r}, 'actual': result.stdout.decode(errors='replace'), 'ok': ok}},\n"
                    "]}\n"
                    "pathlib.Path(os.environ['BLACKBOX_REPORT_JSON']).write_text(json.dumps(report))\n",
                    encoding="utf-8",
                )

            discovery = {
                "schema_version": 1,
                "status": "complete",
                "inventory_fingerprint": "sha256:test",
                "run_targets": [{"id": "main", "argv": ["./program"], "cwd": "."}],
                "test_points": [
                    {
                        "id": "response",
                        "priority": "required",
                        "description": "response",
                        "verified_on_c": True,
                    }
                ],
            }
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": "/bin/true", "timeout_seconds": 30},
                "oracle": {"kind": "agent_inferred", "trust_level": "T1_agent_inferred"},
                "acceptance_policy": {"allow_weak_oracle_pass": True},
                "project_discovery": discovery,
                "plan_analysis": {
                    "discovery_fingerprint": "sha256:test",
                    "coverage_assessment": {"integration_coverage": "sufficient"},
                    "test_point_coverage": [
                        {
                            "test_point_id": "response",
                            "status": "covered",
                            "case_names": ["response"],
                            "rationale": "Checks the replayed response.",
                        }
                    ],
                },
                "cases": [
                    {
                        "name": "response",
                        "kind": "command",
                        "command": "python3",
                        "args": ["{blackbox_root}/generated_oracles/harness.py"],
                        "run_target_id": "main",
                        "covers": ["response"],
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {
                            "type": "script",
                            "script": "{blackbox_root}/generated_oracles/harness.py",
                            "report": "{work_dir}/oracle_report.json",
                        },
                    }
                ],
                "constraints": {"capability_profiles": []},
            }

            write_harness("\n\n")
            accepted = _replay_generated_plan_against_discovered_c(
                plan,
                project_discovery=discovery,
                validation_root=validation_root,
            )
            self.assertEqual(accepted, "")

            write_harness("\r\n\r\n")
            rejected = _replay_generated_plan_against_discovered_c(
                plan,
                project_discovery=discovery,
                validation_root=validation_root,
            )
            self.assertIn("failed replay against verified original C", rejected)
            self.assertIn("separator", rejected)
            replay_payload = json.loads(
                rejected.split(
                    "generated acceptance cases failed replay against verified original C: ",
                    1,
                )[1]
            )
            failed_case = replay_payload["cases"][0]
            self.assertIn(
                "direct harness diagnostic: separator missing",
                failed_case["result"]["stderr"],
            )
            self.assertEqual(failed_case["target_invocations"][0]["argv"], [])
            self.assertIn("report_status", failed_case["pass_evaluation"]["mismatches"])

    def test_original_c_replay_rejects_wrapper_that_masks_the_program_exit_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            validation_root = root / "blackbox"
            workspace = validation_root / "discovery" / "workspace"
            generated = validation_root / "generated_oracles"
            workspace.mkdir(parents=True)
            generated.mkdir(parents=True)
            c_binary = workspace / "program"
            c_binary.write_text("#!/usr/bin/env bash\necho expected-error\nexit 1\n", encoding="utf-8")
            c_binary.chmod(c_binary.stat().st_mode | stat.S_IXUSR)
            wrapper = generated / "masked-exit.sh"
            wrapper.write_text(
                "#!/usr/bin/env bash\n"
                "RESULT=$(\"$BLACKBOX_RUST_BINARY\" 2>&1) || true\n"
                "RC=$?\n"
                "test \"$RC\" -eq 1 && grep -q expected-error <<<\"$RESULT\"\n",
                encoding="utf-8",
            )
            discovery = {
                "schema_version": 1,
                "status": "complete",
                "inventory_fingerprint": "sha256:test",
                "run_targets": [{"id": "main", "argv": ["./program"], "cwd": "."}],
                "test_points": [
                    {
                        "id": "error-path",
                        "priority": "required",
                        "description": "program error path",
                        "verified_on_c": True,
                    }
                ],
            }
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(root),
                "rust_binary": {"build_command": "true", "path": "/bin/true"},
                "oracle": {"kind": "upstream_tests", "trust_level": "T4_upstream_trusted"},
                "project_discovery": discovery,
                "plan_analysis": {
                    "discovery_fingerprint": "sha256:test",
                    "coverage_assessment": {"integration_coverage": "sufficient"},
                    "test_point_coverage": [
                        {
                            "test_point_id": "error-path",
                            "status": "covered",
                            "case_names": ["masked-exit"],
                            "rationale": "Checks the observed error path.",
                        }
                    ],
                },
                "cases": [
                    {
                        "name": "masked-exit",
                        "command": "bash",
                        "args": ["{blackbox_root}/generated_oracles/masked-exit.sh"],
                        "run_target_id": "main",
                        "rust_args": [],
                        "covers": ["error-path"],
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {"type": "returncode", "expected": 0},
                    }
                ],
            }

            error = _replay_generated_plan_against_discovered_c(
                plan,
                project_discovery=discovery,
                validation_root=validation_root,
            )

            self.assertIn("failed replay against verified original C", error)
            self.assertIn("masked-exit", error)

    def test_original_c_replay_does_not_silently_skip_unresolved_or_invalid_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            validation_root = root / "blackbox"
            workspace = validation_root / "discovery" / "workspace"
            workspace.mkdir(parents=True)
            plan = {
                "strategy": "inline",
                "cases": [{"name": "runtime", "run_target_id": "main"}],
            }
            discovery = {
                "run_targets": [{"id": "main", "argv": ["./missing"], "cwd": "."}],
            }

            unresolved = _replay_generated_plan_against_discovered_c(
                plan,
                project_discovery=discovery,
                validation_root=validation_root,
            )
            self.assertIn("cannot resolve executable", unresolved)

            c_binary = workspace / "program"
            c_binary.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            discovery["run_targets"][0]["argv"] = ["./program"]
            not_executable = _replay_generated_plan_against_discovered_c(
                plan,
                project_discovery=discovery,
                validation_root=validation_root,
            )
            self.assertIn("not executable", not_executable)

            c_binary.chmod(c_binary.stat().st_mode | stat.S_IXUSR)
            second_binary = workspace / "other"
            second_binary.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            second_binary.chmod(second_binary.stat().st_mode | stat.S_IXUSR)
            plan["cases"].append({"name": "other", "run_target_id": "other"})
            discovery["run_targets"].append(
                {"id": "other", "argv": ["./other"], "cwd": "."}
            )
            multiple = _replay_generated_plan_against_discovered_c(
                plan,
                project_discovery=discovery,
                validation_root=validation_root,
            )
            self.assertIn("multiple C executables", multiple)

    def test_plan_generation_rejects_unsatisfiable_discovery_before_agent_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            rust = root / "verify_project"
            source.mkdir()
            rust.mkdir()
            discovery = {
                "test_points": [
                    {"id": "normal", "priority": "required"},
                    {"id": "dump", "priority": "required"},
                ],
                "run_targets": [
                    {"id": "normal", "argv": ["./program"], "cwd": "."},
                    {"id": "dump", "argv": ["./program-dump"], "cwd": "."},
                ],
                "verification_commands": [
                    {
                        "id": "normal",
                        "run_target_id": "normal",
                        "test_point_ids": ["normal"],
                    },
                    {
                        "id": "dump",
                        "run_target_id": "dump",
                        "test_point_ids": ["dump"],
                    },
                ],
            }
            agent = FakeAgent("{}")

            plan, error = generate_plan_with_cc_mini(
                agent,
                project_root=root,
                source_root=source,
                rust_project_root=rust,
                candidate_scripts=[],
                project_discovery=discovery,
            )

            self.assertIsNone(plan)
            self.assertIn("discovery acceptance contract is unsatisfiable", error)
            self.assertIn("normal -> program", error)
            self.assertIn("dump -> program-dump", error)
            self.assertEqual(agent.calls, [])

    def test_original_c_replay_failure_is_repaired_in_the_same_plan_agent_loop(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blackbox_root = root / "blackbox"
            workspace = blackbox_root / "discovery" / "workspace"
            generated = blackbox_root / "generated_oracles"
            rust_root = root / "verify_project"
            workspace.mkdir(parents=True)
            generated.mkdir(parents=True)
            rust_root.mkdir()
            c_binary = workspace / "program"
            c_binary.write_text("#!/usr/bin/env bash\nprintf 'left\\n\\nright'\n", encoding="utf-8")
            c_binary.chmod(c_binary.stat().st_mode | stat.S_IXUSR)
            harness = generated / "harness.py"
            discovery = {
                "schema_version": 1,
                "status": "complete",
                "inventory_fingerprint": "sha256:test",
                "run_targets": [{"id": "main", "argv": ["./program"], "cwd": "."}],
                "test_points": [
                    {
                        "id": "response",
                        "priority": "required",
                        "description": "response",
                        "verified_on_c": True,
                    }
                ],
            }
            candidate = {
                "strategy": "inline",
                "plan_analysis": {
                    "oracle_suitability": [],
                    "coverage_assessment": {
                        "candidate_scripts_count": 0,
                        "integration_coverage": "sufficient",
                        "covered_functional_areas": ["response"],
                        "missing_functional_areas": [],
                        "supplemental_cases_added": ["response"],
                        "reason": "The C-verified response is covered.",
                    },
                    "selected_strategy_reason": "Use a deterministic response harness.",
                    "test_point_coverage": [
                        {
                            "test_point_id": "response",
                            "status": "covered",
                            "case_names": ["response"],
                            "rationale": "Checks the response separator.",
                        }
                    ],
                },
                "cases": [
                    {
                        "name": "response",
                        "command": "python3",
                        "args": ["{blackbox_root}/generated_oracles/harness.py"],
                        "run_target_id": "main",
                        "covers": ["response"],
                        "pass": {
                            "type": "script",
                            "script": "{blackbox_root}/generated_oracles/harness.py",
                            "report": "{work_dir}/oracle_report.json",
                        },
                    }
                ],
            }

            class RepairingAgent(FakeAgent):
                def run_task(self, task_description, acceptance_criteria=None, extra_notes=""):
                    separator = "\r\n\r\n" if not self.calls else "\n\n"
                    harness.write_text(
                        "import json, os, pathlib, subprocess\n"
                        "result = subprocess.run([os.environ['BLACKBOX_RUST_BINARY']], capture_output=True)\n"
                        f"ok = {separator!r}.encode() in result.stdout\n"
                        "report = {'status': 'pass' if ok else 'fail', 'assertions': ["
                        f"{{'name': 'separator', 'type': 'stdout_contains', 'target': 'separator', 'expected': {separator!r}, 'actual': result.stdout.decode(errors='replace'), 'ok': ok}}]}}\n"
                        "pathlib.Path(os.environ['BLACKBOX_REPORT_JSON']).write_text(json.dumps(report))\n",
                        encoding="utf-8",
                    )
                    self.response = json.dumps(candidate)
                    return super().run_task(task_description, acceptance_criteria, extra_notes)

            agent = RepairingAgent("")
            plan, error = generate_plan_with_cc_mini(
                agent,
                project_root=root,
                source_root=root,
                rust_project_root=rust_root,
                candidate_scripts=[],
                output_plan_path=blackbox_root / "acceptance_plan.json",
                max_validation_attempts=1,
                max_oracle_repair_attempts=2,
                allow_weak_oracle_pass=True,
                project_discovery=discovery,
            )

            self.assertEqual(error, "")
            self.assertIsNotNone(plan)
            self.assertEqual(len(agent.calls), 2)
            self.assertIn("failed replay against verified original C", agent.calls[1]["task"])

    def test_materialize_generated_plan_supplies_execution_skeleton(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_root = root / "src"
            rust_root = root / "verify_project"
            candidate = {
                "strategy": "inline",
                "plan_analysis": {
                    "oracle_suitability": [],
                    "coverage_assessment": {
                        "candidate_scripts_count": 0,
                        "integration_coverage": "sufficient",
                        "covered_functional_areas": ["deterministic output"],
                        "missing_functional_areas": [],
                        "supplemental_cases_added": ["full-execution"],
                        "reason": "The executable has one deterministic path.",
                    },
                    "selected_strategy_reason": "No reusable scripts exist.",
                },
                "cases": [
                    {
                        "name": "full-execution",
                        "pass": {
                            "type": "stdout_contains_all",
                            "contains": ["ok"],
                            "expected_returncode": 0,
                        },
                    }
                ],
            }

            plan = materialize_generated_plan(
                candidate,
                project_root=root,
                source_root=source_root,
                rust_project_root=rust_root,
            )

            self.assertEqual(plan["project_kind"], "executable")
            self.assertEqual(plan["project_root"], str(root.resolve()))
            self.assertEqual(plan["source_root"], str(source_root.resolve()))
            self.assertEqual(plan["rust_project_root"], str(rust_root.resolve()))
            self.assertEqual(
                plan["rust_binary"],
                {
                    "build_command": "cargo build --quiet",
                    "path": "target/debug/verify_project",
                    "timeout_seconds": 300,
                },
            )
            self.assertEqual(
                plan["constraints"],
                {
                    "may_modify_original_benchmark": False,
                    "may_modify_original_tests": False,
                    "repair_may_modify_plan": True,
                    "capability_profiles": [],
                },
            )
            self.assertEqual(plan["oracle"]["kind"], "agent_inferred")
            self.assertEqual(plan["oracle"]["trust_level"], "T1_agent_inferred")
            self.assertEqual(
                plan["cases"][0],
                {
                    "name": "full-execution",
                    "kind": "command",
                    "command": "{rust_binary}",
                    "cwd": "{work_dir}",
                    "timeout_seconds": 120,
                    "pass": {
                        "type": "stdout_contains_all",
                        "contains": ["ok"],
                        "expected_returncode": 0,
                    },
                },
            )

    def test_materialize_generated_plan_normalizes_unambiguous_agent_aliases(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = materialize_generated_plan(
                {
                    "strategy": "inline",
                    "plan_analysis": {},
                    "cases": [
                        {
                            "name": "run",
                            "timeout": 45,
                            "pass": {
                                "rule": "returncode",
                                "expected_returncode": 7,
                            },
                        }
                    ],
                },
                project_root=root,
                source_root=root / "src",
                rust_project_root=root / "verify_project",
            )

            self.assertEqual(plan["cases"][0]["timeout_seconds"], 45)
            self.assertEqual(plan["cases"][0]["pass"], {"type": "returncode", "expected": 7})
            self.assertEqual(
                plan["plan_analysis"]["normalization_warnings"],
                [
                    "cases[0].timeout normalized to timeout_seconds",
                    "cases[0].pass.rule normalized to pass.type",
                    "cases[0].pass.expected_returncode normalized to pass.expected for returncode",
                ],
            )

    def test_materialize_differential_plan_supplies_required_case_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = materialize_generated_plan(
                {
                    "strategy": "differential",
                    "plan_analysis": {},
                    "oracle": {
                        "kind": "generated_c_baseline",
                        "build_command": "cc main.c -o {oracle_binary}",
                    },
                    "cases": [
                        {
                            "command": "{rust_binary} --scene {source_root}/scene.txt",
                            "pass": {"type": "returncode", "expected_returncode": 0},
                        }
                    ],
                },
                project_root=root,
                source_root=root / "src",
                rust_project_root=root / "verify_project",
            )

            self.assertEqual(plan["cases"][0]["name"], "case_1")
            self.assertEqual(plan["cases"][0]["kind"], "differential")
            self.assertEqual(
                plan["cases"][0]["command"],
                "{rust_binary} --scene {source_root}/scene.txt",
            )
            self.assertEqual(
                plan["cases"][0]["oracle_command"],
                "{oracle_binary} --scene {source_root}/scene.txt",
            )

    def test_materialize_generated_plan_assigns_strategy_owned_oracle_trust(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            expected = {
                "smoke_only": ("smoke_only", "T0_unverified"),
                "inline": ("agent_inferred", "T1_agent_inferred"),
                "differential": ("c_differential", "T3_c_differential"),
                "existing_scripts": ("upstream_tests", "T4_upstream_trusted"),
            }

            for strategy, (kind, trust_level) in expected.items():
                plan = materialize_generated_plan(
                    {"strategy": strategy, "plan_analysis": {}, "oracle": {"trust_level": "T4_upstream_trusted"}, "cases": []},
                    project_root=root,
                    source_root=root,
                    rust_project_root=root / "verify_project",
                )
                self.assertEqual(plan["oracle"]["kind"], kind)
                self.assertEqual(plan["oracle"]["trust_level"], trust_level)

    def test_generate_plan_materializes_sparse_semantic_cases(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_root = root / "src"
            rust_root = root / "verify_project"
            source_root.mkdir()
            rust_root.mkdir()
            candidate = {
                "strategy": "inline",
                "plan_analysis": {
                    "oracle_suitability": [],
                    "coverage_assessment": {
                        "candidate_scripts_count": 0,
                        "integration_coverage": "sufficient",
                        "covered_functional_areas": ["output"],
                        "missing_functional_areas": [],
                        "supplemental_cases_added": ["run"],
                        "reason": "One deterministic execution path.",
                    },
                    "selected_strategy_reason": "No scripts exist.",
                },
                "cases": [
                    {
                        "name": "run",
                        "pass": {
                            "type": "stdout_contains_all",
                            "contains": ["ok"],
                            "expected_returncode": 0,
                        },
                    }
                ],
            }
            agent = FakeAgent(json.dumps(candidate))

            plan, error = generate_plan_with_cc_mini(
                agent,
                project_root=root,
                source_root=source_root,
                rust_project_root=rust_root,
                candidate_scripts=[],
            )

            self.assertEqual(error, "")
            self.assertEqual(plan["cases"][0]["timeout_seconds"], 120)
            validation = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")
            self.assertTrue(validation.ok, validation.message)

    def test_generate_plan_materializes_pipeline_owned_warning_policy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_root = root / "src"
            rust_root = root / "verify_project"
            source_root.mkdir()
            rust_root.mkdir()
            candidate = {
                "strategy": "inline",
                "acceptance_policy": {"allow_weak_oracle_pass": False},
                "plan_analysis": {
                    "oracle_suitability": [],
                    "coverage_assessment": {
                        "candidate_scripts_count": 0,
                        "integration_coverage": "sufficient",
                        "covered_functional_areas": ["output"],
                        "missing_functional_areas": [],
                        "supplemental_cases_added": ["run"],
                        "reason": "One deterministic execution path.",
                    },
                    "selected_strategy_reason": "No scripts exist.",
                },
                "cases": [
                    {
                        "name": "run",
                        "pass": {"type": "returncode", "expected": 0},
                    }
                ],
            }
            agent = FakeAgent(json.dumps(candidate))

            plan, error = generate_plan_with_cc_mini(
                agent,
                project_root=root,
                source_root=source_root,
                rust_project_root=rust_root,
                candidate_scripts=[],
                allow_weak_oracle_pass=True,
            )

            self.assertEqual(error, "")
            self.assertEqual(plan["acceptance_policy"], {"allow_weak_oracle_pass": True})
            self.assertIn("字段名必须是 pass.type", agent.calls[0]["task"])
            self.assertIn("禁止使用 pass.rule", agent.calls[0]["task"])
            self.assertIn('"stdout_contains_all"', agent.calls[0]["task"])
            self.assertIn('"required": [', agent.calls[0]["task"])
            self.assertIn('"acceptance_plan_candidate"', agent.calls[0]["task"])
            self.assertIn('"additionalProperties": false', agent.calls[0]["task"])
            self.assertIn("case.args", agent.calls[0]["task"])
            self.assertIn(
                "Use rust_arg_sets instead",
                agent.calls[0]["task"],
            )
            self.assertIn("shell=False", agent.calls[0]["task"])

    def test_generate_plan_repairs_invalid_plan_before_returning(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_root = root / "src"
            rust_root = root / "verify_project"
            source_root.mkdir()
            rust_root.mkdir()
            analysis = {
                "oracle_suitability": [],
                "coverage_assessment": {
                    "candidate_scripts_count": 0,
                    "integration_coverage": "sufficient",
                    "covered_functional_areas": ["output"],
                    "missing_functional_areas": [],
                    "supplemental_cases_added": ["run"],
                    "reason": "One deterministic execution path.",
                },
                "selected_strategy_reason": "No scripts exist.",
            }
            invalid = {
                "strategy": "inline",
                "plan_analysis": analysis,
                "cases": [
                    {
                        "name": "run",
                        "pass": {
                            "type": "unsupported_rule",
                            "contains": ["ok"],
                        },
                    }
                ],
            }
            repaired = copy.deepcopy(invalid)
            repaired["cases"][0]["pass"] = {
                "type": "stdout_contains_all",
                "contains": ["ok"],
                "expected_returncode": 0,
            }
            agent = SequenceAgent([json.dumps(invalid), json.dumps(repaired)])

            plan, error = generate_plan_with_cc_mini(
                agent,
                project_root=root,
                source_root=source_root,
                rust_project_root=rust_root,
                candidate_scripts=[],
                output_plan_path=root / "blackbox" / "acceptance_plan.json",
            )

            self.assertEqual(error, "")
            self.assertEqual(len(agent.calls), 2)
            self.assertIn("unsupported pass rule type", agent.calls[1]["task"])
            self.assertIn('"type": "unsupported_rule"', agent.calls[1]["task"])
            self.assertEqual(plan["cases"][0]["pass"]["type"], "stdout_contains_all")
            attempts = sorted((root / "blackbox" / "plan_attempts").glob("attempt-*.json"))
            self.assertEqual(len(attempts), 2)
            self.assertEqual(json.loads(attempts[0].read_text(encoding="utf-8")), invalid)
            self.assertEqual(json.loads(attempts[1].read_text(encoding="utf-8")), repaired)
            validation = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")
            self.assertTrue(validation.ok, validation.message)

    def test_generate_plan_does_not_delete_or_reuse_stale_final_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_root = root / "src"
            rust_root = root / "verify_project"
            blackbox_root = root / "blackbox"
            source_root.mkdir()
            rust_root.mkdir()
            blackbox_root.mkdir()
            final_plan_path = blackbox_root / "acceptance_plan.json"
            final_plan_path.write_text('{"stale": true}\n', encoding="utf-8")
            agent = FakeAgent("")

            plan, error = generate_plan_with_cc_mini(
                agent,
                project_root=root,
                source_root=source_root,
                rust_project_root=rust_root,
                candidate_scripts=[],
                output_plan_path=final_plan_path,
                max_validation_attempts=1,
            )

            self.assertIsNone(plan)
            self.assertIn("did not return a parseable JSON plan", error)
            self.assertEqual(final_plan_path.read_text(encoding="utf-8"), '{"stale": true}\n')
            self.assertIn("plan_attempts/attempt-", agent.calls[0]["task"])

    def test_generate_plan_repairs_oracle_until_original_c_satisfies_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_root = root / "src"
            rust_root = root / "verify_project"
            blackbox_root = root / "blackbox"
            source_root.mkdir()
            rust_root.mkdir()
            (source_root / "main.c").write_text(
                '#include <stdio.h>\nint main(void) { puts("c-baseline"); return 0; }\n',
                encoding="utf-8",
            )
            oracle_binary = blackbox_root / "oracle" / "bin" / "c_oracle"
            analysis = {
                "oracle_suitability": [],
                "coverage_assessment": {
                    "candidate_scripts_count": 0,
                    "integration_coverage": "sufficient",
                    "covered_functional_areas": ["output"],
                    "missing_functional_areas": [],
                    "supplemental_cases_added": ["run"],
                    "reason": "One deterministic execution path.",
                },
                "selected_strategy_reason": "Validate an inferred oracle against original C.",
            }

            def candidate(expected):
                return {
                    "strategy": "inline",
                    "plan_analysis": analysis,
                    "oracle": {
                        "kind": "generated_c_baseline",
                        "trust_level": "T2_generated_c_validated",
                        "build_command": "cc src/main.c -o {oracle_binary}",
                        "binary_path": str(oracle_binary),
                        "timeout_seconds": 30,
                    },
                    "cases": [
                        {
                            "name": "run",
                            "pass": {
                                "type": "stdout_contains_all",
                                "contains": [expected],
                                "expected_returncode": 0,
                            },
                        }
                    ],
                }

            agent = SequenceAgent(
                [
                    json.dumps(candidate("wrong-output")),
                    json.dumps(candidate("c-baseline")),
                ]
            )

            plan, error = generate_plan_with_cc_mini(
                agent,
                project_root=root,
                source_root=source_root,
                rust_project_root=rust_root,
                candidate_scripts=[],
                output_plan_path=blackbox_root / "acceptance_plan.json",
            )

            self.assertEqual(error, "")
            self.assertEqual(len(agent.calls), 2)
            self.assertIn("generated C oracle validation failed", agent.calls[1]["task"])
            self.assertIn('"actual_stdout": "c-baseline\\n"', agent.calls[1]["task"])
            self.assertIn('"missing": ["wrong-output"]', agent.calls[1]["task"])
            self.assertEqual(plan["oracle"]["trust_level"], "T2_generated_c_validated")
            self.assertEqual(plan["oracle"]["validation"]["status"], "validated")

    def test_generate_plan_maintains_independent_schema_and_oracle_repair_budgets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_root = root / "src"
            rust_root = root / "verify_project"
            blackbox_root = root / "blackbox"
            source_root.mkdir()
            rust_root.mkdir()
            (source_root / "main.c").write_text("int main(void) { return 0; }\n", encoding="utf-8")
            analysis = {
                "oracle_suitability": [],
                "coverage_assessment": {
                    "candidate_scripts_count": 0,
                    "integration_coverage": "sufficient",
                    "covered_functional_areas": ["execution"],
                    "missing_functional_areas": [],
                    "supplemental_cases_added": ["run"],
                    "reason": "One deterministic execution path.",
                },
                "selected_strategy_reason": "Use the original C executable as a differential oracle.",
            }

            def inline_candidate(pass_rule):
                return {
                    "strategy": "inline",
                    "plan_analysis": analysis,
                    "cases": [{"name": "run", "pass": pass_rule}],
                }

            def differential_candidate(source_name):
                return {
                    "strategy": "differential",
                    "plan_analysis": analysis,
                    "oracle": {
                        "kind": "generated_c_baseline",
                        "build_command": f"cc {source_name} -o {{oracle_binary}}",
                    },
                    "cases": [{"name": "run", "pass": {"type": "returncode", "expected_returncode": 0}}],
                }

            agent = SequenceAgent(
                [
                    json.dumps(inline_candidate({"type": "unsupported_one"})),
                    json.dumps(inline_candidate({"type": "unsupported_two"})),
                    json.dumps(differential_candidate("missing.c")),
                    json.dumps(differential_candidate("main.c")),
                ]
            )

            plan, error = generate_plan_with_cc_mini(
                agent,
                project_root=root,
                source_root=source_root,
                rust_project_root=rust_root,
                candidate_scripts=[],
                output_plan_path=blackbox_root / "acceptance_plan.json",
                max_validation_attempts=3,
                max_oracle_repair_attempts=2,
            )

            self.assertEqual(error, "")
            self.assertEqual(len(agent.calls), 4)
            self.assertEqual(plan["oracle"]["trust_level"], "T3_c_differential")

    def test_generate_differential_plan_certifies_c_baseline_as_t3(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_root = root / "src"
            rust_root = root / "verify_project"
            blackbox_root = root / "blackbox"
            source_root.mkdir()
            rust_root.mkdir()
            (source_root / "main.c").write_text(
                '#include <stdio.h>\nint main(void) { puts("same-output"); return 0; }\n',
                encoding="utf-8",
            )
            candidate = {
                "strategy": "differential",
                "plan_analysis": {
                    "oracle_suitability": [],
                    "coverage_assessment": {
                        "candidate_scripts_count": 0,
                        "integration_coverage": "sufficient",
                        "covered_functional_areas": ["output"],
                        "missing_functional_areas": [],
                        "supplemental_cases_added": ["differential"],
                        "reason": "Original C is the runtime oracle.",
                    },
                    "selected_strategy_reason": "Compare C and Rust output directly.",
                },
                "oracle": {
                    "kind": "generated_c_baseline",
                    "build_command": "cc src/main.c -o {oracle_binary}",
                    "timeout_seconds": 30,
                },
                "cases": [
                    {
                        "name": "differential",
                        "kind": "differential",
                        "command": "{rust_binary}",
                        "oracle_command": "{oracle_binary}",
                        "pass": {"type": "stdout_eq", "expected_returncode": 0},
                    }
                ],
            }
            agent = FakeAgent(json.dumps(candidate))

            plan, error = generate_plan_with_cc_mini(
                agent,
                project_root=root,
                source_root=source_root,
                rust_project_root=rust_root,
                candidate_scripts=[],
                output_plan_path=blackbox_root / "acceptance_plan.json",
            )

            self.assertEqual(error, "")
            self.assertEqual(len(agent.calls), 1)
            self.assertEqual(plan["oracle"]["trust_level"], "T3_c_differential")
            self.assertEqual(plan["oracle"]["validation"]["status"], "validated")
            self.assertTrue((blackbox_root / "oracle" / "oracle_bundle.json").is_file())

    def test_discovers_t_scripts_under_tests_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests = root / "tests"
            tests.mkdir()
            (tests / "t0").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
            (tests / "note.txt").write_text("ignore\n", encoding="utf-8")

            scripts = discover_candidate_scripts(root)

            self.assertEqual([path.name for path in scripts], ["t0"])

    def test_build_existing_script_plan_uses_scripts_as_returncode_oracles(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            tests = root / "tests"
            rust_root.mkdir()
            tests.mkdir()
            script = tests / "t0"
            script.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            script.chmod(script.stat().st_mode | stat.S_IXUSR)

            plan = build_existing_script_plan(
                project_root=root,
                source_root=root / "src",
                rust_project_root=rust_root,
                scripts=[script],
            )

            self.assertEqual(plan["strategy"], "existing_scripts")
            self.assertEqual(plan["rust_binary"]["build_command"], "cargo build --quiet")
            self.assertEqual(plan["cases"][0]["command"], f"bash {script} {{rust_binary}}")
            self.assertEqual(plan["cases"][0]["pass"], {"type": "returncode", "expected": 0})
            self.assertIn("coverage_assessment", plan["plan_analysis"])
            self.assertEqual(
                plan["plan_analysis"]["coverage_assessment"]["candidate_scripts_count"],
                1,
            )

    def test_extract_acceptance_plan_json_accepts_markdown_fenced_json(self):
        payload = {"schema_version": 1, "project_kind": "executable", "strategy": "existing_scripts", "cases": []}
        response = "```json\n" + json.dumps(payload) + "\n```"

        self.assertEqual(extract_acceptance_plan_json(response), payload)

    def test_extract_acceptance_plan_json_ignores_embedded_fixture_example(self):
        response = (
            "Plan written to attempt.json. Example fixture:\n"
            '```json\n{"source":"{project_root}/input.txt","destination":"input.txt"}\n```'
        )

        self.assertIsNone(extract_acceptance_plan_json(response))

    def test_generate_plan_with_cc_mini_asks_agent_to_analyze_candidate_scripts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            src = root / "src"
            tests = root / "tests"
            rust_root.mkdir()
            src.mkdir()
            tests.mkdir()
            (root / "README.md").write_text("reads stdin and prints an md5 digest\n", encoding="utf-8")
            (root / "Makefile").write_text("md5: src/main.c src/md5.c\n", encoding="utf-8")
            (src / "main.c").write_text("int main(void) { return 0; }\n", encoding="utf-8")
            (src / "compile_commands.json").write_text("[]\n", encoding="utf-8")
            script = tests / "t0"
            script.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")

            response_plan = build_existing_script_plan(
                project_root=root,
                source_root=src,
                rust_project_root=rust_root,
                scripts=[script],
            )
            agent = FakeAgent(json.dumps(response_plan))

            plan, error = generate_plan_with_cc_mini(
                agent,
                project_root=root,
                source_root=src,
                rust_project_root=rust_root,
                candidate_scripts=[script],
            )

            self.assertEqual(error, "")
            self.assertEqual(plan["strategy"], "existing_scripts")
            self.assertEqual(len(agent.calls), 1)
            prompt = agent.calls[0]["task"]
            self.assertIn(str(script), prompt)
            self.assertIn("reads stdin and prints an md5 digest", prompt)
            self.assertIn("int main(void)", prompt)
            self.assertIn("compile_commands.json", prompt)

    def test_discovery_backed_plan_uses_compact_evidence_and_locked_coverage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_root = root / "src"
            rust_root = root / "verify_project"
            source_root.mkdir()
            rust_root.mkdir()
            c_workspace = root / "blackbox" / "discovery" / "workspace"
            c_workspace.mkdir(parents=True)
            c_binary = c_workspace / "program"
            c_binary.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            c_binary.chmod(c_binary.stat().st_mode | stat.S_IXUSR)
            (source_root / "main.c").write_text(
                "int main(void) { return 0; }\n" + ("/* repeated source */\n" * 500),
                encoding="utf-8",
            )
            discovery = {
                "schema_version": 1,
                "status": "complete",
                "inventory_fingerprint": "sha256:inventory",
                "project_kinds": ["command"],
                "analysis": "A command with one deterministic behavior.",
                "build_targets": [],
                "run_targets": [{"id": "main", "argv": ["./program"], "cwd": "."}],
                "existing_tests": [],
                "capabilities": [],
                "dependencies": [],
                "test_points": [
                    {
                        "id": "core",
                        "description": "core behavior",
                        "priority": "required",
                        "evidence": ["src/main.c:1"],
                    }
                ],
                "verification_commands": [
                    {
                        "id": "verify-core",
                        "assertion_kind": "self_check",
                        "argv": ["/bin/true"],
                        "test_point_ids": ["core"],
                    }
                ],
                "verification_results": [
                    {
                        "id": "verify-core",
                        "test_point_ids": ["core"],
                        "verified_test_point_ids": ["core"],
                        "ok": True,
                        "runs": [{"returncode": 0, "stdout": "", "stderr": ""}],
                    }
                ],
                "blockers": [],
            }
            response_plan = {
                "strategy": "inline",
                "plan_analysis": {
                    "oracle_suitability": [],
                    "coverage_assessment": {
                        "candidate_scripts_count": 0,
                        "integration_coverage": "sufficient",
                        "covered_functional_areas": ["core"],
                        "missing_functional_areas": [],
                        "supplemental_cases_added": ["core-case"],
                        "reason": "All required discovery points are covered.",
                    },
                    "test_point_coverage": [
                        {
                            "test_point_id": "core",
                            "status": "covered",
                            "case_names": ["core-case"],
                            "rationale": "The case covers the C-verified point.",
                        }
                    ],
                },
                "cases": [
                    {
                        "name": "core-case",
                        "run_target_id": "main",
                        "covers": ["core"],
                        "pass": {"type": "returncode", "expected": 0},
                    }
                ],
            }
            agent = FakeAgent(json.dumps(response_plan))

            plan, error = generate_plan_with_cc_mini(
                agent,
                project_root=root,
                source_root=source_root,
                rust_project_root=rust_root,
                candidate_scripts=[],
                project_discovery=discovery,
            )

            self.assertEqual(error, "")
            self.assertEqual(plan["project_discovery"]["inventory_fingerprint"], "sha256:inventory")
            self.assertTrue(plan["project_discovery"]["test_points"][0]["verified_on_c"])
            self.assertEqual(plan["cases"][0]["covers"], ["core"])
            prompt = agent.calls[0]["task"]
            self.assertIn("project discovery", prompt)
            self.assertNotIn("/* repeated source */", prompt)
            self.assertNotIn(str(rust_root), prompt)
            self.assertNotIn(f"project_root: {root.resolve()}", prompt)
            self.assertNotIn(f"source_root: {source_root.resolve()}", prompt)
            self.assertIn("generated_asset_root", prompt)
            self.assertIn("case.fixtures", prompt)
            self.assertIn("required_assets", prompt)
            self.assertIn("辅助 case", prompt)
            self.assertIn("根据 discovery.build_targets", prompt)
            self.assertIn(str((rust_root.parent / "blackbox" / "generated_oracles").resolve()), prompt)
            self.assertNotIn("plan_attempts/generated_oracles", prompt)

    def test_plan_agent_rust_access_is_a_purity_violation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            rust_root.mkdir()

            error = _plan_agent_purity_error(
                {
                    "tool_calls": [
                        {
                            "name": "Read",
                            "args": {"file_path": str(rust_root / "src" / "main.rs")},
                        }
                    ]
                },
                rust_project_root=rust_root,
                agent_workspace=root / "blackbox",
            )

            self.assertIn("purity violation", error)

    def test_plan_agent_write_outside_blackbox_is_a_purity_violation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blackbox = root / "blackbox"
            blackbox.mkdir()

            error = _plan_agent_purity_error(
                {
                    "tool_calls": [
                        {
                            "name": "Write",
                            "args": {
                                "file_path": str(root / "benchmark" / "_blackbox_harness.py"),
                                "content": "bad",
                            },
                        }
                    ]
                },
                rust_project_root=root / "verify_project",
                agent_workspace=blackbox,
            )

            self.assertIn("outside the blackbox planning workspace", error)

    def test_generated_script_must_be_blackbox_owned_or_preexisting(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            blackbox = root / "blackbox"
            source.mkdir()
            blackbox.mkdir()
            generated = source / "_blackbox_harness.py"
            generated.write_text("print('bad')\n", encoding="utf-8")
            candidate = {
                "cases": [
                    {
                        "pass": {
                            "type": "script",
                            "script": "{source_root}/_blackbox_harness.py",
                            "report": "{work_dir}/report.json",
                        }
                    }
                ]
            }

            error = _validate_generated_plan_assets(
                candidate,
                project_root=root,
                source_root=source,
                blackbox_root=blackbox,
                allowed_original_scripts=[],
            )

            self.assertIn("must stay under {blackbox_root}", error)

    def test_generated_python_oracle_ignores_words_in_docstrings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blackbox = root / "blackbox"
            generated_root = blackbox / "generated_oracles"
            source = root / "source"
            blackbox.mkdir()
            generated_root.mkdir()
            source.mkdir()
            harness = generated_root / "harness.py"
            harness.write_text(
                '"""This is a basic service test description."""\n'
                "def main():\n"
                "    return 0\n",
                encoding="utf-8",
            )
            candidate = {
                "cases": [
                    {
                        "pass": {
                            "type": "script",
                            "script": "{blackbox_root}/generated_oracles/harness.py",
                            "report": "{work_dir}/report.json",
                        }
                    }
                ]
            }

            error = _validate_generated_plan_assets(
                candidate,
                project_root=root,
                source_root=source,
                blackbox_root=blackbox,
                allowed_original_scripts=[],
            )

            self.assertEqual(error, "")

    def test_generated_python_oracle_checks_actual_host_command_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blackbox = root / "blackbox"
            generated_root = blackbox / "generated_oracles"
            source = root / "source"
            blackbox.mkdir()
            generated_root.mkdir()
            source.mkdir()
            harness = generated_root / "harness.py"
            harness.write_text(
                "import subprocess\n"
                "subprocess.run(['service', 'example', 'stop'])\n",
                encoding="utf-8",
            )
            candidate = {
                "cases": [
                    {
                        "pass": {
                            "type": "script",
                            "script": "{blackbox_root}/generated_oracles/harness.py",
                            "report": "{work_dir}/report.json",
                        }
                    }
                ]
            }

            error = _validate_generated_plan_assets(
                candidate,
                project_root=root,
                source_root=source,
                blackbox_root=blackbox,
                allowed_original_scripts=[],
            )

            self.assertIn("actual process operation", error)
            self.assertIn("service", error)

    def test_plan_validation_reserves_final_call_for_full_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_root = root / "src"
            rust_root = root / "verify_project"
            blackbox_root = root / "blackbox"
            source_root.mkdir()
            rust_root.mkdir()
            blackbox_root.mkdir()
            plan = build_existing_script_plan(
                project_root=root,
                source_root=source_root,
                rust_project_root=rust_root,
                scripts=[],
            )
            plan["strategy"] = "inline"
            plan["cases"] = [
                {
                    "name": "run",
                    "pass": {"type": "returncode", "expected": 0},
                }
            ]
            plan_path = blackbox_root / "plan_candidate.json"
            plan_path.write_text(json.dumps(plan), encoding="utf-8")
            tool = BlackboxPlanValidationTool(
                validation_root=blackbox_root,
                project_root=root,
                source_root=source_root,
                rust_project_root=rust_root,
                candidate_scripts=[],
                allow_weak_oracle_pass=True,
                project_discovery=None,
                capability_profiles=[],
                max_calls=5,
            )

            for _ in range(4):
                self.assertEqual(
                    tool.execute(plan_path=str(plan_path), mode="cases")["status"],
                    "accepted",
                )
            routed = tool.execute(plan_path=str(plan_path), mode="cases")
            self.assertEqual(routed["status"], "rejected")
            self.assertEqual(routed["code"], "final_validation_required")
            self.assertEqual(tool.calls, 4)

            accepted = tool.execute(plan_path=str(plan_path), mode="full")
            self.assertEqual(accepted["status"], "accepted")
            self.assertEqual(accepted["stage"], "full_validation")
            self.assertEqual(tool.calls, 5)

    def test_plan_validation_full_mode_executes_rust_cases(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            source_root = root / "source"
            blackbox_root = root / "blackbox"
            (rust_root / "src").mkdir(parents=True)
            source_root.mkdir()
            blackbox_root.mkdir()
            (rust_root / "Cargo.toml").write_text(
                "[package]\nname='verify_project'\nversion='0.1.0'\nedition='2021'\n",
                encoding="utf-8",
            )
            (rust_root / "src" / "main.rs").write_text(
                "fn main() { std::process::exit(7); }\n",
                encoding="utf-8",
            )
            discovery = {
                "schema_version": 1,
                "status": "complete",
                "inventory_fingerprint": "sha256:test",
                "build_targets": [],
                "run_targets": [
                    {
                        "id": "main",
                        "argv": ["./program"],
                        "cwd": ".",
                        "kind": "command",
                        "lifecycle": "one_shot",
                        "required_assets": [],
                    }
                ],
                "test_points": [
                    {
                        "id": "runs",
                        "priority": "required",
                        "description": "Program exits successfully.",
                    }
                ],
                "verification_results": [
                    {
                        "id": "verify-runs",
                        "ok": True,
                        "verified_test_point_ids": ["runs"],
                    }
                ],
                "blockers": [],
            }
            candidate = {
                "strategy": "inline",
                "plan_analysis": {
                    "oracle_suitability": [],
                    "coverage_assessment": {
                        "candidate_scripts_count": 0,
                        "integration_coverage": "sufficient",
                        "covered_functional_areas": ["execution"],
                        "missing_functional_areas": [],
                        "supplemental_cases_added": ["run"],
                        "reason": "Executes the translated program.",
                    },
                    "test_point_coverage": [
                        {
                            "test_point_id": "runs",
                            "status": "covered",
                            "case_names": ["run"],
                            "rationale": "Checks the process exit status.",
                        }
                    ],
                },
                "cases": [
                    {
                        "name": "run",
                        "run_target_id": "main",
                        "covers": ["runs"],
                        "pass": {"type": "returncode", "expected": 0},
                    }
                ],
            }
            plan_path = blackbox_root / "plan_candidate.json"
            plan_path.write_text(json.dumps(candidate), encoding="utf-8")
            tool = BlackboxPlanValidationTool(
                validation_root=blackbox_root,
                project_root=root,
                source_root=source_root,
                rust_project_root=rust_root,
                candidate_scripts=[],
                allow_weak_oracle_pass=True,
                project_discovery=discovery,
                capability_profiles=[],
                max_calls=1,
            )

            with patch(
                "pipeline.executable_acceptance._replay_generated_plan_against_discovered_c",
                return_value="",
            ):
                result = tool.execute(plan_path=str(plan_path), mode="full")

            self.assertEqual(result["status"], "accepted")
            self.assertEqual(result["stage"], "full_validation")
            self.assertEqual(result["rust_preflight"]["status"], "fail")
            self.assertEqual(result["rust_preflight"]["cases"][0]["name"], "run")

    def test_plan_validation_rejects_harness_that_never_invokes_rust(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            source_root = root / "source"
            blackbox_root = root / "blackbox"
            generated_root = blackbox_root / "generated_oracles"
            (rust_root / "src").mkdir(parents=True)
            source_root.mkdir()
            generated_root.mkdir(parents=True)
            (rust_root / "Cargo.toml").write_text(
                "[package]\nname='verify_project'\nversion='0.1.0'\nedition='2021'\n",
                encoding="utf-8",
            )
            (rust_root / "src" / "main.rs").write_text(
                "fn main() {}\n",
                encoding="utf-8",
            )
            harness = generated_root / "fake.py"
            harness.write_text(
                "import json, os, pathlib\n"
                "report = {'status': 'pass', 'assertions': [{\n"
                "  'name': 'fake', 'type': 'stdout_contains', 'ok': True,\n"
                "  'test_point_ids': ['runs'], 'expected': 'ok', 'actual': 'ok'}]}\n"
                "pathlib.Path(os.environ['BLACKBOX_REPORT_JSON']).write_text(json.dumps(report))\n",
                encoding="utf-8",
            )
            discovery = {
                "schema_version": 1,
                "status": "complete",
                "inventory_fingerprint": "sha256:test",
                "build_targets": [],
                "run_targets": [
                    {
                        "id": "main",
                        "argv": ["./program"],
                        "cwd": ".",
                        "kind": "command",
                        "lifecycle": "one_shot",
                        "required_assets": [],
                    }
                ],
                "test_points": [
                    {
                        "id": "runs",
                        "priority": "required",
                        "description": "Program runs.",
                    }
                ],
                "verification_results": [
                    {
                        "id": "verify-runs",
                        "ok": True,
                        "verified_test_point_ids": ["runs"],
                    }
                ],
                "blockers": [],
            }
            candidate = {
                "strategy": "inline",
                "plan_analysis": {
                    "oracle_suitability": [],
                    "coverage_assessment": {
                        "candidate_scripts_count": 0,
                        "integration_coverage": "sufficient",
                        "covered_functional_areas": ["execution"],
                        "missing_functional_areas": [],
                        "supplemental_cases_added": ["fake"],
                        "reason": "Runs a harness.",
                    },
                    "test_point_coverage": [
                        {
                            "test_point_id": "runs",
                            "status": "covered",
                            "case_names": ["fake"],
                            "rationale": "Harness reports execution.",
                        }
                    ],
                },
                "cases": [
                    {
                        "name": "fake",
                        "command": "python3 {blackbox_root}/generated_oracles/fake.py",
                        "run_target_id": "main",
                        "covers": ["runs"],
                        "pass": {
                            "type": "script",
                            "script": "{blackbox_root}/generated_oracles/fake.py",
                            "report": "{work_dir}/report.json",
                        },
                    }
                ],
            }
            plan_path = blackbox_root / "plan_candidate.json"
            plan_path.write_text(json.dumps(candidate), encoding="utf-8")
            tool = BlackboxPlanValidationTool(
                validation_root=blackbox_root,
                project_root=root,
                source_root=source_root,
                rust_project_root=rust_root,
                candidate_scripts=[],
                allow_weak_oracle_pass=True,
                project_discovery=discovery,
                capability_profiles=[],
                max_calls=1,
            )

            with patch(
                "pipeline.executable_acceptance._replay_generated_plan_against_discovered_c",
                return_value="",
            ):
                result = tool.execute(plan_path=str(plan_path), mode="full")

            self.assertEqual(result["status"], "rejected")
            self.assertEqual(result["stage"], "rust_replay")
            self.assertIn(
                "did not invoke",
                result["failed_cases"][0]["message"],
            )

    def test_plan_validation_attempt_summary_keeps_top_level_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_root = root / "src"
            rust_root = root / "verify_project"
            blackbox_root = root / "blackbox"
            source_root.mkdir()
            rust_root.mkdir()
            blackbox_root.mkdir()
            plan_path = blackbox_root / "plan_candidate.json"
            plan_path.write_text("{not-json", encoding="utf-8")
            tool = BlackboxPlanValidationTool(
                validation_root=blackbox_root,
                project_root=root,
                source_root=source_root,
                rust_project_root=rust_root,
                candidate_scripts=[],
                allow_weak_oracle_pass=True,
                project_discovery=None,
                capability_profiles=[],
                max_calls=1,
            )

            tool.execute(plan_path=str(plan_path), mode="full")
            summary = json.loads(
                (blackbox_root / "plan_attempts" / "validation-0001.json").read_text(
                    encoding="utf-8"
                )
            )

            self.assertTrue(summary["errors"])
            self.assertIn("valid JSON", summary["errors"][0])

    def test_plan_validation_returns_all_discovery_contract_errors_together(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_root = root / "src"
            rust_root = root / "verify_project"
            blackbox_root = root / "blackbox"
            source_root.mkdir()
            rust_root.mkdir()
            blackbox_root.mkdir()
            contract = {
                "transport": "tcp",
                "observed_sequence": ["client_connect", "server_send"],
                "client_input_before_first_output": False,
                "evidence": ["_discovery/harness.py"],
            }
            discovery = {
                "schema_version": 1,
                "status": "complete",
                "inventory_fingerprint": "sha256:test",
                "build_targets": [],
                "run_targets": [
                    {
                        "id": "server",
                        "argv": ["./server"],
                        "cwd": ".",
                        "kind": "service",
                        "lifecycle": "long_running",
                        "required_assets": ["index.html"],
                        "interaction_contract": contract,
                    }
                ],
                "test_points": [
                    {
                        "id": "response",
                        "priority": "required",
                        "description": "Sends a response.",
                    },
                    {
                        "id": "bind_port",
                        "priority": "recommended",
                        "description": "Binds its configured port.",
                    },
                ],
                "verification_results": [
                    {
                        "id": "response-replay",
                        "ok": True,
                        "test_point_ids": ["response"],
                    }
                ],
                "blockers": [],
            }
            candidate = {
                "strategy": "inline",
                "oracle": {"kind": "agent_inferred", "timeout_seconds": 30},
                "plan_analysis": {
                    "oracle_suitability": [],
                    "coverage_assessment": {
                        "candidate_scripts_count": 0,
                        "integration_coverage": "sufficient",
                        "covered_functional_areas": ["response"],
                        "missing_functional_areas": [],
                        "supplemental_cases_added": ["service"],
                        "reason": "Exercises the service.",
                    },
                    "test_point_coverage": [
                        {
                            "test_point_id": "response",
                            "status": "covered",
                            "case_names": ["missing-case"],
                            "rationale": "Incorrect reference for the regression test.",
                        },
                        {
                            "test_point_id": "bind_port",
                            "status": "covered",
                            "case_names": ["service"],
                            "rationale": "Incorrectly claims unverified coverage.",
                        },
                    ],
                },
                "cases": [
                    {
                        "name": "service",
                        "command": "{rust_binary}",
                        "run_target_id": "server",
                        "capability_profile": "loopback",
                        "interaction_contract": {"transport": "tcp"},
                        "omit_required_assets": ["unknown.txt"],
                        "covers": ["bind_port"],
                        "pass": {"type": "returncode", "expected": 0},
                    }
                ],
            }
            plan_path = blackbox_root / "plan_candidate.json"
            plan_path.write_text(json.dumps(candidate), encoding="utf-8")
            tool = BlackboxPlanValidationTool(
                validation_root=blackbox_root,
                project_root=root,
                source_root=source_root,
                rust_project_root=rust_root,
                candidate_scripts=[],
                allow_weak_oracle_pass=True,
                project_discovery=discovery,
                capability_profiles=["loopback", "network_namespace"],
                max_calls=5,
            )

            rejected = tool.execute(plan_path=str(plan_path), mode="full")
            messages = "\n".join(
                str(issue.get("message", ""))
                for issue in rejected.get("failed_cases", [])
            )

            self.assertEqual(rejected["status"], "rejected")
            self.assertIn("network_namespace", messages)
            self.assertIn("interaction_contract", messages)
            self.assertIn("unknown.txt", messages)
            self.assertIn("without original C replay evidence", messages)
            self.assertNotIn("missing-case", messages)

    def test_materialize_injects_verified_service_contract_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            contract = {
                "transport": "tcp",
                "observed_sequence": ["client_connect", "server_send"],
                "client_input_before_first_output": False,
                "evidence": ["replay.json"],
            }
            candidate = build_existing_script_plan(
                project_root=root,
                source_root=root,
                rust_project_root=root / "verify_project",
                scripts=[],
            )
            candidate["strategy"] = "inline"
            candidate["cases"] = [
                {
                    "name": "service",
                    "run_target_id": "server",
                    "covers": ["response"],
                    "pass": {"type": "returncode", "expected": 0},
                }
            ]
            discovery = {
                "schema_version": 1,
                "status": "complete",
                "inventory_fingerprint": "sha256:test",
                "build_targets": [],
                "run_targets": [
                    {
                        "id": "server",
                        "argv": ["./server"],
                        "kind": "service",
                        "lifecycle": "long_running",
                        "required_assets": [],
                        "interaction_contract": contract,
                    }
                ],
                "test_points": [],
                "verification_results": [],
                "blockers": [],
            }

            plan = materialize_generated_plan(
                candidate,
                project_root=root,
                source_root=root,
                rust_project_root=root / "verify_project",
                project_discovery=discovery,
                capability_profiles=["network_namespace"],
            )

            self.assertEqual(
                plan["cases"][0]["capability_profile"],
                "network_namespace",
            )
            self.assertEqual(plan["cases"][0]["interaction_contract"], contract)

    def test_generate_plan_prompt_requires_oracle_suitability_analysis_before_reuse(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            src = root / "src"
            tests = root / "tests"
            rust_root.mkdir()
            src.mkdir()
            tests.mkdir()
            (root / "README.md").write_text(
                "generates an artifact from floating point simulation state\n",
                encoding="utf-8",
            )
            (src / "main.c").write_text("int main(void) { return 0; }\n", encoding="utf-8")
            script = tests / "t0"
            script.write_text(
                "#!/usr/bin/env bash\n"
                '"$1" input.txt && cmp reference_output.bin out.bin\n',
                encoding="utf-8",
            )

            response_plan = build_existing_script_plan(
                project_root=root,
                source_root=src,
                rust_project_root=rust_root,
                scripts=[script],
            )
            agent = FakeAgent(json.dumps(response_plan))

            generate_plan_with_cc_mini(
                agent,
                project_root=root,
                source_root=src,
                rust_project_root=rust_root,
                candidate_scripts=[script],
            )

            prompt = agent.calls[0]["task"]
            self.assertIn("cmp", prompt)
            self.assertIn("oracle_suitability", prompt)
            self.assertIn("artifact_bytes_tolerance", prompt)
            self.assertIn("不要盲目复用", prompt)
            self.assertIn("功能语义", prompt)
            self.assertIn("哈希", prompt)
            self.assertIn("浮点", prompt)

    def test_generate_plan_prompt_requires_coverage_assessment_and_supplemental_cases(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            src = root / "src"
            tests = root / "tests"
            rust_root.mkdir()
            src.mkdir()
            tests.mkdir()
            (root / "README.md").write_text(
                "command line tool parses input files, validates errors, and writes artifacts\n",
                encoding="utf-8",
            )
            (src / "main.c").write_text("int main(int argc, char **argv) { return argc > 1 ? 0 : 1; }\n", encoding="utf-8")
            script = tests / "t0"
            script.write_text("#!/usr/bin/env bash\n\"$1\" sample.txt\n", encoding="utf-8")

            response_plan = build_existing_script_plan(
                project_root=root,
                source_root=src,
                rust_project_root=rust_root,
                scripts=[script],
            )
            agent = FakeAgent(json.dumps(response_plan))

            generate_plan_with_cc_mini(
                agent,
                project_root=root,
                source_root=src,
                rust_project_root=rust_root,
                candidate_scripts=[script],
            )

            prompt = agent.calls[0]["task"]
            acceptance = "\n".join(agent.calls[0]["acceptance"] or [])
            self.assertIn("coverage_assessment", prompt)
            self.assertIn("系统集成测试", prompt)
            self.assertIn("覆盖不足", prompt)
            self.assertIn("补充", prompt)
            self.assertIn("稳定", prompt)
            self.assertIn("coverage_assessment", acceptance)
            self.assertIn("supplemental", prompt)

    def test_generate_plan_prompt_defines_generated_c_oracle_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            source_root = root / "src"
            rust_root.mkdir()
            source_root.mkdir()
            (source_root / "main.c").write_text(
                "int main(void) { return 0; }\n",
                encoding="utf-8",
            )
            response = build_existing_script_plan(
                project_root=root,
                source_root=source_root,
                rust_project_root=rust_root,
                scripts=[],
            )
            response["strategy"] = "smoke_only"
            response["cases"] = [
                {
                    "name": "smoke",
                    "kind": "command",
                    "command": "{rust_binary}",
                    "cwd": "{work_dir}",
                    "timeout_seconds": 30,
                    "pass": {"type": "returncode", "expected": 0},
                }
            ]
            agent = FakeAgent(json.dumps(response))

            generate_plan_with_cc_mini(
                agent,
                project_root=root,
                source_root=source_root,
                rust_project_root=rust_root,
                candidate_scripts=[],
            )

            prompt = agent.calls[0]["task"]
            self.assertIn("generated_c_baseline", prompt)
            self.assertIn("不得自报 T2", prompt)
            self.assertIn("不要读取或运行 Rust 输出", prompt)
            self.assertIn("由 pipeline 注入", prompt)

    def test_generate_plan_prompt_requires_artifact_checks_in_same_case(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            src = root / "src"
            tests = root / "tests"
            rust_root.mkdir()
            src.mkdir()
            tests.mkdir()
            script = tests / "t0"
            script.write_text("#!/usr/bin/env bash\n\"$1\" input.txt\ncmp out.bin expected.bin\n", encoding="utf-8")

            response_plan = build_existing_script_plan(
                project_root=root,
                source_root=src,
                rust_project_root=rust_root,
                scripts=[script],
            )
            agent = FakeAgent(json.dumps(response_plan))

            generate_plan_with_cc_mini(
                agent,
                project_root=root,
                source_root=src,
                rust_project_root=rust_root,
                candidate_scripts=[script],
            )

            prompt = agent.calls[0]["task"]
            acceptance = "\n".join(agent.calls[0]["acceptance"] or [])
            self.assertIn("每个 case 都使用独立的 {work_dir}", prompt)
            self.assertIn("artifact", prompt)
            self.assertIn("同一个 case", prompt)
            self.assertIn("不要把 artifact 生成和 artifact 比较拆成两个 case", prompt)
            self.assertIn("不能用 command: true", prompt)
            self.assertIn("artifact", acceptance)

    def test_generate_plan_prompt_rejects_magic_only_artifact_oracles(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            src = root / "src"
            tests = root / "tests"
            rust_root.mkdir()
            src.mkdir()
            tests.mkdir()
            (root / "README.md").write_text("renders a binary artifact file\n", encoding="utf-8")
            (src / "main.c").write_text("int main(void) { return 0; }\n", encoding="utf-8")
            script = tests / "t0"
            script.write_text(
                "#!/usr/bin/env bash\n"
                '"$1" scene.txt\n'
                "head -c 2 out.bmp | grep BM\n",
                encoding="utf-8",
            )
            response_plan = build_existing_script_plan(
                project_root=root,
                source_root=src,
                rust_project_root=rust_root,
                scripts=[script],
            )
            agent = FakeAgent(json.dumps(response_plan))

            generate_plan_with_cc_mini(
                agent,
                project_root=root,
                source_root=src,
                rust_project_root=rust_root,
                candidate_scripts=[script],
            )

            prompt = agent.calls[0]["task"]
            acceptance = "\n".join(agent.calls[0]["acceptance"] or [])
            self.assertIn("artifact_properties", prompt)
            self.assertIn("magic", prompt)
            self.assertIn("header", prompt)
            self.assertIn("returncode", prompt)
            self.assertIn("content-level", prompt)
            self.assertIn("artifact_properties", acceptance)

    def test_generate_plan_prompt_prefers_structured_contains_and_standard_script_oracles(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            src = root / "src"
            tests = root / "tests"
            rust_root.mkdir()
            src.mkdir()
            tests.mkdir()
            (root / "README.md").write_text("prints structured JSON-like reports to stdout\n", encoding="utf-8")
            (src / "main.c").write_text("int main(void) { return 0; }\n", encoding="utf-8")
            script = tests / "t0"
            script.write_text(
                "#!/usr/bin/env bash\n"
                '"$1" > output.txt\n'
                "grep -q '\"Image\"' output.txt\n",
                encoding="utf-8",
            )
            response_plan = build_existing_script_plan(
                project_root=root,
                source_root=src,
                rust_project_root=rust_root,
                scripts=[script],
            )
            agent = FakeAgent(json.dumps(response_plan))

            generate_plan_with_cc_mini(
                agent,
                project_root=root,
                source_root=src,
                rust_project_root=rust_root,
                candidate_scripts=[script],
            )

            prompt = agent.calls[0]["task"]
            acceptance = "\n".join(agent.calls[0]["acceptance"] or [])
            self.assertIn("stdout_contains_all", prompt)
            self.assertIn("artifact_contains_all", prompt)
            self.assertIn("script", prompt)
            self.assertIn("assertion report", prompt)
            self.assertIn("grep", prompt)
            self.assertIn("returncode", prompt)
            self.assertIn("artifact_contains_all", acceptance)
            self.assertIn("assertion report", acceptance)

    def test_generate_plan_with_cc_mini_rejects_plan_without_coverage_assessment(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            src = root / "src"
            tests = root / "tests"
            rust_root.mkdir()
            src.mkdir()
            tests.mkdir()
            script = tests / "t0"
            script.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")

            response_plan = build_existing_script_plan(
                project_root=root,
                source_root=src,
                rust_project_root=rust_root,
                scripts=[script],
            )
            del response_plan["plan_analysis"]["coverage_assessment"]
            agent = FakeAgent(json.dumps(response_plan))

            plan, error = generate_plan_with_cc_mini(
                agent,
                project_root=root,
                source_root=src,
                rust_project_root=rust_root,
                candidate_scripts=[script],
            )

            self.assertIsNone(plan)
            self.assertIn("coverage_assessment", error)

    def test_generate_plan_with_cc_mini_falls_back_to_written_plan_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            src = root / "src"
            tests = root / "tests"
            blackbox = root / "blackbox"
            rust_root.mkdir()
            src.mkdir()
            tests.mkdir()
            blackbox.mkdir()
            script = tests / "t0"
            script.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            plan_path = blackbox / "plan.json"
            plan_path.write_text("{\"stale\": true}", encoding="utf-8")

            response_plan = build_existing_script_plan(
                project_root=root,
                source_root=src,
                rust_project_root=rust_root,
                scripts=[script],
            )

            class FileWritingAgent(FakeAgent):
                def run_task(self, task_description, acceptance_criteria=None, extra_notes=""):
                    output_line = next(
                        line for line in task_description.splitlines() if line.startswith("output_plan_path: ")
                    )
                    attempt_path = Path(output_line.removeprefix("output_plan_path: "))
                    attempt_path.parent.mkdir(parents=True, exist_ok=True)
                    attempt_path.write_text(json.dumps(response_plan), encoding="utf-8")
                    return super().run_task(task_description, acceptance_criteria, extra_notes)

            agent = FileWritingAgent(
                json.dumps(
                    {
                        "strategy": "inline",
                        "cases": [],
                    }
                )
            )

            plan, error = generate_plan_with_cc_mini(
                agent,
                project_root=root,
                source_root=src,
                rust_project_root=rust_root,
                candidate_scripts=[script],
                output_plan_path=plan_path,
            )

            self.assertEqual(error, "")
            self.assertEqual(plan["project_kind"], "executable")
            self.assertNotIn("stale", plan)
            self.assertIn("output_plan_path: ", agent.calls[0]["task"])
            self.assertIn("plan_attempts/attempt-", agent.calls[0]["task"])
            self.assertEqual(json.loads(plan_path.read_text(encoding="utf-8")), {"stale": True})

    def test_generate_plan_with_cc_mini_uses_agent_when_no_scripts_exist(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            src = root / "src"
            rust_root.mkdir()
            src.mkdir()
            (root / "README.md").write_text("reads stdin and prints an md5 digest\n", encoding="utf-8")
            (root / "Makefile").write_text("md5: src/main.c src/md5.c\n", encoding="utf-8")
            (src / "main.c").write_text("int main(void) { return 0; }\n", encoding="utf-8")
            (src / "compile_commands.json").write_text("[]\n", encoding="utf-8")

            response_plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "smoke_only",
                "project_root": str(root),
                "source_root": str(src),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "cargo build --quiet", "path": "target/debug/verify_project"},
                "oracle": {"kind": "none", "build_command": "", "binary_path": ""},
                "plan_analysis": {
                    "oracle_suitability": [],
                    "coverage_assessment": {
                        "candidate_scripts_count": 0,
                        "integration_coverage": "insufficient",
                        "covered_functional_areas": [],
                        "missing_functional_areas": ["no discovered executable test scripts"],
                        "supplemental_cases_added": ["smoke"],
                        "reason": "No candidate scripts exist, so the plan must add a stable smoke case.",
                    },
                    "selected_strategy_reason": "No reusable scripts were discovered.",
                },
                "cases": [
                    {
                        "name": "smoke",
                        "kind": "command",
                        "command": "{rust_binary}",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                    }
                ],
            }
            agent = FakeAgent(json.dumps(response_plan))

            plan, error = generate_plan_with_cc_mini(
                agent,
                project_root=root,
                source_root=src,
                rust_project_root=rust_root,
                candidate_scripts=[],
            )

            self.assertEqual(error, "")
            self.assertEqual(plan["strategy"], "smoke_only")
            prompt = agent.calls[0]["task"]
            self.assertIn("reads stdin and prints an md5 digest", prompt)
            self.assertIn("int main(void)", prompt)
            self.assertIn("compile_commands.json", prompt)


if __name__ == "__main__":
    unittest.main()
