import configparser
import sys
import tempfile
import unittest
from pathlib import Path


TOOL_PY_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOL_PY_ROOT))

from runtime_config import materialize_runtime_config


class RuntimeConfigTest(unittest.TestCase):
    def test_materialize_runtime_config_isolates_func_result_under_tmp_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            configs = root / "configs"
            configs.mkdir()
            base = configs / "config.ini"
            child = configs / "case.ini"
            runtime = root / "runtime.ini"

            base.write_text(
                """
[Paths]
func_result_dir = ../Tool/func_result
src_dir = ../benchmarks/demo/src
test_dir =
tmp_dir = ../Output/base/tmp
output_dir = ../Output/base/Output
output_project_name = verify_project
compile_commands_path = ../benchmarks/demo/src/compile_commands.json

[Params]
max_retries = 5
""".lstrip(),
                encoding="utf-8",
            )
            child.write_text(
                """
[Config]
inherits = config.ini

[Paths]
tmp_dir = ../Output/case/tmp
output_dir = ../Output/case/Output
""".lstrip(),
                encoding="utf-8",
            )

            materialize_runtime_config(str(child), str(runtime))

            parsed = configparser.ConfigParser()
            parsed.read(runtime, encoding="utf-8")
            expected_tmp = root / "Output/case/tmp"
            expected_func_result = expected_tmp / "func_result"
            self.assertEqual(parsed["Paths"]["tmp_dir"], str(expected_tmp.resolve()))
            self.assertEqual(parsed["Paths"]["func_result_dir"], str(expected_func_result.resolve()))
            self.assertTrue(expected_func_result.is_dir())
            self.assertFalse(parsed.has_section("Config"))


if __name__ == "__main__":
    unittest.main()
