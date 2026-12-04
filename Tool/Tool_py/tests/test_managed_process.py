import os
import sys
import tempfile
import time
import unittest
from pathlib import Path


SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC_ROOT))

from pipeline.managed_process import ManagedProcess, run_managed_argv


class ManagedProcessTest(unittest.TestCase):
    def test_context_exit_terminates_background_process_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            pid_path = Path(tmp) / "child.pid"
            command = [
                sys.executable,
                "-c",
                (
                    "import pathlib, subprocess, sys, time; "
                    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
                    f"pathlib.Path({str(pid_path)!r}).write_text(str(child.pid)); "
                    "time.sleep(60)"
                ),
            ]
            with ManagedProcess(command, cwd=tmp):
                for _ in range(30):
                    if pid_path.exists():
                        break
                    time.sleep(0.05)
                self.assertTrue(pid_path.exists())
                child_pid = int(pid_path.read_text(encoding="utf-8"))
                self.assertTrue(Path(f"/proc/{child_pid}").exists())

            for _ in range(30):
                if not Path(f"/proc/{child_pid}").exists():
                    break
                time.sleep(0.05)
            self.assertFalse(Path(f"/proc/{child_pid}").exists())

    def test_run_timeout_terminates_whole_process_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            pid_path = Path(tmp) / "child.pid"
            result = run_managed_argv(
                [
                    sys.executable,
                    "-c",
                    (
                        "import pathlib, subprocess, sys, time; "
                        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
                        f"pathlib.Path({str(pid_path)!r}).write_text(str(child.pid)); "
                        "time.sleep(60)"
                    ),
                ],
                cwd=tmp,
                timeout_seconds=1,
            )
            self.assertEqual(result.returncode, 124)
            child_pid = int(pid_path.read_text(encoding="utf-8"))
            for _ in range(30):
                if not Path(f"/proc/{child_pid}").exists():
                    break
                time.sleep(0.05)
            self.assertFalse(Path(f"/proc/{child_pid}").exists())

    def test_run_timeout_does_not_wait_for_descendant_inherited_stdio(self):
        with tempfile.TemporaryDirectory() as tmp:
            pid_path = Path(tmp) / "child.pid"
            started = time.monotonic()
            result = run_managed_argv(
                [
                    sys.executable,
                    "-c",
                    (
                        "import pathlib, subprocess, sys, time; "
                        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
                        f"pathlib.Path({str(pid_path)!r}).write_text(str(child.pid)); "
                        "time.sleep(30)"
                    ),
                ],
                cwd=tmp,
                timeout_seconds=0.2,
            )
            self.assertEqual(result.returncode, 124)
            self.assertLess(time.monotonic() - started, 2.0)
            child_pid = int(pid_path.read_text(encoding="utf-8"))
            for _ in range(30):
                if not Path(f"/proc/{child_pid}").exists():
                    break
                time.sleep(0.05)
            self.assertFalse(Path(f"/proc/{child_pid}").exists())

    def test_run_memory_limit_is_inherited_by_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_managed_argv(
                [
                    sys.executable,
                    "-c",
                    "value = bytearray(256 * 1024 * 1024); print(len(value))",
                ],
                cwd=tmp,
                timeout_seconds=5,
                memory_limit_bytes=96 * 1024 * 1024,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("MemoryError", result.stderr)

    def test_run_returns_when_background_child_keeps_stdio_open(self):
        with tempfile.TemporaryDirectory() as tmp:
            pid_path = Path(tmp) / "child.pid"
            started = time.monotonic()
            result = run_managed_argv(
                [
                    sys.executable,
                    "-c",
                    (
                        "import pathlib, subprocess, sys, time; "
                        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
                        f"pathlib.Path({str(pid_path)!r}).write_text(str(child.pid)); "
                        "sys.exit(0)"
                    ),
                ],
                cwd=tmp,
                timeout_seconds=2,
            )
            self.assertEqual(result.returncode, 0)
            self.assertLess(time.monotonic() - started, 2)
            child_pid = int(pid_path.read_text(encoding="utf-8"))
            for _ in range(30):
                if not Path(f"/proc/{child_pid}").exists():
                    break
                time.sleep(0.05)
            self.assertFalse(Path(f"/proc/{child_pid}").exists())

    def test_run_reports_heartbeats_while_foreground_process_is_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            heartbeats = []
            result = run_managed_argv(
                [sys.executable, "-c", "import time; time.sleep(0.2)"],
                cwd=tmp,
                timeout_seconds=2,
                heartbeat_callback=heartbeats.append,
                heartbeat_interval_seconds=0.03,
            )

            self.assertEqual(result.returncode, 0)
            self.assertTrue(heartbeats)
            self.assertTrue(all(value > 0 for value in heartbeats))

    def test_run_keyboard_interrupt_terminates_whole_process_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            child_pid_path = Path(tmp) / "child.pid"

            def interrupt(_elapsed):
                raise KeyboardInterrupt()

            with self.assertRaises(KeyboardInterrupt):
                run_managed_argv(
                    [
                        sys.executable,
                        "-c",
                        (
                            "import pathlib, subprocess, sys, time; "
                            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
                            f"pathlib.Path({str(child_pid_path)!r}).write_text(str(child.pid)); "
                            "time.sleep(60)"
                        ),
                    ],
                    cwd=tmp,
                    timeout_seconds=10,
                    heartbeat_callback=interrupt,
                    heartbeat_interval_seconds=0.1,
                )

            child_pid = int(child_pid_path.read_text(encoding="utf-8"))
            for _ in range(30):
                if not Path(f"/proc/{child_pid}").exists():
                    break
                time.sleep(0.05)
            self.assertFalse(Path(f"/proc/{child_pid}").exists())

    def test_stop_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            process = ManagedProcess([sys.executable, "-c", "import time; time.sleep(60)"], cwd=tmp)
            process.start()
            self.assertTrue(process.stop())
            self.assertFalse(process.stop())


if __name__ == "__main__":
    unittest.main()
