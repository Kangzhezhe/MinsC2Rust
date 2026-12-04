import json
import sys
import tempfile
from pathlib import Path


SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC_ROOT))

from pipeline.executable_oracle import certify_generated_oracle


def test_stable_c_baseline_promotes_agent_oracle_to_t2():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        source_root = root / "src"
        rust_root = root / "verify_project"
        oracle_root = root / "blackbox" / "oracle"
        source_root.mkdir()
        rust_root.mkdir()
        (source_root / "main.c").write_text(
            '#include <stdio.h>\nint main(void) { puts("stable-output"); return 0; }\n',
            encoding="utf-8",
        )
        oracle_binary = root / "agent-selected" / "c_oracle"
        plan = {
            "schema_version": 1,
            "project_kind": "executable",
            "strategy": "inline",
            "project_root": str(source_root),
            "source_root": str(source_root),
            "rust_project_root": str(rust_root),
            "rust_binary": {
                "build_command": "cargo build --quiet",
                "path": "target/debug/verify_project",
                "timeout_seconds": 300,
            },
            "oracle": {
                "kind": "generated_c_baseline",
                "trust_level": "T1_agent_inferred",
                "build_command": "cc main.c -o {oracle_binary}",
                "binary_path": str(oracle_binary),
                "timeout_seconds": 30,
            },
            "cases": [
                {
                    "name": "full-execution",
                    "kind": "command",
                    "command": "{rust_binary}",
                    "cwd": "{work_dir}",
                    "timeout_seconds": 30,
                    "pass": {
                        "type": "stdout_contains_all",
                        "contains": ["stable-output"],
                        "expected_returncode": 0,
                    },
                }
            ],
        }

        certified, result = certify_generated_oracle(
            plan,
            oracle_root=oracle_root,
            repeat_count=3,
        )

        assert result["status"] == "validated"
        assert result["stable"] is True
        assert result["repeat_count"] == 3
        assert certified["oracle"]["trust_level"] == "T2_generated_c_validated"
        assert certified["oracle"]["validation"]["status"] == "validated"
        assert certified["oracle"]["binary_path"] == str((oracle_root / "bin" / "c_oracle").resolve())
        bundle = json.loads((oracle_root / "oracle_bundle.json").read_text(encoding="utf-8"))
        assert bundle["trust_level"] == "T2_generated_c_validated"
        assert len(bundle["source_hash"]) == 64
        assert bundle["build_command"] == plan["oracle"]["build_command"]
        assert bundle["cases"][0]["name"] == "full-execution"


