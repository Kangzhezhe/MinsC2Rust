import asyncio
import json
import stat
import tempfile
from pathlib import Path
from types import SimpleNamespace

from pipeline.rr.repair_tools import (
    RrRepairToolset,
    register_blackbox_rr_tools,
)
from pipeline.rr.session import Session


EXPECTED_TOOL_NAMES = {
    "RRRecord",
    "RRReplayStart",
    "RRRun",
    "RRBreakpoint",
    "RRWatchpoint",
    "RRBacktrace",
    "RRInspect",
    "RRReplayClose",
}


def _write_executable(path: Path, source: str) -> None:
    path.write_text(source, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _fake_rr(path: Path) -> None:
    _write_executable(
        path,
        """#!/usr/bin/env python3
import json
import os
import pathlib
import subprocess
import sys

args = sys.argv[1:]
assert args[0] == "record"
output_index = args.index("-o")
trace = pathlib.Path(args[output_index + 1])
separator = args.index("--")
target = args[separator + 1:]
trace.mkdir(parents=True)
(trace / "version").write_text("test", encoding="utf-8")
(trace / "record.json").write_text(
    json.dumps({"argv": target, "cwd": str(pathlib.Path.cwd())}),
    encoding="utf-8",
)
result = subprocess.run(target, check=False).returncode
if result < 0:
    os.kill(os.getpid(), -result)
raise SystemExit(result)
""",
    )


def _tool(toolset: RrRepairToolset, name: str):
    return next(tool for tool in toolset.tools if tool.name == name)


def _stop_result(
    *,
    reason: str = "signal-received",
    signal_name: str | None = None,
    function: str | None = "target",
    breakpoint_id: int | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        reason=reason,
        location=SimpleNamespace(
            event=12,
            tick=0,
            function=function,
            file="src/main.rs" if function != "syscall_traced" else None,
            line=41 if function != "syscall_traced" else None,
            address="0x1234",
        ),
        signal=(
            SimpleNamespace(name=signal_name, meaning=signal_name)
            if signal_name
            else None
        ),
        breakpoint_id=breakpoint_id,
    )


class _FakeSession:
    def __init__(
        self,
        *,
        pending_breakpoint: bool = False,
        signal_stop: bool = False,
        stop_results: list[SimpleNamespace] | None = None,
        breakpoint_failure: bool = False,
        watchpoint_failure: bool = False,
    ) -> None:
        self.session_id = "session-1"
        self.trace = ""
        self.pid = None
        self.fork_pid = None
        self.pending_breakpoint = pending_breakpoint
        self.signal_stop = signal_stop
        self.stop_results = list(stop_results or [])
        self.breakpoint_failure = breakpoint_failure
        self.watchpoint_failure = watchpoint_failure
        self.run_directions: list[str] = []

    def _next_stop(self):
        if self.stop_results:
            return self.stop_results.pop(0)
        if self.signal_stop:
            return _stop_result(signal_name="SIGKILL")
        return _stop_result(reason="breakpoint-hit", breakpoint_id=3)

    async def continue_execution(self, timeout_sec: int = 30):
        self.run_directions.append(f"forward:{timeout_sec}")
        return self._next_stop()

    async def reverse_continue(self, timeout_sec: int = 30):
        self.run_directions.append(f"reverse:{timeout_sec}")
        return self._next_stop()

    async def set_breakpoint(self, location, temporary=False, condition=None):
        if self.breakpoint_failure:
            return None
        if self.pending_breakpoint:
            return SimpleNamespace(
                number=3,
                type="breakpoint",
                enabled=True,
                address="<PENDING>",
                file=None,
                line=None,
                function=None,
                condition=condition,
                times=0,
                watchpoint=False,
            )
        return SimpleNamespace(
            number=3,
            type="breakpoint",
            enabled=True,
            address="0x1234",
            file="src/main.rs",
            line=41,
            function=location,
            condition=condition,
            times=0,
            watchpoint=False,
        )

    async def set_watchpoint(self, expression, access_type="write"):
        if self.watchpoint_failure:
            return None
        return SimpleNamespace(
            number=4,
            type=f"{access_type} watchpoint",
            enabled=True,
            address=None,
            file=None,
            line=None,
            function=None,
            condition=None,
            times=0,
            watchpoint=True,
        )

    async def get_backtrace(self, max_depth=20, full=False):
        return [
            {
                "level": 0,
                "func": "target",
                "file": "src/main.rs",
                "line": 41,
                "addr": "0x1234",
                "locals": [{"name": "value", "value": "7", "type": "i32"}]
                if full
                else [],
            }
        ]

    async def get_local_variables(self):
        return [SimpleNamespace(name="value", value="7", type="i32")]

    async def get_function_arguments(self):
        return [[SimpleNamespace(name="input", value="6", type="i32")]]

    async def evaluate_expression(self, expression):
        return f"value-of({expression})"


class _FakeSessionManager:
    def __init__(
        self,
        *,
        pending_breakpoint: bool = False,
        signal_stop: bool = False,
        stop_results: list[SimpleNamespace] | None = None,
        breakpoint_failure: bool = False,
        watchpoint_failure: bool = False,
    ) -> None:
        self.session = _FakeSession(
            pending_breakpoint=pending_breakpoint,
            signal_stop=signal_stop,
            stop_results=stop_results,
            breakpoint_failure=breakpoint_failure,
            watchpoint_failure=watchpoint_failure,
        )
        self.closed: list[str] = []
        self.close_all_calls = 0

    async def create_session(self, trace, pid=None, fork_pid=None):
        self.session.trace = trace
        self.session.pid = pid
        self.session.fork_pid = fork_pid
        return self.session, SimpleNamespace(
            event=0,
            tick=0,
            function="_start",
            file=None,
            line=None,
            address="0x0",
        )

    def get_session(self, session_id):
        assert session_id == self.session.session_id
        return self.session

    async def close_session(self, session_id):
        self.closed.append(session_id)

    async def close_all(self):
        self.close_all_calls += 1


def test_registers_only_the_selected_rr_repair_tools():
    class Agent:
        def __init__(self):
            self.tools = {}

        def register_tools(self, tools):
            for tool in tools:
                self.tools[tool.name] = tool

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        workspace = root / "verify_project"
        workspace.mkdir()
        binary = workspace / "target"
        _write_executable(binary, "#!/bin/sh\nexit 1\n")
        agent = Agent()

        toolset = register_blackbox_rr_tools(
            agent,
            workspace_root=workspace,
            diagnostics_root=root / "diagnostics",
            rr_executable=root / "missing-rr",
        )
        try:
            assert set(agent.tools) == EXPECTED_TOOL_NAMES
            for tool in agent.tools.values():
                schema = tool.to_api_schema()
                assert schema["name"] == tool.name
                assert schema["input_schema"]["type"] == "object"
                assert schema["input_schema"]["additionalProperties"] is False
                assert tool.is_read_only() is False
        finally:
            toolset.close()


def test_tool_schemas_explain_parameters_and_debugging_workflow():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        workspace = root / "verify_project"
        workspace.mkdir()
        toolset = RrRepairToolset(
            workspace_root=workspace,
            diagnostics_root=root / "diagnostics",
            rr_executable=root / "missing-rr",
        )
        required_guidance = {
            "RRRecord": ("Record an executable", "observed_outcome"),
            "RRReplayStart": ("recorded trace", "session_id"),
            "RRRun": ("direction=reverse", "terminal"),
            "RRBreakpoint": ("file:line", "pending"),
            "RRWatchpoint": ("in scope", "reverse"),
            "RRBacktrace": ("paused", "RRInspect"),
            "RRInspect": ("mode=print", "expression"),
            "RRReplayClose": ("finished", "resources"),
        }
        try:
            for tool in toolset.tools:
                schema = tool.to_api_schema()
                description = schema["description"]
                assert "validation" not in description.lower()
                assert "failing blackbox" not in description.lower()
                for fragment in required_guidance[tool.name]:
                    assert fragment in description
                for name, property_schema in schema["input_schema"]["properties"].items():
                    assert property_schema.get("description"), (
                        f"{tool.name}.{name} is missing a parameter description"
                    )
            record_schema = _tool(toolset, "RRRecord").to_api_schema()["input_schema"]
            assert record_schema["required"] == ["program"]
            assert "expected_returncode" not in record_schema["properties"]
        finally:
            toolset.close()


def test_record_runs_a_workspace_program_and_creates_a_trace():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        workspace = root / "verify_project"
        workspace.mkdir()
        binary = workspace / "target"
        _write_executable(
            binary,
            "#!/bin/sh\nprintf '%s\\n' \"$1\"\nexit 1\n",
        )
        fake_rr = root / "rr"
        _fake_rr(fake_rr)
        toolset = RrRepairToolset(
            workspace_root=workspace,
            diagnostics_root=root / "diagnostics",
            rr_executable=fake_rr,
        )
        try:
            result = json.loads(
                _tool(toolset, "RRRecord")
                .execute(
                    program=str(binary),
                    args=["input value"],
                )
                .content
            )

            assert result["status"] == "recorded"
            assert result["target_returncode"] == 1
            assert result["observed_outcome"] == {"kind": "exit", "returncode": 1}
            assert result["usable_for_replay"] is True
            assert "expected_returncode" not in result
            assert "reproduction_match" not in result
            trace = Path(result["trace_path"])
            assert trace.is_dir()
            recorded = json.loads((trace / "record.json").read_text(encoding="utf-8"))
            assert recorded["argv"][1:] == ["input value"]
        finally:
            toolset.close()


def test_record_reports_the_observed_outcome_without_an_expected_returncode():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        workspace = root / "verify_project"
        workspace.mkdir()
        binary = workspace / "target"
        _write_executable(binary, "#!/bin/sh\nexit 1\n")
        fake_rr = root / "rr"
        _fake_rr(fake_rr)
        toolset = RrRepairToolset(
            workspace_root=workspace,
            diagnostics_root=root / "diagnostics",
            rr_executable=fake_rr,
        )
        try:
            tool_result = _tool(toolset, "RRRecord").execute(program=str(binary))
            result = json.loads(tool_result.content)

            assert not tool_result.is_error
            assert result["status"] == "recorded"
            assert result["target_returncode"] == 1
            assert result["observed_outcome"] == {"kind": "exit", "returncode": 1}
            assert result["usable_for_replay"] is True
            assert Path(result["trace_path"]).is_dir()
        finally:
            toolset.close()


def test_record_rejects_programs_outside_the_repair_workspace():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        workspace = root / "verify_project"
        workspace.mkdir()
        outside = root / "outside"
        _write_executable(outside, "#!/bin/sh\nexit 0\n")
        fake_rr = root / "rr"
        _fake_rr(fake_rr)
        toolset = RrRepairToolset(
            workspace_root=workspace,
            diagnostics_root=root / "diagnostics",
            rr_executable=fake_rr,
        )
        try:
            result = json.loads(
                _tool(toolset, "RRRecord").execute(program=str(outside)).content
            )
            assert result["status"] == "rejected"
            assert "workspace" in result["message"]
        finally:
            toolset.close()


def test_rr_tools_return_unavailable_without_rr():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        workspace = root / "verify_project"
        workspace.mkdir()
        binary = workspace / "target"
        _write_executable(binary, "#!/bin/sh\nexit 1\n")
        toolset = RrRepairToolset(
            workspace_root=workspace,
            diagnostics_root=root / "diagnostics",
            rr_executable=root / "missing-rr",
        )
        try:
            tool_result = _tool(toolset, "RRRecord").execute(
                program=str(binary)
            )
            result = json.loads(tool_result.content)
            assert tool_result.is_error
            assert result["status"] == "unavailable"
            assert "rr executable" in result["message"]
        finally:
            toolset.close()


def test_replay_navigation_and_inspection_use_one_attempt_scoped_session_manager():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        workspace = root / "verify_project"
        workspace.mkdir()
        binary = workspace / "target"
        _write_executable(binary, "#!/bin/sh\nexit 1\n")
        fake_rr = root / "rr"
        _fake_rr(fake_rr)
        manager = _FakeSessionManager()
        toolset = RrRepairToolset(
            workspace_root=workspace,
            diagnostics_root=root / "diagnostics",
            rr_executable=fake_rr,
            session_manager_factory=lambda: manager,
        )
        record = json.loads(
            _tool(toolset, "RRRecord")
            .execute(
                program=str(binary),
                args=["input value"],
            )
            .content
        )
        trace_id = record["trace_id"]

        started = json.loads(
            _tool(toolset, "RRReplayStart").execute(trace_id=trace_id).content
        )
        session_id = started["session_id"]
        breakpoint = json.loads(
            _tool(toolset, "RRBreakpoint")
            .execute(session_id=session_id, location="target")
            .content
        )
        watchpoint = json.loads(
            _tool(toolset, "RRWatchpoint")
            .execute(
                session_id=session_id,
                expression="value",
                access_type="write",
            )
            .content
        )
        stopped = json.loads(
            _tool(toolset, "RRRun")
            .execute(
                session_id=session_id,
                direction="reverse",
                timeout_seconds=5,
            )
            .content
        )
        backtrace = json.loads(
            _tool(toolset, "RRBacktrace")
            .execute(session_id=session_id, max_depth=10, full=True)
            .content
        )
        local_variables = json.loads(
            _tool(toolset, "RRInspect")
            .execute(session_id=session_id, mode="locals")
            .content
        )
        expression = json.loads(
            _tool(toolset, "RRInspect")
            .execute(
                session_id=session_id,
                mode="print",
                expression="value + 1",
            )
            .content
        )
        closed = json.loads(
            _tool(toolset, "RRReplayClose")
            .execute(session_id=session_id)
            .content
        )
        toolset.close()

        assert breakpoint["breakpoint_id"] == 3
        assert watchpoint["watchpoint_id"] == 4
        assert stopped["reason"] == "breakpoint-hit"
        assert backtrace["frames"][0]["func"] == "target"
        assert local_variables["variables"][0]["name"] == "value"
        assert expression["value"] == "value-of(value + 1)"
        assert closed["status"] == "closed"
        assert manager.closed == [session_id]
        assert manager.close_all_calls == 1


def test_run_marks_signal_stop_as_unusable_instead_of_ok():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        workspace = root / "verify_project"
        workspace.mkdir()
        binary = workspace / "target"
        _write_executable(binary, "#!/bin/sh\nexit 1\n")
        fake_rr = root / "rr"
        _fake_rr(fake_rr)
        manager = _FakeSessionManager(signal_stop=True)
        toolset = RrRepairToolset(
            workspace_root=workspace,
            diagnostics_root=root / "diagnostics",
            rr_executable=fake_rr,
            session_manager_factory=lambda: manager,
        )
        try:
            record = json.loads(
                _tool(toolset, "RRRecord")
                .execute(program=str(binary))
                .content
            )
            started = json.loads(
                _tool(toolset, "RRReplayStart")
                .execute(trace_id=record["trace_id"])
                .content
            )
            stopped_tool = _tool(toolset, "RRRun").execute(
                session_id=started["session_id"],
            )
            stopped = json.loads(stopped_tool.content)

            assert stopped_tool.is_error
            assert stopped["status"] == "failed"
            assert stopped["reason"] == "signal-received"
            assert stopped["signal"]["name"] == "SIGKILL"
            assert stopped["usable_for_inspection"] is False
        finally:
            toolset.close()


def test_breakpoint_reports_unresolved_pending_location():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        workspace = root / "verify_project"
        workspace.mkdir()
        binary = workspace / "target"
        _write_executable(binary, "#!/bin/sh\nexit 0\n")
        fake_rr = root / "rr"
        _fake_rr(fake_rr)
        manager = _FakeSessionManager(pending_breakpoint=True)
        toolset = RrRepairToolset(
            workspace_root=workspace,
            diagnostics_root=root / "blackbox" / "repair_diagnostics" / "attempt-0001",
            rr_executable=fake_rr,
            session_manager_factory=lambda: manager,
        )
        try:
            record = json.loads(
                _tool(toolset, "RRRecord")
                .execute(program=str(binary))
                .content
            )
            started = json.loads(
                _tool(toolset, "RRReplayStart")
                .execute(trace_id=record["trace_id"])
                .content
            )
            result = json.loads(
                _tool(toolset, "RRBreakpoint")
                .execute(
                    session_id=started["session_id"],
                    location="missing::symbol",
                )
                .content
            )
            assert result["status"] == "pending"
            assert result["resolved"] is False
            assert "unresolved" in result["message"]
        finally:
            toolset.close()


def test_replay_accepts_a_recorded_nonzero_outcome():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        workspace = root / "verify_project"
        workspace.mkdir()
        binary = workspace / "target"
        _write_executable(binary, "#!/bin/sh\nexit 1\n")
        fake_rr = root / "rr"
        _fake_rr(fake_rr)
        toolset = RrRepairToolset(
            workspace_root=workspace,
            diagnostics_root=root / "diagnostics",
            rr_executable=fake_rr,
            session_manager_factory=_FakeSessionManager,
        )
        try:
            record = json.loads(
                _tool(toolset, "RRRecord")
                .execute(program=str(binary))
                .content
            )
            assert record["observed_outcome"] == {"kind": "exit", "returncode": 1}
            replay = _tool(toolset, "RRReplayStart").execute(
                trace_id=record["trace_id"]
            )
            result = json.loads(replay.content)

            assert not replay.is_error
            assert result["status"] == "started"
        finally:
            toolset.close()


def test_run_classifies_normal_process_exit_as_terminal_and_unusable():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        workspace = root / "verify_project"
        workspace.mkdir()
        binary = workspace / "target"
        _write_executable(binary, "#!/bin/sh\nexit 7\n")
        fake_rr = root / "rr"
        _fake_rr(fake_rr)
        manager = _FakeSessionManager(
            stop_results=[_stop_result(reason="exited-normally", function=None)]
        )
        toolset = RrRepairToolset(
            workspace_root=workspace,
            diagnostics_root=root / "diagnostics",
            rr_executable=fake_rr,
            session_manager_factory=lambda: manager,
        )
        try:
            record = json.loads(
                _tool(toolset, "RRRecord")
                .execute(program=str(binary))
                .content
            )
            started = json.loads(
                _tool(toolset, "RRReplayStart")
                .execute(trace_id=record["trace_id"])
                .content
            )
            stopped_tool = _tool(toolset, "RRRun").execute(
                session_id=started["session_id"]
            )
            stopped = json.loads(stopped_tool.content)

            assert stopped_tool.is_error
            assert stopped["status"] == "terminal"
            assert stopped["reason"] == "exited-normally"
            assert stopped["target_returncode"] == 7
            assert stopped["usable_for_inspection"] is False
        finally:
            toolset.close()


def test_run_consumes_rr_synthetic_sigkill_before_a_normal_exit():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        workspace = root / "verify_project"
        workspace.mkdir()
        binary = workspace / "target"
        _write_executable(binary, "#!/bin/sh\nexit 7\n")
        fake_rr = root / "rr"
        _fake_rr(fake_rr)
        manager = _FakeSessionManager(
            stop_results=[
                _stop_result(signal_name="SIGKILL", function="syscall_traced"),
                _stop_result(reason="exited-normally", function=None),
            ]
        )
        toolset = RrRepairToolset(
            workspace_root=workspace,
            diagnostics_root=root / "diagnostics",
            rr_executable=fake_rr,
            session_manager_factory=lambda: manager,
        )
        try:
            record = json.loads(
                _tool(toolset, "RRRecord")
                .execute(program=str(binary))
                .content
            )
            started = json.loads(
                _tool(toolset, "RRReplayStart")
                .execute(trace_id=record["trace_id"])
                .content
            )
            stopped = json.loads(
                _tool(toolset, "RRRun")
                .execute(session_id=started["session_id"])
                .content
            )

            assert stopped["status"] == "terminal"
            assert stopped["reason"] == "exited-normally"
            assert stopped["rr_exit_transition"]["signal"]["name"] == "SIGKILL"
            assert stopped["usable_for_inspection"] is False
            assert manager.session.run_directions == ["forward:30", "forward:30"]
        finally:
            toolset.close()


def test_run_keeps_a_matching_target_signal_available_for_inspection():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        workspace = root / "verify_project"
        workspace.mkdir()
        binary = workspace / "target"
        _write_executable(binary, "#!/bin/sh\nkill -KILL $$\n")
        fake_rr = root / "rr"
        _fake_rr(fake_rr)
        manager = _FakeSessionManager(
            stop_results=[_stop_result(signal_name="SIGKILL")]
        )
        toolset = RrRepairToolset(
            workspace_root=workspace,
            diagnostics_root=root / "diagnostics",
            rr_executable=fake_rr,
            session_manager_factory=lambda: manager,
        )
        try:
            record = json.loads(
                _tool(toolset, "RRRecord")
                .execute(program=str(binary))
                .content
            )
            assert record["status"] == "recorded"
            assert record["observed_outcome"] == {
                "kind": "signal",
                "signal": "SIGKILL",
                "returncode": -9,
            }
            started = json.loads(
                _tool(toolset, "RRReplayStart")
                .execute(trace_id=record["trace_id"])
                .content
            )
            stopped_tool = _tool(toolset, "RRRun").execute(
                session_id=started["session_id"]
            )
            stopped = json.loads(stopped_tool.content)

            assert not stopped_tool.is_error
            assert stopped["status"] == "ok"
            assert stopped["matched_target_signal"] is True
            assert stopped["target_returncode"] == -9
            assert stopped["usable_for_inspection"] is True
            assert manager.session.run_directions == ["forward:30"]
        finally:
            toolset.close()


def test_session_parses_exit_notifications_as_terminal_reasons():
    session = Session("/tmp/not-used")

    thread_exit = asyncio.run(
        session._parse_stop_result(
            [{"type": "notify", "message": "thread-exited", "payload": {}}]
        )
    )
    process_exit = asyncio.run(
        session._parse_stop_result(
            [{"type": "result", "message": "exit", "payload": {}}]
        )
    )

    assert thread_exit is not None
    assert thread_exit.reason == "thread-exited"
    assert process_exit is not None
    assert process_exit.reason == "exited"


def test_breakpoint_and_watchpoint_creation_fail_closed_when_gdb_returns_no_record():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        workspace = root / "verify_project"
        workspace.mkdir()
        binary = workspace / "target"
        _write_executable(binary, "#!/bin/sh\nexit 0\n")
        fake_rr = root / "rr"
        _fake_rr(fake_rr)
        manager = _FakeSessionManager(
            breakpoint_failure=True,
            watchpoint_failure=True,
        )
        toolset = RrRepairToolset(
            workspace_root=workspace,
            diagnostics_root=root / "diagnostics",
            rr_executable=fake_rr,
            session_manager_factory=lambda: manager,
        )
        try:
            record = json.loads(
                _tool(toolset, "RRRecord")
                .execute(program=str(binary))
                .content
            )
            started = json.loads(
                _tool(toolset, "RRReplayStart")
                .execute(trace_id=record["trace_id"])
                .content
            )
            breakpoint_tool = _tool(toolset, "RRBreakpoint").execute(
                session_id=started["session_id"],
                location="target",
            )
            watchpoint_tool = _tool(toolset, "RRWatchpoint").execute(
                session_id=started["session_id"],
                expression="value",
            )

            assert breakpoint_tool.is_error
            assert json.loads(breakpoint_tool.content)["status"] == "failed"
            assert watchpoint_tool.is_error
            assert json.loads(watchpoint_tool.content)["status"] == "failed"
        finally:
            toolset.close()
