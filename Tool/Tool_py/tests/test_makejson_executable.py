import sys
import unittest
from pathlib import Path


TOOL_PY_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOL_PY_ROOT))

from source_split import split_no_test_dir_sources


class MakejsonExecutableModeTest(unittest.TestCase):
    def test_library_mode_moves_main_sources_to_test_bucket(self):
        src_data = {
            "main": ["main", "helper"],
            "md5": ["md5_update"],
        }

        src_bucket, test_bucket = split_no_test_dir_sources(src_data, project_kind="library")

        self.assertEqual(src_bucket, {"md5": ["md5_update"]})
        self.assertEqual(test_bucket, {"main": ["main", "helper"]})

    def test_executable_mode_keeps_main_sources_in_src_bucket(self):
        src_data = {
            "main": ["main", "helper"],
            "md5": ["md5_update"],
        }

        src_bucket, test_bucket = split_no_test_dir_sources(src_data, project_kind="executable")

        self.assertEqual(src_bucket, src_data)
        self.assertEqual(test_bucket, {})


if __name__ == "__main__":
    unittest.main()
