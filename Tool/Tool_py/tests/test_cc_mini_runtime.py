import json
import os
import sys
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC_ROOT))

from pipeline.cc_mini_runtime import (
    CcMiniCommandToolset,
    CcMiniRuntimeAgentAdapter,
    _ManagedHarnessTool,
)
from pipeline.project_discovery import (
    _cleanup_new_workspace_processes,
    _workspace_process_ids,
)


class _FakeEngine:
    def __init__(self):
        self.tools = []
        self.no_tool_max_retries = None

    def set_tools(self, tools):
        self.tools = list(tools)

    def set_no_tool_max_retries(self, value):
        self.no_tool_max_retries = value


class _RecordingTool:
    def __init__(self, name):
        self.name = name
        self.description = name
        self.input_schema = {"type": "object", "properties": {}}
        self.calls = []

    def execute(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(content="ok", is_error=False)


class _NativeBashFakeAgent:
    def __init__(self, **kwargs):
        self.bash = _RecordingTool("Bash")
        self.engine = _FakeEngine()
        self.engine.tools = [self.bash]

    def call(self, prompt):
        return "done"


class _ExecutingBashTool(_RecordingTool):
    def __init__(self, workspace):
        super().__init__("Bash")
        self.workspace = workspace

    def execute(self, **kwargs):
        self.calls.append(kwargs)
        completed = subprocess.run(
            ["bash", "-lc", str(kwargs.get("command", "") or "")],
            cwd=self.workspace,
            text=True,
            capture_output=True,
            check=False,
        )
        return SimpleNamespace(
            content=completed.stdout + completed.stderr,
            is_error=completed.returncode != 0,
        )


class _ExecutingNativeBashFakeAgent:
    workspace = "."

    def __init__(self, **kwargs):
        self.bash = _ExecutingBashTool(self.workspace)
        self.engine = _FakeEngine()
        self.engine.tools = [self.bash]

    def call(self, prompt):
        return "done"


class _SuccessfulFakeAgent:
    def __init__(self, on_tool_call=None, on_tool_result=None, **kwargs):
        self.on_tool_call = on_tool_call
        self.on_tool_result = on_tool_result
        self.on_reasoning = kwargs.get("on_reasoning")
        self.kwargs = kwargs
        self.engine = _FakeEngine()
        self.prompts = []

    def call(self, prompt):
        self.prompts.append(prompt)
        if self.on_reasoning is not None:
            self.on_reasoning("Need to run cargo test before editing.")
        args = {"command": "echo agent-side-check"}
        result = {"returncode": 0, "stdout": "agent-side-check\n", "stderr": ""}
        self.on_tool_call("run_command", args)
        self.on_tool_result("run_command", args, result)
        return "finished"


class _CloseableFakeAgent(_SuccessfulFakeAgent):
    def __init__(self, on_tool_call=None, on_tool_result=None, **kwargs):
        super().__init__(on_tool_call=on_tool_call, on_tool_result=on_tool_result, **kwargs)
        self.close_called = False

    def close(self):
        self.close_called = True


class _LongReasoningFakeAgent(_SuccessfulFakeAgent):
    def call(self, prompt):
        self.prompts.append(prompt)
        if self.on_reasoning is not None:
            self.on_reasoning("a" * 5000)
        args = {"command": "echo long-reasoning"}
        result = {"returncode": 0, "stdout": "ok\n", "stderr": ""}
        self.on_tool_call("run_command", args)
        self.on_tool_result("run_command", args, result)
        return "finished"


class _FailingFakeAgent:
    def __init__(self, **kwargs):
        self.engine = SimpleNamespace(tools=[])

    def call(self, prompt):
        raise RuntimeError("agent boom")


class _StructuredResponseFakeAgent:
    def __init__(self, **kwargs):
        self.engine = SimpleNamespace(tools=[])

    def call(self, prompt):
        return {"status": "done", "cases": []}


class _LargeStructuredToolInputFakeAgent:
    def __init__(self, on_tool_call=None, on_tool_result=None, **kwargs):
        self.engine = SimpleNamespace(tools=[])
        self.on_tool_call = on_tool_call
        self.on_tool_result = on_tool_result

    def call(self, prompt):
        args = {
            "file_path": "/tmp/plan.json",
            "content": {"payload": "x" * 5000},
        }
        self.on_tool_call("Write", args)
        self.on_tool_result("Write", args, {"ok": True})
        return "done"


class _StructuredToolResultFakeAgent:
    def __init__(self, on_tool_call=None, on_tool_result=None, **kwargs):
        self.engine = SimpleNamespace(tools=[])
        self.on_tool_call = on_tool_call
        self.on_tool_result = on_tool_result

    def call(self, prompt):
        args = {"discovery": {}}
        result = SimpleNamespace(
            content=json.dumps(
                {
                    "status": "fail",
                    "errors": ["build target configure has a missing artifact"],
                }
            ),
            is_error=True,
        )
        self.on_tool_call("ValidateProjectDiscovery", args)
        self.on_tool_result("ValidateProjectDiscovery", args, result)
        return "done"


class CcMiniCommandToolsetTest(unittest.TestCase):
    def test_rust_debug_script_removes_temporary_source_after_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_runner = root / "rust-script"
            fake_runner.write_text(
                "#!/usr/bin/env python3\nprint('debug-ok')\n",
                encoding="utf-8",
            )
            fake_runner.chmod(0o755)

            with mock.patch.dict(os.environ, {"PATH": f"{root}:{os.environ['PATH']}"}, clear=False):
                result = CcMiniCommandToolset(str(root), command_timeout=2).run_rust_debug_script(
                    "fn main() {}",
                )

            self.assertEqual(result["returncode"], 0)
            self.assertIn("debug-ok", result["stdout"])
            self.assertFalse((root / "debug.rs").exists())
            self.assertEqual(list(root.glob(".cc-mini-debug-*")), [])

    def test_rust_debug_script_timeout_cleans_descendants(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pid_path = root / "child.pid"
            fake_runner = root / "rust-script"
            fake_runner.write_text(
                "#!/usr/bin/env python3\n"
                "import pathlib, subprocess, sys, time\n"
                f"child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
                f"pathlib.Path({str(pid_path)!r}).write_text(str(child.pid))\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )
            fake_runner.chmod(0o755)
            with mock.patch.dict(os.environ, {"PATH": f"{root}:{os.environ['PATH']}"}, clear=False):
                result = CcMiniCommandToolset(str(root), command_timeout=2).run_rust_debug_script(
                    "fn main() {}",
                    timeout=1,
                )
            self.assertEqual(result["returncode"], 124)
            child_pid = int(pid_path.read_text(encoding="utf-8"))
            for _ in range(30):
                if not Path(f"/proc/{child_pid}").exists():
                    break
                time.sleep(0.05)
            self.assertFalse(Path(f"/proc/{child_pid}").exists())
            self.assertFalse((root / "debug.rs").exists())
            self.assertEqual(list(root.glob(".cc-mini-debug-*")), [])

    def test_rust_debug_script_inherits_memory_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_runner = root / "rust-script"
            fake_runner.write_text(
                "#!/usr/bin/env python3\n"
                "value = bytearray(256 * 1024 * 1024)\n"
                "print(len(value))\n",
                encoding="utf-8",
            )
            fake_runner.chmod(0o755)
            with mock.patch.dict(
                os.environ,
                {
                    "PATH": f"{root}:{os.environ['PATH']}",
                    "BLACKBOX_PROCESS_MEMORY_LIMIT_MB": "96",
                },
                clear=False,
            ):
                result = CcMiniCommandToolset(str(root), command_timeout=5).run_rust_debug_script(
                    "fn main() {}",
                    timeout=5,
                )
            self.assertNotEqual(result["returncode"], 0)
            self.assertIn("MemoryError", result["stderr"])

    def test_adapter_replaces_native_rust_debug_tool(self):
        class NativeDebugTool:
            name = "run_rust_debug_script"

        class Agent:
            def __init__(self, **_kwargs):
                self.engine = _FakeEngine()
                self.engine.tools = [NativeDebugTool()]

        with tempfile.TemporaryDirectory() as tmp:
            adapter = CcMiniRuntimeAgentAdapter(Agent, tmp, command_timeout=2)
            self.assertIsInstance(adapter.tools["run_rust_debug_script"], object)
            self.assertIs(
                adapter.tools["run_rust_debug_script"]._toolset,
                adapter.toolset,
            )
            self.assertEqual(
                sum(
                    getattr(tool, "name", "") == "run_rust_debug_script"
                    for tool in adapter._agent.engine.tools
                ),
                1,
            )
            adapter.register_tools([NativeDebugTool()])
            self.assertIs(
                adapter.tools["run_rust_debug_script"]._toolset,
                adapter.toolset,
            )

    def test_adapter_configures_no_tool_retry_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = CcMiniRuntimeAgentAdapter(
                cc_mini_cls=_SuccessfulFakeAgent,
                workspace_root=tmp,
                no_tool_max_retries=99,
            )

            self.assertEqual(adapter.cc_mini_no_tool_max_retries, 20)
            self.assertEqual(adapter._agent.engine.no_tool_max_retries, 20)

    def test_run_managed_harness_uses_argv_and_returns_structured_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            toolset = CcMiniCommandToolset(tmp, command_timeout=5)
            tool = _ManagedHarnessTool(toolset)
            result = tool.execute(
                argv=[sys.executable, "-c", "print('managed')"],
                cwd=".",
                timeout_seconds=5,
            )

            self.assertFalse(result.is_error)
            payload = json.loads(result.content)
            self.assertEqual(payload["returncode"], 0)
            self.assertEqual(payload["stdout"].strip(), "managed")

    def test_run_managed_harness_rejects_workspace_escape(self):
        with tempfile.TemporaryDirectory() as tmp:
            toolset = CcMiniCommandToolset(tmp, command_timeout=5)
            tool = _ManagedHarnessTool(toolset)
            result = tool.execute(argv=["pwd"], cwd="..")

            self.assertTrue(result.is_error)
            self.assertIn("escapes workspace", result.content)

    def test_strip_markdown_code_fence_handles_plain_and_fenced_code(self):
        self.assertEqual(CcMiniCommandToolset._strip_markdown_code_fence("plain"), "plain")
        self.assertEqual(
            CcMiniCommandToolset._strip_markdown_code_fence("```rust\nfn main() {}\n```"),
            "fn main() {}",
        )

    def test_run_command_executes_inside_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = CcMiniCommandToolset(tmp, command_timeout=5).run_command("pwd")

            self.assertEqual(result["returncode"], 0)
            self.assertEqual(result["stdout"].strip(), tmp)
            self.assertEqual(result["stderr"], "")

    def test_run_command_blocks_host_wide_process_and_service_mutation(self):
        with tempfile.TemporaryDirectory() as tmp:
            toolset = CcMiniCommandToolset(tmp, command_timeout=5)

            for command in (
                "fuser -k 80/tcp",
                "killall nginx",
                "systemctl stop nginx",
            ):
                result = toolset.run_command(command)
                self.assertEqual(result["returncode"], 126)
                self.assertIn("shared host state", result["stderr"])

    def test_run_command_cleans_workspace_processes_before_returning(self):
        with tempfile.TemporaryDirectory() as tmp:
            toolset = CcMiniCommandToolset(tmp, command_timeout=5)
            baseline = _workspace_process_ids(Path(tmp))

            result = toolset.run_command("sleep 30 >/dev/null 2>&1 &")
            remaining = _workspace_process_ids(Path(tmp)) - baseline
            _cleanup_new_workspace_processes(Path(tmp), baseline)

            self.assertEqual(result["returncode"], 126)
            self.assertIn("leaked workspace processes", result["stderr"])
            self.assertEqual(remaining, set())

    def test_native_bash_tool_is_guarded_without_restricting_normal_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = CcMiniRuntimeAgentAdapter(
                cc_mini_cls=_NativeBashFakeAgent,
                workspace_root=tmp,
                max_call_attempts=1,
            )
            bash = adapter.tools["Bash"]

            blocked = bash.execute(command="pkill nginx")
            allowed = bash.execute(command="printf guarded")

            self.assertTrue(blocked.is_error)
            self.assertIn("shared host state", blocked.content)
            self.assertFalse(allowed.is_error)
            self.assertEqual(allowed.content, "guarded")
            self.assertEqual(adapter._agent.bash.calls, [])

    def test_native_bash_tool_cleans_workspace_processes_before_returning(self):
        with tempfile.TemporaryDirectory() as tmp:
            _ExecutingNativeBashFakeAgent.workspace = tmp
            adapter = CcMiniRuntimeAgentAdapter(
                cc_mini_cls=_ExecutingNativeBashFakeAgent,
                workspace_root=tmp,
                max_call_attempts=1,
            )
            baseline = _workspace_process_ids(Path(tmp))

            result = adapter.tools["Bash"].execute(
                command="sleep 30 >/dev/null 2>&1 &"
            )
            remaining = _workspace_process_ids(Path(tmp)) - baseline
            _cleanup_new_workspace_processes(Path(tmp), baseline)

            self.assertTrue(result.is_error)
            self.assertIn("leaked workspace processes", result.content)
            self.assertEqual(remaining, set())

    def test_native_bash_tool_timeout_terminates_the_command_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            _ExecutingNativeBashFakeAgent.workspace = tmp
            adapter = CcMiniRuntimeAgentAdapter(
                cc_mini_cls=_ExecutingNativeBashFakeAgent,
                workspace_root=tmp,
                max_call_attempts=1,
            )
            started = time.monotonic()
            result = adapter.tools["Bash"].execute(
                command="sleep 60 & wait",
                timeout=1,
            )

            self.assertTrue(result.is_error)
            self.assertIn("command timeout after 1s", result.content)
            self.assertLess(time.monotonic() - started, 3)

    def test_adapter_runs_acceptance_command_and_records_tool_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "cc-mini.log"
            adapter = CcMiniRuntimeAgentAdapter(
                cc_mini_cls=_SuccessfulFakeAgent,
                workspace_root=tmp,
                run_log_path=str(log_path),
                max_call_attempts=1,
            )

            result = adapter.run_task(
                "fix the module",
                acceptance_criteria=["必须执行 `true` 并保持原始退出码"],
                extra_notes="keep changes minimal",
            )

            self.assertTrue(result["success"])
            self.assertEqual(result["final_response"], "finished")
            self.assertEqual(result["cc_mini_tool_call_count"], 1)
            self.assertEqual(len(result["tool_calls"]), 2)
            self.assertEqual(result["tool_calls"][-1]["source"], "adapter_acceptance_check")
            self.assertEqual(result["tool_calls"][-1]["args"], {"command": "true"})
            log_text = log_path.read_text(encoding="utf-8")
            self.assertIn("[CC-MINI CALL START]", log_text)
            self.assertIn(
                '[CC-MINI REASONING] len=10 reasoning= "Need to run cargo test before editing."',
                log_text,
            )
            self.assertIn(
                '[CC-MINI TOOL RESULT] run_command output={"returncode": 0, "stdout": "agent-side-check\\n", "stderr": ""}',
                log_text,
            )
            self.assertNotIn("[CC-MINI TOOL RESULT] run_command input=", log_text)

    def test_adapter_truncates_long_reasoning_log_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "cc-mini.log"
            adapter = CcMiniRuntimeAgentAdapter(
                cc_mini_cls=_LongReasoningFakeAgent,
                workspace_root=tmp,
                run_log_path=str(log_path),
                max_call_attempts=1,
            )

            result = adapter.run_task("fix the module")

            self.assertEqual(result["final_response"], "finished")
            log_text = log_path.read_text(encoding="utf-8")
            self.assertIn("[CC-MINI REASONING] len=1250 reasoning= ", log_text)
            self.assertIn("...(truncated)", log_text)

    def test_adapter_logs_structured_tool_result_content_instead_of_object_repr(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "cc-mini.log"
            adapter = CcMiniRuntimeAgentAdapter(
                cc_mini_cls=_StructuredToolResultFakeAgent,
                workspace_root=tmp,
                run_log_path=str(log_path),
                max_call_attempts=1,
            )

            adapter.run_task("validate discovery")

            log_text = log_path.read_text(encoding="utf-8")
            self.assertIn('"status": "fail"', log_text)
            self.assertIn("build target configure has a missing artifact", log_text)
            self.assertNotIn("SimpleNamespace object at", log_text)

    def test_adapter_does_not_run_acceptance_after_agent_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = CcMiniRuntimeAgentAdapter(
                cc_mini_cls=_FailingFakeAgent,
                workspace_root=tmp,
                max_call_attempts=1,
            )

            result = adapter.run_task(
                "fix the module",
                acceptance_criteria=["必须执行 `true`"],
            )

            self.assertFalse(result["success"])
            self.assertIn("agent boom", result["error"])
            self.assertEqual(result["tool_calls"], [])

    def test_adapter_serializes_structured_agent_response_as_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = CcMiniRuntimeAgentAdapter(
                cc_mini_cls=_StructuredResponseFakeAgent,
                workspace_root=tmp,
                max_call_attempts=1,
            )

            result = adapter.run_task("generate a plan")

            self.assertEqual(result["final_response"], '{"status": "done", "cases": []}')

    def test_adapter_logs_exception_type_and_traceback_location(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "cc-mini.log"
            adapter = CcMiniRuntimeAgentAdapter(
                cc_mini_cls=_FailingFakeAgent,
                workspace_root=tmp,
                run_log_path=str(log_path),
                max_call_attempts=1,
            )

            adapter.run_task("generate a plan")

            log_text = log_path.read_text(encoding="utf-8")
            self.assertIn("type=RuntimeError", log_text)
            self.assertIn("_FailingFakeAgent.call", log_text)

    def test_adapter_summarizes_large_structured_tool_input_in_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "cc-mini.log"
            adapter = CcMiniRuntimeAgentAdapter(
                cc_mini_cls=_LargeStructuredToolInputFakeAgent,
                workspace_root=tmp,
                run_log_path=str(log_path),
                max_call_attempts=1,
            )

            adapter.run_task("generate a plan")

            log_text = log_path.read_text(encoding="utf-8")
            self.assertIn('"value_type": "dict"', log_text)
            self.assertIn('"chars": 5015', log_text)
            self.assertNotIn("x" * 1000, log_text)

    def test_adapter_close_closes_underlying_agent(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = CcMiniRuntimeAgentAdapter(
                cc_mini_cls=_CloseableFakeAgent,
                workspace_root=tmp,
                max_call_attempts=1,
            )

            adapter.close()

            self.assertTrue(adapter._agent.close_called)

    def test_plan_tool_mode_blocks_paths_and_shell_outside_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "blackbox"
            outside = Path(tmp) / "benchmark" / "generated.py"
            workspace.mkdir()
            write_tool = _RecordingTool("Write")
            bash_tool = _RecordingTool("Bash")
            finish_tool = _RecordingTool("finish")
            adapter = CcMiniRuntimeAgentAdapter(
                cc_mini_cls=_SuccessfulFakeAgent,
                workspace_root=str(workspace),
                max_call_attempts=1,
            )
            adapter.register_tools([write_tool, bash_tool, finish_tool])

            adapter.restrict_to_workspace_for_planning(str(workspace))

            self.assertNotIn("Bash", adapter.tools)
            denied = adapter.tools["Write"].execute(
                file_path=str(outside),
                content="bad",
            )
            self.assertTrue(denied.is_error)
            self.assertFalse(outside.exists())
            allowed = adapter.tools["Write"].execute(
                file_path=str(workspace / "generated_oracles" / "oracle.py"),
                content="ok",
            )
            self.assertFalse(allowed.is_error)
            self.assertEqual(len(write_tool.calls), 1)

    @unittest.skipUnless(shutil.which("bwrap"), "bubblewrap is required")
    def test_discovery_tool_mode_keeps_bash_inside_workspace_filesystem(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "discovery" / "workspace"
            outside = root / "benchmark"
            workspace.mkdir(parents=True)
            outside.mkdir()
            (outside / "secret.txt").write_text("host", encoding="utf-8")
            bash_tool = _RecordingTool("Bash")
            write_tool = _RecordingTool("Write")
            finish_tool = _RecordingTool("finish")
            adapter = CcMiniRuntimeAgentAdapter(
                cc_mini_cls=_SuccessfulFakeAgent,
                workspace_root=str(workspace),
                max_call_attempts=1,
            )
            adapter.register_tools([bash_tool, write_tool, finish_tool])

            adapter.restrict_to_workspace_for_discovery(str(workspace))

            result = adapter.tools["Bash"].execute(
                command=(
                    f"test ! -e {outside / 'secret.txt'} && "
                    "printf isolated > _discovery_probe.txt"
                )
            )
            denied = adapter.tools["Write"].execute(
                file_path=str(outside / "generated.txt"),
                content="bad",
            )

            self.assertFalse(result.is_error, result.content)
            self.assertEqual(
                (workspace / "_discovery_probe.txt").read_text(encoding="utf-8"),
                "isolated",
            )
            self.assertTrue(denied.is_error)
            self.assertFalse((outside / "generated.txt").exists())
            self.assertEqual(bash_tool.calls, [])

    def test_discovery_tool_mode_fails_closed_without_bubblewrap(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = CcMiniRuntimeAgentAdapter(
                cc_mini_cls=_SuccessfulFakeAgent,
                workspace_root=tmp,
                max_call_attempts=1,
            )
            adapter.register_tools([_RecordingTool("Bash")])
            adapter.restrict_to_workspace_for_discovery(tmp)

            with mock.patch("pipeline.discovery_sandbox.shutil.which", return_value=None):
                result = adapter.tools["Bash"].execute(command="pwd")

            self.assertTrue(result.is_error)
            self.assertIn("bubblewrap", result.content)

    def test_discovery_mode_keeps_translation_context_submission_tool(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = CcMiniRuntimeAgentAdapter(
                cc_mini_cls=_SuccessfulFakeAgent,
                workspace_root=tmp,
                max_call_attempts=1,
            )
            submission_tool = _RecordingTool("SubmitTranslationContext")
            validation_tool = _RecordingTool("ValidateTranslationContext")
            project_submission_tool = _RecordingTool("SubmitProjectDiscovery")
            project_validation_tool = _RecordingTool("ValidateProjectDiscovery")
            adapter.register_tools(
                [
                    submission_tool,
                    validation_tool,
                    project_submission_tool,
                    project_validation_tool,
                    _RecordingTool("Write"),
                ]
            )

            adapter.restrict_to_workspace_for_discovery(tmp)

            self.assertIn("SubmitTranslationContext", adapter.tools)
            self.assertIn("ValidateTranslationContext", adapter.tools)
            self.assertIn("SubmitProjectDiscovery", adapter.tools)
            self.assertIn("ValidateProjectDiscovery", adapter.tools)


if __name__ == "__main__":
    unittest.main()
