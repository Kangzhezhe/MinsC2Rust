import sys
import unittest
from pathlib import Path


SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC_ROOT))

from pipeline.rust_module_names import (
    RustModuleNameRegistry,
    normalize_rust_module_name,
    rust_module_source_filename,
)


class RustModuleNameRegistryTest(unittest.TestCase):
    def test_normalizes_numeric_prefix_and_rust_keywords(self):
        self.assertEqual(normalize_rust_module_name("3dsloader"), "m_3dsloader")
        self.assertEqual(normalize_rust_module_name("type"), "m_type")
        self.assertEqual(normalize_rust_module_name("crate"), "m_crate")

    def test_collision_mapping_is_unique_and_order_independent(self):
        first = RustModuleNameRegistry(["foo-bar", "foo_bar"])
        second = RustModuleNameRegistry(["foo_bar", "foo-bar"])

        self.assertNotEqual(
            first.module_for_source("foo-bar"),
            first.module_for_source("foo_bar"),
        )
        self.assertEqual(first.as_dict(), second.as_dict())

    def test_exposes_canonical_import_path(self):
        registry = RustModuleNameRegistry(["raytrace", "3dsloader"])

        self.assertEqual(
            registry.import_path_for_source("3dsloader"),
            "crate::m_3dsloader",
        )
        self.assertEqual(registry.source_for_module("m_3dsloader"), "3dsloader")

    def test_cargo_crate_root_filenames_are_reserved(self):
        self.assertEqual(rust_module_source_filename("main"), "c_main.rs")
        self.assertEqual(rust_module_source_filename("lib"), "c_lib.rs")
        self.assertEqual(rust_module_source_filename("sample"), "sample.rs")


if __name__ == "__main__":
    unittest.main()
