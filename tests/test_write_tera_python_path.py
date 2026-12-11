"""Tests for the scripts/write-tera-python-path.py setup helper.

The file it writes carries exactly the interpreter path with no trailing
newline, and main refuses to record an interpreter that lacks TERA's runtime
dependencies instead of writing a path the server cannot start with.
"""

import importlib.util
import sys
from pathlib import Path
from typing import Any

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "write_tera_python_path.py"

_spec = importlib.util.spec_from_file_location("write_tera_python_path", SCRIPT_PATH)
assert _spec is not None, SCRIPT_PATH
script: Any = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(script)


def test_target_path_sits_under_the_user_home(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    assert script.target_path() == tmp_path / ".config" / "opencode" / "tera-python.txt"


def test_write_interpreter_file_creates_parent_directories(tmp_path: Path) -> None:
    target = tmp_path / "opencode" / "tera-python.txt"

    script.write_interpreter_file(target, str(sys.executable))

    assert target.read_text(encoding="utf-8") == str(sys.executable)


def test_write_interpreter_file_overwrites_and_reports_previous_content(tmp_path: Path) -> None:
    target = tmp_path / "tera-python.txt"
    target.write_text("C:/old/python.exe", encoding="utf-8")

    previous = script.write_interpreter_file(target, str(sys.executable))

    assert target.read_text(encoding="utf-8") == str(sys.executable)
    assert previous == "C:/old/python.exe"


def test_write_interpreter_file_returns_none_for_a_new_file(tmp_path: Path) -> None:
    previous = script.write_interpreter_file(tmp_path / "tera-python.txt", str(sys.executable))

    assert previous is None


def test_main_records_the_running_interpreter(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    exit_code = script.main()

    target = tmp_path / ".config" / "opencode" / "tera-python.txt"
    assert exit_code == 0
    assert target.read_text(encoding="utf-8") == sys.executable


def test_main_refuses_to_record_an_interpreter_without_the_runtime_dependencies(
    tmp_path: Path, monkeypatch: Any, capsys: Any
) -> None:
    monkeypatch.setattr(script, "find_spec", lambda name: None)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    exit_code = script.main()

    assert exit_code == 1
    assert not list(tmp_path.rglob("tera-python.txt"))
    assert "runtime dependencies" in capsys.readouterr().err
