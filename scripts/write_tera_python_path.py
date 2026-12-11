"""Record the interpreter path opencode.json uses to start the TERA server.

opencode.json starts the TERA MCP server with the interpreter path read from
~/.config/opencode/tera-python.txt, through the {file:...} substitution. Run
this script with the interpreter of the environment TERA is installed in,
right after the installation, and it writes that path into the file:

    python scripts/write-tera-python-path.py
"""

from __future__ import annotations

import sys
from importlib.util import find_spec
from pathlib import Path

# Home-relative location of the file opencode.json reads through
# {file:~/.config/opencode/tera-python.txt}.
TARGET = Path(".config") / "opencode" / "tera-python.txt"

# src.mcp_server imports these at startup; an interpreter without them starts
# the server into an import error.
RUNTIME_MODULES = ("mcp", "openai")


def target_path() -> Path:
    return Path.home() / TARGET


def missing_runtime_modules() -> list[str]:
    return [name for name in RUNTIME_MODULES if find_spec(name) is None]


def write_interpreter_file(path: Path, interpreter: str) -> str | None:
    """Write interpreter to path without a trailing newline.

    The content is substituted into the server command line, so a trailing
    newline would become part of the program name.

    Returns the previous content, or None when the file did not exist.
    """
    previous = path.read_text(encoding="utf-8") if path.exists() else None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(interpreter, encoding="utf-8")
    return previous


def main() -> int:
    missing = missing_runtime_modules()
    if missing:
        print(
            "Cannot record the interpreter path: this environment does not have TERA's runtime "
            f"dependencies ({', '.join(missing)}). Run this script with the interpreter of the "
            "environment TERA is installed in, for example an activated .venv.",
            file=sys.stderr,
        )
        return 1

    target = target_path()
    previous = write_interpreter_file(target, sys.executable)
    if previous == sys.executable:
        print(f"{target} already records {sys.executable}.")
    else:
        print(f"{target} now records {sys.executable}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
