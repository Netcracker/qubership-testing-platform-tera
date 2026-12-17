"""Filesystem storage for immutable analysis snapshots and JSON artifacts."""

from __future__ import annotations

import json
import os
import re
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Any


class LocalAnalysisStore:
    """Store analysis artifacts below one local analysis directory.

    References are POSIX-style paths relative to the analysis directory. The
    store rejects absolute paths, traversal, and symlink escapes.
    """

    def __init__(self, analysis_directory: str | Path) -> None:
        self.analysis_directory = Path(analysis_directory).expanduser().resolve()

    def write_bytes(self, reference: str, content: bytes) -> str:
        """Atomically write bytes and return the normalized internal ref."""
        destination, normalized_ref = self._destination(reference)
        self._atomic_write(destination, content)
        return normalized_ref

    def write_json(self, reference: str, value: Any) -> str:
        """Write JSON as UTF-8 using the project's human-readable format."""
        content = (
            json.dumps(
                value,
                ensure_ascii=False,
                indent=2,
            ).encode("utf-8")
            + b"\n"
        )
        return self.write_bytes(reference, content)

    def read_bytes(self, reference: str) -> bytes:
        """Read a stored file by its analysis-relative ref."""
        path, _ = self._destination(reference)
        try:
            return path.read_bytes()
        except OSError as exc:
            raise ValueError(f"Cannot read analysis artifact '{reference}': {exc}") from exc

    def _destination(self, reference: str) -> tuple[Path, str]:
        if not isinstance(reference, str) or not reference.strip():
            raise ValueError("An artifact reference must be a non-empty string.")

        normalized = reference.replace("\\", "/")
        relative = Path(normalized)
        if relative.is_absolute() or re.match(r"^[a-zA-Z]:", normalized):
            raise ValueError("Artifact references must be relative to the analysis directory.")
        if any(part in {"", ".", ".."} for part in normalized.split("/")):
            raise ValueError("Artifact reference contains an invalid path component.")

        destination = self.analysis_directory.joinpath(*normalized.split("/"))
        resolved_parent = destination.parent.resolve()
        if not resolved_parent.is_relative_to(self.analysis_directory):
            raise ValueError("Artifact reference escapes the analysis directory.")
        if destination.exists() and not destination.resolve().is_relative_to(self.analysis_directory):
            raise ValueError("Artifact reference resolves outside the analysis directory.")
        return destination, normalized

    @staticmethod
    def _atomic_write(destination: Path, content: bytes) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=destination.parent,
                prefix=f".{destination.name}.",
                suffix=".tmp",
                delete=False,
            ) as temporary_file:
                temporary_path = Path(temporary_file.name)
                temporary_file.write(content)
                temporary_file.flush()
                os.fsync(temporary_file.fileno())
            os.replace(temporary_path, destination)
        except OSError as exc:
            raise ValueError(f"Cannot write analysis artifact '{destination}': {exc}") from exc
        finally:
            if temporary_path is not None and temporary_path.exists():
                with suppress(OSError):
                    temporary_path.unlink(missing_ok=True)
