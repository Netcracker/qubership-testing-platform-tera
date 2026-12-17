from __future__ import annotations

import base64
import json
import os
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import quote

from src.config.config import Config
from src.core.workflow import InputFile
from src.sources.adapters import S3ObjectNotFoundError, _locator_scheme
from src.sources.test_input_resolver import (
    AllureGitLabTestInputResolver,
    TestInputResolutionError,
    _GitLabPathNotFound,
)


class FakeHttp:
    def __init__(self, responses: Mapping[str, tuple[bytes, Mapping[str, str]]]) -> None:
        self.responses = dict(responses)
        self.requests: list[tuple[str, Mapping[str, str] | None]] = []

    def __call__(
        self,
        locator: str,
        headers: Mapping[str, str] | None,
        timeout: float,
    ) -> tuple[bytes, Mapping[str, str]]:
        del timeout
        self.requests.append((locator, headers))
        try:
            return self.responses[locator]
        except KeyError as exc:
            raise AssertionError(f"Unexpected request: {locator}") from exc


class AllureGitLabResolverTests(unittest.TestCase):
    def setUp(self) -> None:
        # cleaned up in addCleanup, not by a with block
        self.temporary_directory = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(self.temporary_directory.cleanup)
        root = Path(self.temporary_directory.name)
        self.config_path = root / "config.yaml"
        config_text = (
            "download:\n"
            "  timeout_seconds: 3\n"
            "test_case_path:\n"
            "  - TestGeneration/tests/TestScenario\n"
            "test_design_path:\n"
            "  - TestGeneration/tests/TestDesign\n"
            "git:\n"
            "  url: https://git.example.test\n"
            "  token: ${GITLAB_TOKEN}\n"
            "  project_path: group/project\n"
            "  branch: master\n"
        )
        self.config_path.write_text(config_text, encoding="utf-8")
        self.original_token = os.environ.get("GITLAB_TOKEN")
        os.environ["GITLAB_TOKEN"] = "test-token"
        self.addCleanup(self._restore_token)

    def _restore_token(self) -> None:
        if self.original_token is None:
            os.environ.pop("GITLAB_TOKEN", None)
        else:
            os.environ["GITLAB_TOKEN"] = self.original_token

    def _resolver(self, http: FakeHttp) -> AllureGitLabTestInputResolver:
        return AllureGitLabTestInputResolver(Config(self.config_path), http_get=http)

    def test_loads_provided_local_test_run_and_checks_case_name(self) -> None:
        source = Path(self.temporary_directory.name) / "provided-run.json"
        source.write_text(json.dumps({"name": "Expected"}), encoding="utf-8")
        resolver = self._resolver(FakeHttp({}))

        result = resolver.load_provided_input(str(source), "TEST_RUN", {"test_name": "Expected"})

        self.assertEqual(json.loads(result.content), {"name": "Expected"})
        self.assertEqual(result.source_locator, str(source.resolve()))
        with self.assertRaisesRegex(TestInputResolutionError, "does not match"):
            resolver.load_provided_input(str(source), "TEST_RUN", {"test_name": "Different"})

    def test_loads_provided_gitlab_test_case_using_configured_api(self) -> None:
        locator = "https://git.example.test/group/project/-/blob/master/TestGeneration/tests/TestScenario/case.ts"
        endpoint = (
            "https://git.example.test/api/v4/projects/group%2Fproject/repository/files/"
            "TestGeneration%2Ftests%2FTestScenario%2Fcase.ts/raw?ref=master"
        )
        http = FakeHttp({endpoint: (b"test source", {})})
        resolver = self._resolver(http)

        result = resolver.load_provided_input(locator, "TEST_CASE", {"test_name": "Expected"})

        self.assertEqual(result.content, b"test source")
        self.assertEqual(result.source_locator, locator)
        self.assertEqual(http.requests[0][1], {"PRIVATE-TOKEN": "test-token", "Accept": "application/json"})

    def test_shallow_clone_uses_configured_project_and_branch_and_is_removed(self) -> None:
        resolver = self._resolver(FakeHttp({}))
        analysis_directory = Path(self.temporary_directory.name) / "analysis" / "analysis-id"
        analysis_directory.mkdir(parents=True)
        clone_directory = analysis_directory / "clone"
        summary = {"_tera_summary_source": "https://results.example.test/summary.json"}

        commands: list[list[str]] = []

        def fake_clone(*args, **kwargs):
            command = args[0]
            commands.append(command)
            if command[1] == "clone":
                self.assertIn("--depth", command)
                self.assertEqual(command[command.index("--depth") + 1], "1")
                self.assertIn("--filter=blob:none", command)
                self.assertIn("--no-checkout", command)
                self.assertEqual(command[command.index("--branch") + 1], "master")
                self.assertEqual(command[-2], "https://git.example.test/group/project.git")
                self.assertEqual(command[-1], str(clone_directory))
                self.assertNotIn("test-token", " ".join(command))
                authorization = kwargs["env"]["GIT_CONFIG_VALUE_0"].partition("Basic ")[2]
                self.assertEqual(base64.b64decode(authorization), b"oauth2:test-token")
                (clone_directory / ".git").mkdir(parents=True)
            elif command[1:3] == ["ls-tree", "-d"]:
                self.assertEqual(kwargs["cwd"], clone_directory)
                return SimpleNamespace(stdout="TestGeneration\n")
            elif command[1:3] == ["sparse-checkout", "init"]:
                self.assertEqual(command[3:], ["--no-cone"])
            elif command[1:3] == ["sparse-checkout", "set"]:
                self.assertEqual(command[3:], ["--no-cone", "TestGeneration/"])
            elif command[1] == "checkout":
                self.assertEqual(command[2], "HEAD")
                test_case_path = clone_directory / "TestGeneration/tests/TestScenario/case.ts"
                test_case_path.parent.mkdir(parents=True)
                test_case_path.write_text("import './helper';", encoding="utf-8")
                (test_case_path.parent / "helper.ts").write_text("export {};", encoding="utf-8")
                description_path = clone_directory / "TestGeneration/tests/TestDesign/case-test-description.md"
                description_path.parent.mkdir(parents=True)
                description_path.write_text("description", encoding="utf-8")
            else:
                self.fail(f"Unexpected git command: {command}")

        with patch("src.sources.test_input_resolver.subprocess.run", side_effect=fake_clone) as clone:
            resolver.prepare_repository(analysis_directory, summary)

        self.assertEqual(clone.call_count, 5)
        self.assertEqual(
            [command[1:3] for command in commands],
            [
                ["clone", "--depth"],
                ["ls-tree", "-d"],
                ["sparse-checkout", "init"],
                ["sparse-checkout", "set"],
                ["checkout", "HEAD"],
            ],
        )
        report = json.dumps({"labels": [{"name": "suite", "value": "case.ts"}]}).encode()
        test_case = resolver._find_test_case(report)
        self.assertIsNotNone(test_case)
        self.assertEqual(test_case.content, b"import './helper';")
        dependencies = resolver._find_test_case_dependencies(test_case)
        self.assertEqual([item.content for item in dependencies], [b"export {};"])
        description = resolver._find_test_description({}, test_case)
        self.assertIsNotNone(description)
        self.assertEqual(description.content, b"description")

        resolver.git_token = ""
        with patch("src.sources.test_input_resolver.subprocess.run", side_effect=AssertionError("clone repeated")):
            resolver.prepare_repository(analysis_directory, summary)

        resumed_test_case = resolver._find_test_case(report)
        self.assertIsNotNone(resumed_test_case)
        self.assertEqual(resumed_test_case.content, b"import './helper';")

        resolver.cleanup_repository(analysis_directory)

        self.assertFalse(clone_directory.exists())

    def test_repository_preparation_skips_local_summary_without_changing_local_search(self) -> None:
        resolver = self._resolver(FakeHttp({}))
        analysis_directory = Path(self.temporary_directory.name) / "analysis" / "analysis-id"
        analysis_directory.mkdir(parents=True)
        resolver.prepare_repository(
            analysis_directory,
            {"_tera_summary_source": str(Path(self.temporary_directory.name) / "summary.json")},
        )
        self.assertFalse((analysis_directory / "clone").exists())

    def test_incomplete_existing_clone_is_removed_before_retry(self) -> None:
        resolver = self._resolver(FakeHttp({}))
        analysis_directory = Path(self.temporary_directory.name) / "analysis" / "analysis-id"
        analysis_directory.mkdir(parents=True)
        clone_directory = analysis_directory / "clone"
        (clone_directory / ".git").mkdir(parents=True)
        (clone_directory / ".git" / "config").write_text("incomplete", encoding="utf-8")

        def fake_clone(*args, **kwargs):
            command = args[0]
            if command[1] == "clone":
                self.assertFalse((clone_directory / ".git" / "config").exists())
                (clone_directory / ".git").mkdir(parents=True)
            elif command[1:3] == ["ls-tree", "-d"]:
                return SimpleNamespace(stdout="")
            elif command[1] == "checkout":
                (clone_directory / "root.txt").write_text("whole project", encoding="utf-8")
            else:
                self.fail(f"Unexpected git command: {command}")

        with patch("src.sources.test_input_resolver.subprocess.run", side_effect=fake_clone) as clone:
            resolver.prepare_repository(
                analysis_directory,
                {"_tera_summary_source": "https://results.example.test/summary.json"},
            )

        self.assertEqual(clone.call_count, 3)
        self.assertTrue((clone_directory / ".git" / "tera-clone-complete").is_file())
        self.assertTrue((clone_directory / "root.txt").is_file())

    def test_clone_falls_back_to_full_project_when_test_generation_is_missing(self) -> None:
        resolver = self._resolver(FakeHttp({}))
        analysis_directory = Path(self.temporary_directory.name) / "analysis" / "analysis-id"
        analysis_directory.mkdir(parents=True)
        clone_directory = analysis_directory / "clone"
        commands: list[list[str]] = []

        def fake_clone(*args, **kwargs):
            command = args[0]
            commands.append(command)
            if command[1] == "clone":
                (clone_directory / ".git").mkdir(parents=True)
            elif command[1:3] == ["ls-tree", "-d"]:
                return SimpleNamespace(stdout="")
            elif command[1] == "checkout":
                (clone_directory / "README.md").write_text("whole repository", encoding="utf-8")
            else:
                self.fail(f"Unexpected git command: {command}")

        with patch("src.sources.test_input_resolver.subprocess.run", side_effect=fake_clone) as clone:
            resolver.prepare_repository(
                analysis_directory,
                {"_tera_summary_source": "https://results.example.test/summary.json"},
            )

        self.assertEqual(clone.call_count, 3)
        self.assertFalse(any(command[1] == "sparse-checkout" for command in commands))
        self.assertTrue((clone_directory / "README.md").is_file())
        self.assertTrue((clone_directory / ".git" / "tera-clone-complete").is_file())

    def test_http_test_run_search_uses_run_root_for_nested_summary(self) -> None:
        summary_url = (
            "https://results.example.test/run/email-notification-generated/email-notification-results-generated.json"
        )
        allure_directory = "https://results.example.test/run/allure-results/"
        report_url = allure_directory + "one-result.json"
        report = json.dumps({"name": "Test case", "labels": []}).encode()
        http = FakeHttp(
            {
                allure_directory: (b"<a href='one-result.json'>report</a>", {}),
                report_url: (report, {}),
            }
        )

        result = self._resolver(http).resolve({"test_name": "Test case"}, {"_tera_summary_source": summary_url})

        self.assertEqual(result["testRunReport"].source_locator, report_url)
        self.assertEqual(http.requests[0][0], allure_directory)

    def test_http_test_run_search_uses_same_directory_for_summary_file(self) -> None:
        summary_url = "https://results.example.test/run/summary.json"
        allure_directory = "https://results.example.test/run/allure-results/"
        report_url = allure_directory + "one-result.json"
        report = json.dumps({"name": "Test case", "labels": []}).encode()
        http = FakeHttp(
            {
                allure_directory: (b"<a href='one-result.json'>report</a>", {}),
                report_url: (report, {}),
            }
        )

        result = self._resolver(http).resolve({"test_name": "Test case"}, {"_tera_summary_source": summary_url})

        self.assertEqual(result["testRunReport"].source_locator, report_url)
        self.assertEqual(http.requests[0][0], allure_directory)

    def test_explicit_http_test_run_path_does_not_fall_back(self) -> None:
        summary_url = "https://results.example.test/run/summary.json"
        selected_url = "https://results.example.test/run/missing.json"
        http = FakeHttp({selected_url: (json.dumps({"name": "Other"}).encode(), {})})

        result = self._resolver(http).resolve(
            {
                "test_name": "Expected",
                "testRunReport": {"path": "missing.json", "isAvailable": True},
            },
            {"_tera_summary_source": summary_url},
        )

        self.assertIsNone(result["testRunReport"])
        self.assertEqual([request[0] for request in http.requests], [selected_url])

    def test_explicit_http_test_run_404_does_not_fall_back(self) -> None:
        class MissingHttp:
            def __init__(self) -> None:
                self.requests: list[str] = []

            def __call__(self, locator, headers, timeout):
                del headers, timeout
                self.requests.append(locator)
                raise TestInputResolutionError("missing")

        http = MissingHttp()
        resolver = self._resolver(http)  # type: ignore[arg-type]
        summary_url = "https://results.example.test/run/summary.json"
        selected_url = "https://results.example.test/run/missing.json"

        with self.assertRaisesRegex(TestInputResolutionError, "missing"):
            resolver.resolve(
                {
                    "test_name": "Expected",
                    "testRunReport": {"path": "missing.json"},
                },
                {"_tera_summary_source": summary_url},
            )

        self.assertEqual(http.requests, [selected_url])

    def test_local_explicit_test_run_path_does_not_search_allure(self) -> None:
        with tempfile.TemporaryDirectory() as temp_directory:
            root = Path(temp_directory)
            summary = root / "summary.json"
            summary.write_text("{}", encoding="utf-8")
            allure = root / "allure-results"
            allure.mkdir()
            (allure / "matching-result.json").write_text(json.dumps({"name": "Expected"}), encoding="utf-8")
            resolver = self._resolver(FakeHttp({}))

            result = resolver.resolve(
                {
                    "test_name": "Expected",
                    "testRunReport": {
                        "path": "missing-result.json",
                        "isAvailable": True,
                    },
                },
                {"_tera_summary_source": str(summary)},
            )

        self.assertIsNone(result["testRunReport"])

    def test_local_windows_drive_scheme_is_not_treated_as_remote(self) -> None:
        self.assertIsNone(_locator_scheme(r"C:\missing\case.spec.ts"))

    def test_explicit_test_case_locator_from_other_source_is_not_searched(self) -> None:
        resolver = self._resolver(FakeHttp({}))
        report = json.dumps({"labels": [{"name": "suite", "value": "CreateRca.spec.ts"}]}).encode()
        resolver._find_local_named = lambda *args: self.fail(  # type: ignore[attr-defined]
            "must not search another source"
        )
        self.assertIsNone(
            resolver._find_local_test_case(
                InputFile("/run/allure-results/result.json", report),
                "/run/summary.json",
                {"testCase": {"path": "s3://bucket/case.spec.ts"}},
            )
        )

    def test_explicit_test_description_path_takes_priority(self) -> None:
        resolver = self._resolver(FakeHttp({}))
        resolver._download_repository_file = lambda path: b"description"  # type: ignore[method-assign]
        resolver._list_repository_tree = lambda path: self.fail(  # type: ignore[method-assign]
            "explicit path must not trigger name search"
        )

        found = resolver._find_test_description(
            {"testDescription": {"path": "TestGeneration/tests/TestDesign/desc.md"}}
        )
        missing = resolver._find_test_description(
            {
                "testDescription": {"path": ""},
            }
        )

        self.assertEqual(found.content, b"description")
        self.assertIsNone(missing)

    def test_gitlab_description_locator_is_resolved_when_summary_is_local(self) -> None:
        resolver = self._resolver(FakeHttp({}))
        locator = (
            "https://git.example.test/group/project/-/blob/master/"
            "TestGeneration/tests/TestDesign/case-test-description.md"
        )
        downloaded: list[str] = []

        def _fake_download(path: str) -> bytes:
            downloaded.append(path)
            return b"description"

        resolver._download_repository_file = _fake_download  # type: ignore[method-assign]
        test_case = InputFile("TestGeneration/tests/TestScenario/case.spec.ts", b"case")

        found = resolver.resolve_test_description(
            test_case,
            {"testDescription": {"path": locator}},
            {"_tera_summary_source": "C:/data/summary.json"},
        )

        self.assertEqual(downloaded, ["TestGeneration/tests/TestDesign/case-test-description.md"])
        self.assertEqual(found.content, b"description")

    def test_explicit_description_url_rejects_unconfigured_host(self) -> None:
        resolver = self._resolver(FakeHttp({}))
        test_case = InputFile("case.spec.ts", b"case")

        with self.assertRaisesRegex(TestInputResolutionError, "configured GitLab host"):
            resolver.resolve_test_description(
                test_case,
                {"testDescription": "https://other.example/case.md"},
                {"_tera_summary_source": "local-summary.json"},
            )

    def test_missing_explicit_test_description_does_not_fall_back_to_search(
        self,
    ) -> None:
        resolver = self._resolver(FakeHttp({}))
        resolver._download_repository_file = lambda path: (_ for _ in ()).throw(  # type: ignore[method-assign]
            _GitLabPathNotFound(path)
        )
        resolver._list_repository_tree = lambda path: self.fail(  # type: ignore[method-assign]
            "missing explicit path must not trigger name search"
        )
        test_case = InputFile(
            "https://git.example.test/group/project/-/blob/master/case.spec.ts",
            b"test case",
        )

        self.assertIsNone(
            resolver._find_test_description(
                {"testDescription": {"path": "TestGeneration/tests/TestDesign/missing.md"}},
                test_case,
            )
        )

    def test_gitlab_test_description_search_uses_test_case_stem_and_first_path(
        self,
    ) -> None:
        resolver = self._resolver(FakeHttp({}))
        resolver._list_repository_tree = lambda path: [  # type: ignore[method-assign]
            {"type": "blob", "path": f"{path}/z/FOO.SPEC-later.md"},
            {"type": "blob", "path": f"{path}/a/foo.spec-test-description.md"},
            {"type": "blob", "path": f"{path}/b/foo.spec-extra.md"},
            {"type": "blob", "path": f"{path}/c/foo.spec.ts-test-description.md"},
        ]
        downloaded: list[str] = []

        def download(path: str) -> bytes:
            downloaded.append(path)
            return b"description"

        resolver._download_repository_file = download
        test_case = InputFile(
            "https://git.example.test/group/project/-/blob/master/TestGeneration/tests/TestScenario/Foo.spec.ts",
            b"test case",
        )

        found = resolver._find_test_description({}, test_case)

        self.assertEqual(
            downloaded,
            ["TestGeneration/tests/TestDesign/a/foo.spec-test-description.md"],
        )
        self.assertEqual(found.content, b"description")
        self.assertTrue(found.source_locator.endswith("foo.spec-test-description.md"))

    def test_gitlab_test_description_search_returns_none_when_not_found(self) -> None:
        resolver = self._resolver(FakeHttp({}))
        resolver._list_repository_tree = lambda path: [  # type: ignore[method-assign]
            {"type": "blob", "path": f"{path}/unrelated.md"}
        ]
        test_case = InputFile(
            "https://git.example.test/group/project/-/blob/master/case.spec.ts",
            b"test case",
        )

        self.assertIsNone(resolver._find_test_description({}, test_case))

    def test_gitlab_test_description_search_propagates_tree_errors(self) -> None:
        resolver = self._resolver(FakeHttp({}))

        def fail_search(path: str) -> list[dict[str, object]]:
            raise TestInputResolutionError("GitLab search failed")

        resolver._list_repository_tree = fail_search  # type: ignore[method-assign]
        test_case = InputFile(
            "https://git.example.test/group/project/-/blob/master/case.spec.ts",
            b"test case",
        )

        with self.assertRaisesRegex(TestInputResolutionError, "GitLab search failed"):
            resolver._find_test_description({}, test_case)

    def test_gitlab_test_description_download_disappearance_is_an_error(self) -> None:
        resolver = self._resolver(FakeHttp({}))
        resolver._list_repository_tree = lambda path: [  # type: ignore[method-assign]
            {"type": "blob", "path": f"{path}/case.spec-test-description.md"}
        ]
        resolver._download_repository_file = lambda path: (_ for _ in ()).throw(  # type: ignore[method-assign]
            _GitLabPathNotFound(path)
        )
        test_case = InputFile(
            "https://git.example.test/group/project/-/blob/master/case.spec.ts",
            b"test case",
        )

        with self.assertRaisesRegex(TestInputResolutionError, "disappeared"):
            resolver._find_test_description({}, test_case)

    def test_local_test_description_search_uses_test_design_path(self) -> None:
        resolver = self._resolver(FakeHttp({}))
        design_root = resolver.project_root / "TestGeneration" / "tests" / "TestDesign"
        design_root.mkdir(parents=True)
        (design_root / "unrelated.md").write_text("ignore", encoding="utf-8")
        (design_root / "Foo.spec-test-description.md").write_bytes(b"description")
        test_case = InputFile("TestGeneration/tests/TestScenario/Foo.spec.ts", b"case")

        found = resolver._find_local_test_description({}, "local-summary.json", test_case)

        self.assertEqual(found.content, b"description")
        self.assertTrue(found.source_locator.endswith("Foo.spec-test-description.md"))

    def test_local_missing_explicit_test_description_does_not_search_by_name(
        self,
    ) -> None:
        resolver = self._resolver(FakeHttp({}))
        design_root = resolver.project_root / "TestGeneration" / "tests" / "TestDesign"
        design_root.mkdir(parents=True)
        (design_root / "Foo.spec-test-description.md").write_bytes(b"description")
        summary = Path(self.temporary_directory.name) / "summary.json"
        summary.write_text("{}", encoding="utf-8")
        test_case = InputFile("TestGeneration/tests/TestScenario/Foo.spec.ts", b"case")

        found = resolver._find_local_test_description(
            {"testDescription": {"path": "missing.md"}},
            str(summary),
            test_case,
        )

        self.assertIsNone(found)

    def test_explicit_gitlab_test_case_path_does_not_fall_back_to_name_search(self) -> None:
        explicit_path = (
            "https://git.example.test/group/project/-/blob/master/TestGeneration/tests/TestScenario/missing.spec.ts"
        )
        gitlab_raw = (
            "https://git.example.test/api/v4/projects/group%2Fproject/"
            "repository/files/TestGeneration%2Ftests%2FTestScenario%2Fmissing.spec.ts/"
            "raw?ref=master"
        )
        resolver = self._resolver(FakeHttp({}))
        resolver.http_get = FakeHttp({gitlab_raw: (b"", {})})  # type: ignore[method-assign]
        resolver._download_repository_file = lambda path: (_ for _ in ()).throw(  # type: ignore[method-assign]
            TestInputResolutionError("missing explicit file")
        )
        resolver._find_test_case = lambda content: self.fail(  # type: ignore[method-assign]
            "must not search by suite after explicit path"
        )
        test_run = json.dumps({"name": "Test case", "labels": []}).encode()
        allure_listing = "https://results.example.test/run/allure-results/"
        result_url = allure_listing + "test-result.json"
        resolver.http_get = FakeHttp(
            {
                allure_listing: (b"<a href='test-result.json'>result</a>", {}),
                result_url: (test_run, {}),
            }
        )

        with self.assertRaisesRegex(TestInputResolutionError, "missing explicit file"):
            resolver.resolve(
                {
                    "test_name": "Test case",
                    "testCase": {"path": explicit_path},
                },
                {"_tera_summary_source": "https://results.example.test/run/summary.json"},
            )

    def test_local_summary_resolves_all_inputs_only_from_local_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temp_directory:
            root = Path(temp_directory)
            summary = root / "run" / "email-notification-generated" / "summary.json"
            summary.parent.mkdir(parents=True)
            summary.write_text("{}", encoding="utf-8")
            allure_directory = root / "run" / "allure-results"
            allure_directory.mkdir()
            report = allure_directory / "matched-result.json"
            report.write_text(json.dumps({"name": "Expected", "labels": []}), encoding="utf-8")
            test_case = root / "case.spec.ts"
            test_case.write_text("test case", encoding="utf-8")
            description = root / "description.md"
            description.write_text("description", encoding="utf-8")
            resolver = self._resolver(FakeHttp({}))

            result = resolver.resolve(
                {
                    "test_name": "Expected",
                    "testCase": {"path": str(test_case), "isAvailable": True},
                    "testDescription": {
                        "path": str(description),
                        "isAvailable": True,
                    },
                },
                {"_tera_summary_source": str(summary)},
            )

        self.assertEqual(result["testRunReport"].source_locator, str(report.resolve()))
        self.assertEqual(result["testCase"].content, b"test case")
        self.assertEqual(result["testDescription"].content, b"description")

    def test_s3_test_run_uses_s3_source_and_gitlab_test_case(self) -> None:
        class S3Stub:
            def __init__(self) -> None:
                self.listed: list[tuple[str, str]] = []

            @staticmethod
            def _parse_locator(locator: str) -> tuple[str, str]:
                bucket, key = locator[5:].split("/", 1)
                return bucket, key

            def list_objects(self, bucket: str, prefix: str) -> list[str]:
                self.listed.append((bucket, prefix))
                return [prefix + "one-result.json"]

            def get_object(self, _bucket: str, _key: str) -> bytes:
                return json.dumps({"name": "Expected", "labels": []}).encode()

        s3 = S3Stub()
        resolver = AllureGitLabTestInputResolver(Config(self.config_path), http_get=FakeHttp({}), s3_adapter=s3)
        resolver._find_test_case = lambda content: InputFile(  # type: ignore[method-assign]
            "https://git.example.test/group/project/-/blob/master/TestGeneration/tests/TestScenario/case.spec.ts",
            b"case",
        )
        resolver._find_test_case_dependencies = lambda test_case: []  # type: ignore[method-assign]
        resolver._find_test_description = lambda test, test_case=None: None  # type: ignore[method-assign]

        result = resolver.resolve(
            {"test_name": "Expected"},
            {"_tera_summary_source": ("s3://bucket/run/email-notification-generated/summary.json")},
        )

        self.assertEqual(
            result["testRunReport"].source_locator,
            "s3://bucket/run/allure-results/one-result.json",
        )
        self.assertEqual(s3.listed, [("bucket", "run/allure-results/")])
        self.assertTrue(result["testCase"].source_locator.startswith("https://git."))

    def test_s3_explicit_test_run_missing_does_not_search_allure(self) -> None:
        class S3Stub:
            listed = False

            @staticmethod
            def _parse_locator(locator: str) -> tuple[str, str]:
                bucket, key = locator[5:].split("/", 1)
                return bucket, key

            def get_object(self, _bucket: str, _key: str) -> bytes:
                raise S3ObjectNotFoundError("missing")

            def list_objects(self, _bucket: str, _prefix: str) -> list[str]:
                self.listed = True
                return []

        s3 = S3Stub()
        resolver = AllureGitLabTestInputResolver(Config(self.config_path), http_get=FakeHttp({}), s3_adapter=s3)
        result = resolver._find_s3_test_run(
            "Expected",
            "s3://bucket/run/summary.json",
            {"testRunReport": {"path": "missing.json", "isAvailable": True}},
        )

        self.assertIsNone(result)
        self.assertFalse(s3.listed)

    def test_finds_matching_allure_report_and_cloned_test_case(self) -> None:
        summary_url = (
            "https://results.example.test/Result/CI-Ivory/2026-12-03/11-42-08/"
            "email-notification-generated/email-notification-results-generated.json"
        )
        allure_directory = "https://results.example.test/Result/CI-Ivory/2026-12-03/11-42-08/allure-results/"
        first_report_url = allure_directory + "a-result.json"
        matched_report_url = allure_directory + "b-result.json"
        listing = b"<a href='a-result.json'>a</a><a href='b-result.json'>b</a><a href='ignore.json'>ignore</a>"
        first_report = json.dumps({"name": "Other test", "labels": []}).encode()
        matched_report = json.dumps(
            {
                "name": "Create RCA with postpaid billing account",
                "labels": [{"name": "suite", "value": "CreateRca.spec.ts"}],
            }
        ).encode()
        test_case = b"test source"
        http = FakeHttp(
            {
                allure_directory: (listing, {}),
                first_report_url: (first_report, {}),
                matched_report_url: (matched_report, {}),
            }
        )
        resolver = self._resolver(http)
        analysis_directory = Path(self.temporary_directory.name) / "analysis" / "analysis-id"
        analysis_directory.mkdir(parents=True)
        clone_directory = analysis_directory / "clone"

        def fake_clone(*args, **kwargs):
            command = args[0]
            if command[1] == "clone":
                (clone_directory / ".git").mkdir(parents=True)
            elif command[1:3] == ["ls-tree", "-d"]:
                return SimpleNamespace(stdout="TestGeneration\n")
            elif command[1:3] == ["sparse-checkout", "init"]:
                pass
            elif command[1:3] == ["sparse-checkout", "set"]:
                pass
            elif command[1] == "checkout":
                scenario_path = clone_directory / "TestGeneration/tests/TestScenario/CreateRca.spec.ts"
                scenario_path.parent.mkdir(parents=True)
                scenario_path.write_bytes(test_case)
                description_path = (
                    clone_directory / "TestGeneration/tests/TestDesign/CreateRca.spec-test-description.md"
                )
                description_path.parent.mkdir(parents=True)
                description_path.write_bytes(b"test description")
            else:
                self.fail(f"Unexpected git command: {command}")

        with patch("src.sources.test_input_resolver.subprocess.run", side_effect=fake_clone):
            resolver.prepare_repository(analysis_directory, {"_tera_summary_source": summary_url})
        result = resolver.resolve(
            {"test_name": "Create RCA with postpaid billing account"},
            {"_tera_summary_source": summary_url},
        )

        self.assertEqual(result["testRunReport"].source_locator, matched_report_url)
        self.assertEqual(result["testRunReport"].content, matched_report)
        self.assertEqual(result["testCase"].content, test_case)
        self.assertIn("CreateRca.spec.ts", result["testCase"].source_locator)
        self.assertEqual(result["testDescription"].content, b"test description")
        self.assertTrue(result["testDescription"].source_locator.endswith("CreateRca.spec-test-description.md"))
        self.assertEqual(result["testCaseDependencies"], [])
        self.assertEqual(
            [locator for locator, _ in http.requests],
            [allure_directory, first_report_url, matched_report_url],
        )

    def test_exact_name_must_match(self) -> None:
        summary_url = "https://results.example.test/run/email-notification-results-generated.json"
        listing_url = "https://results.example.test/run/allure-results/"
        report_url = listing_url + "one-result.json"
        http = FakeHttp(
            {
                listing_url: (b"<a href='one-result.json'>file</a>", {}),
                report_url: (json.dumps({"name": "Test case extra"}).encode(), {}),
            }
        )

        result = self._resolver(http).resolve({"test_name": "Test case"}, {"_tera_summary_source": summary_url})

        self.assertIsNone(result["testRunReport"])
        self.assertIsNone(result["testCase"])

    def test_multiple_same_named_test_cases_are_not_selected_arbitrarily(self) -> None:
        resolver = self._resolver(FakeHttp({}))
        report = json.dumps({"labels": [{"name": "suite", "value": "CreateRca.spec.ts"}]}).encode()
        resolver._list_repository_tree = lambda path: [
            {"type": "blob", "path": f"{path}/CreateRca.spec.ts"},
            {"type": "blob", "path": f"{path}/nested/CreateRca.spec.ts"},
        ]

        with self.assertRaisesRegex(TestInputResolutionError, "Multiple GitLab"):
            resolver._find_test_case(report)

    def test_direct_project_imports_are_resolved_and_external_imports_skipped(self) -> None:
        resolver = self._resolver(FakeHttp({}))
        test_case = InputFile(
            "https://git.example.test/group/project/-/blob/master/TestGeneration/tests/TestScenario/CreateRca.spec.ts",
            b"""
import type { Page } from '@playwright/test';
import { TagHelper } from 'TestGeneration/SharedRuntime/TagHelper';
import { CustomerOnboardingWorkflow } from '../Business/CustomerOnboardingWorkflow';
import { Missing } from '../Business/Missing';
""",
        )

        resolver._repository_root_contains = lambda name: (
            name
            in {
                "TestGeneration",
                "@playwright",
            }
        )
        resolver._list_repository_tree = lambda path, **kwargs: {
            "TestGeneration/SharedRuntime": [
                {
                    "type": "blob",
                    "path": "TestGeneration/SharedRuntime/TagHelper.ts",
                }
            ],
            "TestGeneration/tests/Business": [
                {
                    "type": "blob",
                    "path": "TestGeneration/tests/Business/CustomerOnboardingWorkflow.ts",
                }
            ],
            "TestGeneration/tests/Business/Missing": [],
        }.get(path, [])
        downloaded: list[str] = []

        def download(path: str) -> bytes:
            downloaded.append(path)
            return f"// {path}".encode()

        resolver._download_repository_file = download

        dependencies = resolver._find_test_case_dependencies(test_case)

        self.assertEqual(
            downloaded,
            [
                "TestGeneration/SharedRuntime/TagHelper.ts",
                "TestGeneration/tests/Business/CustomerOnboardingWorkflow.ts",
            ],
        )
        self.assertEqual(len(dependencies), 2)
        self.assertIn("TagHelper.ts", dependencies[0].source_locator)
        self.assertIn("CustomerOnboardingWorkflow.ts", dependencies[1].source_locator)

    def test_gitlab_imports_are_resolved_recursively_without_duplicates_or_cycles(self) -> None:
        resolver = self._resolver(FakeHttp({}))
        test_case = InputFile(
            "https://git.example.test/group/project/-/blob/master/TestGeneration/tests/TestScenario/CreateRca.spec.ts",
            b"import { A } from '../Business/A';\nimport { B } from '../Business/B';\n",
        )
        resolver._list_repository_tree = lambda path, **kwargs: {
            "TestGeneration/tests/Business": [
                {"type": "blob", "path": "TestGeneration/tests/Business/A.ts"},
                {"type": "blob", "path": "TestGeneration/tests/Business/B.ts"},
                {"type": "blob", "path": "TestGeneration/tests/Business/C.ts"},
            ],
        }.get(path, [])
        resolver._download_repository_file = lambda path: {
            "TestGeneration/tests/Business/A.ts": (b"import { C } from './C';\nimport { B } from './B';\n"),
            "TestGeneration/tests/Business/B.ts": b"import { A } from './A';\n",
            "TestGeneration/tests/Business/C.ts": b"export const C = true;\n",
        }[path]

        dependencies = resolver._find_test_case_dependencies(test_case)
        graph_dependencies, dependency_graph = resolver._find_test_case_dependencies_with_graph(test_case)

        paths = [resolver._repository_path_from_locator(item.source_locator) for item in dependencies]
        self.assertEqual(graph_dependencies, dependencies)
        self.assertEqual(
            paths,
            [
                "TestGeneration/tests/Business/A.ts",
                "TestGeneration/tests/Business/B.ts",
                "TestGeneration/tests/Business/C.ts",
            ],
        )
        graph_by_path = {
            resolver._repository_path_from_locator(node["sourceLocator"]): [
                resolver._repository_path_from_locator(locator) for locator in node["imports"]
            ]
            for node in dependency_graph
        }
        self.assertEqual(
            graph_by_path,
            {
                "TestGeneration/tests/TestScenario/CreateRca.spec.ts": [
                    "TestGeneration/tests/Business/A.ts",
                    "TestGeneration/tests/Business/B.ts",
                ],
                "TestGeneration/tests/Business/A.ts": [
                    "TestGeneration/tests/Business/C.ts",
                    "TestGeneration/tests/Business/B.ts",
                ],
                "TestGeneration/tests/Business/B.ts": ["TestGeneration/tests/Business/A.ts"],
                "TestGeneration/tests/Business/C.ts": [],
            },
        )

    def test_local_imports_can_resolve_outside_test_case_search_root(self) -> None:
        resolver = self._resolver(FakeHttp({}))
        scenario_directory = resolver.project_root / "TestGeneration" / "tests" / "TestScenario"
        shared_directory = resolver.project_root / "SharedRuntime"
        business_directory = resolver.project_root / "TestGeneration" / "tests" / "Business"
        scenario_directory.mkdir(parents=True)
        shared_directory.mkdir(parents=True)
        business_directory.mkdir(parents=True)

        test_case_path = scenario_directory / "CreateRca.spec.ts"
        test_case_path.write_text(
            "import { TagHelper } from 'TestGeneration/SharedRuntime/TagHelper';\n"
            "import { Runtime } from 'SharedRuntime/Runtime';\n"
            "import { Workflow } from '../Business/Workflow';\n"
            "import { External } from '@playwright/test';\n"
            "import { Missing } from '../Business/Missing';\n",
            encoding="utf-8",
        )
        (shared_directory / "TagHelper.ts").write_text("export {};", encoding="utf-8")
        test_generation_shared = resolver.project_root / "TestGeneration" / "SharedRuntime"
        test_generation_shared.mkdir(parents=True)
        (test_generation_shared / "TagHelper.ts").write_text("export {};", encoding="utf-8")
        (shared_directory / "Runtime.ts").write_text("export {};", encoding="utf-8")
        (business_directory / "Workflow.ts").write_text("export {};", encoding="utf-8")

        dependencies = resolver._find_local_test_case_dependencies(
            InputFile(str(test_case_path), test_case_path.read_bytes())
        )

        self.assertEqual(
            {item.source_locator for item in dependencies},
            {
                str((test_generation_shared / "TagHelper.ts").resolve()),
                str((shared_directory / "Runtime.ts").resolve()),
                str((business_directory / "Workflow.ts").resolve()),
            },
        )

    def test_local_imports_are_resolved_recursively_without_duplicates_or_cycles(self) -> None:
        resolver = self._resolver(FakeHttp({}))
        source_directory = resolver.project_root / "TestGeneration" / "tests" / "TestScenario"
        source_directory.mkdir(parents=True)
        case_path = source_directory / "Case.spec.ts"
        first_path = source_directory / "First.ts"
        second_path = source_directory / "Second.ts"
        third_path = source_directory / "Third.ts"
        case_path.write_text(
            "import { First } from './First';\nimport { Second } from './Second';\n",
            encoding="utf-8",
        )
        first_path.write_text(
            "import { Third } from './Third';\nimport { Second } from './Second';\n",
            encoding="utf-8",
        )
        second_path.write_text("import { First } from './First';\n", encoding="utf-8")
        third_path.write_text("export const Third = true;\n", encoding="utf-8")

        dependencies = resolver._find_local_test_case_dependencies(InputFile(str(case_path), case_path.read_bytes()))

        self.assertEqual(
            [Path(item.source_locator).name for item in dependencies],
            ["First.ts", "Second.ts", "Third.ts"],
        )

    def test_local_import_resolution_rejects_paths_outside_project_root(self) -> None:
        resolver = self._resolver(FakeHttp({}))
        outside = Path(self.temporary_directory.name).parent / "outside-dependency.ts"
        outside.write_text("export {};", encoding="utf-8")
        self.addCleanup(outside.unlink)
        test_case_path = resolver.project_root / "TestGeneration" / "tests" / "TestScenario" / "case.spec.ts"

        self.assertIsNone(resolver._resolve_local_import("../../../../../../outside-dependency", str(test_case_path)))

    def test_import_path_resolution_uses_test_case_parent_for_relative_paths(self) -> None:
        self.assertEqual(
            AllureGitLabTestInputResolver._resolve_import_path(
                "../Business/CustomerOnboardingWorkflow",
                "TestGeneration/tests/TestScenario/CreateRca.spec.ts",
            ),
            "TestGeneration/tests/Business/CustomerOnboardingWorkflow",
        )
        self.assertEqual(
            AllureGitLabTestInputResolver._resolve_import_path(
                "@playwright/test",
                "TestGeneration/tests/TestScenario/CreateRca.spec.ts",
            ),
            "@playwright/test",
        )


if __name__ == "__main__":
    unittest.main()
