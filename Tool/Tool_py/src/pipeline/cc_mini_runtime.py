"""Runtime adapter for optional CC-MINI fallback sessions.

The translation pipeline should not depend on CC-MINI internals directly.
This module wraps the optional agent, exposes command/debug tools, records
tool calls, and performs the final acceptance command when CC-MINI returns.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
import traceback
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from .project_discovery import (
    DEPENDENCY_INSTALL_COMMANDS,
    _cleanup_new_workspace_processes,
    _workspace_process_ids,
)
from .discovery_sandbox import (
    DiscoverySandboxUnavailable,
    build_discovery_sandbox_argv,
)
from .managed_process import run_managed_argv


_HOST_PROCESS_COMMANDS = {"killall", "pkill"}
_HOST_POWER_COMMANDS = {"halt", "poweroff", "reboot", "shutdown"}
_SERVICE_MUTATING_ACTIONS = {"disable", "enable", "kill", "mask", "restart", "start", "stop"}
_DEFAULT_NO_TOOL_MAX_RETRIES = 8
_MAX_NO_TOOL_RETRIES = 20


@dataclass
class _GuardedToolResult:
    content: str
    is_error: bool = False


def _forbidden_host_command(command: str) -> str:
    """Return the first host-wide destructive command in a shell program."""
    text = str(command or "")
    if not text.strip():
        return ""
    for segment in re.split(r"(?:&&|\|\||[;|\n])", text):
        try:
            tokens = shlex.split(segment, comments=False, posix=True)
        except ValueError:
            tokens = segment.split()
        if not tokens:
            continue
        index = 0
        while index < len(tokens) and "=" in tokens[index] and not tokens[index].startswith("-"):
            index += 1
        while index < len(tokens) and Path(tokens[index]).name.lower() in {"command", "nohup", "sudo"}:
            index += 1
            while index < len(tokens) and tokens[index].startswith("-"):
                index += 1
        if index < len(tokens) and Path(tokens[index]).name.lower() == "env":
            index += 1
            while index < len(tokens) and (tokens[index].startswith("-") or "=" in tokens[index]):
                index += 1
        if index >= len(tokens):
            continue
        token = Path(str(tokens[index])).name.lower()
        if token in _HOST_PROCESS_COMMANDS | _HOST_POWER_COMMANDS:
            return token
        if token == "fuser":
            following = [str(value) for value in tokens[index + 1 :]]
            if any(value == "-k" or (value.startswith("-") and "k" in value[1:]) for value in following):
                return "fuser -k"
        if token in {"service", "systemctl"}:
            following = [Path(str(value)).name.lower() for value in tokens[index + 1 : index + 4]]
            action = next((value for value in following if value in _SERVICE_MUTATING_ACTIONS), "")
            if action:
                return f"{token} {action}"
        if token in {"bash", "sh"} and index + 2 < len(tokens) and tokens[index + 1] == "-c":
            nested = _forbidden_host_command(tokens[index + 2])
            if nested:
                return nested
    return ""


class _HostCommandGuardTool:
    """Delegate Bash while rejecting commands that mutate shared host state."""

    def __init__(self, delegate: Any, workspace_root: str, *, command_timeout: int = 300):
        self._delegate = delegate
        self._workspace = Path(workspace_root).resolve(strict=False)
        self._command_timeout = max(1, int(command_timeout or 300))
        self.name = str(getattr(delegate, "name", "") or "Bash")
        self.description = (
            str(getattr(delegate, "description", "") or "")
            + " Host-wide process killing, service mutation, and power commands are forbidden. "
            "Commands run in an isolated process group and are terminated at their deadline."
        )
        self.input_schema = getattr(delegate, "input_schema", {})

    def is_read_only(self) -> bool:
        method = getattr(self._delegate, "is_read_only", None)
        return bool(method()) if callable(method) else False

    def to_api_schema(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
        }

    def execute(self, **kwargs):
        command = str(kwargs.get("command", "") or kwargs.get("script_code", "") or "")
        forbidden = _forbidden_host_command(command)
        if forbidden:
            return _GuardedToolResult(
                content=(
                    "[TOOL_CALL_ERROR] command may mutate shared host state and was blocked: "
                    + forbidden
                ),
                is_error=True,
            )
        try:
            timeout = max(
                1,
                min(
                    600,
                    int(kwargs.get("timeout", kwargs.get("timeout_seconds", self._command_timeout))),
                ),
            )
        except (TypeError, ValueError):
            timeout = self._command_timeout
        baseline = _workspace_process_ids(self._workspace)
        try:
            result = run_managed_argv(
                ["bash", "-lc", command],
                cwd=self._workspace,
                env=os.environ.copy(),
                timeout_seconds=timeout,
            )
            content = ((result.stdout or "") + (result.stderr or "")).rstrip()
            if result.returncode != 0:
                content = (content + f"\n[exit code {result.returncode}]").strip()
            response = _GuardedToolResult(
                content=content or "(no output)",
                is_error=result.returncode != 0,
            )
            if result.had_background_processes:
                response = _GuardedToolResult(
                    content=(
                        str(response.content).rstrip()
                        + "\n[TOOL_CALL_ERROR] command leaked workspace processes; pipeline cleaned the process group"
                    ).strip(),
                    is_error=True,
                )
        except (OSError, ValueError) as exc:
            response = _GuardedToolResult(
                content=f"[TOOL_CALL_ERROR] {type(exc).__name__}: {exc}",
                is_error=True,
            )
        finally:
            leaked = _cleanup_new_workspace_processes(self._workspace, baseline)
        if leaked:
            prior_content = str(getattr(response, "content", "") or "")
            detail = (
                "[TOOL_CALL_ERROR] command leaked workspace processes; "
                f"pipeline cleaned PIDs: {leaked}"
            )
            return _GuardedToolResult(
                content=(prior_content.rstrip() + "\n" + detail).strip(),
                is_error=True,
            )
        return response


class _WorkspacePathGuardTool:
    """Delegate a file tool only when its path stays inside one workspace."""

    _PATH_KEYS = {
        "Read": ("file_path",),
        "Write": ("file_path",),
        "Edit": ("file_path",),
        "Glob": ("path",),
        "Grep": ("path",),
    }

    def __init__(self, delegate: Any, workspace_root: str):
        self._delegate = delegate
        self._workspace = Path(workspace_root).resolve(strict=False)
        self.name = str(getattr(delegate, "name", "") or "")
        self.description = (
            str(getattr(delegate, "description", "") or "")
            + " Paths are restricted to the current planning workspace."
        )
        self.input_schema = getattr(delegate, "input_schema", {})

    def is_read_only(self) -> bool:
        method = getattr(self._delegate, "is_read_only", None)
        return bool(method()) if callable(method) else False

    def to_api_schema(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
        }

    def execute(self, **kwargs):
        for key in self._PATH_KEYS.get(self.name, ()):
            raw_path = kwargs.get(key, ".")
            if not isinstance(raw_path, str) or not raw_path.strip():
                raw_path = "."
            candidate = Path(raw_path)
            if not candidate.is_absolute():
                candidate = self._workspace / candidate
            try:
                candidate.resolve(strict=False).relative_to(self._workspace)
            except ValueError:
                return _GuardedToolResult(
                    content=(
                        f"[TOOL_CALL_ERROR] {self.name} path escapes the planning workspace: "
                        f"{raw_path}"
                    ),
                    is_error=True,
                )
        return self._delegate.execute(**kwargs)


class _ManagedHarnessTool:
    """Run one argv-based harness with an explicit lifecycle deadline."""

    name = "RunManagedHarness"
    description = (
        "Run an argv-based test harness inside the current workspace. The harness may "
        "start services itself, but must use its own managed_process.py context manager; "
        "the runner kills the complete process group on timeout."
    )
    input_schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "argv": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
            },
            "cwd": {"type": "string"},
            "env": {
                "type": "object",
                "additionalProperties": {"type": "string"},
            },
            "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 600},
        },
        "required": ["argv"],
    }

    def __init__(self, toolset: "CcMiniCommandToolset") -> None:
        self._toolset = toolset

    def is_read_only(self) -> bool:
        return False

    def to_api_schema(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
        }

    def execute(
        self,
        *,
        argv: List[str],
        cwd: str = ".",
        env: Optional[Dict[str, str]] = None,
        timeout_seconds: int = 300,
    ) -> _GuardedToolResult:
        result = self._toolset.run_command_argv(
            argv,
            cwd=cwd,
            env=env,
            timeout=timeout_seconds,
        )
        return _GuardedToolResult(
            content=json.dumps(result, ensure_ascii=False),
            is_error=int(result.get("returncode", 1)) != 0,
        )


class _ManagedRustDebugScriptTool:
    """Expose the project-owned Rust debug runner with managed lifecycle."""

    name = "run_rust_debug_script"
    description = (
        "Write and run a focused Rust debug script in the current workspace. "
        "The pipeline owns timeout, process-group cleanup, and resource limits."
    )
    input_schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "script_code": {"type": "string"},
            "relative_crate_path": {"type": "string"},
            "timeout": {"type": "integer", "minimum": 1, "maximum": 600},
        },
        "required": ["script_code"],
    }

    def __init__(self, toolset: "CcMiniCommandToolset") -> None:
        self._toolset = toolset

    def is_read_only(self) -> bool:
        return False

    def to_api_schema(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
        }

    def execute(self, **kwargs: Any) -> _GuardedToolResult:
        result = self._toolset.run_rust_debug_script(
            str(kwargs.get("script_code", "") or ""),
            relative_crate_path=str(kwargs.get("relative_crate_path", ".") or "."),
            timeout=kwargs.get("timeout"),
        )
        return _GuardedToolResult(
            content=json.dumps(result, ensure_ascii=False),
            is_error=int(result.get("returncode", 1)) != 0,
        )


class _DiscoveryBashSandboxTool:
    """Run discovery shell commands with only the copied project writable/visible."""

    def __init__(
        self,
        delegate: Any,
        workspace_root: str,
        *,
        command_timeout: int,
        allow_dependency_install: bool,
    ):
        self._delegate = delegate
        self._workspace = Path(workspace_root).resolve(strict=False)
        self._command_timeout = max(1, int(command_timeout or 300))
        self._allow_dependency_install = bool(allow_dependency_install)
        self.name = str(getattr(delegate, "name", "") or "Bash")
        self.description = (
            str(getattr(delegate, "description", "") or "")
            + " Commands run in an isolated filesystem containing the copied C project and read-only system toolchain."
        )
        self.input_schema = getattr(delegate, "input_schema", {})

    def is_read_only(self) -> bool:
        return False

    def to_api_schema(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
        }

    def execute(self, **kwargs):
        command = str(kwargs.get("command", "") or kwargs.get("script_code", "") or "")
        if not command.strip():
            return _GuardedToolResult(
                content="[TOOL_CALL_ERROR] discovery command is empty",
                is_error=True,
            )
        forbidden = _forbidden_host_command(command)
        if forbidden:
            return _GuardedToolResult(
                content=(
                    "[TOOL_CALL_ERROR] command may mutate shared host state and was blocked: "
                    + forbidden
                ),
                is_error=True,
            )

        dependency_argv = self._dependency_install_argv(command)
        if dependency_argv is not None:
            if not self._allow_dependency_install:
                return _GuardedToolResult(
                    content="[TOOL_CALL_ERROR] dependency installation is disabled for this discovery stage",
                    is_error=True,
                )
            return self._run_process(dependency_argv, timeout=kwargs.get("timeout"))

        try:
            argv = build_discovery_sandbox_argv(
                self._workspace,
                cwd=self._workspace,
                argv=["/usr/bin/bash", "-lc", command],
            )
        except (DiscoverySandboxUnavailable, OSError, ValueError) as exc:
            return _GuardedToolResult(
                content=f"[TOOL_CALL_ERROR] cannot prepare discovery sandbox: {exc}",
                is_error=True,
            )
        return self._run_process(argv, timeout=kwargs.get("timeout"))

    def _dependency_install_argv(self, command: str) -> list[str] | None:
        """Recognize one direct package-manager argv without evaluating shell syntax."""
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        try:
            tokens = list(lexer)
        except ValueError:
            return None
        if not tokens or any(token in {"&", "&&", "|", "||", ";", "<", ">", "(", ")"} for token in tokens):
            return None
        index = 0
        while index < len(tokens) and "=" in tokens[index] and not tokens[index].startswith("-"):
            key, _, _value = tokens[index].partition("=")
            if not key.isidentifier():
                break
            index += 1
        if index < len(tokens) and Path(tokens[index]).name == "sudo":
            index += 1
            while index < len(tokens) and tokens[index].startswith("-"):
                index += 1
        if index >= len(tokens):
            return None
        executable = Path(tokens[index]).name.lower()
        if executable not in DEPENDENCY_INSTALL_COMMANDS:
            return None
        return [tokens[index], *tokens[index + 1 :]]

    def _run_process(self, argv: list[str], *, timeout: Any = None) -> _GuardedToolResult:
        try:
            effective_timeout = max(1, int(timeout or self._command_timeout))
        except (TypeError, ValueError):
            effective_timeout = self._command_timeout
        baseline = _workspace_process_ids(self._workspace)
        try:
            result = run_managed_argv(
                argv,
                cwd=str(self._workspace),
                env=os.environ.copy(),
                timeout_seconds=effective_timeout,
            )
            if result.timed_out:
                return _GuardedToolResult(
                    content=(result.stdout or "") + (result.stderr or ""),
                    is_error=True,
                )
            content = ((result.stdout or "") + (result.stderr or "")).rstrip()
            if result.returncode != 0:
                content = (content + f"\n[exit code {result.returncode}]").strip()
            if result.had_background_processes:
                content = (
                    content
                    + "\n[TOOL_CALL_ERROR] command leaked workspace processes; pipeline cleaned the process group"
                ).strip()
            return _GuardedToolResult(
                content=content or "(no output)",
                is_error=result.returncode != 0 or result.had_background_processes,
            )
        except OSError as exc:
            return _GuardedToolResult(
                content=f"[TOOL_CALL_ERROR] {type(exc).__name__}: {exc}",
                is_error=True,
            )
        finally:
            _cleanup_new_workspace_processes(self._workspace, baseline)


class CcMiniCommandToolset:
    """Small command/debug toolset exposed to CC-MINI fallback sessions."""

    def __init__(self, workspace_root: str, command_timeout: int = 300):
        self.workspace_root = os.path.abspath(workspace_root)
        self.command_timeout = max(1, int(command_timeout or 300))
        self.debug_script_dependency_overrides: Dict[str, str] = {}

    @staticmethod
    def _strip_markdown_code_fence(raw: str) -> str:
        text = str(raw or "").strip()
        if not text.startswith("```"):
            return text
        lines = text.splitlines()
        if len(lines) >= 2 and lines[-1].strip().startswith("```"):
            return "\n".join(lines[1:-1]).strip()
        return text

    def run_command(self, command: str) -> Dict[str, Any]:
        forbidden = _forbidden_host_command(command)
        if forbidden:
            return {
                "returncode": 126,
                "stdout": "",
                "stderr": "command may mutate shared host state and was blocked: " + forbidden,
            }
        baseline = _workspace_process_ids(Path(self.workspace_root))
        try:
            env = os.environ.copy()
            shared_target_dir = os.path.join(self.workspace_root, "tmp", "cargo_target_shared")
            os.makedirs(shared_target_dir, exist_ok=True)
            env["CARGO_TARGET_DIR"] = shared_target_dir

            proc = run_managed_argv(
                ["bash", "-lc", command],
                cwd=self.workspace_root,
                env=env,
                timeout_seconds=self.command_timeout,
            )
            result = {
                "returncode": int(proc.returncode),
                "stdout": proc.stdout or "",
                "stderr": proc.stderr or "",
            }
            if proc.had_background_processes:
                result["returncode"] = 126
                result["stderr"] = (
                    str(result["stderr"]).rstrip()
                    + "\ncommand leaked workspace processes; pipeline cleaned the process group"
                ).strip()
        except subprocess.TimeoutExpired as exc:
            result = {
                "returncode": 124,
                "stdout": (exc.stdout or "") if hasattr(exc, "stdout") else "",
                "stderr": f"command timeout after {self.command_timeout}s",
            }
        except Exception as exc:
            result = {
                "returncode": 1,
                "stdout": "",
                "stderr": str(exc),
            }
        leaked = _cleanup_new_workspace_processes(
            Path(self.workspace_root),
            baseline,
        )
        if leaked:
            result["returncode"] = 126
            result["stderr"] = (
                str(result.get("stderr", "") or "").rstrip()
                + "\ncommand leaked workspace processes; pipeline cleaned PIDs: "
                + str(leaked)
            ).strip()
        return result

    def run_command_argv(
        self,
        argv: List[str],
        *,
        cwd: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
        timeout: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Run a non-shell argv under the same lifecycle policy as run_command."""
        if not argv:
            return {"returncode": 1, "stdout": "", "stderr": "argv is empty"}
        raw_cwd = Path(cwd or ".")
        command_cwd = str(
            (raw_cwd if raw_cwd.is_absolute() else Path(self.workspace_root) / raw_cwd)
            .resolve(strict=False)
        )
        try:
            Path(command_cwd).resolve(strict=False).relative_to(
                Path(self.workspace_root).resolve(strict=False)
            )
        except ValueError:
            return {"returncode": 126, "stdout": "", "stderr": "cwd escapes workspace"}
        baseline = _workspace_process_ids(Path(self.workspace_root))
        try:
            proc = run_managed_argv(
                [str(value) for value in argv],
                cwd=command_cwd,
                env=env or os.environ.copy(),
                timeout_seconds=int(timeout or self.command_timeout),
            )
            result = {
                "returncode": int(proc.returncode),
                "stdout": proc.stdout or "",
                "stderr": proc.stderr or "",
            }
            if proc.had_background_processes:
                result["returncode"] = 126
                result["stderr"] = (
                    str(result["stderr"]).rstrip()
                    + "\ncommand leaked workspace processes; pipeline cleaned the process group"
                ).strip()
        except Exception as exc:
            result = {"returncode": 1, "stdout": "", "stderr": str(exc)}
        leaked = _cleanup_new_workspace_processes(Path(self.workspace_root), baseline)
        if leaked:
            result["returncode"] = 126
            result["stderr"] = (
                str(result.get("stderr", "") or "").rstrip()
                + "\ncommand leaked workspace processes; pipeline cleaned PIDs: "
                + str(leaked)
            ).strip()
        return result

    def run_rust_debug_script(
        self,
        script_code: str,
        relative_crate_path: str = ".",
        timeout: Optional[int] = None,
    ) -> Dict[str, Any]:
        body = self._strip_markdown_code_fence(script_code)
        if not body:
            return {
                "returncode": 1,
                "stdout": "",
                "stderr": "script_code is empty",
            }

        crate_path = Path(str(relative_crate_path or ".").strip() or ".")
        if not crate_path.is_absolute():
            crate_path = Path(self.workspace_root) / crate_path
        crate_path = crate_path.resolve(strict=False)
        dep_lines = [
            f"//! verify_project = {{ path = {json.dumps(str(crate_path))} }}",
        ]
        for dep_name in sorted((self.debug_script_dependency_overrides or {}).keys()):
            dep_key = str(dep_name or "").strip()
            if not dep_key or dep_key == "verify_project":
                continue
            dep_val = str((self.debug_script_dependency_overrides or {}).get(dep_key, "")).strip()
            if not dep_val:
                continue
            dep_lines.append(f"//! {dep_key} = {dep_val}")

        header = "\n".join(
            [
                "#!/usr/bin/env rust-script",
                "//! ```cargo",
                "//! [dependencies]",
                *dep_lines,
                "//! ```",
                "",
            ]
        )
        full_script = header + body.strip() + "\n"

        script_dir = tempfile.mkdtemp(prefix=".cc-mini-debug-", dir=self.workspace_root)
        script_path = os.path.join(script_dir, "debug.rs")
        try:
            with open(script_path, "w", encoding="utf-8") as f:
                f.write(full_script)

            effective_timeout = int(timeout or self.command_timeout)
            commands = [
                ["rust-script", script_path],
                ["cargo", "script", script_path],
            ]

            last_error = ""
            baseline = _workspace_process_ids(Path(self.workspace_root))
            for idx, cmd in enumerate(commands):
                try:
                    result = run_managed_argv(
                        cmd,
                        cwd=self.workspace_root,
                        env=os.environ.copy(),
                        timeout_seconds=effective_timeout,
                    )
                except FileNotFoundError:
                    last_error = f"command not found: {cmd[0]}"
                    continue
                except OSError as exc:
                    last_error = f"{type(exc).__name__}: {exc}"
                    continue

                leaked = _cleanup_new_workspace_processes(Path(self.workspace_root), baseline)
                returncode = int(result.returncode)
                stderr = result.stderr or ""
                if result.timed_out:
                    return {
                        "script_path": "<temporary>/debug.rs",
                        "runner": " ".join(cmd[:2]),
                        "returncode": 124,
                        "stdout": result.stdout or "",
                        "stderr": (stderr.rstrip() + f"\ndebug script timeout after {effective_timeout}s").strip(),
                        "timeout": effective_timeout,
                        "fallback_used": idx > 0,
                        "background_processes_cleaned": leaked,
                    }
                if result.had_background_processes or leaked:
                    returncode = 126
                    stderr = (
                        stderr.rstrip()
                        + "\ndebug script leaked workspace processes; pipeline cleaned the process group"
                    ).strip()

                return {
                    "script_path": "<temporary>/debug.rs",
                    "runner": " ".join(cmd[:2]),
                    "returncode": returncode,
                    "stdout": result.stdout or "",
                    "stderr": stderr,
                    "timeout": effective_timeout,
                    "fallback_used": idx > 0,
                    "background_processes_cleaned": leaked,
                }

            return {
                "script_path": "<temporary>/debug.rs",
                "runner": "",
                "returncode": 1,
                "stdout": "",
                "stderr": "rust-script unavailable; please install rust-script" + (f"; last_error={last_error}" if last_error else ""),
                "timeout": effective_timeout,
                "fallback_used": False,
            }
        finally:
            shutil.rmtree(script_dir, ignore_errors=True)


