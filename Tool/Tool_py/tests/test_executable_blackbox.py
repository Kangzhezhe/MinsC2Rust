import json
import hashlib
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path


SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC_ROOT))

from pipeline.executable_blackbox import (
    _run_argv_command,
    _case_staged_required_assets,
    _effective_oracle_trust,
    _load_and_validate_script_report,
    _validate_script_report_against_oracle_baseline,
    normalize_acceptance_plan,
    render_blackbox_report_markdown,
    run_acceptance_plan,
    materialize_generated_oracle_assets,
    snapshot_generated_oracle_assets,
    validate_generated_oracle_assets,
    validate_acceptance_plan,
)


class ExecutableBlackboxTest(unittest.TestCase):
    def test_argv_timeout_cleans_harness_descendants(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pid_path = root / "child.pid"
            harness = root / "harness.py"
            harness.write_text(
                "import pathlib, subprocess, sys, time\n"
                "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
                f"pathlib.Path({str(pid_path)!r}).write_text(str(child.pid))\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )
            started = __import__("time").monotonic()
            result = _run_argv_command(
                str(harness),
                [],
                cwd=root,
                timeout_seconds=0.2,
            )
            self.assertEqual(result["returncode"], 124)
            self.assertLess(__import__("time").monotonic() - started, 2.0)
            child_pid = int(pid_path.read_text(encoding="utf-8"))
            for _ in range(30):
                if not Path(f"/proc/{child_pid}").exists():
                    break
                __import__("time").sleep(0.05)
            self.assertFalse(Path(f"/proc/{child_pid}").exists())

    def test_argv_command_applies_configured_memory_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["BLACKBOX_PROCESS_MEMORY_LIMIT_MB"] = "96"
            result = _run_argv_command(
                sys.executable,
                ["-c", "value = bytearray(256 * 1024 * 1024); print(len(value))"],
                cwd=Path(tmp),
                timeout_seconds=5,
                env=env,
            )
            self.assertNotEqual(result["returncode"], 0)
            self.assertIn("MemoryError", result["stderr"])

    def test_directory_generated_oracle_asset_is_locked_validated_and_materialized(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "blackbox"
            generated_dir = source / "generated_oracles" / "runtime" / "include"
            generated_dir.mkdir(parents=True)
            (generated_dir / "nested").mkdir()
            (generated_dir / "nested" / "header.h").write_text(
                "#define VALUE 7\n", encoding="utf-8"
            )
            (generated_dir / "config.h").write_text(
                "#define CONFIG 1\n", encoding="utf-8"
            )
            candidate = {
                "cases": [
                    {
                        "fixtures": [
                            {
                                "source": (
                                    "{blackbox_root}/generated_oracles/"
                                    "runtime/include"
                                ),
                                "destination": "include",
                            }
                        ]
                    }
                ]
            }
            manifest = snapshot_generated_oracle_assets(source, plan=candidate)
            candidate["generated_oracle_assets"] = manifest

            directory_path = "generated_oracles/runtime/include"
            directory_entries = [
                entry for entry in manifest if entry["path"] == directory_path
            ]
            self.assertEqual(len(directory_entries), 1)
            self.assertEqual(directory_entries[0]["kind"], "directory")
            self.assertTrue(
                any(entry["path"].endswith("nested/header.h") for entry in manifest)
            )
            self.assertTrue(
                validate_generated_oracle_assets(
                    candidate,
                    blackbox_root=source,
                    require_manifest=True,
                ).ok
            )

            destination = root / "roundtrip"
            materialized = materialize_generated_oracle_assets(
                candidate,
                source_blackbox_root=source,
                destination_blackbox_root=destination,
            )
            self.assertTrue(materialized.ok, materialized.message)
            self.assertEqual(
                (destination / directory_path / "nested" / "header.h").read_text(
                    encoding="utf-8"
                ),
                "#define VALUE 7\n",
            )

            (generated_dir / "config.h").write_text(
                "#define CONFIG 2\n", encoding="utf-8"
            )
            changed = validate_generated_oracle_assets(
                candidate,
                blackbox_root=source,
                require_manifest=True,
            )
            self.assertFalse(changed.ok)
            self.assertIn(directory_path, changed.message)

    def test_directory_generated_oracle_asset_locks_empty_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blackbox_root = root / "blackbox"
            generated_dir = blackbox_root / "generated_oracles" / "runtime" / "include"
            generated_dir.mkdir(parents=True)
            plan = {
                "cases": [
                    {
                        "fixtures": [
                            {
                                "source": (
                                    "{blackbox_root}/generated_oracles/"
                                    "runtime/include"
                                ),
                                "destination": "include",
                            }
                        ]
                    }
                ]
            }
            plan["generated_oracle_assets"] = snapshot_generated_oracle_assets(
                blackbox_root,
                plan=plan,
            )

            (generated_dir / "empty").mkdir()

            result = validate_generated_oracle_assets(
                plan,
                blackbox_root=blackbox_root,
                require_manifest=True,
            )
            self.assertFalse(result.ok)
            self.assertIn("hash changed", result.message)

    def test_locked_directory_does_not_cover_a_missing_descendant_reference(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blackbox_root = root / "blackbox"
            generated_dir = blackbox_root / "generated_oracles" / "runtime" / "include"
            generated_dir.mkdir(parents=True)
            (generated_dir / "present.h").write_text("#define PRESENT 1\n", encoding="utf-8")
            plan = {
                "cases": [
                    {
                        "fixtures": [
                            {
                                "source": (
                                    "{blackbox_root}/generated_oracles/"
                                    "runtime/include"
                                ),
                                "destination": "include",
                            },
                            {
                                "source": (
                                    "{blackbox_root}/generated_oracles/"
                                    "runtime/include/missing.h"
                                ),
                                "destination": "missing.h",
                            },
                        ]
                    }
                ]
            }
            plan["generated_oracle_assets"] = snapshot_generated_oracle_assets(
                blackbox_root,
                plan=plan,
            )

            result = validate_generated_oracle_assets(
                plan,
                blackbox_root=blackbox_root,
                require_manifest=True,
            )
            self.assertFalse(result.ok)
            self.assertIn("referenced generated oracle asset is missing", result.message)

    def test_oracle_baseline_rejects_changed_runtime_fixture(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture = root / "work" / "input.txt"
            fixture.parent.mkdir(parents=True)
            fixture.write_text("original", encoding="utf-8")
            expected_bytes = b"original\n"
            baseline_path = root / "oracle-baseline.json"
            baseline_path.write_text(
                json.dumps(
                    {
                        "provenance": "original_c_replay",
                        "assertions": [
                            {
                                "name": "output",
                                "type": "stdout_contains",
                                "test_point_ids": ["render"],
                                "expected": "ok",
                            }
                        ],
                        "fixture_provenance": [
                            {
                                "destination": "input.txt",
                                "sha256": "sha256:" + hashlib.sha256(expected_bytes).hexdigest(),
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            report_validation = {
                "report": {
                    "assertions": [
                        {
                            "name": "output",
                            "type": "stdout_contains",
                            "test_point_ids": ["render"],
                            "expected": "ok",
                            "actual": "ok",
                            "ok": True,
                        }
                    ]
                }
            }

            result = _validate_script_report_against_oracle_baseline(
                report_validation,
                baseline_path,
                work_dir=fixture.parent,
            )

            self.assertEqual(result["status"], "fail")
            self.assertIn("oracle_fixture_drift", result["mismatches"])
            self.assertEqual(result["fixture_drift"][0]["destination"], "input.txt")

    def test_discovery_baseline_coverage_upgrades_weak_plan_trust(self):
        plan = {
            "oracle": {
                "kind": "agent_inferred",
                "trust_level": "T1_agent_inferred",
            },
            "project_discovery": {
                "test_points": [
                    {"id": "render", "priority": "required", "verified_on_c": True},
                    {"id": "format", "priority": "required", "verified_on_c": True},
                ]
            },
            "cases": [
                {
                    "name": "render",
                    "covers": ["render", "format"],
                }
            ],
        }
        reports = [
            {
                "name": "render",
                "status": "pass",
                "pass_evaluation": {
                    "oracle_baseline_validation": {
                        "status": "pass",
                        "verified_test_point_ids": ["render", "format"],
                    }
                },
            }
        ]

        trust = _effective_oracle_trust(plan, reports)

        self.assertEqual(trust["kind"], "discovery_c_replay")
        self.assertEqual(trust["level"], "T2_generated_c_validated")

    def test_required_runtime_asset_is_matched_by_fixture_destination(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = {
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(root / "verify_project"),
            }
            case = {
                "fixtures": [
                    {
                        "source": "{project_root}/server/index.html",
                        "destination": "index.html",
                    }
                ]
            }

            staged = _case_staged_required_assets(
                case,
                plan=plan,
                required_assets=["index.html"],
            )

            self.assertEqual(staged, {"index.html"})

    def test_required_runtime_asset_does_not_match_wrong_fixture_destination(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = {
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(root / "verify_project"),
            }
            case = {
                "fixtures": [
                    {
                        "source": "{project_root}/server/index.html",
                        "destination": "server/index.html",
                    }
                ]
            }

            staged = _case_staged_required_assets(
                case,
                plan=plan,
                required_assets=["index.html"],
            )

            self.assertEqual(staged, set())

    def test_script_report_unknown_type_returns_actionable_enum_feedback(self):
        with tempfile.TemporaryDirectory() as tmp:
            report_path = Path(tmp) / "report.json"
            report_path.write_text(
                json.dumps(
                    {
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
                ),
                encoding="utf-8",
            )

            validation = _load_and_validate_script_report(report_path)

            self.assertIn("report_invalid", validation["mismatches"])
            self.assertIn("assertions_invalid", validation["mismatches"])
            self.assertIn("content_assertion", validation["mismatches"])
            self.assertTrue(
                any("$.assertions[0].type" in error for error in validation["schema_errors"])
            )
            self.assertIn(
                "stdout_contains",
                validation["content_assertion_types"],
            )
            self.assertNotIn("stdout", validation["allowed_assertion_types"])

    def test_command_args_bypass_shell_and_preserve_parentheses(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            rust_root.mkdir()
            binary = root / "print_arg"
            binary.write_text(
                "#!/usr/bin/env bash\nprintf '%s\\n' \"$1\"\n",
                encoding="utf-8",
            )
            binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {
                    "build_command": "true",
                    "path": str(binary),
                    "timeout_seconds": 30,
                },
                "oracle": {
                    "kind": "agent_inferred",
                    "trust_level": "T1_agent_inferred",
                },
                "acceptance_policy": {"allow_weak_oracle_pass": True},
                "cases": [
                    {
                        "name": "parentheses",
                        "kind": "command",
                        "command": "{rust_binary}",
                        "args": ["(1+2)*3"],
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {
                            "type": "stdout_contains_all",
                            "contains": ["(1+2)*3"],
                            "expected_returncode": 0,
                        },
                    }
                ],
            }

            validation = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")
            self.assertTrue(validation.ok, validation.message)
            report = run_acceptance_plan(plan, blackbox_root=root / "blackbox")

            self.assertEqual(report["status"], "pass")
            self.assertEqual(report["cases"][0]["result"]["argv"][-1], "(1+2)*3")
            self.assertEqual(report["cases"][0]["result"]["stdout"], "(1+2)*3\n")

    def test_focused_case_run_is_not_rejected_by_full_discovery_coverage_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            rust_root.mkdir()
            binary = root / "print_arg"
            binary.write_text(
                "#!/usr/bin/env bash\nprintf '%s\\n' \"$1\"\n",
                encoding="utf-8",
            )
            binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {
                    "build_command": "true",
                    "path": str(binary),
                    "timeout_seconds": 30,
                },
                "oracle": {
                    "kind": "upstream_tests",
                    "trust_level": "T4_upstream_trusted",
                },
                "project_discovery": {
                    "schema_version": 1,
                    "status": "complete",
                    "inventory_fingerprint": "sha256:test",
                    "build_targets": [],
                    "run_targets": [
                        {
                            "id": "target",
                            "argv": [str(binary)],
                            "cwd": ".",
                            "kind": "command",
                            "lifecycle": "short_lived",
                        }
                    ],
                    "test_points": [
                        {"id": "one", "priority": "required", "verified_on_c": True},
                        {"id": "two", "priority": "required", "verified_on_c": True},
                    ],
                    "blockers": [],
                },
                "plan_analysis": {
                    "discovery_fingerprint": "sha256:test",
                    "test_point_coverage": [
                        {
                            "test_point_id": "one",
                            "status": "covered",
                            "case_names": ["one"],
                            "rationale": "direct observation",
                        },
                        {
                            "test_point_id": "two",
                            "status": "covered",
                            "case_names": ["two"],
                            "rationale": "direct observation",
                        },
                    ],
                    "coverage_assessment": {"integration_coverage": "sufficient"},
                },
                "cases": [
                    {
                        "name": name,
                        "kind": "command",
                        "command": "{rust_binary}",
                        "args": [name],
                        "run_target_id": "target",
                        "covers": [name],
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {
                            "type": "stdout_contains_all",
                            "contains": [name],
                            "expected_returncode": 0,
                        },
                    }
                    for name in ("one", "two")
                ],
            }

            report = run_acceptance_plan(
                plan,
                blackbox_root=root / "blackbox",
                case_names=["one"],
            )

            self.assertEqual(report["status"], "pass", report.get("message"))
            self.assertEqual([case["name"] for case in report["cases"]], ["one"])

    def test_rejects_invalid_shell_syntax_and_recommends_args(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(root),
                "rust_binary": {
                    "build_command": "true",
                    "path": "/bin/true",
                    "timeout_seconds": 30,
                },
                "cases": [
                    {
                        "name": "broken-parentheses",
                        "kind": "command",
                        "command": "{rust_binary} (1+2)*3",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {"type": "returncode", "expected": 0},
                    }
                ],
            }

            validation = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")

            self.assertFalse(validation.ok)
            self.assertIn("invalid shell syntax", validation.message)
            self.assertIn("case.args", validation.message)

    def test_markdown_explains_backfill_roundtrip_failure(self):
        markdown = render_blackbox_report_markdown(
            {
                "status": "fail",
                "semantic_status": "pass",
                "strategy": "inline",
                "build": {"status": "pass"},
                "cases": [{"name": "run", "status": "pass", "result": {"returncode": 0}}],
                "backfill": {"ok": True, "message": "backfilled 2 sources"},
                "backfill_roundtrip": {
                    "ok": False,
                    "message": "round-trip executable blackbox failed: rust build failed",
                    "report": {"status": "fail", "message": "rust build failed"},
                },
            }
        )

        self.assertIn("## Backfill", markdown)
        self.assertIn("backfilled 2 sources", markdown)
        self.assertIn("## Backfill Roundtrip", markdown)
        self.assertIn("rust build failed", markdown)

    def test_markdown_reports_function_identities_accepted_by_backfill(self):
        markdown = render_blackbox_report_markdown(
            {
                "status": "pass",
                "semantic_status": "pass",
                "strategy": "inline",
                "build": {"status": "pass"},
                "cases": [],
                "backfill": {
                    "ok": True,
                    "message": "backfilled 1 sources",
                    "removed_functions": ["codegen::has_flonum1"],
                },
            }
        )

        self.assertIn("accepted removed function identities", markdown)
        self.assertIn("codegen::has_flonum1", markdown)

    def test_markdown_reports_stale_retirement_normalization(self):
        markdown = render_blackbox_report_markdown(
            {
                "status": "pass",
                "semantic_status": "pass",
                "strategy": "inline",
                "build": {"status": "pass"},
                "cases": [],
                "backfill": {
                    "ok": True,
                    "message": "backfilled 1 sources",
                    "normalized_retirements": ["parse::logor"],
                },
            }
        )

        self.assertIn("normalized stale retirement annotations", markdown)
        self.assertIn("parse::logor", markdown)

    def test_markdown_reports_revision_commit_separately_from_roundtrip(self):
        markdown = render_blackbox_report_markdown(
            {
                "status": "fail",
                "semantic_status": "pass",
                "strategy": "inline",
                "build": {"status": "pass"},
                "cases": [],
                "backfill_roundtrip": {
                    "ok": True,
                    "message": "round-trip executable blackbox passed",
                    "report": {"status": "pass", "build": {"status": "pass"}},
                },
                "revision_commit": {
                    "ok": False,
                    "message": "implicit AST item deletion",
                },
            }
        )

        self.assertIn("## Backfill Roundtrip", markdown)
        self.assertIn("- status: `pass`", markdown)
        self.assertIn("## Revision Commit", markdown)
        self.assertIn("implicit AST item deletion", markdown)

    def test_negative_c_returncode_matches_normalized_process_exit_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            rust_root.mkdir()
            binary = root / "fake_binary"
            binary.write_text(
                "#!/usr/bin/env bash\nprintf 'expected error\\n'\nexit 255\n",
                encoding="utf-8",
            )
            binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {
                    "build_command": "true",
                    "path": str(binary),
                    "timeout_seconds": 30,
                },
                "cases": [
                    {
                        "name": "negative-return",
                        "kind": "command",
                        "command": "{rust_binary}",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {"type": "returncode", "expected": -1},
                    },
                    {
                        "name": "negative-return-with-output",
                        "kind": "command",
                        "command": "{rust_binary}",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {
                            "type": "stdout_contains_all",
                            "contains": ["expected error"],
                            "expected_returncode": -1,
                        },
                    },
                ],
            }

            report = run_acceptance_plan(plan, blackbox_root=root / "blackbox")

            self.assertEqual(report["status"], "pass")
            self.assertTrue(all(case["status"] == "pass" for case in report["cases"]))

    def test_rejects_pass_rule_without_explicit_type(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(root),
                "rust_binary": {
                    "build_command": "true",
                    "path": "/bin/true",
                    "timeout_seconds": 30,
                },
                "cases": [
                    {
                        "name": "semantic-output",
                        "kind": "command",
                        "command": "{rust_binary}",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {
                            "rule": "stdout_contains_all",
                            "contains": ["expected output"],
                            "expected_returncode": 0,
                        },
                    }
                ],
            }

            validation = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")

            self.assertFalse(validation.ok)
            self.assertIn("pass.type is required", validation.message)

    def test_generated_c_oracle_build_must_target_pipeline_binary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(root),
                "rust_binary": {"build_command": "true", "path": "/bin/true", "timeout_seconds": 30},
                "oracle": {
                    "kind": "generated_c_baseline",
                    "trust_level": "T1_agent_inferred",
                    "build_command": "cc main.c -o /tmp/agent-selected",
                    "binary_path": "",
                    "timeout_seconds": 30,
                },
                "cases": [
                    {
                        "name": "run",
                        "kind": "command",
                        "command": "{rust_binary}",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {"type": "returncode", "expected": 0},
                    }
                ],
            }

            validation = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")

            self.assertFalse(validation.ok)
            self.assertIn("{oracle_binary}", validation.message)

    def test_exact_output_requires_expected_except_for_differential(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = {
                "schema_version": 1,
                "project_kind": "executable",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(root),
                "rust_binary": {"build_command": "true", "path": "/bin/true", "timeout_seconds": 30},
            }
            inline = {
                **base,
                "strategy": "inline",
                "cases": [
                    {
                        "name": "inline-output",
                        "kind": "command",
                        "command": "{rust_binary}",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {"type": "stdout_eq", "expected_returncode": 0},
                    }
                ],
            }
            differential = {
                **base,
                "strategy": "differential",
                "oracle": {
                    "kind": "c_differential",
                    "build_command": "",
                    "binary_path": "/bin/true",
                    "timeout_seconds": 30,
                },
                "cases": [
                    {
                        "name": "differential-output",
                        "kind": "differential",
                        "command": "{rust_binary}",
                        "oracle_command": "{oracle_binary}",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {"type": "stdout_eq", "expected_returncode": 0},
                    }
                ],
            }

            inline_validation = validate_acceptance_plan(inline, blackbox_root=root / "inline")
            differential_validation = validate_acceptance_plan(differential, blackbox_root=root / "differential")

            self.assertFalse(inline_validation.ok)
            self.assertIn("stdout_eq.expected is required", inline_validation.message)
            self.assertTrue(differential_validation.ok, differential_validation.message)

    def test_existing_script_plan_runs_binary_path_argument(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project_root = root / "project"
            rust_root = root / "verify_project"
            blackbox_root = root / "blackbox"
            tests_dir = project_root / "tests"
            project_root.mkdir()
            rust_root.mkdir()
            tests_dir.mkdir()
            blackbox_root.mkdir()

            binary = root / "fake_binary"
            binary.write_text("#!/usr/bin/env bash\necho ok\n", encoding="utf-8")
            binary.chmod(binary.stat().st_mode | stat.S_IXUSR)

            script = tests_dir / "t0"
            script.write_text("#!/usr/bin/env bash\n\"$1\" | grep ok\n", encoding="utf-8")
            script.chmod(script.stat().st_mode | stat.S_IXUSR)

            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "existing_scripts",
                "status": "draft",
                "project_root": str(project_root),
                "source_root": str(project_root),
                "rust_project_root": str(rust_root),
                "rust_binary": {
                    "build_command": "true",
                    "path": str(binary),
                    "timeout_seconds": 30,
                },
                "oracle": {
                    "kind": "none",
                    "build_command": "",
                    "binary_path": "",
                    "timeout_seconds": 30,
                },
                "cases": [
                    {
                        "name": "t0",
                        "kind": "script",
                        "command": f"bash {script} {{rust_binary}}",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {"type": "returncode", "expected": 0},
                    }
                ],
                "constraints": {
                    "may_modify_original_benchmark": False,
                    "may_modify_original_tests": False,
                    "repair_may_modify_plan": False,
                },
            }

            validation = validate_acceptance_plan(plan, blackbox_root=blackbox_root)
            self.assertTrue(validation.ok, validation.message)

            report = run_acceptance_plan(plan, blackbox_root=blackbox_root)

            self.assertEqual(report["status"], "pass")
            self.assertEqual(report["semantic_status"], "pass")
            self.assertEqual(report["cases"][0]["status"], "pass")

    def test_rejects_privileged_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "existing_scripts",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(root),
                "rust_binary": {"build_command": "true", "path": "/bin/true", "timeout_seconds": 30},
                "cases": [
                    {
                        "name": "bad",
                        "kind": "script",
                        "command": "sudo true",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {"type": "returncode", "expected": 0},
                    }
                ],
            }

            validation = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")

            self.assertFalse(validation.ok)
            self.assertIn("forbidden command token", validation.message)

    def test_differential_plan_builds_oracle_and_compares_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project_root = root / "project"
            rust_root = root / "verify_project"
            blackbox_root = root / "blackbox"
            project_root.mkdir()
            rust_root.mkdir()

            rust_binary = root / "rust_binary"
            rust_binary.write_text("#!/usr/bin/env bash\necho same\n", encoding="utf-8")
            rust_binary.chmod(rust_binary.stat().st_mode | stat.S_IXUSR)

            oracle_binary = root / "oracle_binary"
            oracle_binary.write_text("#!/usr/bin/env bash\necho same\n", encoding="utf-8")
            oracle_binary.chmod(oracle_binary.stat().st_mode | stat.S_IXUSR)
            oracle_marker = blackbox_root / "oracle_built"

            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "differential",
                "project_root": str(project_root),
                "source_root": str(project_root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": str(rust_binary), "timeout_seconds": 30},
                "oracle": {
                    "kind": "build_command",
                    "build_command": f"touch {oracle_marker}",
                    "binary_path": str(oracle_binary),
                    "timeout_seconds": 30,
                },
                "cases": [
                    {
                        "name": "same-output",
                        "kind": "differential",
                        "command": "{rust_binary}",
                        "oracle_command": "{oracle_binary}",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                    }
                ],
            }

            report = run_acceptance_plan(plan, blackbox_root=blackbox_root)

            self.assertTrue(oracle_marker.exists())
            self.assertEqual(report["oracle_build"]["status"], "pass")
            self.assertEqual(report["status"], "pass")
            self.assertEqual(report["semantic_status"], "pass")
            self.assertEqual(report["cases"][0]["comparison"], {"ok": True, "mismatches": []})

    def test_differential_oracle_build_uses_source_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project_root = root / "project"
            source_root = project_root / "src"
            rust_root = root / "verify_project"
            blackbox_root = root / "blackbox"
            source_root.mkdir(parents=True)
            rust_root.mkdir()

            rust_binary = root / "rust_binary"
            rust_binary.write_text("#!/usr/bin/env bash\necho same\n", encoding="utf-8")
            rust_binary.chmod(rust_binary.stat().st_mode | stat.S_IXUSR)
            oracle_binary = root / "oracle_binary"
            oracle_binary.write_text("#!/usr/bin/env bash\necho same\n", encoding="utf-8")
            oracle_binary.chmod(oracle_binary.stat().st_mode | stat.S_IXUSR)

            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "differential",
                "project_root": str(project_root),
                "source_root": str(source_root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": str(rust_binary), "timeout_seconds": 30},
                "oracle": {
                    "kind": "build_command",
                    "trust_level": "T3_c_differential",
                    "build_command": "touch oracle_built",
                    "binary_path": str(oracle_binary),
                    "timeout_seconds": 30,
                },
                "cases": [
                    {
                        "name": "same-output",
                        "kind": "differential",
                        "command": "{rust_binary}",
                        "oracle_command": "{oracle_binary}",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                    }
                ],
            }

            report = run_acceptance_plan(plan, blackbox_root=blackbox_root)

            self.assertTrue((source_root / "oracle_built").exists())
            self.assertEqual(report["status"], "pass")

    def test_differential_output_mismatch_fails_without_llm_judgement(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            rust_root.mkdir()
            rust_binary = root / "rust_binary"
            oracle_binary = root / "oracle_binary"
            rust_binary.write_text("#!/usr/bin/env bash\necho rust\n", encoding="utf-8")
            oracle_binary.write_text("#!/usr/bin/env bash\necho oracle\n", encoding="utf-8")
            rust_binary.chmod(rust_binary.stat().st_mode | stat.S_IXUSR)
            oracle_binary.chmod(oracle_binary.stat().st_mode | stat.S_IXUSR)

            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "differential",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": str(rust_binary), "timeout_seconds": 30},
                "oracle": {"kind": "none", "build_command": "", "binary_path": str(oracle_binary), "timeout_seconds": 30},
                "cases": [
                    {
                        "name": "mismatch",
                        "kind": "differential",
                        "command": "{rust_binary}",
                        "oracle_command": "{oracle_binary}",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                    }
                ],
            }

            report = run_acceptance_plan(plan, blackbox_root=root / "blackbox")

            self.assertEqual(report["status"], "fail")
            self.assertEqual(report["semantic_status"], "fail")
            self.assertEqual(report["cases"][0]["comparison"]["mismatches"], ["stdout"])

    def test_smoke_only_plan_is_marked_incomplete_even_when_command_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            rust_root.mkdir()
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "smoke_only",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": "/bin/true", "timeout_seconds": 30},
                "cases": [
                    {
                        "name": "build-only",
                        "kind": "command",
                        "command": "true",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                    }
                ],
            }

            report = run_acceptance_plan(plan, blackbox_root=root / "blackbox")

            self.assertEqual(report["status"], "incomplete")
            self.assertEqual(report["semantic_status"], "incomplete")

    def test_agent_inferred_oracle_cannot_claim_semantic_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            rust_root.mkdir()
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {
                    "build_command": "true",
                    "path": "/bin/true",
                    "timeout_seconds": 30,
                },
                "oracle": {
                    "kind": "agent_inferred",
                    "trust_level": "T1_agent_inferred",
                    "build_command": "",
                    "binary_path": "",
                    "timeout_seconds": 30,
                },
                "cases": [
                    {
                        "name": "inferred",
                        "kind": "command",
                        "command": "{rust_binary}",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {"type": "returncode", "expected": 0},
                    }
                ],
            }

            report = run_acceptance_plan(plan, blackbox_root=root / "blackbox")

            self.assertEqual(report["status"], "incomplete")
            self.assertEqual(report["semantic_status"], "incomplete")
            self.assertEqual(report["oracle_trust"]["level"], "T1_agent_inferred")
            self.assertEqual(report["cases"][0]["status"], "pass")

    def test_warning_policy_allows_passing_agent_inferred_oracle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            rust_root.mkdir()
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": "/bin/true", "timeout_seconds": 30},
                "oracle": {
                    "kind": "agent_inferred",
                    "trust_level": "T1_agent_inferred",
                    "build_command": "",
                    "binary_path": "",
                    "timeout_seconds": 30,
                },
                "acceptance_policy": {"allow_weak_oracle_pass": True},
                "cases": [
                    {
                        "name": "inferred",
                        "kind": "command",
                        "command": "{rust_binary}",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {"type": "returncode", "expected": 0},
                    }
                ],
            }

            report = run_acceptance_plan(plan, blackbox_root=root / "blackbox")

            self.assertEqual(report["status"], "pass")
            self.assertEqual(report["semantic_status"], "pass")
            self.assertEqual(report["cases"][0]["status"], "pass")
            self.assertTrue(report["warnings"])
            self.assertIn("T1_agent_inferred", report["warnings"][0])

    def test_artifact_bytes_tolerance_allows_small_binary_artifact_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            blackbox_root = root / "blackbox"
            rust_root.mkdir()
            expected = root / "expected.bin"
            expected.write_bytes(bytes([0, 1, 2, 3]))
            binary = root / "fake_binary"
            binary.write_text(
                "#!/usr/bin/env bash\n"
                "python3 - <<'PY'\n"
                "from pathlib import Path\n"
                "Path('out.bin').write_bytes(bytes([0, 1, 2, 4]))\n"
                "PY\n",
                encoding="utf-8",
            )
            binary.chmod(binary.stat().st_mode | stat.S_IXUSR)

            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "existing_scripts",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": str(binary), "timeout_seconds": 30},
                "cases": [
                    {
                        "name": "artifact",
                        "kind": "command",
                        "command": "{rust_binary}",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {
                            "type": "artifact_bytes_tolerance",
                            "actual": "{work_dir}/out.bin",
                            "expected": str(expected),
                            "expected_returncode": 0,
                            "max_different_bytes": 1,
                            "max_different_bytes_ratio": 0.25,
                            "max_mean_abs_error": 0.25,
                            "max_abs_error": 1,
                        },
                    }
                ],
            }

            validation = validate_acceptance_plan(plan, blackbox_root=blackbox_root)
            self.assertTrue(validation.ok, validation.message)

            report = run_acceptance_plan(plan, blackbox_root=blackbox_root)

            self.assertEqual(report["status"], "pass")
            evaluation = report["cases"][0]["pass_evaluation"]
            self.assertTrue(evaluation["ok"])
            self.assertEqual(evaluation["comparison"]["different_bytes"], 1)

    def test_inline_plan_runs_command_cases(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            blackbox_root = root / "blackbox"
            rust_root.mkdir()

            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": "/bin/true", "timeout_seconds": 30},
                "cases": [
                    {
                        "name": "inline-returncode",
                        "kind": "command",
                        "command": "true",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {"type": "returncode", "expected": 0},
                    }
                ],
            }

            validation = validate_acceptance_plan(plan, blackbox_root=blackbox_root)
            self.assertTrue(validation.ok, validation.message)

            report = run_acceptance_plan(plan, blackbox_root=blackbox_root)

            self.assertEqual(report["status"], "pass")
            self.assertEqual(report["semantic_status"], "pass")
            self.assertEqual(report["cases"][0]["status"], "pass")

    def test_custom_command_strategy_is_canonicalized_to_inline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            blackbox_root = root / "blackbox"
            rust_root.mkdir()

            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "custom_command",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": "/bin/true", "timeout_seconds": 30},
                "cases": [
                    {
                        "name": "custom-command-returncode",
                        "kind": "command",
                        "command": "true",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {"type": "returncode", "expected": 0},
                    }
                ],
            }

            normalized = normalize_acceptance_plan(plan)
            self.assertEqual(normalized["strategy"], "inline")
            self.assertEqual(plan["strategy"], "custom_command")

            validation = validate_acceptance_plan(plan, blackbox_root=blackbox_root)
            self.assertTrue(validation.ok, validation.message)

            report = run_acceptance_plan(plan, blackbox_root=blackbox_root)

            self.assertEqual(report["strategy"], "inline")
            self.assertEqual(report["status"], "pass")
            self.assertEqual(report["semantic_status"], "pass")

    def test_inline_case_kind_is_canonicalized_to_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            blackbox_root = root / "blackbox"
            rust_root.mkdir()

            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": "/bin/true", "timeout_seconds": 30},
                "cases": [
                    {
                        "name": "inline-kind",
                        "kind": "inline",
                        "command": "true",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {"type": "returncode", "expected": 0},
                    }
                ],
            }

            normalized = normalize_acceptance_plan(plan)
            self.assertEqual(normalized["cases"][0]["kind"], "command")

            validation = validate_acceptance_plan(plan, blackbox_root=blackbox_root)
            self.assertTrue(validation.ok, validation.message)

            report = run_acceptance_plan(plan, blackbox_root=blackbox_root)

            self.assertEqual(report["status"], "pass")
            self.assertEqual(report["cases"][0]["kind"], "command")

    def test_stdout_contains_all_checks_text_semantics(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            rust_root.mkdir()
            binary = root / "fake_binary"
            binary.write_text(
                "#!/usr/bin/env bash\n"
                "printf 'Version: 1.7.19\\n{\"Image\":{\"Title\":\"View\"}}\\nSunday\\n'\n",
                encoding="utf-8",
            )
            binary.chmod(binary.stat().st_mode | stat.S_IXUSR)

            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": str(binary), "timeout_seconds": 30},
                "cases": [
                    {
                        "name": "stdout-structure",
                        "kind": "command",
                        "command": "{rust_binary}",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {
                            "type": "stdout_contains_all",
                            "contains": ["Version:", "\"Image\"", "Sunday"],
                            "expected_returncode": 0,
                        },
                    }
                ],
            }

            validation = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")
            self.assertTrue(validation.ok, validation.message)

            report = run_acceptance_plan(plan, blackbox_root=root / "blackbox")

            self.assertEqual(report["status"], "pass")
            evaluation = report["cases"][0]["pass_evaluation"]
            self.assertTrue(evaluation["ok"])
            self.assertEqual(evaluation["missing"], [])

    def test_stdout_eq_also_checks_expected_returncode(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            rust_root.mkdir()
            binary = root / "fake_binary"
            binary.write_text("#!/usr/bin/env bash\nprintf 'exact-output\\n'\nexit 7\n", encoding="utf-8")
            binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": str(binary), "timeout_seconds": 30},
                "cases": [
                    {
                        "name": "exact-output",
                        "kind": "command",
                        "command": "{rust_binary}",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {
                            "type": "stdout_eq",
                            "expected": "exact-output\n",
                            "expected_returncode": 0,
                        },
                    }
                ],
            }

            report = run_acceptance_plan(plan, blackbox_root=root / "blackbox")

            self.assertEqual(report["status"], "fail")
            evaluation = report["cases"][0]["pass_evaluation"]
            self.assertFalse(evaluation["ok"])
            self.assertEqual(evaluation["mismatches"], ["returncode"])

    def test_process_eq_checks_stdin_returncode_and_both_output_streams(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            rust_root.mkdir()
            binary = root / "fake_binary.py"
            binary.write_text(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "value = sys.stdin.read()\n"
                "sys.stdout.write(value.upper())\n"
                "sys.stderr.write('bytes=' + str(len(value)))\n"
                "raise SystemExit(7)\n",
                encoding="utf-8",
            )
            binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "existing_scripts",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {
                    "build_command": "true",
                    "path": str(binary),
                    "timeout_seconds": 30,
                },
                "oracle": {"kind": "upstream_tests", "trust_level": "T4_upstream_trusted"},
                "cases": [
                    {
                        "name": "stdin-process",
                        "kind": "command",
                        "command": "{rust_binary}",
                        "args": [],
                        "stdin": "hello\n",
                        "timeout_seconds": 30,
                        "pass": {
                            "type": "process_eq",
                            "expected_returncode": 7,
                            "stdout": {"pattern": "HELLO\\n", "is_regex": True},
                            "stderr": {"pattern": "bytes=6", "is_regex": False},
                        },
                    }
                ],
            }

            validation = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")
            self.assertTrue(validation.ok, validation.message)
            report = run_acceptance_plan(plan, blackbox_root=root / "blackbox")

            self.assertEqual(report["status"], "pass")
            self.assertEqual(report["cases"][0]["pass_evaluation"]["mismatches"], [])

    def test_script_report_defaults_type_and_recomputes_missing_ok(self):
        with tempfile.TemporaryDirectory() as tmp:
            report_path = Path(tmp) / "report.json"
            report_path.write_text(
                json.dumps(
                    {
                        "assertions": [
                            {"name": "same", "expected": {"value": 7}, "actual": {"value": 7}}
                        ]
                    }
                ),
                encoding="utf-8",
            )

            validation = _load_and_validate_script_report(report_path)

            self.assertEqual(validation["report_status"], "pass")
            self.assertEqual(validation["assertions"][0]["type"], "json_eq")
            self.assertTrue(validation["assertions"][0]["ok"])

    def test_artifact_contains_all_allows_text_artifact_semantics_without_grep_returncode(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            rust_root.mkdir()
            binary = root / "fake_binary"
            binary.write_text(
                "#!/usr/bin/env bash\n"
                "cat > output.txt <<'EOF'\n"
                "Version: 1.7.19\n"
                "{\"Image\":{\"Title\":\"View from 15th Floor\",\"Latitude\":37.7}}\n"
                "[\"Sunday\",\"Monday\",\"Saturday\"]\n"
                "EOF\n",
                encoding="utf-8",
            )
            binary.chmod(binary.stat().st_mode | stat.S_IXUSR)

            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": str(binary), "timeout_seconds": 30},
                "cases": [
                    {
                        "name": "json-structure",
                        "kind": "command",
                        "command": "{rust_binary}",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {
                            "type": "artifact_contains_all",
                            "actual": "output.txt",
                            "contains": ["Version:", "\"Image\"", "\"Latitude\"", "Sunday", "Saturday"],
                            "expected_returncode": 0,
                        },
                        "oracle_rationale": "Checks semantic structure in the output file rather than byte-exact formatting.",
                    }
                ],
            }

            validation = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")
            self.assertTrue(validation.ok, validation.message)

            report = run_acceptance_plan(plan, blackbox_root=root / "blackbox")

            self.assertEqual(report["status"], "pass")
            evaluation = report["cases"][0]["pass_evaluation"]
            self.assertTrue(evaluation["ok"])
            self.assertEqual(Path(evaluation["actual_path"]), root / "blackbox" / "work" / "json-structure" / "output.txt")

    def test_standard_script_oracle_requires_structured_assertion_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            blackbox_root = root / "blackbox"
            rust_root.mkdir()
            blackbox_root.mkdir()
            binary = root / "fake_binary"
            binary.write_text(
                "#!/usr/bin/env bash\n"
                "printf 'result: 7\\ntrace: add\\n' > output.txt\n",
                encoding="utf-8",
            )
            binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
            oracle = blackbox_root / "oracle.py"
            oracle.write_text(
                "import json, os, pathlib\n"
                "work = pathlib.Path(os.environ['BLACKBOX_WORK_DIR'])\n"
                "text = (work / 'output.txt').read_text()\n"
                "assertions = [\n"
                "    {'name': 'has_result', 'type': 'artifact_contains', 'target': 'output.txt', 'expected': 'result: 7', 'actual': text, 'ok': 'result: 7' in text},\n"
                "    {'name': 'has_trace', 'type': 'artifact_contains', 'target': 'output.txt', 'expected': 'trace:', 'actual': text, 'ok': 'trace:' in text},\n"
                "]\n"
                "pathlib.Path(os.environ['BLACKBOX_REPORT_JSON']).write_text(json.dumps({'status': 'pass', 'assertions': assertions}))\n",
                encoding="utf-8",
            )

            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": str(binary), "timeout_seconds": 30},
                "cases": [
                    {
                        "name": "script-oracle",
                        "kind": "command",
                        "command": "{rust_binary}",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {
                            "type": "script",
                            "script": "oracle.py",
                            "report": "oracle_report.json",
                            "expected_returncode": 0,
                        },
                    }
                ],
            }

            validation = validate_acceptance_plan(plan, blackbox_root=blackbox_root)
            self.assertTrue(validation.ok, validation.message)

            report = run_acceptance_plan(plan, blackbox_root=blackbox_root)

            self.assertEqual(report["status"], "pass")
            evaluation = report["cases"][0]["pass_evaluation"]
            self.assertTrue(evaluation["ok"])
            self.assertEqual(evaluation["assertion_count"], 2)

    def test_standard_script_oracle_rejects_report_without_content_assertions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            blackbox_root = root / "blackbox"
            rust_root.mkdir()
            blackbox_root.mkdir()
            oracle = blackbox_root / "oracle.py"
            oracle.write_text(
                "import json, os, pathlib\n"
                "pathlib.Path(os.environ['BLACKBOX_REPORT_JSON']).write_text(json.dumps({\n"
                "    'status': 'pass',\n"
                "    'assertions': [{'name': 'exit', 'type': 'returncode', 'ok': True}],\n"
                "}))\n",
                encoding="utf-8",
            )
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": "/bin/true", "timeout_seconds": 30},
                "cases": [
                    {
                        "name": "weak-script",
                        "kind": "command",
                        "command": "{rust_binary}",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {
                            "type": "script",
                            "script": "oracle.py",
                            "report": "oracle_report.json",
                        },
                    }
                ],
            }

            report = run_acceptance_plan(plan, blackbox_root=blackbox_root)

            self.assertEqual(report["status"], "incomplete")
            evaluation = report["cases"][0]["pass_evaluation"]
            self.assertFalse(evaluation["ok"])
            self.assertIn("content_assertion", evaluation["mismatches"])

    def test_standard_script_oracle_failed_assertions_are_semantic_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            blackbox_root = root / "blackbox"
            rust_root.mkdir()
            blackbox_root.mkdir()
            harness = blackbox_root / "harness.py"
            harness.write_text(
                "import json, os, pathlib, sys\n"
                "pathlib.Path(os.environ['BLACKBOX_REPORT_JSON']).write_text(json.dumps({\n"
                "    'status': 'fail',\n"
                "    'assertions': [\n"
                "        {'name': 'body', 'type': 'artifact_contains', 'target': 'response.bin', 'ok': False},\n"
                "    ],\n"
                "}))\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": "/bin/true", "timeout_seconds": 30},
                "cases": [
                    {
                        "name": "failed-harness",
                        "kind": "command",
                        "command": "python3",
                        "args": [str(harness)],
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {
                            "type": "script",
                            "script": str(harness),
                            "report": "{work_dir}/oracle_report.json",
                        },
                    }
                ],
            }

            report = run_acceptance_plan(plan, blackbox_root=blackbox_root)

            self.assertEqual(report["status"], "fail")
            self.assertEqual(report["semantic_status"], "fail")
            self.assertEqual(report["cases"][0]["status"], "fail")
            evaluation = report["cases"][0]["pass_evaluation"]
            self.assertIn("assertion_failures", evaluation["mismatches"])
            self.assertNotIn("assertions_invalid", evaluation["mismatches"])

    def test_standard_script_oracle_empty_assertions_are_incomplete(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            blackbox_root = root / "blackbox"
            rust_root.mkdir()
            blackbox_root.mkdir()
            harness = blackbox_root / "harness.py"
            harness.write_text(
                "import json, os, pathlib, sys\n"
                "pathlib.Path(os.environ['BLACKBOX_REPORT_JSON']).write_text(json.dumps({\n"
                "    'status': 'fail', 'assertions': [],\n"
                "}))\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": "/bin/true", "timeout_seconds": 30},
                "cases": [
                    {
                        "name": "empty-assertions",
                        "kind": "command",
                        "command": "python3",
                        "args": [str(harness)],
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {
                            "type": "script",
                            "script": str(harness),
                            "report": "{work_dir}/oracle_report.json",
                        },
                    }
                ],
            }

            report = run_acceptance_plan(plan, blackbox_root=blackbox_root)

            self.assertEqual(report["status"], "incomplete")
            self.assertEqual(report["cases"][0]["status"], "incomplete")
            self.assertIn(
                "assertions_invalid",
                report["cases"][0]["pass_evaluation"]["mismatches"],
            )

    def test_standard_script_oracle_recomputes_reported_assertions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            rust_root.mkdir()
            script = root / "oracle.py"
            script.write_text(
                "import json, os, pathlib\n"
                "report = {'status': 'pass', 'assertions': [{\n"
                "  'name': 'content', 'type': 'stdout_contains', 'ok': True,\n"
                "  'expected': 'required text', 'actual': 'different text',\n"
                "}]}\n"
                "pathlib.Path(os.environ['BLACKBOX_REPORT_JSON']).write_text(json.dumps(report))\n",
                encoding="utf-8",
            )
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {
                    "build_command": "true",
                    "path": "/bin/true",
                    "timeout_seconds": 30,
                },
                "cases": [
                    {
                        "name": "dishonest-report",
                        "kind": "command",
                        "command": "true",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {
                            "type": "script",
                            "script": str(script),
                            "report": "{work_dir}/report.json",
                            "interpreter": "python3",
                        },
                    }
                ],
            }

            report = run_acceptance_plan(plan, blackbox_root=root / "blackbox")

            self.assertEqual(report["status"], "fail")
            evaluation = report["cases"][0]["pass_evaluation"]
            self.assertIn("assertion_semantics", evaluation["mismatches"])
            self.assertEqual(
                evaluation["assertion_semantic_errors"][0]["name"],
                "content",
            )

    def test_standard_script_oracle_requires_recomputable_passing_assertions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            rust_root.mkdir()
            script = root / "oracle.py"
            script.write_text(
                "import json, os, pathlib\n"
                "report = {'status': 'pass', 'assertions': [{\n"
                "  'name': 'content', 'type': 'stdout_contains', 'ok': True,\n"
                "  'expected': 'required text',\n"
                "}]}\n"
                "pathlib.Path(os.environ['BLACKBOX_REPORT_JSON']).write_text(json.dumps(report))\n",
                encoding="utf-8",
            )
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {
                    "build_command": "true",
                    "path": "/bin/true",
                    "timeout_seconds": 30,
                },
                "cases": [
                    {
                        "name": "missing-actual",
                        "kind": "command",
                        "command": "true",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {
                            "type": "script",
                            "script": str(script),
                            "report": "{work_dir}/report.json",
                            "interpreter": "python3",
                        },
                    }
                ],
            }

            report = run_acceptance_plan(plan, blackbox_root=root / "blackbox")

            self.assertEqual(report["status"], "incomplete")
            evaluation = report["cases"][0]["pass_evaluation"]
            self.assertIn("assertions_invalid", evaluation["mismatches"])
            self.assertIn("content", evaluation["invalid_assertions"])

    def test_standard_script_oracle_rejects_structural_only_artifact_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            rust_root.mkdir()
            script = root / "oracle.py"
            script.write_text(
                "import json, os, pathlib\n"
                "report = {'status': 'pass', 'assertions': [{\n"
                "  'name': 'shape', 'type': 'artifact_properties', 'ok': True,\n"
                "  'expected': {'width': 1024, 'height': 768, 'nonzero': True},\n"
                "  'actual': {'width': 1024, 'height': 768, 'nonzero': True},\n"
                "}]}\n"
                "pathlib.Path(os.environ['BLACKBOX_REPORT_JSON']).write_text(json.dumps(report))\n",
                encoding="utf-8",
            )
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {
                    "build_command": "true",
                    "path": "/bin/true",
                    "timeout_seconds": 30,
                },
                "cases": [
                    {
                        "name": "structural-report",
                        "kind": "command",
                        "command": "true",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {
                            "type": "script",
                            "script": str(script),
                            "report": "{work_dir}/report.json",
                            "interpreter": "python3",
                        },
                    }
                ],
            }

            report = run_acceptance_plan(plan, blackbox_root=root / "blackbox")

            self.assertEqual(report["status"], "fail")
            evaluation = report["cases"][0]["pass_evaluation"]
            self.assertIn("assertion_semantics", evaluation["mismatches"])
            self.assertIn(
                "non-vacuous content metric",
                evaluation["assertion_semantic_errors"][0]["error"],
            )

    def test_promoted_script_oracle_rejects_expected_derived_from_current_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            blackbox_root = root / "blackbox"
            generated = blackbox_root / "generated_oracles" / "discovery_verified"
            rust_root.mkdir()
            generated.mkdir(parents=True)
            script = generated / "oracle.py"
            script.write_text(
                "import json, os, pathlib\n"
                "report = {'status': 'pass', 'assertions': [{\n"
                "  'name': 'render', 'type': 'artifact_properties', 'ok': True,\n"
                "  'test_point_ids': ['render'],\n"
                "  'expected': {'content_sha256': 'rust-white'},\n"
                "  'actual': {'content_sha256': 'rust-white'},\n"
                "}]}\n"
                "pathlib.Path(os.environ['BLACKBOX_REPORT_JSON']).write_text(json.dumps(report))\n",
                encoding="utf-8",
            )
            baseline = generated / "oracle.py.oracle-baseline.json"
            baseline.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "provenance": "original_c_replay",
                        "command_id": "render",
                        "run_target_id": "main",
                        "replay_count": 1,
                        "verified_test_point_ids": ["render"],
                        "assertions": [
                            {
                                "name": "render",
                                "type": "artifact_properties",
                                "test_point_ids": ["render"],
                                "expected": {"content_sha256": "c-render"},
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {
                    "build_command": "true",
                    "path": "/bin/true",
                    "timeout_seconds": 30,
                },
                "oracle": {
                    "kind": "agent_inferred",
                    "trust_level": "T1_agent_inferred",
                },
                "acceptance_policy": {"allow_weak_oracle_pass": True},
                "cases": [
                    {
                        "name": "render",
                        "kind": "command",
                        "command": "true",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {
                            "type": "script",
                            "script": (
                                "{blackbox_root}/generated_oracles/"
                                "discovery_verified/oracle.py"
                            ),
                            "report": "report.json",
                            "interpreter": "python3",
                            "oracle_baseline": (
                                "{blackbox_root}/generated_oracles/"
                                "discovery_verified/oracle.py.oracle-baseline.json"
                            ),
                        },
                    }
                ],
            }
            plan["generated_oracle_assets"] = snapshot_generated_oracle_assets(
                blackbox_root
            )

            report = run_acceptance_plan(plan, blackbox_root=blackbox_root)

            self.assertEqual(report["status"], "fail")
            evaluation = report["cases"][0]["pass_evaluation"]
            self.assertIn("oracle_expected_drift", evaluation["mismatches"])
            provenance = evaluation["oracle_baseline_validation"]
            self.assertEqual(provenance["status"], "fail")
            self.assertEqual(provenance["expected_drift"], ["render"])
            self.assertEqual(provenance["failing_assertions"], ["render"])

    def test_case_fixtures_are_copied_into_a_fresh_work_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_root = root / "source"
            rust_root = root / "verify_project"
            blackbox_root = root / "blackbox"
            source_root.mkdir()
            rust_root.mkdir()
            (source_root / "server").mkdir()
            (source_root / "server" / "index.html").write_text("fixture body\n", encoding="utf-8")
            binary = root / "fixture_reader"
            binary.write_text(
                "#!/usr/bin/env bash\n"
                "test ! -e stale.txt || exit 9\n"
                "cat index.html\n",
                encoding="utf-8",
            )
            binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
            stale_dir = blackbox_root / "work" / "fixture-case"
            stale_dir.mkdir(parents=True)
            (stale_dir / "stale.txt").write_text("old run", encoding="utf-8")
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(source_root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": str(binary), "timeout_seconds": 30},
                "cases": [
                    {
                        "name": "fixture-case",
                        "kind": "command",
                        "command": "{rust_binary}",
                        "args": [],
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "fixtures": [
                            {
                                "source": "{source_root}/server/index.html",
                                "destination": "index.html",
                            }
                        ],
                        "pass": {
                            "type": "stdout_contains_all",
                            "contains": ["fixture body"],
                            "expected_returncode": 0,
                        },
                    }
                ],
            }

            validation = validate_acceptance_plan(plan, blackbox_root=blackbox_root)
            self.assertTrue(validation.ok, validation.message)
            report = run_acceptance_plan(plan, blackbox_root=blackbox_root)

            self.assertEqual(report["status"], "pass")
            self.assertFalse((stale_dir / "stale.txt").exists())
            self.assertEqual((stale_dir / "index.html").read_text(encoding="utf-8"), "fixture body\n")

    def test_case_fixture_destination_cannot_escape_work_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            rust_root.mkdir()
            fixture = root / "input.txt"
            fixture.write_text("input", encoding="utf-8")
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": "/bin/true", "timeout_seconds": 30},
                "cases": [
                    {
                        "name": "escape",
                        "kind": "command",
                        "command": "{rust_binary}",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "fixtures": [
                            {"source": "{source_root}/input.txt", "destination": "../input.txt"}
                        ],
                        "pass": {"type": "returncode", "expected": 0},
                    }
                ],
            }

            validation = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")

            self.assertFalse(validation.ok)
            self.assertIn("inside work_dir", validation.message)

    def test_script_harness_used_as_case_command_runs_only_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            blackbox_root = root / "blackbox"
            rust_root.mkdir()
            blackbox_root.mkdir()
            harness = blackbox_root / "harness.py"
            harness.write_text(
                "import json, os, pathlib\n"
                "work = pathlib.Path(os.environ['BLACKBOX_WORK_DIR'])\n"
                "count = work / 'count.txt'\n"
                "n = int(count.read_text()) + 1 if count.exists() else 1\n"
                "count.write_text(str(n))\n"
                "report = {'status': 'pass', 'assertions': ["
                "{'name': 'ran', 'type': 'stdout_contains', 'target': 'harness', "
                "'expected': 'ran', 'actual': 'ran', 'ok': True}]}\n"
                "pathlib.Path(os.environ['BLACKBOX_REPORT_JSON']).write_text(json.dumps(report))\n",
                encoding="utf-8",
            )
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": "/bin/true", "timeout_seconds": 30},
                "oracle": {"kind": "upstream_tests", "trust_level": "T4_upstream_trusted"},
                "plan_analysis": {"coverage_assessment": {"integration_coverage": "sufficient"}},
                "cases": [
                    {
                        "name": "service-harness",
                        "kind": "command",
                        "command": "python3",
                        "args": ["{blackbox_root}/harness.py"],
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {
                            "type": "script",
                            "script": "{blackbox_root}/harness.py",
                            "report": "{work_dir}/report.json",
                        },
                    }
                ],
            }

            report = run_acceptance_plan(plan, blackbox_root=blackbox_root)

            self.assertEqual(report["status"], "pass")
            work = blackbox_root / "work" / "service-harness"
            self.assertEqual((work / "count.txt").read_text(encoding="utf-8"), "1")
            self.assertTrue(
                report["cases"][0]["pass_evaluation"]["script_result"]["reused_case_execution"]
            )

    def test_script_harness_receives_portable_target_argv_environment(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            blackbox_root = root / "blackbox"
            rust_root.mkdir()
            blackbox_root.mkdir()
            binary = root / "program"
            binary.write_text(
                "#!/usr/bin/env bash\nprintf 'version: 7\\n'\n",
                encoding="utf-8",
            )
            binary.chmod(0o755)
            harness = blackbox_root / "harness.py"
            harness.write_text(
                "import json, os, pathlib, subprocess\n"
                "argv = json.loads(os.environ['BLACKBOX_TARGET_ARGV_JSON'])\n"
                "result = subprocess.run(argv, cwd=os.environ['BLACKBOX_TARGET_CWD'], "
                "capture_output=True, text=True)\n"
                "ok = result.returncode == 0 and 'version: 7' in result.stdout\n"
                "report = {'status': 'pass' if ok else 'fail', 'assertions': [{\n"
                "  'name': 'version', 'type': 'stdout_contains', 'ok': ok,\n"
                "  'expected': 'version: 7', 'actual': result.stdout,\n"
                "}]}\n"
                "pathlib.Path(os.environ['BLACKBOX_REPORT_JSON']).write_text(json.dumps(report))\n",
                encoding="utf-8",
            )
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {
                    "build_command": "true",
                    "path": str(binary),
                    "timeout_seconds": 30,
                },
                "oracle": {
                    "kind": "upstream_tests",
                    "trust_level": "T4_upstream_trusted",
                },
                "project_discovery": {
                    "schema_version": 1,
                    "pipeline_contract_version": 3,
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
                            "interaction_contract": None,
                        }
                    ],
                    "test_points": [
                        {
                            "id": "prints_version",
                            "priority": "required",
                            "description": "prints version",
                            "verified_on_c": True,
                        }
                    ],
                    "blockers": [],
                },
                "plan_analysis": {
                    "discovery_fingerprint": "sha256:test",
                    "coverage_assessment": {"integration_coverage": "sufficient"},
                    "test_point_coverage": [
                        {
                            "test_point_id": "prints_version",
                            "status": "covered",
                            "case_names": ["portable-harness"],
                            "rationale": "Runs the verified harness.",
                        }
                    ],
                },
                "cases": [
                    {
                        "name": "portable-harness",
                        "kind": "command",
                        "command": "python3",
                        "args": ["{blackbox_root}/harness.py"],
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "run_target_id": "main",
                        "rust_args": [],
                        "covers": ["prints_version"],
                        "pass": {
                            "type": "script",
                            "script": "{blackbox_root}/harness.py",
                            "report": "{work_dir}/report.json",
                        },
                    }
                ],
            }

            validation = validate_acceptance_plan(plan, blackbox_root=blackbox_root)
            self.assertTrue(validation.ok, validation.message)
            report = run_acceptance_plan(plan, blackbox_root=blackbox_root)

            self.assertEqual(report["status"], "pass")
            self.assertTrue(report["cases"][0]["pass_evaluation"]["ok"])

    def test_rejects_artifact_magic_header_oracle_as_too_weak(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            rust_root.mkdir()
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": "/bin/true", "timeout_seconds": 30},
                "cases": [
                    {
                        "name": "artifact_bmp_magic",
                        "kind": "command",
                        "command": "{rust_binary} scene.txt && head -c 2 out.bmp",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "semantic_subject": "artifact",
                        "pass": {"type": "stdout_eq", "expected": "BM"},
                        "oracle_rationale": "Checks that the output artifact has a BMP header magic value.",
                    }
                ],
            }

            validation = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")

            self.assertFalse(validation.ok)
            self.assertIn("weak artifact oracle", validation.message)

    def test_rejects_artifact_returncode_only_case_when_rationale_claims_output_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            rust_root.mkdir()
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": "/bin/true", "timeout_seconds": 30},
                "cases": [
                    {
                        "name": "render_smoke",
                        "kind": "command",
                        "command": "{rust_binary} scene.txt",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "semantic_subject": "artifact",
                        "pass": {"type": "returncode", "expected": 0},
                        "oracle_rationale": "Runs the renderer and writes out.bmp as the main output file.",
                    }
                ],
            }

            validation = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")

            self.assertFalse(validation.ok)
            self.assertIn("artifact", validation.message)
            self.assertIn("content", validation.message)

    def test_allows_returncode_only_error_case_when_rationale_explicitly_says_no_artifact(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            rust_root.mkdir()
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": "/bin/false", "timeout_seconds": 30},
                "cases": [
                    {
                        "name": "missing_arguments",
                        "kind": "command",
                        "command": "{rust_binary}",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {"type": "returncode", "expected": 1},
                        "oracle_rationale": "Missing arguments are rejected. No artifact is produced.",
                    }
                ],
            }

            validation = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")

            self.assertTrue(validation.ok, validation.message)

    def test_command_policy_ignores_forbidden_words_inside_arguments(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            rust_root.mkdir()
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {
                    "build_command": "true",
                    "path": "/bin/true",
                    "timeout_seconds": 30,
                },
                "cases": [
                    {
                        "name": "diagnostic-text",
                        "kind": "command",
                        "command": "python3",
                        "args": ["-c", "print('systemctl stop nginx; sudo true')"],
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {"type": "returncode", "expected": 0},
                    }
                ],
            }

            validation = validate_acceptance_plan(
                plan,
                blackbox_root=root / "blackbox",
            )

            self.assertTrue(validation.ok, validation.message)

    def test_artifact_words_in_rationale_do_not_change_semantic_classification(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            rust_root.mkdir()
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {
                    "build_command": "true",
                    "path": "/bin/true",
                    "timeout_seconds": 30,
                },
                "cases": [
                    {
                        "name": "error-path",
                        "kind": "command",
                        "command": "{rust_binary}",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "semantic_subject": "process",
                        "pass": {"type": "returncode", "expected": 0},
                        "oracle_rationale": (
                            "This diagnostic mentions artifact headers only as background."
                        ),
                    }
                ],
            }

            validation = validate_acceptance_plan(
                plan,
                blackbox_root=root / "blackbox",
            )

            self.assertTrue(validation.ok, validation.message)

    def test_artifact_bytes_tolerance_accepts_threshold_alias_for_different_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            blackbox_root = root / "blackbox"
            rust_root.mkdir()
            expected = root / "expected.bin"
            expected.write_bytes(bytes([0, 1, 2, 3]))
            binary = root / "fake_binary"
            binary.write_text(
                "#!/usr/bin/env bash\n"
                "python3 - <<'PY'\n"
                "from pathlib import Path\n"
                "Path('out.bin').write_bytes(bytes([0, 9, 2, 3]))\n"
                "PY\n",
                encoding="utf-8",
            )
            binary.chmod(binary.stat().st_mode | stat.S_IXUSR)

            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": str(binary), "timeout_seconds": 30},
                "cases": [
                    {
                        "name": "artifact",
                        "kind": "command",
                        "command": "{rust_binary}",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {
                            "type": "artifact_bytes_tolerance",
                            "actual": "{work_dir}/out.bin",
                            "expected": str(expected),
                            "expected_returncode": 0,
                            "threshold": 1,
                        },
                    }
                ],
            }

            validation = validate_acceptance_plan(plan, blackbox_root=blackbox_root)
            self.assertTrue(validation.ok, validation.message)

            report = run_acceptance_plan(plan, blackbox_root=blackbox_root)

            self.assertEqual(report["status"], "pass")
            evaluation = report["cases"][0]["pass_evaluation"]
            self.assertTrue(evaluation["ok"])
            self.assertEqual(evaluation["comparison"]["different_bytes"], 1)

    def test_artifact_bytes_tolerance_resolves_relative_paths_against_case_work_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            blackbox_root = root / "blackbox"
            rust_root.mkdir()
            expected = root / "expected.bin"
            expected.write_bytes(bytes([1, 2, 3]))
            binary = root / "fake_binary"
            binary.write_text(
                "#!/usr/bin/env bash\n"
                "python3 - <<'PY'\n"
                "from pathlib import Path\n"
                "Path('out.bin').write_bytes(bytes([1, 2, 3]))\n"
                "PY\n",
                encoding="utf-8",
            )
            binary.chmod(binary.stat().st_mode | stat.S_IXUSR)

            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": str(binary), "timeout_seconds": 30},
                "cases": [
                    {
                        "name": "artifact-relative",
                        "kind": "command",
                        "command": "{rust_binary}",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {
                            "type": "artifact_bytes_tolerance",
                            "actual": "out.bin",
                            "expected": str(expected),
                            "max_different_bytes": 0,
                        },
                    }
                ],
            }

            report = run_acceptance_plan(plan, blackbox_root=blackbox_root)

            self.assertEqual(report["status"], "pass")
            evaluation = report["cases"][0]["pass_evaluation"]
            self.assertTrue(evaluation["ok"])
            self.assertEqual(Path(evaluation["actual_path"]), blackbox_root / "work" / "artifact-relative" / "out.bin")

    def test_artifact_bytes_tolerance_fails_when_binary_artifact_exceeds_threshold(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            rust_root.mkdir()
            expected = root / "expected.bin"
            expected.write_bytes(bytes([0, 1, 2, 3]))
            binary = root / "fake_binary"
            binary.write_text(
                "#!/usr/bin/env bash\n"
                "python3 - <<'PY'\n"
                "from pathlib import Path\n"
                "Path('out.bin').write_bytes(bytes([9, 9, 2, 3]))\n"
                "PY\n",
                encoding="utf-8",
            )
            binary.chmod(binary.stat().st_mode | stat.S_IXUSR)

            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "existing_scripts",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": str(binary), "timeout_seconds": 30},
                "cases": [
                    {
                        "name": "artifact",
                        "kind": "command",
                        "command": "{rust_binary}",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {
                            "type": "artifact_bytes_tolerance",
                            "actual": "{work_dir}/out.bin",
                            "expected": str(expected),
                            "expected_returncode": 0,
                            "max_different_bytes": 1,
                        },
                    }
                ],
            }

            report = run_acceptance_plan(plan, blackbox_root=root / "blackbox")

            self.assertEqual(report["status"], "fail")
            evaluation = report["cases"][0]["pass_evaluation"]
            self.assertFalse(evaluation["ok"])
            self.assertIn("different_bytes", evaluation["mismatches"])

    def test_rejects_artifact_case_that_does_not_run_rust_binary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            expected = root / "expected.bin"
            expected.write_bytes(b"abc")
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(root),
                "rust_binary": {"build_command": "true", "path": "/bin/true", "timeout_seconds": 30},
                "cases": [
                    {
                        "name": "compare-only",
                        "kind": "command",
                        "command": "true",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {
                            "type": "artifact_bytes_tolerance",
                            "actual": "out.bin",
                            "expected": str(expected),
                            "max_different_bytes": 0,
                        },
                    }
                ],
            }

            validation = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")

            self.assertFalse(validation.ok)
            self.assertIn("artifact", validation.message)
            self.assertIn("same case", validation.message)

    def test_artifact_properties_rejects_magic_only_rule(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(root),
                "rust_binary": {"build_command": "true", "path": "/bin/true", "timeout_seconds": 30},
                "cases": [
                    {
                        "name": "artifact-structure-only",
                        "kind": "command",
                        "command": "{rust_binary} input",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {
                            "type": "artifact_properties",
                            "actual": "out.bin",
                            "magic_bytes": "BM",
                        },
                    }
                ],
            }

            validation = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")

            self.assertFalse(validation.ok)
            self.assertIn("content property", validation.message)

    def test_artifact_properties_fails_constant_artifact_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            rust_root.mkdir()
            binary = root / "fake_binary"
            binary.write_text(
                "#!/usr/bin/env bash\n"
                "python3 - <<'PY'\n"
                "from pathlib import Path\n"
                "Path('out.bin').write_bytes(bytes([255]) * 128)\n"
                "PY\n",
                encoding="utf-8",
            )
            binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": str(binary), "timeout_seconds": 30},
                "cases": [
                    {
                        "name": "artifact-distribution",
                        "kind": "command",
                        "command": "{rust_binary}",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {
                            "type": "artifact_properties",
                            "actual": "out.bin",
                            "expected_returncode": 0,
                            "min_size": 64,
                            "min_unique_bytes": 2,
                            "max_byte_frequency_ratio": 0.99,
                        },
                    }
                ],
            }

            validation = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")
            self.assertTrue(validation.ok, validation.message)

            report = run_acceptance_plan(plan, blackbox_root=root / "blackbox")

            self.assertEqual(report["status"], "fail")
            evaluation = report["cases"][0]["pass_evaluation"]
            self.assertFalse(evaluation["ok"])
            self.assertIn("unique_bytes", evaluation["mismatches"])
            self.assertIn("byte_frequency_ratio", evaluation["mismatches"])

    def test_artifact_properties_accepts_nested_properties_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            rust_root.mkdir()
            binary = root / "fake_binary"
            binary.write_text(
                "#!/usr/bin/env bash\n"
                "printf 'Version: 1.7.19\\n{\"Image\":\"ok\",\"Latitude\":37.7}\\nSunday\\n' > output.txt\n",
                encoding="utf-8",
            )
            binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": str(binary), "timeout_seconds": 30},
                "cases": [
                    {
                        "name": "nested-properties",
                        "kind": "command",
                        "command": "{rust_binary}",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {
                            "type": "artifact_properties",
                            "actual": "output.txt",
                            "properties": {
                                "min_unique_bytes": 10,
                                "min_nonzero_bytes": 30,
                                "max_zero_byte_ratio": 0.05,
                            },
                        },
                    }
                ],
            }

            validation = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")
            self.assertTrue(validation.ok, validation.message)

            report = run_acceptance_plan(plan, blackbox_root=root / "blackbox")

            self.assertEqual(report["status"], "pass")
            evaluation = report["cases"][0]["pass_evaluation"]
            self.assertTrue(evaluation["ok"])
            self.assertGreaterEqual(evaluation["properties"]["unique_bytes"], 10)

    def test_rejects_unknown_placeholders(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "existing_scripts",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(root),
                "rust_binary": {"build_command": "true", "path": "/bin/true", "timeout_seconds": 30},
                "cases": [
                    {
                        "name": "bad",
                        "kind": "command",
                        "command": "echo {not_allowed}",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                    }
                ],
            }

            validation = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")

            self.assertFalse(validation.ok)
            self.assertIn("unknown placeholder", validation.message)

    def test_insufficient_coverage_cannot_be_promoted_by_weak_oracle_policy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(root),
                "rust_binary": {"build_command": "true", "path": "/bin/true", "timeout_seconds": 30},
                "oracle": {"kind": "agent_inferred", "trust_level": "T1_agent_inferred"},
                "acceptance_policy": {"allow_weak_oracle_pass": True},
                "plan_analysis": {
                    "coverage_assessment": {"integration_coverage": "insufficient"},
                },
                "cases": [
                    {
                        "name": "error-only",
                        "kind": "command",
                        "command": "{rust_binary}",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {"type": "returncode", "expected": 0},
                    }
                ],
            }

            report = run_acceptance_plan(plan, blackbox_root=root / "blackbox")

            self.assertEqual(report["status"], "incomplete")
            self.assertEqual(report["semantic_status"], "incomplete")
            self.assertIn("integration coverage", report["message"])

    def test_discovery_contract_requires_bidirectional_case_coverage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(root),
                "rust_binary": {"build_command": "true", "path": "/bin/true", "timeout_seconds": 30},
                "oracle": {"kind": "upstream_tests", "trust_level": "T4_upstream_trusted"},
                "project_discovery": {
                    "schema_version": 1,
                    "status": "complete",
                    "inventory_fingerprint": "sha256:test",
                    "run_targets": [
                        {
                            "id": "main",
                            "argv": ["./program"],
                            "cwd": ".",
                        }
                    ],
                    "test_points": [
                        {
                            "id": "core",
                            "priority": "required",
                            "description": "core behavior",
                            "verified_on_c": True,
                        }
                    ],
                    "blockers": [],
                },
                "plan_analysis": {
                    "discovery_fingerprint": "sha256:test",
                    "coverage_assessment": {"integration_coverage": "sufficient"},
                    "test_point_coverage": [
                        {
                            "test_point_id": "core",
                            "status": "covered",
                            "case_names": ["core-case"],
                            "rationale": "The case exercises the verified behavior.",
                        }
                    ],
                },
                "cases": [
                    {
                        "name": "core-case",
                        "kind": "command",
                        "command": "{rust_binary}",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "run_target_id": "main",
                        "args": [],
                        "covers": ["core"],
                        "pass": {"type": "returncode", "expected": 0},
                    }
                ],
            }

            valid = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")
            self.assertTrue(valid.ok, valid.message)
            plan["plan_analysis"]["coverage_assessment"]["integration_coverage"] = "partial"
            inconsistent = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")
            self.assertFalse(inconsistent.ok)
            self.assertIn("recommended points do not lower", inconsistent.message)
            plan["plan_analysis"]["coverage_assessment"]["integration_coverage"] = "sufficient"
            plan["cases"][0]["covers"] = []
            invalid = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")

            self.assertFalse(invalid.ok)
            self.assertIn("case.covers", invalid.message)

            plan["cases"][0]["covers"] = ["core"]
            plan["cases"][0]["args"] = ["invented"]
            invented_args = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")
            self.assertTrue(invented_args.ok, invented_args.message)

    def test_discovery_harness_cannot_invent_rust_arguments(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            rust_root.mkdir()
            harness = root / "harness.py"
            harness.write_text(
                "import os, subprocess, sys\n"
                "p = subprocess.run([os.environ['BLACKBOX_RUST_BINARY'], 'invented'], "
                "text=True, capture_output=True)\n"
                "sys.stderr.write(p.stderr)\n"
                "raise SystemExit(p.returncode)\n",
                encoding="utf-8",
            )
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": "/bin/true", "timeout_seconds": 30},
                "oracle": {"kind": "upstream_tests", "trust_level": "T4_upstream_trusted"},
                "project_discovery": {
                    "schema_version": 1,
                    "status": "complete",
                    "inventory_fingerprint": "sha256:test",
                    "run_targets": [{"id": "main", "argv": ["./program"], "cwd": "."}],
                    "test_points": [
                        {
                            "id": "core",
                            "priority": "required",
                            "description": "core behavior",
                            "verified_on_c": True,
                        }
                    ],
                    "blockers": [],
                },
                "plan_analysis": {
                    "discovery_fingerprint": "sha256:test",
                    "coverage_assessment": {"integration_coverage": "sufficient"},
                    "test_point_coverage": [
                        {
                            "test_point_id": "core",
                            "status": "covered",
                            "case_names": ["harness"],
                            "rationale": "C replay evidence is checked by the harness.",
                        }
                    ],
                },
                "cases": [
                    {
                        "name": "harness",
                        "kind": "command",
                        "command": sys.executable,
                        "args": [str(harness)],
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "run_target_id": "main",
                        "covers": ["core"],
                        "pass": {"type": "returncode", "expected": 0},
                    }
                ],
            }

            validation = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")
            self.assertTrue(validation.ok, validation.message)
            report = run_acceptance_plan(plan, blackbox_root=root / "blackbox")
            self.assertEqual(report["status"], "fail")
            self.assertEqual(report["cases"][0]["result"]["returncode"], 126)
            diagnostic = json.loads(report["cases"][0]["result"]["stderr"])
            self.assertEqual(
                diagnostic,
                {
                    "error": "invocation_contract_mismatch",
                    "received_argv": ["invented"],
                    "allowed_argv": [[]],
                },
            )
            self.assertEqual(
                report["cases"][0]["failure_code"],
                "invocation_contract_mismatch",
            )

            plan["cases"][0]["rust_args"] = ["invented"]
            declared = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")
            self.assertTrue(declared.ok, declared.message)
            declared_report = run_acceptance_plan(plan, blackbox_root=root / "blackbox")
            self.assertEqual(declared_report["status"], "pass")

    def test_discovery_harness_can_declare_multiple_rust_argument_sets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            rust_root.mkdir()
            harness = root / "harness.py"
            harness.write_text(
                "import json, os, subprocess\n"
                "target = json.loads(os.environ['BLACKBOX_TARGET_ARGV_JSON'])\n"
                "for args in (['alpha'], ['beta', 'two']):\n"
                "    subprocess.run(target + args, check=True)\n",
                encoding="utf-8",
            )
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {
                    "build_command": "true",
                    "path": "/bin/true",
                    "timeout_seconds": 30,
                },
                "oracle": {
                    "kind": "upstream_tests",
                    "trust_level": "T4_upstream_trusted",
                },
                "project_discovery": {
                    "schema_version": 1,
                    "status": "complete",
                    "inventory_fingerprint": "sha256:test",
                    "run_targets": [
                        {"id": "main", "argv": ["./program"], "cwd": "."}
                    ],
                    "test_points": [
                        {
                            "id": "core",
                            "priority": "required",
                            "description": "core behavior",
                            "verified_on_c": True,
                        }
                    ],
                    "blockers": [],
                },
                "plan_analysis": {
                    "discovery_fingerprint": "sha256:test",
                    "coverage_assessment": {"integration_coverage": "sufficient"},
                    "test_point_coverage": [
                        {
                            "test_point_id": "core",
                            "status": "covered",
                            "case_names": ["harness"],
                            "rationale": "Exercises two verified input variants.",
                        }
                    ],
                },
                "cases": [
                    {
                        "name": "harness",
                        "kind": "command",
                        "command": sys.executable,
                        "args": [str(harness)],
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "run_target_id": "main",
                        "rust_arg_sets": [["alpha"], ["beta", "two"]],
                        "covers": ["core"],
                        "pass": {"type": "returncode", "expected": 0},
                    }
                ],
            }

            validation = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")
            self.assertTrue(validation.ok, validation.message)
            report = run_acceptance_plan(plan, blackbox_root=root / "blackbox")

            self.assertEqual(report["status"], "pass")
            self.assertEqual(
                [item["argv"] for item in report["cases"][0]["target_invocations"]],
                [["alpha"], ["beta", "two"]],
            )

    def test_discovery_harness_renders_argument_contract_templates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            rust_root.mkdir()
            harness = root / "harness.py"
            harness.write_text(
                "import json, os, subprocess\n"
                "target = json.loads(os.environ['BLACKBOX_TARGET_ARGV_JSON'])\n"
                "path = os.path.join(os.environ['BLACKBOX_WORK_DIR'], 'image.bin')\n"
                "subprocess.run(target + ['--format', path], check=True)\n",
                encoding="utf-8",
            )
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {
                    "build_command": "true",
                    "path": "/bin/true",
                    "timeout_seconds": 30,
                },
                "oracle": {
                    "kind": "upstream_tests",
                    "trust_level": "T4_upstream_trusted",
                },
                "project_discovery": {
                    "schema_version": 1,
                    "status": "complete",
                    "inventory_fingerprint": "sha256:test",
                    "run_targets": [
                        {"id": "main", "argv": ["./program"], "cwd": "."}
                    ],
                    "test_points": [
                        {
                            "id": "format",
                            "priority": "required",
                            "description": "format an image",
                            "verified_on_c": True,
                        }
                    ],
                    "blockers": [],
                },
                "plan_analysis": {
                    "discovery_fingerprint": "sha256:test",
                    "coverage_assessment": {"integration_coverage": "sufficient"},
                    "test_point_coverage": [
                        {
                            "test_point_id": "format",
                            "status": "covered",
                            "case_names": ["harness"],
                            "rationale": "Formats a case-local image.",
                        }
                    ],
                },
                "cases": [
                    {
                        "name": "harness",
                        "kind": "command",
                        "command": sys.executable,
                        "args": [str(harness)],
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "run_target_id": "main",
                        "rust_arg_sets": [
                            ["--format", "{work_dir}/image.bin"],
                        ],
                        "covers": ["format"],
                        "pass": {"type": "returncode", "expected": 0},
                    }
                ],
            }

            validation = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")
            self.assertTrue(validation.ok, validation.message)
            report = run_acceptance_plan(plan, blackbox_root=root / "blackbox")

            self.assertEqual(report["status"], "pass")
            invocation = report["cases"][0]["target_invocations"][0]
            self.assertTrue(invocation["contract_ok"])
            self.assertEqual(
                invocation["argv"],
                ["--format", str(root / "blackbox" / "work" / "harness" / "image.bin")],
            )
            self.assertEqual(invocation["allowed_argv"], [invocation["argv"]])

    def test_discovery_harness_accepts_a_replayed_temporary_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            rust_root.mkdir()
            harness = root / "harness.py"
            harness.write_text(
                "import json, os, pathlib, subprocess, tempfile\n"
                "target = json.loads(os.environ['BLACKBOX_TARGET_ARGV_JSON'])\n"
                "runtime_root = pathlib.Path(tempfile.mkdtemp(prefix='runtime-harness-'))\n"
                "image = runtime_root / 'image.bin'\n"
                "mount = runtime_root / 'mount'\n"
                "subprocess.run(target + ['--format', str(image)], check=True)\n"
                "subprocess.run(target + ['--mount', str(image), str(mount)], check=True)\n",
                encoding="utf-8",
            )
            observed_root = Path(tempfile.gettempdir()) / "discovery-harness-fixed"
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {
                    "build_command": "true",
                    "path": "/bin/true",
                    "timeout_seconds": 30,
                },
                "oracle": {
                    "kind": "upstream_tests",
                    "trust_level": "T4_upstream_trusted",
                },
                "project_discovery": {
                    "schema_version": 1,
                    "status": "complete",
                    "inventory_fingerprint": "sha256:test",
                    "run_targets": [
                        {"id": "main", "argv": ["./program"], "cwd": "."}
                    ],
                    "test_points": [
                        {
                            "id": "mount",
                            "priority": "required",
                            "description": "mount an image",
                            "verified_on_c": True,
                        }
                    ],
                    "blockers": [],
                },
                "plan_analysis": {
                    "discovery_fingerprint": "sha256:test",
                    "coverage_assessment": {"integration_coverage": "sufficient"},
                    "test_point_coverage": [
                        {
                            "test_point_id": "mount",
                            "status": "covered",
                            "case_names": ["harness"],
                            "rationale": "Uses a temporary image and mount directory.",
                        }
                    ],
                },
                "cases": [
                    {
                        "name": "harness",
                        "kind": "command",
                        "command": sys.executable,
                        "args": [str(harness)],
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "run_target_id": "main",
                        "rust_arg_sets": [
                            ["--format", str(observed_root / "image.bin")],
                            [
                                "--mount",
                                str(observed_root / "image.bin"),
                                str(observed_root / "mount"),
                            ],
                        ],
                        "covers": ["mount"],
                        "pass": {"type": "returncode", "expected": 0},
                    }
                ],
            }

            validation = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")
            self.assertTrue(validation.ok, validation.message)
            report = run_acceptance_plan(plan, blackbox_root=root / "blackbox")

            self.assertEqual(report["status"], "pass")
            invocations = report["cases"][0]["target_invocations"]
            self.assertTrue(all(item["contract_ok"] for item in invocations))
            self.assertEqual(
                Path(invocations[0]["argv"][1]).parent,
                Path(invocations[1]["argv"][1]).parent,
            )
            self.assertEqual(
                Path(invocations[1]["argv"][1]).parent,
                Path(invocations[1]["argv"][2]).parent,
            )

    def test_discovery_validator_scans_wrapper_scripts_and_aggregates_missing_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blackbox_root = root / "blackbox"
            generated = blackbox_root / "generated_oracles"
            generated.mkdir(parents=True)
            wrapper = generated / "wrapper"
            wrapper.write_text(
                "#!/usr/bin/env bash\n\"$BLACKBOX_RUST_BINARY\"\n",
                encoding="utf-8",
            )
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(root),
                "rust_binary": {"build_command": "true", "path": "/bin/true"},
                "oracle": {"kind": "upstream_tests", "trust_level": "T4_upstream_trusted"},
                "project_discovery": {
                    "schema_version": 1,
                    "status": "complete",
                    "inventory_fingerprint": "sha256:test",
                    "run_targets": [{"id": "main", "argv": ["./program"], "cwd": "."}],
                    "test_points": [
                        {
                            "id": "core",
                            "priority": "required",
                            "description": "core behavior",
                            "verified_on_c": True,
                        }
                    ],
                },
                "plan_analysis": {
                    "discovery_fingerprint": "sha256:test",
                    "coverage_assessment": {"integration_coverage": "sufficient"},
                    "test_point_coverage": [
                        {
                            "test_point_id": "core",
                            "status": "covered",
                            "case_names": ["wrapper-a"],
                            "rationale": "The wrapper checks core behavior.",
                        }
                    ],
                },
                "cases": [
                    {
                        "name": name,
                        "command": "bash",
                        "args": ["{blackbox_root}/generated_oracles/wrapper"],
                        "covers": ["core"] if name == "wrapper-a" else [],
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {"type": "returncode", "expected": 0},
                    }
                    for name in ("wrapper-a", "wrapper-b")
                ],
            }

            validation = validate_acceptance_plan(plan, blackbox_root=blackbox_root)

            self.assertFalse(validation.ok)
            self.assertIn("wrapper-a, wrapper-b", validation.message)
            self.assertIn("discovery run target", validation.message)

            for case in plan["cases"]:
                case["run_target_id"] = "main"
            plan["project_discovery"]["run_targets"] = []
            unknown_target = validate_acceptance_plan(plan, blackbox_root=blackbox_root)
            self.assertFalse(unknown_target.ok)
            self.assertIn("must reference a discovery run target", unknown_target.message)

    def test_unverified_recommended_point_cannot_be_claimed_by_case(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = {
                "project_kind": "executable",
                "strategy": "inline",
                "rust_project_root": str(root),
                "rust_binary": {"build_command": "true", "path": "/bin/true"},
                "project_discovery": {
                    "schema_version": 1,
                    "status": "complete",
                    "inventory_fingerprint": "sha256:test",
                    "run_targets": [{"id": "main", "argv": ["./program"], "cwd": "."}],
                    "test_points": [
                        {
                            "id": "optional-error",
                            "priority": "recommended",
                            "description": "unverified error path",
                            "verified_on_c": False,
                        }
                    ],
                    "blockers": [],
                },
                "plan_analysis": {
                    "discovery_fingerprint": "sha256:test",
                    "coverage_assessment": {"integration_coverage": "sufficient"},
                    "test_point_coverage": [],
                },
                "cases": [
                    {
                        "name": "claim",
                        "command": "{rust_binary}",
                        "args": [],
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "run_target_id": "main",
                        "covers": ["optional-error"],
                        "pass": {"type": "returncode", "expected": 0},
                    }
                ],
            }

            validation = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")
            self.assertFalse(validation.ok)
            self.assertIn("without original C replay evidence", validation.message)

    def test_case_background_process_is_cleaned_and_fails_case(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            rust_root.mkdir()
            harness = root / "leak.py"
            harness.write_text(
                "import subprocess\n"
                "subprocess.Popen(['sleep', '30'], stdin=subprocess.DEVNULL, "
                "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n",
                encoding="utf-8",
            )
            plan = {
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": "/bin/true", "timeout_seconds": 30},
                "oracle": {"kind": "upstream_tests", "trust_level": "T4_upstream_trusted"},
                "cases": [
                    {
                        "name": "leak",
                        "command": sys.executable,
                        "args": [str(harness)],
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {"type": "returncode", "expected": 0},
                    }
                ],
            }

            report = run_acceptance_plan(plan, blackbox_root=root / "blackbox")
            self.assertEqual(report["status"], "fail")
            self.assertTrue(report["cases"][0]["leaked_processes_cleaned"])
            self.assertIn(
                "background_process_leak",
                report["cases"][0]["pass_evaluation"]["mismatches"],
            )

    def test_direct_python_harness_does_not_require_executable_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            blackbox_root = root / "blackbox"
            rust_root.mkdir()
            blackbox_root.mkdir()
            harness = blackbox_root / "harness.py"
            harness.write_text(
                "import json, os, pathlib\n"
                "pathlib.Path(os.environ['BLACKBOX_REPORT_JSON']).write_text(json.dumps({"
                "'status':'pass','assertions':[{'name':'content','type':'stdout_contains',"
                "'target':'verified content','expected':'verified','actual':'verified content',"
                "'ok':True}]}))\n",
                encoding="utf-8",
            )
            self.assertEqual(stat.S_IMODE(harness.stat().st_mode), 0o644)
            plan = {
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": "/bin/true"},
                "oracle": {"kind": "upstream_tests", "trust_level": "T4_upstream_trusted"},
                "cases": [
                    {
                        "name": "harness",
                        "command": str(harness),
                        "args": [],
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {
                            "type": "script",
                            "script": str(harness),
                            "report": "{work_dir}/report.json",
                        },
                    }
                ],
            }

            report = run_acceptance_plan(plan, blackbox_root=blackbox_root)

            self.assertEqual(report["status"], "pass")
            self.assertEqual(report["cases"][0]["argv"][0], "python3")

    def test_script_oracle_rust_subprocess_timeout_is_semantic_target_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            blackbox_root = root / "blackbox"
            rust_root.mkdir()
            blackbox_root.mkdir()
            binary = root / "slow-rust-binary"
            binary.write_text(
                "#!/usr/bin/env python3\nimport time\ntime.sleep(5)\n",
                encoding="utf-8",
            )
            binary.chmod(0o700)
            harness = blackbox_root / "timeout_harness.py"
            harness.write_text(
                "import os, subprocess\n"
                "subprocess.run([os.environ['BLACKBOX_RUST_BINARY']], timeout=0.1)\n",
                encoding="utf-8",
            )
            plan = {
                "schema_version": 1,
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": str(binary)},
                "oracle": {
                    "kind": "upstream_tests",
                    "trust_level": "T4_upstream_trusted",
                },
                "project_discovery": {
                    "schema_version": 1,
                    "status": "complete",
                    "inventory_fingerprint": "sha256:test",
                    "run_targets": [
                        {"id": "main", "argv": [str(binary)], "cwd": "."}
                    ],
                    "test_points": [
                        {
                            "id": "timeout",
                            "priority": "required",
                            "description": "target completes",
                            "verified_on_c": True,
                        }
                    ],
                    "blockers": [],
                },
                "plan_analysis": {
                    "discovery_fingerprint": "sha256:test",
                    "coverage_assessment": {"integration_coverage": "sufficient"},
                    "test_point_coverage": [
                        {
                            "test_point_id": "timeout",
                            "status": "covered",
                            "case_names": ["target-timeout"],
                            "rationale": "The original target completes promptly.",
                        }
                    ],
                },
                "cases": [
                    {
                        "name": "target-timeout",
                        "command": str(harness),
                        "args": [],
                        "run_target_id": "main",
                        "rust_args": [],
                        "covers": ["timeout"],
                        "cwd": "{work_dir}",
                        "timeout_seconds": 5,
                        "pass": {
                            "type": "script",
                            "script": str(harness),
                            "report": "{work_dir}/report.json",
                        },
                    }
                ],
            }

            report = run_acceptance_plan(plan, blackbox_root=blackbox_root)

            self.assertEqual(report["status"], "fail")
            self.assertEqual(report["semantic_status"], "fail")
            case = report["cases"][0]
            self.assertEqual(case["status"], "fail")
            self.assertIn("target_timeout", case["message"])
            self.assertTrue(case["pass_evaluation"]["target_timeout"])
            self.assertIn("target_timeout", case["pass_evaluation"]["mismatches"])
            self.assertNotIn("report_missing", case["pass_evaluation"]["mismatches"])

    def test_script_oracle_crash_without_target_timeout_remains_incomplete(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            blackbox_root = root / "blackbox"
            rust_root.mkdir()
            blackbox_root.mkdir()
            harness = blackbox_root / "broken_harness.py"
            harness.write_text("raise RuntimeError('oracle bug')\n", encoding="utf-8")
            plan = {
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": "/bin/true"},
                "cases": [
                    {
                        "name": "oracle-crash",
                        "command": str(harness),
                        "args": [],
                        "cwd": "{work_dir}",
                        "timeout_seconds": 5,
                        "pass": {
                            "type": "script",
                            "script": str(harness),
                            "report": "{work_dir}/report.json",
                        },
                    }
                ],
            }

            report = run_acceptance_plan(plan, blackbox_root=blackbox_root)

            self.assertEqual(report["status"], "incomplete")
            self.assertEqual(report["semantic_status"], "incomplete")
            case = report["cases"][0]
            self.assertEqual(case["status"], "incomplete")
            self.assertIn("report_missing", case["pass_evaluation"]["mismatches"])
            self.assertNotIn("target_timeout", case["pass_evaluation"]["mismatches"])

    def test_missing_script_oracle_is_infrastructure_incomplete(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            rust_root.mkdir()
            missing = root / "missing.py"
            plan = {
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": "/bin/true"},
                "cases": [
                    {
                        "name": "missing",
                        "command": "python3",
                        "args": [str(missing)],
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {
                            "type": "script",
                            "script": str(missing),
                            "report": "{work_dir}/report.json",
                        },
                    }
                ],
            }

            report = run_acceptance_plan(plan, blackbox_root=root / "blackbox")

            self.assertEqual(report["status"], "incomplete")
            self.assertEqual(report["semantic_status"], "incomplete")
            self.assertIn("script_missing", report["message"])

    def test_locked_generated_oracle_hash_and_mode_are_enforced(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rust_root = root / "verify_project"
            blackbox_root = root / "blackbox"
            generated = blackbox_root / "generated_oracles"
            rust_root.mkdir()
            generated.mkdir(parents=True)
            harness = generated / "harness.py"
            harness.write_text("print('ok')\n", encoding="utf-8")
            plan = {
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(rust_root),
                "rust_binary": {"build_command": "true", "path": "/bin/true"},
                "cases": [
                    {
                        "name": "locked",
                        "command": "python3",
                        "args": ["{blackbox_root}/generated_oracles/harness.py"],
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {"type": "returncode", "expected": 0},
                    }
                ],
            }
            plan["generated_oracle_assets"] = snapshot_generated_oracle_assets(blackbox_root)
            harness.write_text("print('changed')\n", encoding="utf-8")

            report = run_acceptance_plan(plan, blackbox_root=blackbox_root)

            self.assertEqual(report["status"], "incomplete")
            self.assertIn("hash changed", report["message"])
            self.assertEqual(report["cases"], [])

            harness.write_text("print('ok')\n", encoding="utf-8")
            harness.chmod(0o755)
            mode_report = run_acceptance_plan(plan, blackbox_root=blackbox_root)
            self.assertEqual(mode_report["status"], "incomplete")
            self.assertIn("mode changed", mode_report["message"])

    def test_service_discovery_case_requires_namespace_and_exact_interaction_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.html").write_text("fixture", encoding="utf-8")
            contract = {
                "transport": "tcp",
                "observed_sequence": ["client_connect", "server_send", "client_read"],
                "client_input_before_first_output": False,
                "evidence": ["replayed harness"],
            }
            plan = {
                "project_kind": "executable",
                "strategy": "inline",
                "project_root": str(root),
                "source_root": str(root),
                "rust_project_root": str(root),
                "rust_binary": {"build_command": "true", "path": "/bin/true"},
                "constraints": {"capability_profiles": ["network_namespace"]},
                "project_discovery": {
                    "schema_version": 1,
                    "status": "complete",
                    "inventory_fingerprint": "sha256:test",
                    "run_targets": [
                        {
                            "id": "server",
                            "argv": ["./server"],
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
                            "description": "response",
                            "verified_on_c": True,
                        }
                    ],
                },
                "plan_analysis": {
                    "discovery_fingerprint": "sha256:test",
                    "coverage_assessment": {"integration_coverage": "sufficient"},
                    "test_point_coverage": [
                        {
                            "test_point_id": "response",
                            "status": "covered",
                            "case_names": ["service"],
                            "rationale": "Replays the interaction.",
                        }
                    ],
                },
                "cases": [
                    {
                        "name": "service",
                        "command": "python3",
                        "args": ["harness.py"],
                        "run_target_id": "server",
                        "covers": ["response"],
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {"type": "returncode", "expected": 0},
                    }
                ],
            }

            missing_namespace = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")
            self.assertFalse(missing_namespace.ok)
            self.assertIn("network_namespace", missing_namespace.message)

            plan["cases"][0]["capability_profile"] = "network_namespace"
            missing_contract = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")
            self.assertFalse(missing_contract.ok)
            self.assertIn("interaction_contract", missing_contract.message)

            plan["cases"][0]["interaction_contract"] = contract
            missing_asset_policy = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")
            self.assertFalse(missing_asset_policy.ok)
            self.assertIn("required assets", missing_asset_policy.message)

            plan["cases"][0]["fixtures"] = [
                {"source": "{project_root}/index.html", "destination": "index.html"}
            ]
            valid = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")
            self.assertTrue(valid.ok, valid.message)

            plan["cases"][0].pop("fixtures")
            plan["cases"][0]["omit_required_assets"] = ["index.html"]
            intentional_omission = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")
            self.assertTrue(intentional_omission.ok, intentional_omission.message)

            plan["cases"].append(
                {
                    "name": "static-binary-check",
                    "command": "python3",
                    "args": ["validate_binary.py"],
                    "covers": [],
                    "cwd": "{work_dir}",
                    "timeout_seconds": 30,
                    "pass": {"type": "returncode", "expected": 0},
                }
            )
            auxiliary_case = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")
            self.assertTrue(auxiliary_case.ok, auxiliary_case.message)

            plan["cases"][-1]["command"] = "{rust_binary}"
            direct_without_target = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")
            self.assertFalse(direct_without_target.ok)
            self.assertIn("must each reference a discovery run target", direct_without_target.message)

    def test_plan_rejects_host_service_mutation_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = {
                "project_kind": "executable",
                "strategy": "inline",
                "rust_project_root": str(root),
                "rust_binary": {"build_command": "true", "path": "/bin/true"},
                "cases": [
                    {
                        "name": "unsafe",
                        "command": "systemctl stop nginx",
                        "cwd": "{work_dir}",
                        "timeout_seconds": 30,
                        "pass": {"type": "returncode", "expected": 0},
                    }
                ],
            }

            validation = validate_acceptance_plan(plan, blackbox_root=root / "blackbox")

            self.assertFalse(validation.ok)
            self.assertIn("forbidden command token", validation.message)


if __name__ == "__main__":
    unittest.main()
