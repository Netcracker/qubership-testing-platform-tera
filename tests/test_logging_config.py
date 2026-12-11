from __future__ import annotations

import logging
from collections.abc import Generator
from pathlib import Path

import pytest
from src.config.config import Config
from src.core.logging_config import configure_logging


@pytest.fixture
def tera_logger() -> Generator[logging.Logger, None, None]:
    logger = logging.getLogger("tera")
    yield logger
    for handler in tuple(logger.handlers):
        if getattr(handler, "_tera_file_handler", False):
            logger.removeHandler(handler)
            handler.close()
    logger.disabled = False
    logger.propagate = True
    logger.setLevel(logging.NOTSET)


def _write_config(path: Path, contents: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents, encoding="utf-8")
    return path


def test_configure_logging_writes_to_file_at_configured_level(
    tmp_path: Path,
    # the parameter takes the pytest fixture of the same name
    tera_logger: logging.Logger,  # pylint: disable=redefined-outer-name
) -> None:
    config_path = _write_config(
        tmp_path / "config" / "config.yaml",
        "log:\n  enable: true\n  level: WARNING\n",
    )

    configure_logging(Config(config_path))
    tera_logger.info("filtered entry")
    tera_logger.warning("written entry")

    log_file = tmp_path / "logs" / "tera.log"
    contents = log_file.read_text(encoding="utf-8")
    assert "written entry" in contents
    assert "filtered entry" not in contents
    assert tera_logger.level == logging.WARNING


def test_configure_logging_disabled_does_not_create_log_file(
    tmp_path: Path,
    # the parameter takes the pytest fixture of the same name
    tera_logger: logging.Logger,  # pylint: disable=redefined-outer-name
) -> None:
    config_path = _write_config(
        tmp_path / "config" / "config.yaml",
        "log:\n  enable: false\n  level: INFO\n",
    )

    configure_logging(Config(config_path))
    tera_logger.info("should not be written")

    assert tera_logger.disabled
    assert not (tmp_path / "logs").exists()


def test_configure_logging_does_not_duplicate_file_handlers(
    tmp_path: Path,
    # the parameter takes the pytest fixture of the same name
    tera_logger: logging.Logger,  # pylint: disable=redefined-outer-name
) -> None:
    config_path = _write_config(
        tmp_path / "config" / "config.yaml",
        "log:\n  enable: true\n  level: INFO\n",
    )
    config = Config(config_path)

    configure_logging(config)
    configure_logging(config)

    file_handlers = [handler for handler in tera_logger.handlers if getattr(handler, "_tera_file_handler", False)]
    assert len(file_handlers) == 1


@pytest.mark.parametrize(
    ("setting", "message"),
    [
        ('enable: "true"', "log.enable"),
        ("enable: true\n  level: VERBOSE", "log.level"),
    ],
)
def test_configure_logging_rejects_invalid_configuration(
    tmp_path: Path,
    # the fixture cleans up handlers; the value itself is not used
    tera_logger: logging.Logger,  # pylint: disable=redefined-outer-name,unused-argument
    setting: str,
    message: str,
) -> None:
    config_path = _write_config(tmp_path / "config" / "config.yaml", f"log:\n  {setting}\n")

    with pytest.raises(ValueError, match=message):
        configure_logging(Config(config_path))
