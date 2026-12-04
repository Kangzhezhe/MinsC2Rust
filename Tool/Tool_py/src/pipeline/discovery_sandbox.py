"""Filesystem isolation shared by C discovery commands and replay harnesses."""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Iterable


class DiscoverySandboxUnavailable(RuntimeError):
    pass


def build_discovery_sandbox_argv(
    workspace_root: os.PathLike[str] | str,
    *,
    cwd: os.PathLike[str] | str,
    argv: Iterable[str],
) -> list[str]:
    """Wrap one argv in a minimal filesystem containing a writable workspace."""
    bwrap = shutil.which("bwrap") or shutil.which("bubblewrap")
    if not bwrap:
        raise DiscoverySandboxUnavailable(
            "bubblewrap is unavailable; refusing discovery execution without filesystem isolation"
        )

    workspace = Path(workspace_root).resolve(strict=False)
    command_cwd = Path(cwd).resolve(strict=False)
    try:
        command_cwd.relative_to(workspace)
    except ValueError as exc:
        raise ValueError(f"sandbox cwd escapes discovery workspace: {command_cwd}") from exc

    command = [str(value) for value in argv]
    if not command:
        raise ValueError("sandbox command argv is empty")

    generated = workspace / "_discovery"
    home = generated / "home"
    temp = generated / "tmp"
    home.mkdir(parents=True, exist_ok=True)
    temp.mkdir(parents=True, exist_ok=True)

    wrapped = [bwrap, "--die-with-parent", "--new-session"]
    mounted_roots: list[Path] = []
    for system_root in ("/usr", "/usr/local", "/etc", "/opt", "/var", "/sys"):
        path = Path(system_root)
        if path.exists():
            wrapped.extend(["--ro-bind", system_root, system_root])
            mounted_roots.append(path)
    for link_name in ("/bin", "/sbin", "/lib", "/lib64"):
        link = Path(link_name)
        if link.is_symlink():
            wrapped.extend(["--symlink", os.readlink(link), link_name])
        elif link.exists():
            wrapped.extend(["--ro-bind", link_name, link_name])
            mounted_roots.append(link)
    wrapped.extend(["--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"])

    for parent in reversed(workspace.parents):
        if parent == Path("/"):
            continue
        if any(parent == root or root in parent.parents for root in mounted_roots):
            continue
        wrapped.extend(["--dir", str(parent)])
    wrapped.extend(
        [
            "--bind",
            str(workspace),
            str(workspace),
            "--chdir",
            str(command_cwd),
            "--setenv",
            "HOME",
            str(home),
            "--setenv",
            "TMPDIR",
            str(temp),
            *command,
        ]
    )
    return wrapped