def test_stable_differential_c_baseline_is_certified_without_inline_expected():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        source_root = root / "src"
        rust_root = root / "verify_project"
        oracle_root = root / "blackbox" / "oracle"
        source_root.mkdir()
        rust_root.mkdir()
        (source_root / "main.c").write_text(
            '#include <stdio.h>\nint main(void) { puts("c-output"); return 0; }\n',
            encoding="utf-8",
        )
        plan = {
            "schema_version": 1,
            "project_kind": "executable",
            "strategy": "differential",
            "project_root": str(source_root),
            "source_root": str(source_root),
            "rust_project_root": str(rust_root),
            "rust_binary": {
                "build_command": "cargo build --quiet",
                "path": "target/debug/verify_project",
                "timeout_seconds": 300,
            },
            "oracle": {
                "kind": "generated_c_baseline",
                "trust_level": "T1_agent_inferred",
                "build_command": "cc main.c -o {oracle_binary}",
                "binary_path": "",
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

        certified, result = certify_generated_oracle(plan, oracle_root=oracle_root, repeat_count=3)

        assert result["status"] == "validated"
        assert result["stable"] is True
        assert result["repeat_count"] == 3
        assert certified["oracle"]["trust_level"] == "T3_c_differential"
        bundle = json.loads((oracle_root / "oracle_bundle.json").read_text(encoding="utf-8"))
        assert bundle["trust_level"] == "T3_c_differential"


def test_differential_c_baseline_preserves_artifact_content_rule_during_certification():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        source_root = root / "src"
        rust_root = root / "verify_project"
        oracle_root = root / "blackbox" / "oracle"
        source_root.mkdir()
        rust_root.mkdir()
        (source_root / "main.c").write_text(
            '#include <stdio.h>\nint main(void) { FILE *f = fopen("out.bin", "wb"); '
            'fputs("stable-artifact", f); fclose(f); return 0; }\n',
            encoding="utf-8",
        )
        plan = {
            "schema_version": 1,
            "project_kind": "executable",
            "strategy": "differential",
            "project_root": str(source_root),
            "source_root": str(source_root),
            "rust_project_root": str(rust_root),
            "rust_binary": {"build_command": "true", "path": "/bin/true", "timeout_seconds": 30},
            "oracle": {
                "kind": "generated_c_baseline",
                "trust_level": "T1_agent_inferred",
                "build_command": "cc main.c -o {oracle_binary}",
                "binary_path": "",
                "timeout_seconds": 30,
            },
            "cases": [
                {
                    "name": "artifact-output",
                    "kind": "differential",
                    "command": "{rust_binary}",
                    "oracle_command": "{oracle_binary}",
                    "cwd": "{work_dir}",
                    "timeout_seconds": 30,
                    "pass": {
                        "type": "artifact_properties",
                        "actual": "{work_dir}/out.bin",
                        "min_unique_bytes": 2,
                        "expected_returncode": 0,
                    },
                    "oracle_rationale": "The program writes out.bin and its content must be non-trivial.",
                }
            ],
        }

        certified, result = certify_generated_oracle(plan, oracle_root=oracle_root, repeat_count=2)

        assert result["status"] == "validated"
        assert result["stable"] is True
        assert certified["oracle"]["trust_level"] == "T3_c_differential"
        assert result["runs"][0]["case_results"][0]["pass_evaluation"]["type"] == "artifact_properties"


def test_c_baseline_artifact_changes_are_detected_as_unstable():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        source_root = root / "src"
        rust_root = root / "verify_project"
        oracle_root = root / "blackbox" / "oracle"
        source_root.mkdir()
        rust_root.mkdir()
        (source_root / "main.c").write_text(
            '#include <stdio.h>\n#include <unistd.h>\nint main(void) { FILE *f = fopen("out.bin", "wb"); '
            'fprintf(f, "%ld", (long)getpid()); fclose(f); return 0; }\n',
            encoding="utf-8",
        )
        plan = {
            "schema_version": 1,
            "project_kind": "executable",
            "strategy": "differential",
            "project_root": str(source_root),
            "source_root": str(source_root),
            "rust_project_root": str(rust_root),
            "rust_binary": {"build_command": "true", "path": "/bin/true", "timeout_seconds": 30},
            "oracle": {
                "kind": "generated_c_baseline",
                "trust_level": "T1_agent_inferred",
                "build_command": "cc main.c -o {oracle_binary}",
                "binary_path": "",
                "timeout_seconds": 30,
            },
            "cases": [
                {
                    "name": "artifact-output",
                    "kind": "differential",
                    "command": "{rust_binary}",
                    "oracle_command": "{oracle_binary}",
                    "cwd": "{work_dir}",
                    "timeout_seconds": 30,
                    "pass": {
                        "type": "artifact_properties",
                        "actual": "{work_dir}/out.bin",
                        "min_nonzero_bytes": 1,
                        "expected_returncode": 0,
                    },
                }
            ],
        }

        certified, result = certify_generated_oracle(plan, oracle_root=oracle_root, repeat_count=3)

        assert result["status"] == "unstable"
        assert result["stable"] is False
        assert certified["oracle"]["trust_level"] == "T1_agent_inferred"


def test_generated_c_baseline_builds_relative_to_source_root():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        source_root = root / "benchmark"
        rust_root = root / "verify_project"
        oracle_root = root / "blackbox" / "oracle"
        source_root.mkdir()
        rust_root.mkdir()
        (source_root / "main.c").write_text(
            '#include <stdio.h>\nint main(void) { puts("source-root"); return 0; }\n',
            encoding="utf-8",
        )
        plan = {
            "schema_version": 1,
            "project_kind": "executable",
            "strategy": "differential",
            "project_root": str(root),
            "source_root": str(source_root),
            "rust_project_root": str(rust_root),
            "rust_binary": {"build_command": "true", "path": "/bin/true", "timeout_seconds": 30},
            "oracle": {
                "kind": "generated_c_baseline",
                "trust_level": "T1_agent_inferred",
                "build_command": "cc main.c -o {oracle_binary}",
                "binary_path": "",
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
                    "pass": {"type": "returncode", "expected_returncode": 0},
                }
            ],
        }

        certified, result = certify_generated_oracle(plan, oracle_root=oracle_root, repeat_count=2)

        assert result["status"] == "validated"
        assert certified["oracle"]["trust_level"] == "T3_c_differential"


def test_nondeterministic_c_baseline_remains_t1():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        source_root = root / "src"
        rust_root = root / "verify_project"
        oracle_root = root / "blackbox" / "oracle"
        source_root.mkdir()
        rust_root.mkdir()
        (source_root / "main.c").write_text(
            "#include <stdio.h>\n#include <unistd.h>\n"
            "int main(void) { printf(\"%ld\\n\", (long)getpid()); return 0; }\n",
            encoding="utf-8",
        )
        oracle_binary = oracle_root / "bin" / "c_oracle"
        plan = {
            "schema_version": 1,
            "project_kind": "executable",
            "strategy": "inline",
            "project_root": str(source_root),
            "source_root": str(source_root),
            "rust_project_root": str(rust_root),
            "rust_binary": {"build_command": "true", "path": "/bin/true", "timeout_seconds": 30},
            "oracle": {
                "kind": "generated_c_baseline",
                "trust_level": "T1_agent_inferred",
                "build_command": "cc main.c -o {oracle_binary}",
                "binary_path": str(oracle_binary),
                "timeout_seconds": 30,
            },
            "cases": [
                {
                    "name": "full-execution",
                    "kind": "command",
                    "command": "{rust_binary}",
                    "cwd": "{work_dir}",
                    "timeout_seconds": 30,
                    "pass": {"type": "returncode", "expected": 0},
                }
            ],
        }

        certified, result = certify_generated_oracle(plan, oracle_root=oracle_root, repeat_count=3)

        assert result["status"] == "unstable"
        assert result["stable"] is False
        assert certified["oracle"]["trust_level"] == "T1_agent_inferred"


def test_c_baseline_build_failure_is_reported_explicitly():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        oracle_root = root / "blackbox" / "oracle"
        plan = {
            "schema_version": 1,
            "project_kind": "executable",
            "strategy": "inline",
            "project_root": str(root),
            "source_root": str(root),
            "rust_project_root": str(root / "verify_project"),
            "rust_binary": {"build_command": "true", "path": "/bin/true", "timeout_seconds": 30},
            "oracle": {
                "kind": "generated_c_baseline",
                "trust_level": "T1_agent_inferred",
                "build_command": "cc missing.c -o {oracle_binary}",
                "binary_path": str(oracle_root / "bin" / "c_oracle"),
                "timeout_seconds": 30,
            },
            "cases": [
                {
                    "name": "full-execution",
                    "kind": "command",
                    "command": "{rust_binary}",
                    "cwd": "{work_dir}",
                    "timeout_seconds": 30,
                    "pass": {"type": "returncode", "expected": 0},
                }
            ],
        }

        certified, result = certify_generated_oracle(plan, oracle_root=oracle_root, repeat_count=3)

        assert result["status"] == "build_failed"
        assert result["repeat_count"] == 1
        assert certified["oracle"]["trust_level"] == "T1_agent_inferred"
