"""Configure file logging for the TERA application."""

from __future__ import annotations

import logging
from pathlib import Path

from src.config.config import Config

_LOGGER_NAME = "tera"
_LEVELS = {
    "CRITICAL": logging.CRITICAL,
    "ERROR": logging.ERROR,
    "WARNING": logging.WARNING,
    "INFO": logging.INFO,
    "DEBUG": logging.DEBUG,
    "NOTSET": logging.NOTSET,
}
_HANDLER_MARKER = "_tera_file_handler"


def configure_logging(config: Config | None = None) -> None:
    """Set up TERA file logging according to the ``log`` configuration."""
    selected_config = config or Config()
    options = selected_config.section("log")

    enabled = options.get("enable", False)
    if not isinstance(enabled, bool):
        raise ValueError("log.enable must be set to a YAML boolean.")

    configured_level = options.get("level", "INFO")
    if not isinstance(configured_level, str):
        raise ValueError("log.level must be a logging level name.")
    level_name = configured_level.upper()
    if level_name not in _LEVELS:
        raise ValueError(f"Unsupported log.level: {configured_level}")

    logger = logging.getLogger(_LOGGER_NAME)
    logger.disabled = not enabled
    logger.propagate = False
    logger.setLevel(_LEVELS[level_name])

    for handler in tuple(logger.handlers):
        if getattr(handler, _HANDLER_MARKER, False):
            logger.removeHandler(handler)
            handler.close()

    if not enabled:
        return

    project_root = selected_config.path.resolve().parent.parent
    log_directory = project_root / "logs"
    log_directory.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(log_directory / "tera.log", encoding="utf-8")
    setattr(handler, _HANDLER_MARKER, True)
    handler.setFormatter(
        logging.Formatter(
            fmt="%(asctime)s %(levelname)s %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    logger.addHandler(handler)
