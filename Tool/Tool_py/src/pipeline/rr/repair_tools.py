"""CC-MINI tools for attempt-scoped rr diagnostics during blackbox repair."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import signal
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any, Callable


_SUCCESS_STATUSES = {"closed", "ok", "pending", "recorded", "started"}
_TERMINAL_REASONS = {
    "end-of-recording",
    "exited",
    "exited-normally",
    "exited-signalled",
    "thread-exited",
}


BLACKBOX_RR_REPAIR_GUIDE = (
    "[RR 调试参考]\n"
    "- 录制与回放：RRRecord -> RRReplayStart。\n"
    "- 崩溃/信号：RRRecord -> RRReplayStart -> RRRun(direction=forward) 到预期信号 -> "
    "RRBacktrace -> RRInspect。\n"
    "- 错误输出/返回值：在错误分支、状态判断或输出之前设置精确 src/file:line 断点，"
    "RRRun(direction=forward) -> RRInspect；若返回 terminal，关闭并重新创建 replay session 后设置更早的断点。\n"
    "- 数据损坏：先在变量进入作用域且坏值可见的位置暂停，RRInspect 确认坏值，再设置 "
    "RRWatchpoint(write) 并 RRRun(direction=reverse)，命中后用 RRBacktrace/RRInspect 找到最后一次写入。\n"
)


class RrRepairToolResult(dict):
    """Structured result compatible with the CC-MINI tool interface."""

    @property
    def content(self) -> str:
        return json.dumps(self, ensure_ascii=False, default=str)

    @property
    def is_error(self) -> bool:
        return str(self.get("status", "") or "") not in _SUCCESS_STATUSES


def _jsonable(value: Any) -> Any:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return _jsonable(dataclasses.asdict(value))
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if hasattr(value, "__dict__"):
        return {
            str(key): _jsonable(item)
            for key, item in vars(value).items()
            if not str(key).startswith("_")
        }
    return value


def _clip_value(value: Any, limit: int = 12_000) -> Any:
    normalized = _jsonable(value)
    if isinstance(normalized, str) and len(normalized) > limit:
        return normalized[:limit] + f"\n...[truncated {len(normalized) - limit} chars]"
    if isinstance(normalized, list):
        return [_clip_value(item, limit=limit) for item in normalized[:100]]
    if isinstance(normalized, dict):
        return {
            key: _clip_value(item, limit=limit)
            for key, item in list(normalized.items())[:100]
        }
    return normalized


def _observed_outcome(returncode: int) -> dict[str, Any]:
    if returncode >= 0:
        return {"kind": "exit", "returncode": returncode}
    signal_number = -returncode
    try:
        signal_name = signal.Signals(signal_number).name
    except ValueError:
        signal_name = f"SIG{signal_number}"
    return {
        "kind": "signal",
        "signal": signal_name,
        "returncode": returncode,
    }


class _AsyncSessionBridge:
    """Keep one asyncio loop and replay manager alive for a repair attempt."""

    def __init__(self, manager_factory: Callable[[], Any]) -> None:
        self._manager_factory = manager_factory
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._closed = False
        self._startup_error: BaseException | None = None
        self.manager: Any = None
        self._thread = threading.Thread(
            target=self._run,
            name="blackbox-rr-replay",
            daemon=True,
        )
        self._thread.start()
        self._ready.wait(timeout=10)
        if not self._ready.is_set():
            raise RuntimeError("timed out starting rr replay event loop")
        if self._startup_error is not None:
            raise RuntimeError(f"cannot initialize rr replay manager: {self._startup_error}")

    def _run(self) -> None:
        try:
            asyncio.set_event_loop(self._loop)
            self.manager = self._manager_factory()
        except BaseException as exc:  # pragma: no cover - defensive startup guard
            self._startup_error = exc
            self._ready.set()
            self._loop.close()
            return
        self._ready.set()
        self._loop.run_forever()
        self._loop.close()

    def call(self, awaitable: Any, *, timeout: int = 90) -> Any:
        if self._closed:
            raise RuntimeError("rr replay manager is closed")
        future = asyncio.run_coroutine_threadsafe(awaitable, self._loop)
        return future.result(timeout=timeout)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.manager is not None and self._loop.is_running():
            try:
                future = asyncio.run_coroutine_threadsafe(
                    self.manager.close_all(),
                    self._loop,
                )
                future.result(timeout=15)
            except Exception:
                pass
            self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=15)


class _RrRepairTool:
    def __init__(
        self,
        *,
        toolset: "RrRepairToolset",
        name: str,
        description: str,
        input_schema: dict[str, Any],
        handler: Callable[..., RrRepairToolResult],
    ) -> None:
        self._toolset = toolset
        self.name = name
        self.description = description
        self.input_schema = input_schema
        self._handler = handler

    def is_read_only(self) -> bool:
        return False

    def to_api_schema(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
        }

    def execute(self, **kwargs: Any) -> RrRepairToolResult:
        try:
            return self._handler(**kwargs)
        except Exception as exc:
            return self._toolset._result(
                self.name,
                "failed",
                message=f"{type(exc).__name__}: {exc}",
            )


def _object_schema(
    properties: dict[str, Any],
    *,
    required: tuple[str, ...] = (),
) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "additionalProperties": False,
        "properties": properties,
    }
    if required:
        schema["required"] = list(required)
    return schema


class RrRepairToolset:
    """Own traces and replay sessions for one blackbox repair attempt."""

    def __init__(
        self,
        *,
        workspace_root: os.PathLike[str] | str,
        diagnostics_root: os.PathLike[str] | str,
        rr_executable: os.PathLike[str] | str | None = None,
        session_manager_factory: Callable[[], Any] | None = None,
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve(strict=False)
        self.diagnostics_root = Path(diagnostics_root).resolve(strict=False)
        self.repair_root = self.diagnostics_root.parent.parent
        self.rr_executable = self._resolve_rr_executable(rr_executable)
        self._session_manager_factory = session_manager_factory
        self._bridge: _AsyncSessionBridge | None = None
        self._traces: dict[str, Path] = {}
        self._trace_returncodes: dict[str, int] = {}
        self._session_trace_ids: dict[str, str] = {}
        self._sessions: set[str] = set()
        self._calls = 0
        self._closed = False
        self.tools = self._create_tools()

    @staticmethod
    def _resolve_rr_executable(
        value: os.PathLike[str] | str | None,
    ) -> Path | None:
        if value is None:
            found = shutil.which("rr")
            return Path(found).resolve(strict=False) if found else None
        raw = os.fspath(value)
        if os.sep not in raw:
            found = shutil.which(raw)
            if found:
                return Path(found).resolve(strict=False)
        return Path(raw).expanduser().resolve(strict=False)

    def _create_tools(self) -> list[_RrRepairTool]:
        session = {
            "session_id": {
                "type": "string",
                "minLength": 1,
                "description": "Session returned by RRReplayStart.",
            }
        }
        return [
            _RrRepairTool(
                toolset=self,
                name="RRRecord",
                description=(
                    "Record an executable with rr using the supplied program, args, cwd, and env. "
                    "Returns trace_id for RRReplayStart, observed_outcome, and captured stdout/stderr."
                ),
                input_schema=_object_schema(
                    {
                        "program": {
                            "type": "string",
                            "minLength": 1,
                            "description": "Executable path inside the Rust workspace.",
                        },
                        "args": {
                            "type": "array",
                            "items": {"type": "string"},
                            "maxItems": 200,
                            "default": [],
                            "description": "Argv entries for the recorded process, excluding program.",
                        },
                        "cwd": {
                            "type": "string",
                            "description": "Working directory inside this repair attempt; defaults to the Rust workspace.",
                        },
                        "env": {
                            "type": "object",
                            "additionalProperties": {"type": "string"},
                            "maxProperties": 100,
                            "default": {},
                            "description": "Environment overrides for the recorded process.",
                        },
                        "timeout_seconds": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 300,
                            "default": 30,
                            "description": "Maximum recording time in seconds.",
                        },
                    },
                    required=("program",),
                ),
                handler=self._record,
            ),
            _RrRepairTool(
                toolset=self,
                name="RRReplayStart",
                description=(
                    "Start an rr replay session for a recorded trace returned by RRRecord. "
                    "Returns session_id for every later RR tool. Omit pid/fork_pid for the main "
                    "process; use at most one when a known child process must be replayed."
                ),
                input_schema=_object_schema(
                    {
                        "trace_id": {
                            "type": "string",
                            "minLength": 1,
                            "description": "Matching trace_id returned by RRRecord.",
                        },
                        "pid": {
                            "type": "integer",
                            "minimum": 1,
                            "description": "Optional PID of a child process that called exec; mutually exclusive with fork_pid.",
                        },
                        "fork_pid": {
                            "type": "integer",
                            "minimum": 1,
                            "description": "Optional PID of a forked-without-exec child; mutually exclusive with pid.",
                        },
                    },
                    required=("trace_id",),
                ),
                handler=self._replay_start,
            ),
            _RrRepairTool(
                toolset=self,
                name="RRRun",
                description=(
                    "Continue a replay until a breakpoint, watchpoint, signal, or process end. "
                    "Use direction=forward to reach a symptom or prepared breakpoint; use "
                    "direction=reverse after confirming bad state and setting a breakpoint or "
                    "watchpoint to find its cause. status=terminal means execution ended without "
                    "an inspectable diagnostic stop: start a fresh session and set an earlier "
                    "exact breakpoint. Inspect only results with usable_for_inspection=true."
                ),
                input_schema=_object_schema(
                    {
                        **session,
                        "direction": {
                            "type": "string",
                            "enum": ["forward", "reverse"],
                            "default": "forward",
                            "description": "Execution direction: forward toward a symptom, reverse toward its cause.",
                        },
                        "timeout_seconds": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 60,
                            "default": 30,
                            "description": "Maximum continue time in seconds.",
                        },
                    },
                    required=("session_id",),
                ),
                handler=self._run,
            ),
            _RrRepairTool(
                toolset=self,
                name="RRBreakpoint",
                description=(
                    "Set a function, address, or src/file:line breakpoint in a paused replay. "
                    "A pending breakpoint is unresolved at the current replay location. After a "
                    "resolved breakpoint, call RRRun and then RRBacktrace/RRInspect."
                ),
                input_schema=_object_schema(
                    {
                        **session,
                        "location": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 500,
                            "description": "Function, exact source file:line, or *0xaddress location.",
                        },
                        "temporary": {
                            "type": "boolean",
                            "default": False,
                            "description": "Delete the breakpoint automatically after its first hit.",
                        },
                        "condition": {
                            "type": "string",
                            "maxLength": 500,
                            "description": "Optional GDB expression that must be true for the breakpoint to stop.",
                        },
                    },
                    required=("session_id", "location"),
                ),
                handler=self._breakpoint,
            ),
            _RrRepairTool(
                toolset=self,
                name="RRWatchpoint",
                description=(
                    "Set a hardware watchpoint for an expression in scope at the current paused "
                    "location. To locate data corruption, first confirm the bad "
                    "value with RRInspect, set a write watchpoint, then RRRun in reverse to stop "
                    "at the most recent modification."
                ),
                input_schema=_object_schema(
                    {
                        **session,
                        "expression": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 500,
                            "description": "In-scope variable, field, dereference, or memory expression to watch.",
                        },
                        "access_type": {
                            "type": "string",
                            "enum": ["write", "read", "access"],
                            "default": "write",
                            "description": "Stop on writes, reads, or either kind of access.",
                        },
                    },
                    required=("session_id", "expression"),
                ),
                handler=self._watchpoint,
            ),
            _RrRepairTool(
                toolset=self,
                name="RRBacktrace",
                description=(
                    "Read the call stack from the current paused replay. Use full=true for locals "
                    "in each frame, then RRInspect for focused arguments, locals, or expressions."
                ),
                input_schema=_object_schema(
                    {
                        **session,
                        "max_depth": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 30,
                            "default": 20,
                            "description": "Maximum number of stack frames to return.",
                        },
                        "full": {
                            "type": "boolean",
                            "default": False,
                            "description": "Include local variables for each returned frame.",
                        },
                    },
                    required=("session_id",),
                ),
                handler=self._backtrace,
            ),
            _RrRepairTool(
                toolset=self,
                name="RRInspect",
                description=(
                    "Inspect state in the current paused replay. Use mode=locals for current-frame "
                    "locals, mode=args for function arguments, "
                    "or mode=print with a required expression for one focused GDB evaluation."
                ),
                input_schema=_object_schema(
                    {
                        **session,
                        "mode": {
                            "type": "string",
                            "enum": ["locals", "args", "print"],
                            "description": "Inspection kind: current locals, function arguments, or one expression.",
                        },
                        "expression": {
                            "type": "string",
                            "maxLength": 500,
                            "description": "GDB expression required when mode=print; omit for locals or args.",
                        },
                    },
                    required=("session_id", "mode"),
                ),
                handler=self._inspect,
            ),
            _RrRepairTool(
                toolset=self,
                name="RRReplayClose",
                description=(
                    "Close a replay session when inspection is finished or before restarting from "
                    "the trace with earlier breakpoints. Always close finished sessions to release "
                    "rr and GDB resources."
                ),
                input_schema=_object_schema(session, required=("session_id",)),
                handler=self._replay_close,
            ),
        ]

    def _result(
        self,
        tool: str,
        status: str,
        *,
        message: str = "",
        **payload: Any,
    ) -> RrRepairToolResult:
        result = RrRepairToolResult(
            {
                "status": status,
                "tool": tool,
                **_clip_value(payload),
            }
        )
        if message:
            result["message"] = str(message)
        return result

    def _rr_unavailable(self, tool: str) -> RrRepairToolResult | None:
        path = self.rr_executable
        if path is not None and path.is_file() and os.access(path, os.X_OK):
            return None
        shown = str(path) if path is not None else "rr"
        return self._result(
            tool,
            "unavailable",
            message=f"rr executable is unavailable or not executable: {shown}",
        )

    def _record(
        self,
        *,
        program: str,
        args: list[str] | None = None,
        cwd: str = "",
        env: dict[str, str] | None = None,
        timeout_seconds: int = 30,
        **kwargs: Any,
    ) -> RrRepairToolResult:
        del kwargs
        unavailable = self._rr_unavailable("RRRecord")
        if unavailable is not None:
            return unavailable
        program_path = Path(str(program or "").strip()).expanduser()
        if not program_path.is_absolute():
            program_path = self.workspace_root / program_path
        program_path = program_path.resolve(strict=False)
        if not _is_within(program_path, self.workspace_root):
            return self._result(
                "RRRecord",
                "rejected",
                message="program must be inside the current Rust workspace",
            )
        if not program_path.is_file() or not os.access(program_path, os.X_OK):
            return self._result(
                "RRRecord",
                "rejected",
                message=f"program is missing or not executable: {program_path}",
            )
        argv = args or []
        if not isinstance(argv, list) or any(not isinstance(item, str) for item in argv):
            return self._result(
                "RRRecord",
                "rejected",
                message="args must be an array of strings",
            )
        working_directory = Path(str(cwd or "").strip() or self.workspace_root)
        if not working_directory.is_absolute():
            working_directory = self.workspace_root / working_directory
        working_directory = working_directory.resolve(strict=False)
        if not (
            _is_within(working_directory, self.workspace_root)
            or _is_within(working_directory, self.repair_root)
        ):
            return self._result(
                "RRRecord",
                "rejected",
                message="cwd must be inside the Rust workspace or this blackbox attempt",
            )
        if not working_directory.is_dir():
            return self._result(
                "RRRecord",
                "rejected",
                message=f"cwd does not exist or is not a directory: {working_directory}",
            )
        environment = env or {}
        if not isinstance(environment, dict) or any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in environment.items()
        ):
            return self._result(
                "RRRecord",
                "rejected",
                message="env must be an object containing string values",
            )

        self._calls += 1
        call_root = self.diagnostics_root / f"record-{self._calls:04d}"
        try:
            call_root.mkdir(parents=True, exist_ok=False)
        except OSError as exc:
            return self._result(
                "RRRecord",
                "failed",
                message=f"cannot create rr diagnostics directory: {type(exc).__name__}: {exc}",
            )
        trace_path = call_root / "trace"
        command = [
            str(self.rr_executable),
            "record",
            "-o",
            str(trace_path),
            "--",
            str(program_path),
            *argv,
        ]
        process_env = os.environ.copy()
        process_env.update(environment)
        process = subprocess.Popen(
            command,
            cwd=working_directory,
            env=process_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        timeout = max(1, min(int(timeout_seconds), 300))
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            stdout, stderr = process.communicate()
            return self._result(
                "RRRecord",
                "failed",
                message=f"rr recording timed out after {timeout} seconds",
                stdout=stdout,
                stderr=stderr,
            )
        trace_path = trace_path.resolve(strict=False)
        trace_valid = trace_path.is_dir() and any(trace_path.iterdir())
        if not trace_valid:
            return self._result(
                "RRRecord",
                "failed",
                message="rr did not produce a replayable trace directory",
                rr_returncode=process.returncode,
                stdout=stdout,
                stderr=stderr,
            )
        trace_id = f"trace-{len(self._traces) + 1:04d}"
        self._traces[trace_id] = trace_path
        self._trace_returncodes[trace_id] = process.returncode
        return self._result(
            "RRRecord",
            "recorded",
            trace_id=trace_id,
            trace_path=str(trace_path),
            program=str(program_path),
            args=argv,
            cwd=str(working_directory),
            target_returncode=process.returncode,
            observed_outcome=_observed_outcome(process.returncode),
            usable_for_replay=True,
            stdout=stdout,
            stderr=stderr,
        )

    def _ensure_bridge(self) -> _AsyncSessionBridge:
        if self._bridge is not None:
            return self._bridge
        unavailable = self._rr_unavailable("RRReplayStart")
        if unavailable is not None:
            raise RuntimeError(str(unavailable.get("message", "rr is unavailable")))
        factory = self._session_manager_factory
        if factory is None:
            rr_path = str(self.rr_executable)

            def factory() -> Any:
                from .session import SessionManager

                return SessionManager(rr_executable=rr_path)

        self._bridge = _AsyncSessionBridge(factory)
        return self._bridge

    def _session(self, session_id: str) -> tuple[_AsyncSessionBridge, Any]:
        value = str(session_id or "").strip()
        if value not in self._sessions:
            raise ValueError(f"session {value!r} does not belong to this repair attempt")
        bridge = self._ensure_bridge()
        return bridge, bridge.manager.get_session(value)

    def _replay_start(
        self,
        *,
        trace_id: str,
        pid: int | None = None,
        fork_pid: int | None = None,
        **kwargs: Any,
    ) -> RrRepairToolResult:
        del kwargs
        unavailable = self._rr_unavailable("RRReplayStart")
        if unavailable is not None:
            return unavailable
        trace_key = str(trace_id or "").strip()
        trace_path = self._traces.get(trace_key)
        if trace_path is None:
            return self._result(
                "RRReplayStart",
                "rejected",
                message=f"trace {trace_key!r} was not recorded in this repair attempt",
            )
        if pid is not None and fork_pid is not None:
            return self._result(
                "RRReplayStart",
                "rejected",
                message="pid and fork_pid are mutually exclusive",
            )
        bridge = self._ensure_bridge()
        replay, location = bridge.call(
            bridge.manager.create_session(
                str(trace_path),
                pid=pid,
                fork_pid=fork_pid,
            ),
            timeout=330 if fork_pid is not None else 90,
        )
        session_id = str(replay.session_id)
        self._sessions.add(session_id)
        self._session_trace_ids[session_id] = trace_key
        return self._result(
            "RRReplayStart",
            "started",
            session_id=session_id,
            trace_id=trace_key,
            location=_jsonable(location),
        )

    def _run(
        self,
        *,
        session_id: str,
        direction: str = "forward",
        timeout_seconds: int = 30,
        **kwargs: Any,
    ) -> RrRepairToolResult:
        del kwargs
        bridge, replay = self._session(session_id)
        direction = str(direction or "forward")
        if direction not in {"forward", "reverse"}:
            return self._result("RRRun", "rejected", message="direction must be forward or reverse")
        timeout = max(1, min(int(timeout_seconds), 60))
        operation = (
            replay.reverse_continue(timeout_sec=timeout)
            if direction == "reverse"
            else replay.continue_execution(timeout_sec=timeout)
        )
        stopped = bridge.call(operation, timeout=timeout + 10)
        if stopped is None:
            return self._result(
                "RRRun",
                "failed",
                direction=direction,
                usable_for_inspection=False,
                message=(
                    "rr replay produced no stop result; no runtime evidence was collected"
                ),
            )
        payload = _jsonable(stopped)
        signal_payload = payload.get("signal") if isinstance(payload, dict) else None
        reason = str(payload.get("reason", "") or "") if isinstance(payload, dict) else ""
        trace_id = self._session_trace_ids.get(str(session_id))
        target_returncode = (
            self._trace_returncodes.get(trace_id) if trace_id is not None else None
        )

        # rr stops with a synthetic SIGKILL at exit_group before reporting the
        # normal process exit. A non-negative recorded return code proves that
        # SIGKILL was not the target's terminating signal. Advance once so the
        # agent receives one stable terminal result instead of a false failure.
        if (
            direction == "forward"
            and isinstance(signal_payload, dict)
            and signal_payload.get("name") == "SIGKILL"
            and target_returncode is not None
            and target_returncode >= 0
            and isinstance(payload.get("location"), dict)
            and payload["location"].get("function") == "syscall_traced"
        ):
            follow_up = bridge.call(
                replay.continue_execution(timeout_sec=timeout),
                timeout=timeout + 10,
            )
            follow_payload = _jsonable(follow_up) if follow_up is not None else None
            follow_reason = (
                str(follow_payload.get("reason", "") or "")
                if isinstance(follow_payload, dict)
                else ""
            )
            if isinstance(follow_payload, dict) and follow_reason in _TERMINAL_REASONS:
                return self._result(
                    "RRRun",
                    "terminal",
                    direction=direction,
                    **follow_payload,
                    target_returncode=target_returncode,
                    rr_exit_transition={
                        "reason": reason,
                        "signal": signal_payload,
                        "location": payload.get("location"),
                    },
                    usable_for_inspection=False,
                    message=(
                        "rr replay reached process exit without a diagnostic breakpoint; "
                        "set an exact source breakpoint and replay again"
                    ),
                )

        if signal_payload or reason == "signal-received":
            signal_name = (
                str(signal_payload.get("name", ""))
                if isinstance(signal_payload, dict)
                else "unknown signal"
            )
            matched_target_signal = False
            if target_returncode is not None and target_returncode < 0:
                try:
                    matched_target_signal = target_returncode == -int(
                        signal.Signals[signal_name]
                    )
                except (KeyError, ValueError):
                    matched_target_signal = False
            if matched_target_signal:
                return self._result(
                    "RRRun",
                    "ok",
                    direction=direction,
                    **payload,
                    target_returncode=target_returncode,
                    matched_target_signal=True,
                    usable_for_inspection=True,
                    message=(
                        f"rr replay stopped on the target's expected {signal_name}; "
                        "collect RRBacktrace and RRInspect"
                    ),
                )
            return self._result(
                "RRRun",
                "failed",
                direction=direction,
                **payload,
                usable_for_inspection=False,
                target_returncode=target_returncode,
                message=(
                    f"rr replay stopped on unexpected {signal_name}; "
                    "the stop does not match the recorded blackbox outcome"
                ),
            )
        if reason in _TERMINAL_REASONS:
            return self._result(
                "RRRun",
                "terminal",
                direction=direction,
                **payload,
                target_returncode=target_returncode,
                usable_for_inspection=False,
                message=(
                    "rr replay reached process exit without a diagnostic breakpoint; "
                    "set an exact source breakpoint and replay again"
                ),
            )
        return self._result(
            "RRRun",
            "ok",
            direction=direction,
            **payload,
            target_returncode=target_returncode,
            usable_for_inspection=True,
        )

    def _breakpoint(
        self,
        *,
        session_id: str,
        location: str,
        temporary: bool = False,
        condition: str = "",
        **kwargs: Any,
    ) -> RrRepairToolResult:
        del kwargs
        bridge, replay = self._session(session_id)
        breakpoint = bridge.call(
            replay.set_breakpoint(
                str(location),
                temporary=bool(temporary),
                condition=str(condition or "") or None,
            )
        )
        detail = _jsonable(breakpoint)
        if not isinstance(detail, dict):
            return self._result(
                "RRBreakpoint",
                "failed",
                resolved=False,
                usable_for_inspection=False,
                message="rr did not return a breakpoint record",
            )
        number = detail.get("number") if isinstance(detail, dict) else None
        pending = (
            isinstance(detail, dict)
            and str(detail.get("address", "") or "") == "<PENDING>"
        )
        return self._result(
            "RRBreakpoint",
            "pending" if pending else "ok",
            message=(
                "breakpoint is unresolved at the current replay location; "
                "use an exact symbol or file:line, then run the replay"
                if pending
                else ""
            ),
            breakpoint_id=number,
            breakpoint=detail,
            resolved=not pending,
            usable_for_inspection=not pending,
            next_action=(
                "run once, then set an exact src/file:line breakpoint"
                if pending
                else "run to this breakpoint, then collect RRBacktrace and RRInspect"
            ),
        )

    def _watchpoint(
        self,
        *,
        session_id: str,
        expression: str,
        access_type: str = "write",
        **kwargs: Any,
    ) -> RrRepairToolResult:
        del kwargs
        bridge, replay = self._session(session_id)
        access = str(access_type or "write")
        if access not in {"write", "read", "access"}:
            return self._result("RRWatchpoint", "rejected", message="invalid access_type")
        watchpoint = bridge.call(
            replay.set_watchpoint(str(expression), access_type=access)
        )
        detail = _jsonable(watchpoint)
        if not isinstance(detail, dict):
            return self._result(
                "RRWatchpoint",
                "failed",
                usable_for_inspection=False,
                message="rr did not return a watchpoint record",
            )
        number = detail.get("number") if isinstance(detail, dict) else None
        return self._result(
            "RRWatchpoint",
            "ok",
            watchpoint_id=number,
            watchpoint=detail,
        )

    def _backtrace(
        self,
        *,
        session_id: str,
        max_depth: int = 20,
        full: bool = False,
        **kwargs: Any,
    ) -> RrRepairToolResult:
        del kwargs
        bridge, replay = self._session(session_id)
        depth = max(1, min(int(max_depth), 30))
        frames = bridge.call(replay.get_backtrace(max_depth=depth, full=bool(full)))
        return self._result("RRBacktrace", "ok", frames=_jsonable(frames))

    def _inspect(
        self,
        *,
        session_id: str,
        mode: str,
        expression: str = "",
        **kwargs: Any,
    ) -> RrRepairToolResult:
        del kwargs
        bridge, replay = self._session(session_id)
        selected = str(mode or "")
        if selected == "locals":
            variables = bridge.call(replay.get_local_variables())
            return self._result("RRInspect", "ok", mode=selected, variables=variables)
        if selected == "args":
            variables = bridge.call(replay.get_function_arguments())
            return self._result("RRInspect", "ok", mode=selected, variables=variables)
        if selected != "print":
            return self._result("RRInspect", "rejected", message="invalid inspection mode")
        value_expression = str(expression or "").strip()
        if not value_expression:
            return self._result(
                "RRInspect",
                "rejected",
                message="expression is required when mode=print",
            )
        value = bridge.call(replay.evaluate_expression(value_expression))
        return self._result(
            "RRInspect",
            "ok",
            mode=selected,
            expression=value_expression,
            value=value,
        )

    def _replay_close(
        self,
        *,
        session_id: str,
        **kwargs: Any,
    ) -> RrRepairToolResult:
        del kwargs
        value = str(session_id or "").strip()
        bridge, _ = self._session(value)
        bridge.call(bridge.manager.close_session(value))
        self._sessions.discard(value)
        self._session_trace_ids.pop(value, None)
        return self._result("RRReplayClose", "closed", session_id=value)

    def summary(self) -> dict[str, Any]:
        return {
            "rr_available": self._rr_unavailable("summary") is None,
            "record_calls": self._calls,
            "trace_count": len(self._traces),
            "active_sessions": len(self._sessions),
            "diagnostics_root": str(self.diagnostics_root),
        }

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._bridge is not None:
            self._bridge.close()
        self._sessions.clear()
        self._session_trace_ids.clear()


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def register_blackbox_rr_tools(
    agent: Any,
    **kwargs: Any,
) -> RrRepairToolset:
    """Register the bounded rr toolset on one CC-MINI repair agent."""
    register_tools = getattr(agent, "register_tools", None)
    if not callable(register_tools):
        raise TypeError("CC-MINI repair agent does not support tool registration")
    toolset = RrRepairToolset(**kwargs)
    register_tools(toolset.tools)
    return toolset
