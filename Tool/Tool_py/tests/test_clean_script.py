import importlib.util
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[3]
CLEAN_PY = REPO_ROOT / "Tool" / "clean.py"


def _load_clean_module():
    spec = importlib.util.spec_from_file_location("tool_clean", CLEAN_PY)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class CleanScriptTest(unittest.TestCase):
    def test_clean_build_artifacts_skips_python_virtualenvs(self):
        clean = _load_clean_module()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            normal_build = root / "project" / "build"
            normal_build.mkdir(parents=True)
            (normal_build / "generated.o").write_text("delete", encoding="utf-8")
            (normal_build / "compile_commands.json").write_text("keep", encoding="utf-8")

            venv_root = root / "qodo-cover" / ".venv_qodo"
            venv_build = venv_root / "lib/python3.12/site-packages/pip/_internal/operations/build"
            venv_build.mkdir(parents=True)
            (venv_root / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
            (venv_build / "marker.py").write_text("keep", encoding="utf-8")

            clean.clean_build_artifacts(str(root))

            self.assertFalse((normal_build / "generated.o").exists())
            self.assertTrue((normal_build / "compile_commands.json").exists())
            self.assertTrue((venv_build / "marker.py").exists())

    def test_clean_build_artifacts_skips_common_venv_directory_names(self):
        clean = _load_clean_module()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            venv_build = root / ".venv" / "lib/python3.12/site-packages/pkg/build"
            venv_build.mkdir(parents=True)
            (venv_build / "marker.py").write_text("keep", encoding="utf-8")

            clean.clean_build_artifacts(str(root))

            self.assertTrue((venv_build / "marker.py").exists())


if __name__ == "__main__":
    unittest.main()
