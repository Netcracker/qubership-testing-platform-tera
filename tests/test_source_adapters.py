from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
import uuid
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from botocore.exceptions import ClientError
from src.core.source_ingestion import (
    SummaryIngestionError,
    SummarySourceIngestor,
    generate_analysis_id,
)
from src.sources.adapters import (
    HttpSourceAdapter,
    LocalSourceAdapter,
    S3SourceAdapter,
    SourceAdapterError,
    SourceAdapterRegistry,
)
from src.storage.local_store import LocalAnalysisStore


class LocalSourceAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        # cleaned up in addCleanup, not by a with block
        self.temporary_directory = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(self.temporary_directory.cleanup)
        self.root = Path(self.temporary_directory.name)
        self.adapter = LocalSourceAdapter()

    def test_reads_direct_file(self) -> None:
        source = self.root / "summary.json"
        source.write_text('{"test_details": []}', encoding="utf-8")

        result = self.adapter.fetch(str(source))

        self.assertEqual(result.file_name, "summary.json")
        self.assertEqual(result.content, b'{"test_details": []}')
        # The returned locator is the canonical absolute path, not the input
        # string: on Windows the input may use 8.3 short names, for example
        # when TEMP is set to one.
        self.assertEqual(result.source_locator, str(source.resolve()))

    def test_reads_exact_input_file_without_summary_discovery(self) -> None:
        source = self.root / "test-case.ts"
        source.write_text("test source", encoding="utf-8")

        result = self.adapter.fetch_file(str(source))

        self.assertEqual(result.source_locator, str(source.resolve()))
        self.assertEqual(result.file_name, "test-case.ts")
        self.assertEqual(result.content, b"test source")

    def test_downloads_https_summary_with_safe_snapshot_name(self) -> None:
        response = BytesIO(b'{"test_details": []}')
        response.geturl = lambda: "https://example.test/path/summary.json"  # type: ignore[method-assign]
        with (
            patch("src.sources.adapters.build_opener") as build_opener,
            patch(
                "src.core.source_ingestion._PROJECT_ROOT",
                self.root / "missing-project",
            ),
        ):
            build_opener.return_value.open.return_value.__enter__.return_value = response
            result = SummarySourceIngestor(analysis_root=self.root / "analysis").ingest(
                "https://example.test/path/summary.json"
            )

        self.assertEqual(result["summaryRef"], "inputs/summary.json")
        self.assertEqual(result["summarySource"], "https://example.test/path/summary.json")

    def test_reads_file_uri(self) -> None:
        source = self.root / "summary report.json"
        source.write_text("{}", encoding="utf-8")

        result = self.adapter.fetch(source.as_uri())

        self.assertEqual(result.file_name, source.name)
        self.assertEqual(result.content, b"{}")

    def test_reads_file_with_unicode_and_spaces_in_path(self) -> None:
        directory = self.root / "отчёты прогона"
        source = directory / "сводка отчёта.json"
        directory.mkdir()
        source.write_text("{}", encoding="utf-8")

        result = self.adapter.fetch(str(source))

        self.assertEqual(result.file_name, "сводка отчёта.json")
        self.assertEqual(result.content, b"{}")
        self.assertEqual(result.source_locator, str(source.resolve()))

    def test_reads_unicode_file_uri(self) -> None:
        directory = self.root / "отчёты прогона"
        source = directory / "сводка.json"
        directory.mkdir()
        source.write_text("{}", encoding="utf-8")

        result = self.adapter.fetch(source.as_uri())

        self.assertEqual(result.file_name, "сводка.json")
        self.assertEqual(result.content, b"{}")
        self.assertEqual(result.source_locator, str(source.resolve()))

    def test_resolves_extensionless_file(self) -> None:
        source = self.root / "email-notification-results-generated.json"
        source.write_text("{}", encoding="utf-8")

        result = self.adapter.fetch(str(source.with_suffix("")))

        self.assertEqual(result.file_name, source.name)

    def test_finds_summary_nested_in_directory(self) -> None:
        source = self.root / "execution" / "email-notification-generated" / "email-notification-results-generated.json"
        source.parent.mkdir(parents=True)
        source.write_text("{}", encoding="utf-8")

        result = self.adapter.fetch(str(self.root / "execution"))

        self.assertEqual(result.file_name, source.name)
        self.assertEqual(result.content, b"{}")

    def test_rejects_directory_with_multiple_summary_reports(self) -> None:
        first = self.root / "one" / "summary-test-run-report.json"
        second = self.root / "two" / "summary-test-run-report.json"
        first.parent.mkdir()
        second.parent.mkdir()
        first.write_text("{}", encoding="utf-8")
        second.write_text("{}", encoding="utf-8")

        with self.assertRaisesRegex(SourceAdapterError, "Multiple summary reports"):
            self.adapter.fetch(str(self.root))

    def test_rejects_directory_without_summary_report(self) -> None:
        (self.root / "unrelated.json").write_text("{}", encoding="utf-8")

        with self.assertRaisesRegex(SourceAdapterError, "No summary report"):
            self.adapter.fetch(str(self.root))

    def test_registry_dispatches_s3_scheme_to_s3_adapter(self) -> None:
        registry = SourceAdapterRegistry()
        s3_adapter = registry._adapters[-1]
        s3_adapter.fetch = lambda locator: None  # type: ignore[method-assign]

        self.assertIsNone(registry.fetch("s3://bucket/report.json"))

    def test_http_adapter_downloads_direct_file(self) -> None:
        response = BytesIO(b'{"test_details": []}')
        response.geturl = lambda: "https://example.test/summary.json"  # type: ignore[method-assign]
        with patch("src.sources.adapters.build_opener") as build_opener:
            build_opener.return_value.open.return_value.__enter__.return_value = response
            result = HttpSourceAdapter().fetch("https://example.test/summary.json")

        self.assertEqual(result.file_name, "summary.json")
        self.assertEqual(result.content, b'{"test_details": []}')
        self.assertEqual(result.source_locator, "https://example.test/summary.json")

    def test_http_fetch_file_does_not_apply_summary_json_validation(self) -> None:
        response = BytesIO(b"typescript source")
        response.geturl = lambda: "https://example.test/TestCase.spec.ts"  # type: ignore[method-assign]
        with patch("src.sources.adapters.build_opener") as build_opener:
            build_opener.return_value.open.return_value.__enter__.return_value = response
            result = HttpSourceAdapter().fetch_file("https://example.test/TestCase.spec.ts")

        self.assertEqual(result.file_name, "TestCase.spec.ts")
        self.assertEqual(result.content, b"typescript source")
        self.assertEqual(result.source_locator, "https://example.test/TestCase.spec.ts")


class HttpSummaryLocatorTests(unittest.TestCase):
    def test_locator_without_extension_checks_exact_then_json_variant(self) -> None:
        response = BytesIO(b'{"test_details": []}')
        response.geturl = lambda: "https://example.test/summary-test-run-report.json"  # type: ignore[method-assign]
        with patch("src.sources.adapters.build_opener") as build_opener:
            build_opener.return_value.open.side_effect = [
                HTTPError(
                    "https://example.test/summary-test-run-report",
                    404,
                    "missing",
                    {},
                    None,
                ),
                response,
            ]
            retrieved = HttpSourceAdapter().fetch("https://example.test/summary-test-run-report")

        self.assertEqual(retrieved.file_name, "summary-test-run-report.json")
        self.assertEqual(build_opener.return_value.open.call_count, 2)
        self.assertEqual(
            [call.args[0].full_url for call in build_opener.return_value.open.call_args_list],
            [
                "https://example.test/summary-test-run-report",
                "https://example.test/summary-test-run-report.json",
            ],
        )

    def test_exact_json_locator_404_does_not_fall_back_to_directory(self) -> None:
        with patch("src.sources.adapters.build_opener") as build_opener:
            build_opener.return_value.open.side_effect = HTTPError(
                "https://example.test/summary-test-run-report.json",
                404,
                "missing",
                {},
                None,
            )
            with self.assertRaisesRegex(SourceAdapterError, "not found"):
                HttpSourceAdapter().fetch("https://example.test/summary-test-run-report.json")

        build_opener.return_value.open.assert_called_once()

    def test_http_404_does_not_switch_to_summary_directory(self) -> None:
        with patch("src.sources.adapters.build_opener") as build_opener:
            build_opener.return_value.open.side_effect = HTTPError(
                "https://example.test/summary.json", 404, "missing", {}, None
            )
            with self.assertRaisesRegex(SourceAdapterError, "not found"):
                HttpSourceAdapter().fetch("https://example.test/summary.json")

        build_opener.return_value.open.assert_called_once()

    def test_http_locator_without_extension_404_does_not_search_directory(self) -> None:
        with patch("src.sources.adapters.build_opener") as build_opener:
            build_opener.return_value.open.side_effect = HTTPError(
                "https://example.test/summary-test-run-report",
                404,
                "missing",
                {},
                None,
            )
            with self.assertRaisesRegex(SourceAdapterError, "No summary report"):
                HttpSourceAdapter().fetch("https://example.test/summary-test-run-report")

        self.assertEqual(build_opener.return_value.open.call_count, 2)


