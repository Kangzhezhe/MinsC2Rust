import json
import os
import subprocess
import tempfile
from pathlib import Path

import pytest

from pipeline.rr.repair_tools import register_blackbox_rr_tools


pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_RR_INTEGRATION") != "1",
    reason="set RUN_RR_INTEGRATION=1 to run the host rr integration test",
)


class _Agent:
    def __init__(self) -> None:
        self.tools = {}

    def register_tools(self, tools) -> None:
        for tool in tools:
            self.tools[tool.name] = tool


def _result(agent: _Agent, name: str, **kwargs):
    result = agent.tools[name].execute(**kwargs)
    return result, json.loads(result.content)


def test_real_rr_record_replay_navigation_and_inspection():
    with tempfile.TemporaryDirectory(prefix="rr-repair-tools-") as tmp:
        root = Path(tmp)
        workspace = root / "verify_project"
        source = workspace / "src"
        source.mkdir(parents=True)
        (workspace / "Cargo.toml").write_text(
            """[package]
name = "rr-tool-smoke"
version = "0.1.0"
edition = "2021"
""",
            encoding="utf-8",
        )
        (source / "main.rs").write_text(
            """#[no_mangle]
static mut OBSERVED: i32 = 0;

#[inline(never)]
fn target(value: i32) -> i32 {
    unsafe {
        OBSERVED = value;
        std::hint::black_box(OBSERVED + 1)
    }
}

fn main() {
    let value = std::env::args()
        .nth(1)
        .unwrap_or_else(|| "6".to_string())
        .parse::<i32>()
        .unwrap();
    eprintln!("result={}", target(value));
    std::process::exit(1);
}
""",
            encoding="utf-8",
        )
        subprocess.run(
            ["cargo", "build", "--quiet"],
            cwd=workspace,
            check=True,
            timeout=120,
        )

        agent = _Agent()
        toolset = register_blackbox_rr_tools(
            agent,
            workspace_root=workspace,
            diagnostics_root=root / "diagnostics",
        )
        try:
            raw, recorded = _result(
                agent,
                "RRRecord",
                program=str(workspace / "target/debug/rr-tool-smoke"),
                args=["6"],
            )
            assert not raw.is_error, recorded
            assert recorded["status"] == "recorded"
            trace_id = recorded["trace_id"]

            raw, started = _result(agent, "RRReplayStart", trace_id=trace_id)
            assert not raw.is_error, started
            session_id = started["session_id"]

            raw, breakpoint = _result(
                agent,
                "RRBreakpoint",
                session_id=session_id,
                location="rr_tool_smoke::target",
            )
            assert not raw.is_error, breakpoint

            raw, stopped = _result(
                agent,
                "RRRun",
                session_id=session_id,
                direction="forward",
                timeout_seconds=20,
            )
            assert not raw.is_error, stopped
            assert stopped["reason"] == "breakpoint-hit"

            raw, watchpoint = _result(
                agent,
                "RRWatchpoint",
                session_id=session_id,
                expression="OBSERVED",
                access_type="write",
            )
            assert not raw.is_error, watchpoint

            raw, watched = _result(
                agent,
                "RRRun",
                session_id=session_id,
                direction="forward",
                timeout_seconds=20,
            )
            assert not raw.is_error, watched

            raw, backtrace = _result(
                agent,
                "RRBacktrace",
                session_id=session_id,
                max_depth=10,
                full=True,
            )
            assert not raw.is_error, backtrace
            assert backtrace["frames"]

            raw, inspected = _result(
                agent,
                "RRInspect",
                session_id=session_id,
                mode="locals",
            )
            assert not raw.is_error, inspected

            raw, reversed_stop = _result(
                agent,
                "RRRun",
                session_id=session_id,
                direction="reverse",
                timeout_seconds=20,
            )
            assert not raw.is_error, reversed_stop

            raw, closed = _result(
                agent,
                "RRReplayClose",
                session_id=session_id,
            )
            assert not raw.is_error, closed
            assert closed["status"] == "closed"
        finally:
            toolset.close()


def test_real_rr_distinguishes_terminal_exit_panic_and_target_signal():
    with tempfile.TemporaryDirectory(prefix="rr-repair-status-") as tmp:
        root = Path(tmp)
        workspace = root / "verify_project"
        source = workspace / "src"
        source.mkdir(parents=True)
        (workspace / "Cargo.toml").write_text(
            """[package]
name = "rr-status-matrix"
version = "0.1.0"
edition = "2021"
""",
            encoding="utf-8",
        )
        (source / "main.rs").write_text(
            """fn main() {
    match std::env::args().nth(1).as_deref() {
        Some("exit7") => std::process::exit(7),
        Some("panic") => panic!("intentional panic"),
        Some("abort") => std::process::abort(),
        _ => {}
    }
}
""",
            encoding="utf-8",
        )
        subprocess.run(
            ["cargo", "build", "--quiet"],
            cwd=workspace,
            check=True,
            timeout=120,
        )
        binary = workspace / "target/debug/rr-status-matrix"

        agent = _Agent()
        toolset = register_blackbox_rr_tools(
            agent,
            workspace_root=workspace,
            diagnostics_root=root / "diagnostics",
        )
        try:
            for argument, returncode in (("exit7", 7), ("panic", 101)):
                raw, recorded = _result(
                    agent,
                    "RRRecord",
                    program=str(binary),
                    args=[argument],
                )
                assert not raw.is_error, recorded
                assert recorded["observed_outcome"] == {
                    "kind": "exit",
                    "returncode": returncode,
                }
                raw, started = _result(
                    agent,
                    "RRReplayStart",
                    trace_id=recorded["trace_id"],
                )
                assert not raw.is_error, started
                raw, stopped = _result(
                    agent,
                    "RRRun",
                    session_id=started["session_id"],
                    direction="forward",
                    timeout_seconds=20,
                )
                assert raw.is_error, stopped
                assert stopped["status"] == "terminal"
                assert stopped["target_returncode"] == returncode
                assert stopped["usable_for_inspection"] is False
                assert stopped["rr_exit_transition"]["signal"]["name"] == "SIGKILL"
                _result(
                    agent,
                    "RRReplayClose",
                    session_id=started["session_id"],
                )

            raw, recorded = _result(
                agent,
                "RRRecord",
                program=str(binary),
                args=["abort"],
            )
            assert not raw.is_error, recorded
            assert recorded["observed_outcome"] == {
                "kind": "signal",
                "signal": "SIGABRT",
                "returncode": -6,
            }
            raw, started = _result(
                agent,
                "RRReplayStart",
                trace_id=recorded["trace_id"],
            )
            assert not raw.is_error, started
            session_id = started["session_id"]
            raw, stopped = _result(
                agent,
                "RRRun",
                session_id=session_id,
                direction="forward",
                timeout_seconds=20,
            )
            assert not raw.is_error, stopped
            assert stopped["status"] == "ok"
            assert stopped["signal"]["name"] == "SIGABRT"
            assert stopped["target_returncode"] == -6
            assert stopped["matched_target_signal"] is True
            assert stopped["usable_for_inspection"] is True
            raw, backtrace = _result(
                agent,
                "RRBacktrace",
                session_id=session_id,
                max_depth=10,
                full=False,
            )
            assert not raw.is_error, backtrace
            assert backtrace["frames"]
            _result(agent, "RRReplayClose", session_id=session_id)

        finally:
            toolset.close()
