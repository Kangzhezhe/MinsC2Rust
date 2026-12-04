import sys
import unittest
from pathlib import Path


SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC_ROOT))

from pipeline.executable_export import find_main_entry_source, select_export_sources


class ExecutableExportSelectionTest(unittest.TestCase):
    def test_find_main_entry_source_prefers_bucket_containing_main_function(self):
        archive = {
            "md5": {"md5": "pub fn md5() {}"},
            "main": {"helper": "pub fn helper() {}", "main": "pub fn main() -> i32 { 0 }"},
        }

        self.assertEqual(find_main_entry_source(archive), "main")

    def test_find_main_entry_source_rejects_missing_or_ambiguous_main(self):
        self.assertIsNone(find_main_entry_source({"foo": {"foo": ""}}))
        self.assertIsNone(
            find_main_entry_source(
                {
                    "a": {"main": ""},
                    "b": {"main": ""},
                }
            )
        )

    def test_select_export_sources_keeps_all_non_test_sources_for_executable(self):
        archive = {
            "main": {"main": ""},
            "md5": {"md5": ""},
            "test-md5": {"test_md5": ""},
        }

        selected = select_export_sources(
            archive=archive,
            preferred_sources=["md5"],
            is_test_source=lambda name: name.startswith("test-"),
        )

        self.assertCountEqual(selected, ["main", "md5"])

    def test_select_export_sources_keeps_entry_source_even_when_name_looks_like_test(self):
        archive = {
            "cJSON": {"cJSON_Version": ""},
            "test": {"main": ""},
            "test-uncovered_cJSON": {"test_parse": ""},
        }

        selected = select_export_sources(
            archive=archive,
            preferred_sources=["cJSON"],
            entry_source="test",
            is_test_source=lambda name: name in {"test"} or name.startswith("test-"),
        )

        self.assertEqual(selected, ["cJSON", "test"])


if __name__ == "__main__":
    unittest.main()