class S3SummaryAdapterTests(unittest.TestCase):
    def test_missing_exact_summary_key_does_not_fallback_to_prefix(self) -> None:
        class Client:
            def __init__(self) -> None:
                self.calls: list[str] = []

            def get_object(self, **kwargs):
                self.calls.append(kwargs["Key"])
                raise ClientError(
                    {"Error": {"Code": "NoSuchKey", "Message": "missing"}},
                    "GetObject",
                )

        client = Client()
        adapter = S3SourceAdapter(client=client)

        with self.assertRaises(SourceAdapterError):
            adapter.fetch("s3://bucket/summary-test-run-report.json")
        self.assertEqual(client.calls, ["summary-test-run-report.json"])

    def test_summary_locator_without_extension_checks_exact_json_variant(self) -> None:
        class Client:
            def __init__(self) -> None:
                self.keys: list[str] = []

            def get_object(self, **kwargs):
                self.keys.append(kwargs["Key"])
                if kwargs["Key"].endswith(".json"):
                    return {"Body": BytesIO(b'{"test_details": []}')}
                raise ClientError(
                    {"Error": {"Code": "NoSuchKey", "Message": "missing"}},
                    "GetObject",
                )

            def get_paginator(self, *_args):
                raise AssertionError("must not search a prefix")

        client = Client()
        result = S3SourceAdapter(client=client).fetch("s3://bucket/summary-test-run-report")

        self.assertEqual(result.source_locator, "s3://bucket/summary-test-run-report.json")
        self.assertEqual(
            client.keys,
            ["summary-test-run-report", "summary-test-run-report.json"],
        )

    def test_missing_s3_summary_name_does_not_search_as_prefix(self) -> None:
        class Client:
            def __init__(self) -> None:
                self.keys: list[str] = []

            def get_object(self, **kwargs):
                self.keys.append(kwargs["Key"])
                raise ClientError(
                    {"Error": {"Code": "NoSuchKey", "Message": "missing"}},
                    "GetObject",
                )

            def get_paginator(self, *_args):
                raise AssertionError("must not search a prefix")

        client = Client()
        with self.assertRaises(SourceAdapterError):
            S3SourceAdapter(client=client).fetch("s3://bucket/summary-test-run-report")

        self.assertEqual(
            client.keys,
            ["summary-test-run-report", "summary-test-run-report.json"],
        )


class LocalAnalysisStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        # cleaned up in addCleanup, not by a with block
        self.temporary_directory = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(self.temporary_directory.cleanup)
        self.store = LocalAnalysisStore(Path(self.temporary_directory.name) / "analysis")

    def test_writes_and_reads_artifact(self) -> None:
        reference = self.store.write_json("inputs/manifest.json", {"ok": True})

        self.assertEqual(reference, "inputs/manifest.json")
        self.assertEqual(
            json.loads(self.store.read_bytes(reference)),
            {"ok": True},
        )

    def test_rejects_path_traversal(self) -> None:
        with self.assertRaisesRegex(ValueError, "invalid path component"):
            self.store.write_bytes("../outside.json", b"unsafe")


class SummarySourceIngestorTests(unittest.TestCase):
    def setUp(self) -> None:
        # cleaned up in addCleanup, not by a with block
        self.temporary_directory = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(self.temporary_directory.cleanup)
        self.root = Path(self.temporary_directory.name)
        self.input_directory = self.root / "source"
        self.input_directory.mkdir()
        self.summary = self.input_directory / "email-notification-results-generated.json"
        self.summary_content = b'{"test_details": []}'
        self.summary.write_bytes(self.summary_content)

    def test_default_adapters_resolve_s3_credentials_from_config_environment(self) -> None:
        config_directory = self.root / "config"
        config_directory.mkdir()
        config_path = config_directory / "config.yaml"
        config_path.write_text(
            "download:\n"
            "  timeout_seconds: 12\n"
            "s3:\n"
            "  endpoint_url: https://s3.example.test\n"
            "  region: test-region\n"
            "  access_key: ${TEST_S3_ACCESS_KEY}\n"
            "  secret_key: ${TEST_S3_SECRET_KEY}\n"
            "  bucket: test-bucket\n"
            "  verify_ssl: false\n",
            encoding="utf-8",
        )
        with (
            patch("src.core.source_ingestion._PROJECT_ROOT", self.root),
            patch.dict(
                "os.environ",
                {
                    "TEST_S3_ACCESS_KEY": "test-access-key",
                    "TEST_S3_SECRET_KEY": "test-secret-key",
                },
            ),
            patch("src.core.source_ingestion.SourceAdapterRegistry") as registry_factory,
            patch("src.core.source_ingestion.S3SourceAdapter") as s3_factory,
        ):
            registry_factory.return_value = object()

            adapters = SummarySourceIngestor._default_adapters()

        registry_factory.assert_called_once_with(
            http_timeout_seconds=12.0,
            s3_adapter=s3_factory.return_value,
        )
        s3_factory.assert_called_once_with(
            bucket="test-bucket",
            endpoint_url="https://s3.example.test",
            region_name="test-region",
            access_key="test-access-key",
            secret_key="test-secret-key",
            verify=False,
        )
        self.assertIs(adapters, registry_factory.return_value)

    def test_ingests_file_and_writes_schema_valid_manifest(self) -> None:
        ingestor = SummarySourceIngestor(analysis_root=self.root / "analysis")
        analysis_id = str(uuid.uuid4())

        result = ingestor.ingest(str(self.input_directory), analysis_id)

        analysis_directory = Path(result["analysisDirectory"])
        snapshot = analysis_directory / result["summaryRef"]
        manifest_path = analysis_directory / result["manifestRef"]
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

        self.assertEqual(snapshot.read_bytes(), self.summary_content)
        self.assertEqual(result["analysisId"], analysis_id)
        self.assertEqual(analysis_directory.name, analysis_id)
        self.assertRegex(analysis_directory.parent.name, r"^\d{4}-\d{2}-\d{2}$")
        self.assertEqual(analysis_directory.parent.parent, (self.root / "analysis").resolve())
        self.assertEqual(manifest["analysisId"], analysis_id)
        self.assertEqual(
            manifest["sources"][0]["sourceHash"],
            "sha256:" + hashlib.sha256(self.summary_content).hexdigest(),
        )

    def test_rejects_invalid_json_before_creating_analysis_directory(self) -> None:
        self.summary.write_text("not-json", encoding="utf-8")
        analysis_root = self.root / "analysis"
        ingestor = SummarySourceIngestor(analysis_root=analysis_root)

        with self.assertRaisesRegex(SummaryIngestionError, "not valid JSON"):
            ingestor.ingest(str(self.summary), str(uuid.uuid4()))

        self.assertFalse(analysis_root.exists())

    def test_rejects_unsafe_analysis_id(self) -> None:
        ingestor = SummarySourceIngestor(analysis_root=self.root / "analysis")

        with self.assertRaisesRegex(SummaryIngestionError, "UUID"):
            ingestor.ingest(str(self.summary), "../unsafe")

    def test_does_not_overwrite_existing_analysis_directory(self) -> None:
        analysis_root = self.root / "analysis"
        analysis_id = str(uuid.uuid4())
        current_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        existing = analysis_root / current_date / analysis_id
        existing.mkdir(parents=True)
        marker = existing / "keep.txt"
        marker.write_text("keep", encoding="utf-8")
        ingestor = SummarySourceIngestor(analysis_root=analysis_root)

        with self.assertRaisesRegex(SummaryIngestionError, "already exists"):
            ingestor.ingest(str(self.summary), analysis_id)

        self.assertEqual(marker.read_text(encoding="utf-8"), "keep")

    def test_does_not_reuse_legacy_analysis_directory(self) -> None:
        analysis_root = self.root / "analysis"
        analysis_id = str(uuid.uuid4())
        legacy = analysis_root / analysis_id
        legacy.mkdir(parents=True)
        marker = legacy / "keep.txt"
        marker.write_text("keep", encoding="utf-8")
        ingestor = SummarySourceIngestor(analysis_root=analysis_root)

        with self.assertRaisesRegex(SummaryIngestionError, "already exists"):
            ingestor.ingest(str(self.summary), analysis_id)

        self.assertEqual(marker.read_text(encoding="utf-8"), "keep")

    def test_default_analysis_root_is_project_analysis_directory(self) -> None:
        ingestor = SummarySourceIngestor()

        self.assertEqual(
            ingestor.analysis_root,
            Path(__file__).resolve().parents[1] / "analysis",
        )

    def test_generated_analysis_id_is_created_once_and_reused(self) -> None:
        analysis_id = str(uuid.uuid4())
        ingestor = SummarySourceIngestor(analysis_root=self.root / "analysis")

        with patch(
            "src.core.source_ingestion.generate_analysis_id",
            return_value=analysis_id,
        ) as generator:
            result = ingestor.ingest(str(self.summary))

        generator.assert_called_once_with()
        analysis_directory = Path(result["analysisDirectory"])
        manifest = json.loads((analysis_directory / result["manifestRef"]).read_text(encoding="utf-8"))
        self.assertEqual(result["analysisId"], analysis_id)
        self.assertEqual(analysis_directory.name, analysis_id)
        self.assertRegex(analysis_directory.parent.name, r"^\d{4}-\d{2}-\d{2}$")
        self.assertEqual(manifest["analysisId"], analysis_id)


class AnalysisIdTests(unittest.TestCase):
    def test_id_is_uuid5_of_formatted_utc_timestamp(self) -> None:
        timestamp = datetime(2026, 12, 4, 10, 11, 12, 123456, tzinfo=timezone.utc)
        timestamp_string = "2026-12-04T10:11:12.123456Z"

        self.assertEqual(
            generate_analysis_id(timestamp),
            str(uuid.uuid5(uuid.NAMESPACE_URL, timestamp_string)),
        )

    def test_naive_timestamp_is_treated_as_utc(self) -> None:
        # deliberately naive; generate_analysis_id must treat it as UTC
        naive = datetime(2026, 12, 4, 10, 11, 12, 123456)  # noqa: DTZ001
        aware = naive.replace(tzinfo=timezone.utc)

        self.assertEqual(generate_analysis_id(naive), generate_analysis_id(aware))


if __name__ == "__main__":
    unittest.main()
