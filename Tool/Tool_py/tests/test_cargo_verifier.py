import sys
import tempfile
import unittest
from pathlib import Path


TOOL_PY_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOL_PY_ROOT))

from cargo_verifier import CargoVerifier


class CargoVerifierTest(unittest.TestCase):
    def test_verify_modules_checks_test_targets_with_dev_dependencies(self):
        with tempfile.TemporaryDirectory() as tmp:
            verifier = CargoVerifier(base_tmp_dir=tmp)
            verifier.manifest_sections = {
                "dev-dependencies": {"serial_test": "2.0"},
            }

            result = verifier.verify_modules(
                {
                    "test_alloc_testing": (
                        "use serial_test::serial;\n"
                        "#[test]\n#[serial]\n"
                        "pub fn shared_state_test() {}\n"
                    )
                },
                crate_name="verify_dev_dependency",
            )

            self.assertTrue(result.success, result.summarize_for_llm())

    def test_verify_project_renders_structured_manifest_sections(self):
        with tempfile.TemporaryDirectory() as tmp:
            verifier = CargoVerifier(base_tmp_dir=tmp)
            verifier.manifest_sections = {
                "dependencies": {"serde": {"version": "1", "features": ["derive"]}},
                "features": {"default": ["serde/derive"]},
            }
            src_dir = Path(tmp) / "verify_project" / "src"
            src_dir.mkdir(parents=True)

            verifier._write_cargo_project(
                crate_name="verify_project",
                src_dir=str(src_dir),
                module_sources={"sample": "pub fn sample() {}"},
            )

            cargo_toml = (src_dir.parent / "Cargo.toml").read_text(encoding="utf-8")
            self.assertIn('serde = { features = ["derive"], version = "1" }', cargo_toml)
            self.assertIn('[features]\ndefault = ["serde/derive"]', cargo_toml)

    def test_verify_project_does_not_depend_on_libc_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            verifier = CargoVerifier(base_tmp_dir=tmp)
            src_dir = Path(tmp) / "verify_project" / "src"
            src_dir.mkdir(parents=True)

            verifier._write_cargo_project(
                crate_name="verify_project",
                src_dir=str(src_dir),
                module_sources={"arraylist": "pub fn arraylist_new() -> i32 { 1 }"},
            )

            cargo_toml = (src_dir.parent / "Cargo.toml").read_text(encoding="utf-8")
            self.assertNotIn("libc =", cargo_toml)

    def test_verify_project_keeps_explicit_dependency_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            verifier = CargoVerifier(base_tmp_dir=tmp)
            verifier.dependency_overrides = {"regex": '"1"'}
            src_dir = Path(tmp) / "verify_project" / "src"
            src_dir.mkdir(parents=True)

            verifier._write_cargo_project(
                crate_name="verify_project",
                src_dir=str(src_dir),
                module_sources={"arraylist": "pub fn arraylist_new() -> i32 { 1 }"},
            )

            cargo_toml = (src_dir.parent / "Cargo.toml").read_text(encoding="utf-8")
            self.assertIn("[dependencies]", cargo_toml)
            self.assertIn('regex = "1"', cargo_toml)

    def test_main_module_is_not_written_as_cargo_auto_binary(self):
        with tempfile.TemporaryDirectory() as tmp:
            verifier = CargoVerifier(base_tmp_dir=tmp)
            src_dir = Path(tmp) / "verify_project" / "src"
            src_dir.mkdir(parents=True)

            verifier._write_cargo_project(
                crate_name="verify_project",
                src_dir=str(src_dir),
                module_sources={
                    "md5": "pub fn md5() {}\n",
                    "main": "use crate::md5::md5;\npub fn main() { md5(); }\n",
                },
            )

            lib_text = (src_dir / "lib.rs").read_text(encoding="utf-8")
            self.assertFalse((src_dir / "main.rs").exists())
            self.assertTrue((src_dir / "c_main.rs").exists())
            self.assertIn('#[path = "c_main.rs"]', lib_text)
            self.assertIn("pub mod main;", lib_text)

            result = verifier.verify_modules(
                {
                    "md5": "pub fn md5() {}\n",
                    "main": "use crate::md5::md5;\npub fn main() { md5(); }\n",
                },
                crate_name="verify_project",
            )

            self.assertTrue(result.success, result.summarize_for_llm())

    def test_lib_module_is_not_written_over_cargo_crate_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            verifier = CargoVerifier(base_tmp_dir=tmp)
            src_dir = Path(tmp) / "verify_project" / "src"
            src_dir.mkdir(parents=True)

            verifier._write_cargo_project(
                crate_name="verify_project",
                src_dir=str(src_dir),
                module_sources={"lib": "pub fn bin2hex() {}\n"},
            )

            lib_text = (src_dir / "lib.rs").read_text(encoding="utf-8")
            self.assertTrue((src_dir / "c_lib.rs").exists())
            self.assertIn('#[path = "c_lib.rs"]', lib_text)
            self.assertIn("pub mod lib;", lib_text)

            result = verifier.verify_modules(
                {"lib": "pub fn bin2hex() {}\n"},
                crate_name="verify_project",
            )
            self.assertTrue(result.success, result.summarize_for_llm())


if __name__ == "__main__":
    unittest.main()
