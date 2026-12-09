"""Prepare and persist a summary report as an immutable analysis input."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator, ValidationError

from src.config.config import Config
from src.sources.adapters import S3SourceAdapter, SourceAdapterRegistry
from src.storage.local_store import LocalAnalysisStore

_PROJECT_ROOT = Path(__file__).resolve().parents[2]


class SummaryIngestionError(Exception):
    """Raised when summary input retrieval or persistence fails."""


class SummarySourceIngestor:
    """Retrieve a summary through a source adapter and save its snapshot."""

    def __init__(
        self,
        *,
        adapters: SourceAdapterRegistry | None = None,
        analysis_root: str | Path | None = None,
        s3_adapter: S3SourceAdapter | None = None,
    ) -> None:
        self.adapters = adapters if adapters is not None else self._default_adapters(
            s3_adapter=s3_adapter
        )
        if analysis_root is None:
            analysis_root = _PROJECT_ROOT / "analysis"
        self.analysis_root = Path(analysis_root).expanduser().resolve()

    @staticmethod
    def _default_adapters(
        *, s3_adapter: S3SourceAdapter | None = None
    ) -> SourceAdapterRegistry:
        config_path = _PROJECT_ROOT / "config" / "config.yaml"
        timeout_seconds = 60.0
        s3_values: dict[str, Any] = {}
        try:
            config = Config(config_path)
            download = config.get("download", {})
            s3_values = config.section("s3")
            configured_timeout = (
                download.get("timeout_seconds", timeout_seconds)
                if isinstance(download, dict)
                else timeout_seconds
            )
            if (
                not isinstance(configured_timeout, bool)
                and isinstance(configured_timeout, (int, float))
                and configured_timeout > 0
            ):
                timeout_seconds = float(configured_timeout)
            elif isinstance(download, dict) and "timeout_seconds" in download:
                raise ValueError("download.timeout_seconds must be greater than zero.")
        except OSError:
            pass
        if s3_adapter is None:
            verify_ssl = s3_values.get("verify_ssl", True)
            s3_adapter = S3SourceAdapter(
                bucket=s3_values.get("bucket"),
                endpoint_url=s3_values.get("endpoint_url"),
                region_name=s3_values.get("region"),
                access_key=s3_values.get("access_key"),
                secret_key=s3_values.get("secret_key"),
                verify=verify_ssl if isinstance(verify_ssl, (bool, str)) else True,
            )
        return SourceAdapterRegistry(
            http_timeout_seconds=timeout_seconds,
            s3_adapter=s3_adapter,
        )

    def ingest(
        self,
        summary_source: str,
        analysis_id: str | None = None,
    ) -> dict[str, Any]:
        """Snapshot a summary file and create the schema-validated manifest.

        This prepares the durable input for a workflow. It does not claim that
        the test analysis itself has run.
        """
        # Generate once at the workflow entry point. Callers resuming or
        # continuing the same workflow pass the already-issued UUID explicitly.
        selected_analysis_id = (
            analysis_id if analysis_id is not None else generate_analysis_id()
        )
        self._validate_analysis_id(selected_analysis_id)

        staging_directory: Path | None = None
        try:
            retrieved = self.adapters.fetch(summary_source)
            self._validate_summary_json(retrieved.content)
            if retrieved.file_name.casefold() == "manifest.json":
                raise SummaryIngestionError(
                    "The source file name 'manifest.json' is reserved for the input manifest."
                )
            source_hash = f"sha256:{hashlib.sha256(retrieved.content).hexdigest()}"
            snapshot_name = retrieved.file_name
            if urlsplit(retrieved.source_locator).scheme.casefold() in {"http", "https"}:
                snapshot_name = Path(snapshot_name).name
            snapshot_ref = f"inputs/{snapshot_name}"
            manifest = {
                "schemaVersion": "1.0",
                "analysisId": selected_analysis_id,
                "sources": [
                    {
                        "sourceKind": "SUMMARY_TEST_RUN_REPORT",
                        "sourceLocator": retrieved.source_locator,
                        "snapshotRef": snapshot_ref,
                        "sourceHash": source_hash,
                    }
                ],
            }
            self._validate_manifest(manifest)

            legacy_directory = self.analysis_root / selected_analysis_id
            analysis_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            date_directory = self.analysis_root / analysis_date
            analysis_directory = date_directory / selected_analysis_id
            if legacy_directory.exists() or analysis_directory.exists():
                raise SummaryIngestionError(
                    f"Analysis directory already exists: '{analysis_directory}'."
                )
            self.analysis_root.mkdir(parents=True, exist_ok=True)
            date_directory.mkdir(parents=True, exist_ok=True)
            if date_directory.is_symlink() or not date_directory.resolve().is_relative_to(
                self.analysis_root
            ):
                raise SummaryIngestionError(
                    "Analysis date directory must be a real directory inside the analysis root."
                )
            staging_directory = Path(
                tempfile.mkdtemp(
                    prefix=f".{selected_analysis_id}.",
                    dir=date_directory,
                )
            )
            store = LocalAnalysisStore(staging_directory)

            store.write_bytes(snapshot_ref, retrieved.content)
            manifest_ref = store.write_json("inputs/manifest.json", manifest)
            if (
                legacy_directory.exists()
                or analysis_directory.exists()
            ):
                raise SummaryIngestionError(
                    f"Analysis directory already exists: '{analysis_directory}'."
                )
            os.replace(staging_directory, analysis_directory)
            staging_directory = None
        except Exception as exc:
            if isinstance(exc, SummaryIngestionError):
                raise
            raise SummaryIngestionError(str(exc)) from exc
        finally:
            if staging_directory is not None:
                shutil.rmtree(staging_directory, ignore_errors=True)

        return {
            "analysisId": selected_analysis_id,
            "analysisDirectory": str(analysis_directory),
            "summaryRef": snapshot_ref,
            "summarySource": retrieved.source_locator,
            "summaryHash": source_hash,
            "manifestRef": manifest_ref,
        }

    @staticmethod
    def _validate_analysis_id(analysis_id: str) -> None:
        if not isinstance(analysis_id, str):
            raise SummaryIngestionError(
                "analysis_id must be a canonical UUID string."
            )
        try:
            parsed_id = uuid.UUID(analysis_id)
        except (ValueError, AttributeError) as exc:
            raise SummaryIngestionError(
                "analysis_id must be a canonical UUID string."
            ) from exc
        if str(parsed_id) != analysis_id:
            raise SummaryIngestionError(
                "analysis_id must be a canonical lowercase UUID string."
            )

    @staticmethod
    def _validate_manifest(manifest: dict[str, Any]) -> None:
        schema_path = (
            Path(__file__).resolve().parents[2]
            / "docs"
            / "schemas"
            / "input-manifest.schema.json"
        )
        try:
            schema = json.loads(schema_path.read_text(encoding="utf-8"))
            Draft202012Validator(schema).validate(manifest)
        except (OSError, json.JSONDecodeError, ValidationError, ValueError) as exc:
            raise SummaryIngestionError(f"Generated input manifest is invalid: {exc}") from exc

    @staticmethod
    def _validate_summary_json(content: bytes) -> None:
        try:
            parsed = json.loads(content)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SummaryIngestionError(
                f"Summary report is not valid JSON: {exc}"
            ) from exc
        if not isinstance(parsed, dict):
            raise SummaryIngestionError("Summary report JSON root must be an object.")


def generate_analysis_id(timestamp: datetime | None = None) -> str:
    """Create a stable UUID from one UTC timestamp string.

    The default timestamp is captured once at call time and formatted with
    microsecond precision before UUIDv5 conversion. Supplying ``timestamp`` is
    intended for deterministic tests; a naive value is treated as UTC.
    """
    captured_at = timestamp if timestamp is not None else datetime.now(timezone.utc)
    if captured_at.tzinfo is None:
        captured_at = captured_at.replace(tzinfo=timezone.utc)
    timestamp_string = captured_at.astimezone(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"
    )
    return str(uuid.uuid5(uuid.NAMESPACE_URL, timestamp_string))