@contextmanager
def _pushd(path: str):
    prev = os.getcwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(prev)


class CcMiniRuntimeAgentAdapter:
    """Adapter around the optional CC-MINI Agent dependency.

    The project must keep running when CC-MINI is unavailable, but when fallback
    is enabled this adapter normalizes tool registration, run logs, and return
    values so the main pipeline does not depend on CC-MINI internals directly.
    """

    def __init__(
        self,
        cc_mini_cls,
        workspace_root: str,
        cc_mini_options: Optional[Dict[str, Any]] = None,
        command_timeout: int = 300,
        run_log_path: str = "",
        max_call_attempts: int = 2,
        no_tool_max_retries: int = _DEFAULT_NO_TOOL_MAX_RETRIES,
    ):
        self.workspace_root = os.path.abspath(workspace_root)
        self.run_log_path = str(run_log_path or "").strip()
        self.cc_mini_max_call_attempts = max(1, int(max_call_attempts or 2))
        try:
            configured_no_tool_retries = int(no_tool_max_retries)
        except (TypeError, ValueError):
            configured_no_tool_retries = _DEFAULT_NO_TOOL_MAX_RETRIES
        self.cc_mini_no_tool_max_retries = max(
            0,
            min(_MAX_NO_TOOL_RETRIES, configured_no_tool_retries),
        )
        self._agent_tool_calls: List[Dict[str, Any]] = []
        self._pending_reasoning_log: str = ""

        def _on_reasoning(reasoning: str) -> None:
            self._pending_reasoning_log = str(reasoning or "")

        def _append_pending_reasoning_log() -> None:
            if not self._pending_reasoning_log:
                return
            reasoning_text = self._pending_reasoning_log
            self._pending_reasoning_log = ""
            token_len = self._estimate_token_count(reasoning_text)
            self._append_run_log(
                "[CC-MINI REASONING] "
                + f"len={token_len} reasoning= "
                + self._safe_json(reasoning_text, max_chars=4000)
            )

        def _on_tool_call(tool_name: str, tool_input: dict) -> None:
            tool_name_text = str(tool_name or "")
            tool_input_dict = dict(tool_input or {})
            self._agent_tool_calls.append(
                {
                    "name": tool_name_text,
                    "args": tool_input_dict,
                }
            )
            _append_pending_reasoning_log()
            self._append_run_log(
                "[CC-MINI TOOL CALL] "
                + tool_name_text
                + " input="
                + self._safe_json(self._summarize_tool_input(tool_input_dict), max_chars=3000)
            )
            if tool_name_text == "Bash" and "script_code" in tool_input_dict:
                self._append_run_log("[CC-MINI TOOL HINT] model used Bash to run embedded script; consider run_rust_debug_script")

        def _on_tool_result(tool_name: str, tool_input: dict, result: object) -> None:
            tool_name_text = str(tool_name or "")
            tool_input_dict = dict(tool_input or {})
            result_payload = self._tool_result_payload(result)
            for item in reversed(self._agent_tool_calls):
                if item.get("name") == tool_name_text and item.get("args") == tool_input_dict:
                    item["result"] = result_payload
                    self._append_run_log(
                        "[CC-MINI TOOL RESULT] "
                        + tool_name_text
                        + " output="
                        + self._safe_json(result_payload, max_chars=8000)
                    )
                    return
            self._agent_tool_calls.append(
                {
                    "name": tool_name_text,
                    "args": tool_input_dict,
                    "result": result_payload,
                }
            )
            self._append_run_log(
                "[CC-MINI TOOL RESULT] "
                + tool_name_text
                + " output="
                + self._safe_json(result_payload, max_chars=8000)
            )

        kwargs = dict(cc_mini_options or {})
        kwargs.setdefault("on_tool_call", _on_tool_call)
        kwargs.setdefault("on_tool_result", _on_tool_result)
        kwargs.setdefault("on_reasoning", _on_reasoning)
        with _pushd(self.workspace_root):
            self._agent = cc_mini_cls(**kwargs)
        engine = getattr(self._agent, "engine", None)
        set_no_tool_retries = getattr(engine, "set_no_tool_max_retries", None)
        if callable(set_no_tool_retries):
            set_no_tool_retries(self.cc_mini_no_tool_max_retries)
        elif engine is not None and hasattr(engine, "_no_tool_max_retries"):
            # Compatibility with an older local Engine that has the field but
            # not the setter yet.
            engine._no_tool_max_retries = self.cc_mini_no_tool_max_retries
        self.toolset = CcMiniCommandToolset(self.workspace_root, command_timeout=command_timeout)
        self.tools: Dict[str, Any] = {}
        self.tools[_ManagedHarnessTool.name] = _ManagedHarnessTool(self.toolset)

        try:
            engine = getattr(self._agent, "engine", None)
            engine_tools = list(getattr(engine, "tools", []) or getattr(engine, "_tools", {}).values() if engine else [])
            guarded_engine_tools = []
            for t in engine_tools:
                t_name = getattr(t, "name", "")
                if t_name == "Bash":
                    t = _HostCommandGuardTool(
                        t,
                        self.workspace_root,
                        command_timeout=command_timeout,
                    )
                if t_name:
                    self.tools[t_name] = t
                    guarded_engine_tools.append(t)
            engine_tools = guarded_engine_tools
            engine_tools.append(self.tools[_ManagedHarnessTool.name])
            if engine is not None and hasattr(engine, "set_tools"):
                engine.set_tools(engine_tools)
            
            # Always use the project-owned wrapper. The optional native tool can
            # use subprocess.run directly and bypass process-group cleanup.
            engine_tools = [
                tool
                for tool in engine_tools
                if str(getattr(tool, "name", "") or "") != "run_rust_debug_script"
            ]
            debug_tool = _ManagedRustDebugScriptTool(self.toolset)
            self.tools[debug_tool.name] = debug_tool
            engine_tools.append(debug_tool)
            if hasattr(engine, "set_tools"):
                engine.set_tools(engine_tools)
        except Exception:
            pass

    def register_tools(self, tools: List[Any]) -> None:
        for tool in tools or []:
            name = getattr(tool, "name", getattr(tool, "__name__", ""))
            if name:
                if name == "run_rust_debug_script":
                    tool = _ManagedRustDebugScriptTool(self.toolset)
                if name == "Bash" and not isinstance(tool, _HostCommandGuardTool):
                    tool = _HostCommandGuardTool(
                        tool,
                        self.workspace_root,
                        command_timeout=self.toolset.command_timeout,
                    )
                self.tools[name] = tool
        
        try:
            engine = getattr(self._agent, "engine", None)
            if hasattr(engine, "set_tools"):
                engine.set_tools(list(self.tools.values()))
        except Exception:
            pass

    def restrict_to_workspace_for_planning(self, workspace_root: str | None = None) -> None:
        """Expose only path-guarded file tools during acceptance-plan generation.

        Translation repair sessions remain unrestricted. This mode is applied only
        to the disposable blackbox planning agent. The plan validator is a
        pipeline-owned tool and is retained alongside the path-guarded file tools;
        it can execute only the original-C replay and static validation that it
        was constructed to perform.
        """
        root = os.path.abspath(workspace_root or self.workspace_root)
        allowed_names = {
            "Read",
            "Glob",
            "Grep",
            "Write",
            "Edit",
            "finish",
            "ValidateBlackboxPlan",
        }
        guarded_tools = []
        for name, tool in self.tools.items():
            if name not in allowed_names:
                continue
            if name in _WorkspacePathGuardTool._PATH_KEYS:
                guarded_tools.append(_WorkspacePathGuardTool(tool, root))
            else:
                guarded_tools.append(tool)
        self.tools = {
            str(getattr(tool, "name", "") or ""): tool
            for tool in guarded_tools
            if str(getattr(tool, "name", "") or "")
        }
        engine = getattr(self._agent, "engine", None)
        if engine is not None and hasattr(engine, "set_tools"):
            engine.set_tools(guarded_tools)

    def restrict_to_workspace_for_discovery(
        self,
        workspace_root: str | None = None,
        *,
        allow_dependency_install: bool = False,
    ) -> None:
        """Keep discovery file and shell tools inside the disposable C copy."""
        root = os.path.abspath(workspace_root or self.workspace_root)
        allowed_names = {
            "Read",
            "Glob",
            "Grep",
            "Write",
            "Edit",
            "Bash",
            "SubmitTranslationContext",
            "ValidateTranslationContext",
            "SubmitProjectDiscovery",
            "ValidateProjectDiscovery",
            "finish",
        }
        guarded_tools = []
        for name, tool in self.tools.items():
            if name not in allowed_names:
                continue
            if name in _WorkspacePathGuardTool._PATH_KEYS:
                if not isinstance(tool, _WorkspacePathGuardTool):
                    tool = _WorkspacePathGuardTool(tool, root)
            elif name == "Bash":
                if isinstance(tool, _DiscoveryBashSandboxTool):
                    tool._allow_dependency_install = bool(allow_dependency_install)
                else:
                    tool = _DiscoveryBashSandboxTool(
                        tool,
                        root,
                        command_timeout=self.toolset.command_timeout,
                        allow_dependency_install=allow_dependency_install,
                    )
            guarded_tools.append(tool)
        self.tools = {
            str(getattr(tool, "name", "") or ""): tool
            for tool in guarded_tools
            if str(getattr(tool, "name", "") or "")
        }
        engine = getattr(self._agent, "engine", None)
        if engine is not None and hasattr(engine, "set_tools"):
            engine.set_tools(guarded_tools)

    @staticmethod
    def _safe_json(data: Any, max_chars: int = 4000) -> str:
        try:
            text = json.dumps(data, ensure_ascii=False, default=str)
        except Exception:
            text = str(data)
        if len(text) <= max_chars:
            return text
        return text[: max_chars - 14] + "...(truncated)"

    @staticmethod
    def _tool_result_payload(result: Any) -> Any:
        """Expose ToolResult content in logs and returned call records."""
        if isinstance(result, (Mapping, list, tuple, str, int, float, bool)) or result is None:
            return result
        content = getattr(result, "content", None)
        if content is None:
            return result
        if isinstance(content, str):
            try:
                return json.loads(content)
            except json.JSONDecodeError:
                pass
        return {
            "content": content,
            "is_error": bool(getattr(result, "is_error", False)),
        }

    @classmethod
    def _summarize_tool_input(cls, tool_input: Dict[str, Any]) -> Dict[str, Any]:
        summarized: Dict[str, Any] = {}
        for key, value in (tool_input or {}).items():
            serialized = value if isinstance(value, str) else cls._safe_json(value, max_chars=100_000)
            if len(serialized) <= 2000:
                summarized[key] = value
                continue
            summarized[key] = {
                "value_type": type(value).__name__,
                "chars": len(serialized),
                "preview": serialized[:500] + "...(truncated)",
            }
        return summarized

    @staticmethod
    def _response_text(response: Any) -> str:
        if response is None:
            return ""
        if isinstance(response, str):
            return response
        try:
            return json.dumps(response, ensure_ascii=False, default=str)
        except Exception:
            return str(response)

    @staticmethod
    def _estimate_token_count(text: str) -> int:
        raw = str(text or "")
        if not raw:
            return 0
        cjk_count = sum(1 for ch in raw if "\u4e00" <= ch <= "\u9fff")
        non_cjk_count = len(raw) - cjk_count
        return cjk_count + max(1, (non_cjk_count + 3) // 4)

    def _append_run_log(self, message: str) -> None:
        if not self.run_log_path:
            return
        try:
            os.makedirs(os.path.dirname(self.run_log_path), exist_ok=True)
            with open(self.run_log_path, "a", encoding="utf-8") as f:
                f.write(message.rstrip("\n") + "\n")
        except Exception:
            return

    def run_task(
        self,
        task_description: str,
        acceptance_criteria: Optional[List[str]] = None,
        extra_notes: str = "",
    ) -> Dict[str, Any]:
        self._agent_tool_calls = []
        prompt_parts = [
            (
                str(task_description or "").strip()
            )
        ]
        if acceptance_criteria:
            prompt_parts.append("\n验收标准:\n" + "\n".join(f"- {c}" for c in acceptance_criteria if c))
        if extra_notes:
            prompt_parts.append("\n附加策略:\n" + str(extra_notes))
        prompt = "\n\n".join(part for part in prompt_parts if part)

        final_response = ""
        error_text = ""
        max_call_attempts = max(1, int(getattr(self, "cc_mini_max_call_attempts", 2)))
        for call_attempt in range(1, max_call_attempts + 1):
            self._append_run_log(
                f"[CC-MINI CALL START] attempt={call_attempt}/{max_call_attempts} prompt_chars={len(prompt)}"
            )
            try:
                with _pushd(self.workspace_root):
                    final_response = self._response_text(self._agent.call(prompt))
                error_text = ""
                self._append_run_log(
                    f"[CC-MINI CALL OK] attempt={call_attempt}/{max_call_attempts} response_chars={len(final_response or '')}"
                )
                break
            except Exception as exc:
                error_text = str(exc)
                frames = traceback.extract_tb(exc.__traceback__)
                origin = frames[-1].name if frames else "unknown"
                agent_name = type(self._agent).__name__
                traceback_text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
                self._append_run_log(
                    "[CC-MINI CALL ERROR] attempt="
                    + f"{call_attempt}/{max_call_attempts} type={type(exc).__name__} "
                    + f"origin={agent_name}.{origin} err="
                    + self._safe_json(error_text, max_chars=1200)
                    + " traceback="
                    + self._safe_json(traceback_text, max_chars=3000)
                )
                if call_attempt < max_call_attempts:
                    time.sleep(1)

        compile_cmd = ""
        if acceptance_criteria:
            for criterion in acceptance_criteria:
                m = re.search(r"`([^`]+)`", str(criterion or ""))
                if m:
                    cmd = m.group(1).strip()
                    if cmd:
                        compile_cmd = cmd
                        break

        tool_calls: List[Dict[str, Any]] = list(self._agent_tool_calls)
        success = False
        should_run_acceptance = not bool(error_text)
        if compile_cmd and should_run_acceptance:
            cmd_result = self.toolset.run_command(compile_cmd)
            self._append_run_log(
                "[CC-MINI TOOL CALL] run_command input="
                + self._safe_json({"command": compile_cmd}, max_chars=3000)
                + " source=adapter_acceptance_check"
            )
            self._append_run_log(
                "[CC-MINI TOOL RESULT] run_command output="
                + self._safe_json(cmd_result, max_chars=8000)
                + " source=adapter_acceptance_check"
            )
            tool_calls.append(
                {
                    "name": "run_command",
                    "args": {"command": compile_cmd},
                    "result": cmd_result,
                    "source": "adapter_acceptance_check",
                }
            )
            success = int((cmd_result or {}).get("returncode", 1)) == 0
        elif compile_cmd and not should_run_acceptance:
            self._append_run_log(
                "[CC-MINI ACCEPTANCE SKIPPED] reason=agent_call_failed command="
                + self._safe_json(compile_cmd, max_chars=1200)
            )

        if error_text:
            success = False

        return {
            "success": bool(success),
            "iterations": 1,
            "error": error_text,
            "final_response": final_response,
            "tool_calls": tool_calls,
            "cc_mini_tool_call_count": len(self._agent_tool_calls),
        }

    def close(self) -> None:
        close = getattr(getattr(self, "_agent", None), "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass
