from __future__ import annotations

from pathlib import Path

import pytest
from src.config.config import Config


def _config(tmp_path: Path, contents: str) -> Config:
    path = tmp_path / "config.yaml"
    path.write_text(contents, encoding="utf-8")
    return Config(path)


def test_continue_if_test_description_not_found_defaults_to_false(tmp_path: Path) -> None:
    config = _config(tmp_path, "cloud_enable: false\n")

    assert config.continue_if_test_description_not_found() is False


@pytest.mark.parametrize("value", ["true", "false"])
def test_continue_if_test_description_not_found_reads_boolean_setting(tmp_path: Path, value: str) -> None:
    config = _config(tmp_path, f"workflow:\n  continue_if_test_description_not_found: {value}\n")

    assert config.continue_if_test_description_not_found() is (value == "true")


def test_continue_if_test_description_not_found_rejects_non_boolean(tmp_path: Path) -> None:
    config = _config(tmp_path, 'workflow:\n  continue_if_test_description_not_found: "true"\n')

    with pytest.raises(ValueError, match="workflow.continue_if_test_description_not_found"):
        config.continue_if_test_description_not_found()


def test_thread_pool_size_defaults_to_one_and_reads_setting(tmp_path: Path) -> None:
    assert _config(tmp_path, "cloud_enable: false\n").thread_pool_size() == 1
    assert _config(tmp_path, "workflow:\n  thread_pool_size: 3\n").thread_pool_size() == 3


@pytest.mark.parametrize("value", ["0", "-2", '"2"', "true", "1.5"])
def test_thread_pool_size_rejects_non_positive_or_non_integer_values(tmp_path: Path, value: str) -> None:
    config = _config(tmp_path, f"workflow:\n  thread_pool_size: {value}\n")

    with pytest.raises(ValueError, match="workflow.thread_pool_size"):
        config.thread_pool_size()
