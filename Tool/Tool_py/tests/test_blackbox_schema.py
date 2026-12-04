import json
import sys
import unittest
from pathlib import Path


SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC_ROOT))

from pipeline.blackbox_schema import (
    blackbox_model_schema_contract,
    blackbox_pass_rule_types,
    blackbox_schema_contract,
    blackbox_schema_enum,
    blackbox_schema_property_const,
    blackbox_schema_property_enum,
    load_blackbox_schema,
    validate_blackbox_schema,
)
from pipeline.executable_blackbox import (
    SCRIPT_ASSERTION_TYPES,
    SCRIPT_CONTENT_ASSERTION_TYPES,
    SCRIPT_NON_CONTENT_ASSERTION_TYPES,
    SCRIPT_REPORT_STATUSES,
)
from pipeline.project_discovery import (
    ASSERTION_KINDS,
    DISCOVERY_SCHEMA_VERSION,
    DISCOVERY_STATUSES,
    PROJECT_KINDS,
    TEST_POINT_PRIORITIES,
)


def _plan_candidate():
    return {
        "strategy": "inline",
        "plan_analysis": {
            "oracle_suitability": [],
            "coverage_assessment": {
                "candidate_scripts_count": 0,
                "integration_coverage": "sufficient",
                "covered_functional_areas": ["output"],
                "missing_functional_areas": [],
                "supplemental_cases_added": ["version"],
                "reason": "The deterministic output case covers the required behavior.",
            },
            "selected_strategy_reason": "Use one deterministic command case.",
        },
        "cases": [
            {
                "name": "version",
                "args": ["--version"],
                "pass": {
                    "type": "stdout_contains_all",
                    "contains": ["version"],
                    "expected_returncode": 0,
                },
            }
        ],
    }


class BlackboxSchemaTest(unittest.TestCase):
    def test_model_schema_hides_pipeline_and_legacy_plan_fields(self):
        contract = blackbox_model_schema_contract(
            "acceptance_plan_candidate",
            derive_discovery_coverage=True,
        )
        definitions = contract["$defs"]
        candidate = definitions["acceptance_plan_candidate"]
        case = definitions["case_candidate"]
        analysis = definitions["plan_analysis"]

        self.assertEqual(candidate["required"], ["strategy", "cases"])
        self.assertNotIn("project_root", candidate["properties"])
        self.assertNotIn("rust_binary", candidate["properties"])
        self.assertNotIn("rust_command", case["properties"])
        self.assertNotIn("timeout", case["properties"])
        self.assertNotIn("coverage_assessment", analysis["properties"])
        self.assertNotIn("test_point_coverage", analysis["properties"])
        self.assertNotIn("coverage_assessment", definitions)

    def test_discovery_schema_accepts_omitted_pipeline_defaults(self):
        candidate = {
            "status": "complete",
            "project_kinds": ["command"],
            "analysis": "A deterministic command.",
            "test_points": [
                {
                    "id": "runs",
                    "description": "Runs successfully.",
                    "priority": "required",
                    "evidence": ["main.c:1"],
                }
            ],
            "verification_commands": [
                {
                    "id": "runs",
                    "assertion_kind": "returncode_semantics",
                    "argv": ["/usr/bin/true"],
                    "test_point_ids": ["runs"],
                }
            ],
        }

        self.assertEqual(
            validate_blackbox_schema(candidate, "project_discovery_candidate"),
            [],
        )

    def test_shared_schema_is_valid_and_contract_is_self_contained(self):
        schema = load_blackbox_schema()
        contract = blackbox_schema_contract("acceptance_plan_candidate")

        self.assertIn("acceptance_plan_candidate", schema["$defs"])
        self.assertEqual(contract["$ref"], "#/$defs/acceptance_plan_candidate")
        self.assertIn("pass_rule", contract["$defs"])
        self.assertNotIn("project_discovery_candidate", contract["$defs"])
        self.assertEqual(
            blackbox_pass_rule_types(),
            (
                "returncode",
                "stdout_eq",
                "stderr_eq",
                "process_eq",
                "stdout_contains_all",
                "stderr_contains_all",
                "artifact_contains_all",
                "artifact_bytes_tolerance",
                "artifact_properties",
                "script",
            ),
        )

    def test_generated_oracle_asset_schema_matches_file_and_directory_contracts(self):
        legacy_file = {
            "path": "generated_oracles/oracle.py",
            "sha256": "sha256:file",
            "mode": 0o644,
            "size": 10,
        }
        directory = {
            "path": "generated_oracles/include",
            "kind": "directory",
            "sha256": "sha256:tree",
            "size": 10,
            "file_count": 2,
        }

        self.assertEqual(
            validate_blackbox_schema(legacy_file, "generated_oracle_asset"),
            [],
        )
        self.assertEqual(
            validate_blackbox_schema(directory, "generated_oracle_asset"),
            [],
        )

        missing_mode = dict(legacy_file, kind="file")
        missing_mode.pop("mode")
        missing_count = dict(directory)
        missing_count.pop("file_count")
        self.assertTrue(
            any(
                "mode" in error
                for error in validate_blackbox_schema(
                    missing_mode,
                    "generated_oracle_asset",
                )
            )
        )
        self.assertTrue(
            any(
                "file_count" in error
                for error in validate_blackbox_schema(
                    missing_count,
                    "generated_oracle_asset",
                )
            )
        )

    def test_runtime_protocol_enums_are_derived_from_the_shared_schema(self):
        content_types = set(blackbox_schema_enum("script_content_assertion_type"))
        non_content_types = set(
            blackbox_schema_enum("script_non_content_assertion_type")
        )

        self.assertEqual(SCRIPT_CONTENT_ASSERTION_TYPES, content_types)
        self.assertEqual(SCRIPT_NON_CONTENT_ASSERTION_TYPES, non_content_types)
        self.assertEqual(SCRIPT_ASSERTION_TYPES, content_types | non_content_types)
        self.assertEqual(
            SCRIPT_REPORT_STATUSES,
            set(blackbox_schema_property_enum("script_assertion_report", "status")),
        )
        self.assertEqual(
            PROJECT_KINDS,
            set(
                blackbox_schema_enum(
                    "project_discovery_candidate",
                    "properties",
                    "project_kinds",
                    "items",
                )
            ),
        )
        self.assertEqual(
            DISCOVERY_STATUSES,
            set(
                blackbox_schema_property_enum(
                    "project_discovery_candidate",
                    "status",
                )
            ),
        )
        self.assertEqual(
            TEST_POINT_PRIORITIES,
            set(blackbox_schema_property_enum("discovery_test_point", "priority")),
        )
        self.assertEqual(
            ASSERTION_KINDS,
            set(
                blackbox_schema_property_enum(
                    "discovery_verification_command",
                    "assertion_kind",
                )
            ),
        )
        self.assertEqual(
            DISCOVERY_SCHEMA_VERSION,
            blackbox_schema_property_const(
                "project_discovery_candidate",
                "schema_version",
            ),
        )

    def test_plan_candidate_rejects_nested_rust_args_at_exact_paths(self):
        candidate = _plan_candidate()
        candidate["cases"][0]["rust_args"] = [["--version"], ["--help"]]

        errors = validate_blackbox_schema(
            candidate,
            "acceptance_plan_candidate",
        )

        self.assertIn("$.cases[0].rust_args[0]", errors[0])
        self.assertIn("not of type 'string'", errors[0])
        self.assertIn("$.cases[0].rust_args[1]", errors[1])

    def test_plan_candidate_accepts_explicit_multiple_rust_argument_sets(self):
        candidate = _plan_candidate()
        candidate["cases"][0]["rust_arg_sets"] = [
            [],
            ["--version"],
            ["--format", "json"],
        ]

        errors = validate_blackbox_schema(
            candidate,
            "acceptance_plan_candidate",
        )

        self.assertEqual(errors, [])

    def test_plan_candidate_rejects_unknown_fields(self):
        candidate = _plan_candidate()
        candidate["cases"][0]["invented_field"] = True

        errors = validate_blackbox_schema(
            candidate,
            "acceptance_plan_candidate",
        )

        self.assertTrue(any("invented_field" in error for error in errors))

    def test_discovery_and_script_report_contracts_validate_valid_shapes(self):
        discovery = {
            "schema_version": 1,
            "status": "complete",
            "project_kinds": ["command"],
            "analysis": "A command with deterministic version output.",
            "build_targets": [],
            "run_targets": [],
            "existing_tests": [],
            "capabilities": [],
            "dependencies": [],
            "test_points": [
                {
                    "id": "version",
                    "category": "output",
                    "description": "Prints a version.",
                    "priority": "required",
                    "evidence": ["main.c:1"],
                }
            ],
            "verification_commands": [
                {
                    "id": "version",
                    "purpose": "Verify version output.",
                    "assertion_kind": "self_check",
                    "argv": ["./program", "--version"],
                    "cwd": ".",
                    "env": {},
                    "timeout_seconds": 30,
                    "repeat": 1,
                    "expected_returncodes": [0],
                    "test_point_ids": ["version"],
                    "replay": True,
                }
            ],
            "blockers": [],
        }
        report = {
            "status": "pass",
            "assertions": [
                {
                    "name": "version",
                    "type": "stdout_contains",
                    "target": "stdout",
                    "expected": "version",
                    "ok": True,
                }
            ],
        }

        self.assertEqual(
            validate_blackbox_schema(discovery, "project_discovery_candidate"),
            [],
        )
        self.assertEqual(
            validate_blackbox_schema(report, "script_assertion_report"),
            [],
        )
        json.dumps(load_blackbox_schema())

    def test_script_report_rejects_unknown_assertion_type_with_exact_path(self):
        report = {
            "status": "pass",
            "assertions": [
                {
                    "name": "output",
                    "type": "stdout",
                    "target": "stdout",
                    "ok": True,
                }
            ],
        }

        errors = validate_blackbox_schema(report, "script_assertion_report")

        self.assertTrue(any("$.assertions[0].type" in error for error in errors))
        self.assertTrue(any("'stdout'" in error for error in errors))

    def test_script_report_schema_requires_content_level_assertion(self):
        report = {
            "status": "pass",
            "assertions": [
                {
                    "name": "exit",
                    "type": "returncode",
                    "ok": True,
                }
            ],
        }

        errors = validate_blackbox_schema(report, "script_assertion_report")

        self.assertTrue(any("$.assertions" in error for error in errors))
        self.assertTrue(any("does not contain items matching" in error for error in errors))

    def test_oracle_suitability_uses_canonical_verdicts(self):
        candidate = _plan_candidate()
        candidate["plan_analysis"]["oracle_suitability"] = [
            {
                "candidate": "legacy test",
                "verdict": "suitable_but_converted",
                "reason": "Conversion details belong in this reason.",
            }
        ]

        errors = validate_blackbox_schema(
            candidate,
            "acceptance_plan_candidate",
        )

        self.assertTrue(
            any("suitable_but_converted" in error for error in errors)
        )


if __name__ == "__main__":
    unittest.main()
