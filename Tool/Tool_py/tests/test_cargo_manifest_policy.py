import sys
import unittest
from pathlib import Path


SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC_ROOT))

from pipeline.cargo_manifest_policy import CargoManifestPolicy


class CargoManifestPolicyTest(unittest.TestCase):
    def test_profile_survives_validation_and_rendering(self):
        import tomllib
        before = '[package]\nname="sample"\nversion="0.1.0"\n'
        after = before + '\n[profile.dev]\nopt-level=3\n[profile.release]\ndebug=true\n'
        result = CargoManifestPolicy.validate_edit(before, after)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(tomllib.loads(CargoManifestPolicy.render_sections(result.sections)),
                         {"profile": {"dev": {"opt-level": 3}, "release": {"debug": True}}})

    def test_merges_dependency_patch_without_dropping_existing_dependencies(self):
        result = CargoManifestPolicy.merge_dependency_patch(
            {"dependencies": {"serde": "1"}},
            '[dependencies]\nfastrand = "2"\n',
        )

        self.assertTrue(result.ok, result.message)
        self.assertEqual(
            result.sections["dependencies"],
            {"serde": "1", "fastrand": "2"},
        )

    def test_dependency_patch_rejects_non_dependency_sections(self):
        result = CargoManifestPolicy.merge_dependency_patch(
            {},
            '[package]\nname = "changed"\n',
        )

        self.assertFalse(result.ok)
        self.assertIn("only [dependencies]", result.message)

    def test_accepts_and_renders_supported_manifest_sections(self):
        before = "[package]\nname = \"sandbox\"\nversion = \"0.1.0\"\n"
        after = before + "\n".join(
            [
                "",
                "[dependencies]",
                'serde = { version = "1", features = ["derive"] }',
                "",
                "[dev-dependencies]",
                'proptest = "1"',
                "",
                "[features]",
                'default = ["serde/derive"]',
            ]
        )

        result = CargoManifestPolicy.validate_edit(before, after)
        rendered = CargoManifestPolicy.render_sections(result.sections)

        self.assertTrue(result.ok, result.message)
        self.assertIn("[dependencies]", rendered)
        self.assertIn('serde = { features = ["derive"], version = "1" }', rendered)
        self.assertIn("[dev-dependencies]", rendered)
        self.assertIn("[features]", rendered)

    def test_rejects_changes_outside_allowed_dependency_and_feature_sections(self):
        before = "\n".join(
            [
                "[package]",
                'name = "sandbox"',
                'version = "0.1.0"',
                "",
                "[dependencies]",
                'regex = "1"',
            ]
        )
        after = before.replace('name = "sandbox"', 'name = "different"')

        result = CargoManifestPolicy.validate_edit(before, after)

        self.assertFalse(result.ok)
        self.assertIn("package", result.message)


if __name__ == "__main__":
    unittest.main()
