"""Process-group based lifecycle management for agent-owned subprocesses."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from typing import Callable, Mapping, Sequence


DEFAULT_PROCESS_MEMORY_LIMIT_MB = 2048


@dataclass(frozen=True)
class ManagedCommandResult:
    returncode: int
    stdout: str
    stderr: str
    elapsed_seconds: float
    timed_out: bool = False
    had_background_processes: bool = False
    background_process_ids: tuple[int, ...] = ()


class ManagedProcess:
    """Own one process group and terminate it deterministically on exit.

    The caller supplies an argv rather than a shell command. Descendants that do
    not create a new session remain in the same process group and are cleaned
    together. Long-running services default to file descriptors instead of
    pipes, so an unread stdout stream cannot deadlock the parent process.
    """

    def __init__(
        self,
        argv: Sequence[str],
        *,
        cwd: os.PathLike[str] | str,
        env: Mapping[str, str] | None = None,
        stdin=None,
        stdout=None,
        stderr=None,
        terminate_grace_seconds: float = 0.5,
        memory_limit_bytes: int | None = None,
    ) -> None:
        self.argv = [str(value) for value in argv]
        if not self.argv:
            raise ValueError("managed process argv is empty")
        self.cwd = str(Path(cwd).resolve(strict=False))
        self.env = None if env is None else {str(key): str(value) for key, value in env.items()}
        self.stdin = stdin
        self.stdout = stdout
        self.stderr = stderr
        self.terminate_grace_seconds = max(0.0, float(terminate_grace_seconds))
        self.memory_limit_bytes = memory_limit_bytes
        self.process: subprocess.Popen[str] | None = None

    @property
    def pid(self) -> int | None:
        return self.process.pid if self.process is not None else None

    def start(self) -> "ManagedProcess":
        if self.process is not None:
            raise RuntimeError("managed process has already started")
        effective_memory_limit = (
            configured_process_memory_limit_bytes(self.env)
            if self.memory_limit_bytes is None
            else int(self.memory_limit_bytes)
        )
        self.process = subprocess.Popen(
            _with_address_space_limit(self.argv, effective_memory_limit),
            cwd=self.cwd,
            env=self.env,
            text=True,
            stdin=subprocess.DEVNULL if self.stdin is None else self.stdin,
            stdout=subprocess.DEVNULL if self.stdout is None else self.stdout,
            stderr=subprocess.DEVNULL if self.stderr is None else self.stderr,
            start_new_session=True,
        )
        return self

    def poll(self) -> int | None:
        return self.process.poll() if self.process is not None else None

    def wait(self, timeout_seconds: float | None = None) -> int:
        if self.process is None:
            raise RuntimeError("managed process has not started")
        return int(self.process.wait(timeout=timeout_seconds))

    def stop(self) -> bool:
        """Terminate the owned process group; return whether a live process existed."""
        process = self.process
        if process is None or process.poll() is not None:
            return False
        _terminate_process_group(process.pid, grace_seconds=self.terminate_grace_seconds)
        try:
            process.wait(timeout=max(0.1, self.terminate_grace_seconds + 0.1))
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        return True

    def __enter__(self) -> "ManagedProcess":
        return self.start()

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.stop()


def run_managed_argv(
    argv: Sequence[str],
    *,
    cwd: os.PathLike[str] | str,
    env: Mapping[str, str] | None = None,
    timeout_seconds: float = 60,
    memory_limit_bytes: int | None = None,
    heartbeat_callback: Callable[[float], None] | None = None,
    heartbeat_interval_seconds: float = 10,
    input_text: str | None = None,
) -> ManagedCommandResult:
    """Run one argv without allowing descendant stdio to delay completion.

    Pipes are unsafe here: a background descendant can inherit them after the
    foreground process exits, making ``communicate`` wait for EOF indefinitely.
    Temporary files preserve captured output while allowing us to wait on the
    owned foreground process and then clean up its process group.
    """
    started = time.monotonic()
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as stdin_file:
        if input_text is not None:
            stdin_file.write(str(input_text))
            stdin_file.seek(0)
        with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as stdout_file:
            with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as stderr_file:
                effective_memory_limit = (
                    configured_process_memory_limit_bytes(env)
                    if memory_limit_bytes is None
                    else int(memory_limit_bytes)
                )
                manager = ManagedProcess(
                    argv,
                    cwd=cwd,
                    env=env,
                    stdin=stdin_file if input_text is not None else None,
                    stdout=stdout_file,
                    stderr=stderr_file,
                    memory_limit_bytes=effective_memory_limit,
                ).start()
                process = manager.process
                assert process is not None
                timed_out = False
                timeout = max(0.001, float(timeout_seconds))
                background_process_ids: tuple[int, ...] = ()
                try:
                    if heartbeat_callback is None:
                        try:
                            process.wait(timeout=timeout)
                        except subprocess.TimeoutExpired:
                            timed_out = True
                    else:
                        deadline = started + timeout
                        interval = max(0.001, float(heartbeat_interval_seconds))
                        while process.poll() is None:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                timed_out = True
                                break
                            try:
                                process.wait(timeout=min(interval, remaining))
                            except subprocess.TimeoutExpired:
                                try:
                                    heartbeat_callback(time.monotonic() - started)
                                except Exception:
                                    pass

                    # A foreground process can exit while leaving children alive in
                    # its process group. Capture them before the unconditional cleanup.
                    background_process_ids = tuple(
                        sorted(_process_group_members(process.pid))
                    )
                finally:
                    _terminate_process_group(
                        process.pid,
                        grace_seconds=manager.terminate_grace_seconds,
                    )
                    try:
                        process.wait(
                            timeout=max(
                                0.1,
                                manager.terminate_grace_seconds + 0.1,
                            )
                        )
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()

                had_background_processes = bool(background_process_ids)
                stdout_file.seek(0)
                stderr_file.seek(0)
                stdout = stdout_file.read()
                stderr = stderr_file.read()
                if timed_out:
                    stderr = stderr.rstrip() + (
                        f"\ncommand timeout after {timeout_seconds}s"
                    )
                return ManagedCommandResult(
                    returncode=124 if timed_out else int(process.returncode),
                    stdout=stdout or "",
                    stderr=stderr or "",
                    elapsed_seconds=round(time.monotonic() - started, 3),
                    timed_out=timed_out,
                    had_background_processes=had_background_processes,
                    background_process_ids=background_process_ids,
                )


def configured_process_memory_limit_bytes(
    env: Mapping[str, str] | None = None,
) -> int:
    """Read the process address-space budget; zero explicitly disables it."""
    values = os.environ if env is None else env
    raw = values.get(
        "BLACKBOX_PROCESS_MEMORY_LIMIT_MB",
        str(DEFAULT_PROCESS_MEMORY_LIMIT_MB),
    )
    try:
        megabytes = int(str(raw).strip())
    except (TypeError, ValueError):
        megabytes = DEFAULT_PROCESS_MEMORY_LIMIT_MB
    return max(0, megabytes) * 1024 * 1024


def _with_address_space_limit(
    argv: Sequence[str],
    memory_limit_bytes: int | None,
) -> list[str]:
    rendered = [str(value) for value in argv]
    if not rendered:
        raise ValueError("managed process argv is empty")
    limit = int(memory_limit_bytes or 0)
    if limit <= 0:
        return rendered
    # Avoid preexec_fn: this pipeline can be multi-threaded, and running Python
    # code between fork and exec can deadlock. The small launcher sets a hard
    # inherited limit and immediately replaces itself with the target.
    launcher = (
        "import os,resource,sys; "
        "limit=int(sys.argv[1]); "
        "resource.setrlimit(resource.RLIMIT_AS,(limit,limit)); "
        "os.execvp(sys.argv[2],sys.argv[2:])"
    )
    return [sys.executable, "-c", launcher, str(limit), *rendered]


def _terminate_process_group(process_group_id: int, *, grace_seconds: float) -> bool:
    try:
        os.killpg(int(process_group_id), signal.SIGTERM)
    except ProcessLookupError:
        return False
    except OSError:
        return False
    if grace_seconds:
        time.sleep(grace_seconds)
    try:
        os.killpg(int(process_group_id), signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError:
        pass
    return True


def _process_group_members(process_group_id: int) -> set[int]:
    """Return live members of a process group, excluding the group leader."""
    members: set[int] = set()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            fields = (entry / "stat").read_text(encoding="ascii").split()
            if len(fields) > 4 and int(fields[4]) == int(process_group_id):
                pid = int(entry.name)
                if pid != int(process_group_id):
                    members.add(pid)
        except (OSError, ValueError):
            continue
    return members


def materialize_managed_process_helper(directory: os.PathLike[str] | str) -> Path:
    """Copy this dependency-free helper beside an agent-generated harness."""
    destination_dir = Path(directory).resolve(strict=False)
    destination_dir.mkdir(parents=True, exist_ok=True)
    destination = destination_dir / "managed_process.py"
    destination.write_text(Path(__file__).read_text(encoding="utf-8"), encoding="utf-8")
    destination.chmod(0o644)
    return destination
