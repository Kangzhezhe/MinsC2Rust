import json
import sys
import tempfile
import unittest
from pathlib import Path


SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC_ROOT))

from pipeline.delivery_audit import audit_rust_delivery
from pipeline.function_identity import make_function_ref
from pipeline.function_retirement import (
    RETIREMENT_FINAL,
    RETIREMENT_PENDING,
    build_retired_placeholder,
    retirement_metadata_from_code,
)


class DeliveryAuditTest(unittest.TestCase):
    def _project(self, root: Path, source: str) -> Path:
        project = root / "verify_project"
        (project / "src").mkdir(parents=True)
        (project / "Cargo.toml").write_text(
            "[package]\nname='delivery_test'\nversion='0.1.0'\nedition='2021'\n",
            encoding="utf-8",
        )
        (project / "src" / "main.rs").write_text(source, encoding="utf-8")
        return project

    def test_safe_project_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = self._project(
                Path(tmp),
                "fn main() { let values = vec![1, 2, 3]; assert_eq!(values.len(), 3); }\n",
            )

            result = audit_rust_delivery(project)

            self.assertEqual(result["status"], "pass")
            self.assertEqual(result["violations"], [])

    def test_ast_reports_ffi_but_only_placeholders_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = self._project(
                Path(tmp),
                """
extern "C" { fn external_value() -> i32; }
unsafe fn read_ptr(value: *const i32) -> i32 { unsafe { *value } }
fn unfinished() { todo!("later"); }
fn retired() { unimplemented!("translation-retired"); }
fn main() {}
""",
            )

            result = audit_rust_delivery(project)

            self.assertEqual(result["status"], "fail")
            kinds = {item["kind"] for item in result["violations"]}
            self.assertIn("placeholder_macro", kinds)
            advisory_kinds = {
                item["kind"] for item in result["non_blocking_findings"]
            }
            self.assertIn("unsafe_function", advisory_kinds)
            self.assertIn("unsafe_block", advisory_kinds)
            self.assertIn("raw_pointer", advisory_kinds)
            self.assertIn("foreign_module", advisory_kinds)

    def test_general_unsafe_raw_pointers_and_mutable_statics_are_non_blocking(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = self._project(
                Path(tmp),
                """
static mut VALUE: i32 = 0;
unsafe fn read_ptr(value: *const i32) -> i32 { unsafe { *value } }
fn main() {}
""",
            )

            result = audit_rust_delivery(project)

            self.assertEqual(result["status"], "pass")
            self.assertEqual(result["violations"], [])
            self.assertEqual(
                {item["kind"] for item in result["non_blocking_findings"]},
                {"mutable_static", "raw_pointer", "unsafe_block", "unsafe_function"},
            )

    def test_rust_defined_c_abi_export_is_not_an_external_ffi_dependency(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = self._project(
                Path(tmp),
                'pub extern "C" fn exported_value() -> i32 { 7 }\nfn main() {}\n',
            )

            result = audit_rust_delivery(project)

            self.assertEqual(result["status"], "pass")
            self.assertEqual(result["violations"], [])
            self.assertIn(
                "foreign_abi",
                {item["kind"] for item in result["non_blocking_findings"]},
            )

    def test_required_delivery_export_is_not_treated_as_an_ffi_dependency(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = self._project(
                Path(tmp),
                """
#[no_mangle]
pub unsafe extern "C" fn convert(value: *const u8) -> i32 {
    if value.is_null() { 0 } else { unsafe { *value as i32 } }
}
fn main() {}
""",
            )

            result = audit_rust_delivery(
                project,
                delivery_contract={
                    "artifact_kind": "cdylib",
                    "required_exports": [
                        {
                            "source": "codec",
                            "function": "convert",
                            "symbol": "convert",
                            "abi": "C",
                            "preserve_c_signature": True,
                        }
                    ],
                },
            )

            self.assertEqual(result["status"], "pass")
            self.assertEqual(result["violations"], [])
            self.assertEqual(
                result["accepted_delivery_exports"],
                [{"path": "src/main.rs", "line": 3, "function": "convert"}],
            )
            self.assertIn(
                "foreign_abi",
                {item["kind"] for item in result["non_blocking_findings"]},
            )

    def test_delivery_contract_does_not_make_unrelated_ffi_blocking(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = self._project(
                Path(tmp),
                """
extern "C" { fn dependency() -> i32; }
pub extern "C" fn required_export() -> i32 { 7 }
pub extern "C" fn unrelated_export() -> i32 { 9 }
fn main() {}
""",
            )

            result = audit_rust_delivery(
                project,
                delivery_contract={
                    "artifact_kind": "cdylib",
                    "required_exports": [
                        {
                            "source": "codec",
                            "function": "required_export",
                            "symbol": "required_export",
                            "abi": "C",
                            "preserve_c_signature": True,
                        }
                    ],
                },
            )

            self.assertEqual(result["status"], "pass")
            self.assertEqual(result["violations"], [])
            self.assertIn(
                "foreign_abi",
                {item["kind"] for item in result["non_blocking_findings"]},
            )
            self.assertIn(
                "foreign_module",
                {item["kind"] for item in result["non_blocking_findings"]},
            )
            self.assertEqual(
                result["accepted_delivery_exports"],
                [
                    {
                        "path": "src/main.rs",
                        "line": 3,
                        "function": "required_export",
                    }
                ],
            )

    def test_ffi_is_advisory_but_placeholders_still_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = self._project(
                Path(tmp),
                'extern "C" { fn external_value() -> i32; }\nfn main() { todo!(); }\n',
            )

            result = audit_rust_delivery(project)

            self.assertEqual(result["status"], "fail")
            self.assertEqual(
                {item["kind"] for item in result["violations"]},
                {"placeholder_macro"},
            )

    def test_finalized_standard_retirement_is_accepted(self):
        with tempfile.TemporaryDirectory() as tmp:
            placeholder, error = build_retired_placeholder(
                name="release",
                signature="pub fn release()",
                reason="Ownership performs cleanup automatically.",
                caller_action="Remove calls and let the owner drop.",
            )
            self.assertEqual(error, "")
            project = self._project(Path(tmp), placeholder + "\nfn main() {}\n")
            metadata = retirement_metadata_from_code("memory", "release", placeholder)
            self.assertIsNotNone(metadata)
            metadata["status"] = RETIREMENT_FINAL

            result = audit_rust_delivery(
                project,
                retired_functions={make_function_ref("memory", "release"): metadata},
            )

            self.assertEqual(result["status"], "pass")
            self.assertEqual(result["violations"], [])
            self.assertEqual(
                result["accepted_retirements"],
                [{"path": "src/main.rs", "line": 1, "function": "release"}],
            )

    def test_pending_standard_retirement_remains_a_placeholder_violation(self):
        with tempfile.TemporaryDirectory() as tmp:
            placeholder, error = build_retired_placeholder(
                name="release",
                signature="pub fn release()",
                reason="Ownership performs cleanup automatically.",
                caller_action="Remove calls and let the owner drop.",
            )
            self.assertEqual(error, "")
            project = self._project(Path(tmp), placeholder + "\nfn main() {}\n")
            metadata = retirement_metadata_from_code("memory", "release", placeholder)
            self.assertIsNotNone(metadata)
            metadata["status"] = RETIREMENT_PENDING

            result = audit_rust_delivery(
                project,
                retired_functions={make_function_ref("memory", "release"): metadata},
            )

            self.assertEqual(result["status"], "fail")
            self.assertEqual(
                {item["kind"] for item in result["violations"]},
                {"placeholder_macro"},
            )

    def test_root_build_script_native_link_is_advisory(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = self._project(Path(tmp), "fn main() {}\n")
            package_id = "path+file:///tmp/verify_project#delivery_test@0.1.0"

            def runner(command, cwd, timeout):
                if command[:2] == ["cargo", "metadata"]:
                    return {
                        "returncode": 0,
                        "stdout": json.dumps(
                            {
                                "packages": [
                                    {
                                        "id": package_id,
                                        "manifest_path": str(project / "Cargo.toml"),
                                    }
                                ]
                            }
                        ),
                        "stderr": "",
                    }
                return {
                    "returncode": 0,
                    "stdout": json.dumps(
                        {
                            "reason": "build-script-executed",
                            "package_id": package_id,
                            "linked_libs": ["static=local_shim"],
                            "linked_paths": ["native=/tmp/out"],
                        }
                    ),
                    "stderr": "",
                }

            result = audit_rust_delivery(
                project,
                command_runner=runner,
            )

            self.assertEqual(result["status"], "pass")
            self.assertEqual(result["violations"], [])
            self.assertIn(
                "native_link",
                {item["kind"] for item in result["non_blocking_findings"]},
            )


if __name__ == "__main__":
    unittest.main()
