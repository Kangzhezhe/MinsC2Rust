import configparser
import os
import sys
from pathlib import Path

from parse_config import read_config


def materialize_runtime_config(
    source_config_path: str,
    destination_config_path: str,
    *,
    isolate_func_result_dir: bool = True,
) -> str:
    """Write a resolved per-run config.

    Child configs commonly inherit a shared `func_result_dir` from config.ini.
    That is fine for sequential runs, but parallel experiments can overwrite
    each other's processed function JSON. Runtime configs isolate that mutable
    directory under the run's own tmp_dir while preserving all other resolved
    config values.
    """

    cfg = read_config(source_config_path)
    if cfg.has_section("Config"):
        cfg.remove_section("Config")

    if not cfg.has_section("Paths"):
        raise KeyError("missing [Paths] section")

    if isolate_func_result_dir:
        tmp_dir = Path(cfg["Paths"]["tmp_dir"]).resolve()
        func_result_dir = tmp_dir / "func_result"
        func_result_dir.mkdir(parents=True, exist_ok=True)
        cfg["Paths"]["func_result_dir"] = str(func_result_dir)
    elif cfg["Paths"].get("func_result_dir", ""):
        Path(cfg["Paths"]["func_result_dir"]).mkdir(parents=True, exist_ok=True)

    destination = Path(destination_config_path).resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("w", encoding="utf-8") as f:
        cfg.write(f)
    return str(destination)


def _main(argv: list[str]) -> int:
    if len(argv) != 3:
        print("Usage: python runtime_config.py <source_config> <destination_config>", file=sys.stderr)
        return 2
    materialize_runtime_config(argv[1], argv[2])
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv))
