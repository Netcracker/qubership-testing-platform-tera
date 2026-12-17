"""Project configuration loader for TERA."""

import os
import re
from pathlib import Path
from typing import Any

import yaml

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_CONFIG_PATH = _PROJECT_ROOT / "config" / "config.yaml"
_ENVIRONMENT_VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class Config:
    """Read YAML configuration and resolve ``${ENV_VAR}`` values."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path).expanduser() if path is not None else _DEFAULT_CONFIG_PATH
        if not self.path.is_file():
            raise FileNotFoundError(f"Configuration file not found: {self.path}")

        with self.path.open(encoding="utf-8") as file:
            values = yaml.safe_load(file) or {}

        if not isinstance(values, dict):
            raise ValueError(f"Configuration must be a YAML mapping: {self.path}")
        self._values = self._resolve_environment_variables(values)

    @classmethod
    def _resolve_environment_variables(cls, value: Any) -> Any:
        if isinstance(value, dict):
            return {key: cls._resolve_environment_variables(item) for key, item in value.items()}
        if isinstance(value, list):
            return [cls._resolve_environment_variables(item) for item in value]
        if isinstance(value, str):
            match = _ENVIRONMENT_VARIABLE.fullmatch(value)
            if match:
                return os.environ.get(match.group(1), "")
        return value

    def get(self, key: str, default: Any = None) -> Any:
        """Return a top-level configuration value."""
        return self._values.get(key, default)

    def as_dict(self) -> dict[str, Any]:
        """Return a shallow copy of the full configuration mapping."""
        return self._values.copy()

    def section(self, name: str) -> dict[str, Any]:
        """Return a configuration section overlaid with supported runtime env.

        Secrets and deployment-specific endpoints are intentionally read from
        the process environment, not from ``config/config.yaml``.
        """
        value = self._values.get(name, {})
        if not isinstance(value, dict):
            raise ValueError(f"The '{name}' section in {self.path} must be a mapping.")

        result = value.copy()
        environment = {
            "llm": {
                "api_key": "TERA_LLM_API_KEY",
                "host": "TERA_LLM_HOST",
                "model": "TERA_LLM_MODEL",
            },
            "storage": {
                "analysis_root": "TERA_STORAGE_ROOT",
                "s3_bucket": "TERA_S3_BUCKET",
                "s3_prefix": "TERA_S3_PREFIX",
                "s3_endpoint_url": "TERA_S3_ENDPOINT",
                "s3_region": "AWS_REGION",
            },
        }.get(name, {})
        for key, variable in environment.items():
            configured = os.environ.get(variable)
            if configured is not None:
                result[key] = configured
        return result

    def cloud_enabled(self) -> bool:
        """Return the validated CLOUD_ENABLE setting (accepting legacy casing)."""
        value = self.get("CLOUD_ENABLE", self.get("cloud_enable"))
        if not isinstance(value, bool):
            raise ValueError("CLOUD_ENABLE must be set to a YAML boolean.")
        return value

    def continue_if_test_description_not_found(self) -> bool:
        """Return whether analysis can continue without a TestDescription."""
        workflow = self.section("workflow")
        value = workflow.get("continue_if_test_description_not_found", False)
        if not isinstance(value, bool):
            raise ValueError("workflow.continue_if_test_description_not_found must be a YAML boolean.")
        return value

    def thread_pool_size(self) -> int:
        """Return the validated process-wide limit for concurrent test jobs."""
        workflow = self.section("workflow")
        value = workflow.get("thread_pool_size", 1)
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError("workflow.thread_pool_size must be a positive integer.")
        return value

    def path_list(self, key: str) -> list[str]:
        """Return a validated path list, accepting legacy lowercase keys."""
        value = self.get(key, self.get(key.lower()))
        if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
            raise ValueError(f"{key} must be a YAML list of strings.")
        if any(not item.strip() for item in value):
            raise ValueError(f"{key} must not contain empty path entries.")
        return list(value)
