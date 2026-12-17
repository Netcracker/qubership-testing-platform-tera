"""Resolve a test's Allure report and GitLab TestCase from a summary entry."""

from __future__ import annotations

import base64
import json
import os
import posixpath
import re
import shutil
import subprocess
from collections.abc import Callable, Mapping
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from threading import RLock
from typing import TYPE_CHECKING, Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from src.config.config import Config
from src.sources.adapters import (
    HttpSourceAdapter,
    LocalSourceAdapter,
    RetrievedSource,
    S3ObjectNotFoundError,
    S3SourceAdapter,
    SourceAdapterError,
    _locator_scheme,
)

if TYPE_CHECKING:
    from src.core.workflow import InputFile


class TestInputResolutionError(Exception):
    """Raised when an input search cannot be completed reliably."""

    __test__ = False


class _GitLabPathNotFound(Exception):
    """Raised when GitLab returns 404 for a repository path."""


class _HttpPathNotFound(TestInputResolutionError):
    """Raised when a selected HTTP artifact returns 404."""


class _LinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.hrefs: list[str] = []

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        if tag.casefold() != "a":
            return
        for key, value in attrs:
            if key.casefold() == "href" and value:
                self.hrefs.append(value)


class _NoRedirectHandler(HTTPRedirectHandler):
    """Prevent a GitLab token from being forwarded to a redirect target."""

    def redirect_request(
        self,
        req: Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        del req, fp, code, msg, headers, newurl


def _as_input_file(source_locator: str, content: bytes) -> InputFile:
    # Lazy import: src.core.workflow imports this module at module scope.
    from src.core.workflow import InputFile  # pylint: disable=import-outside-toplevel

    return InputFile(source_locator=source_locator, content=content)


class AllureGitLabTestInputResolver:
    """Find TestRun by exact Allure name and TestCase by its suite label."""

    __test__ = False

    _IMPORT_PATTERN = re.compile(
        r"^\s*import\s+(?:type\s+)?"
        r"(?:(?:[\w$*{},\s]+?)\s+from\s+)?['\"]([^'\"]+)['\"]",
        re.MULTILINE,
    )
    _MODULE_EXTENSIONS = (
        ".ts",
        ".tsx",
        ".mts",
        ".cts",
        ".d.ts",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".json",
    )

    def __init__(
        self,
        config: Config,
        *,
        http_get: Callable[[str, Mapping[str, str] | None, float], tuple[bytes, Mapping[str, str]]] | None = None,
        s3_adapter: S3SourceAdapter | None = None,
    ) -> None:
        self.config = config
        download = config.get("download", {})
        if not isinstance(download, dict):
            raise ValueError("The 'download' configuration must be a mapping.")
        timeout = download.get("timeout_seconds", 60)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise ValueError("download.timeout_seconds must be greater than zero.")
        self.timeout_seconds = float(timeout)
        self.http_get = http_get or self._http_get

        git = config.section("git")
        self.git_url = self._required_string(git, "url").rstrip("/")
        if urlsplit(self.git_url).scheme.casefold() != "https":
            raise ValueError("git.url must use HTTPS to protect the GitLab token.")
        self.project_path = self._required_string(git, "project_path").strip("/")
        if not self.project_path or any(part in {".", ".."} for part in self.project_path.split("/")):
            raise ValueError("git.project_path must be a repository path without dot components.")
        self.branch = self._required_string(git, "branch")
        token = git.get("token")
        self.git_token = token.strip() if isinstance(token, str) else ""
        self.test_case_paths = self._configured_paths(config, "test_case_path")
        self.test_design_paths = self._configured_paths(config, "test_design_path")
        config_directory = config.path.resolve().parent
        self.project_root = (
            config_directory.parent if config_directory.name.casefold() == "config" else config_directory
        )
        self.local_adapter = LocalSourceAdapter()
        self.http_adapter = HttpSourceAdapter(timeout_seconds=self.timeout_seconds)
        s3_config = config.section("s3")
        verify_ssl = s3_config.get("verify_ssl", True)
        self.s3_adapter = (
            s3_adapter
            if s3_adapter is not None
            else S3SourceAdapter(
                bucket=s3_config.get("bucket"),
                endpoint_url=s3_config.get("endpoint_url"),
                region_name=s3_config.get("region"),
                access_key=s3_config.get("access_key"),
                secret_key=s3_config.get("secret_key"),
                verify=verify_ssl if isinstance(verify_ssl, (bool, str)) else True,
            )
        )
        self._repository_tree_cache: dict[str, list[dict[str, Any]]] = {}
        self._repository_cache_lock = RLock()
        self._clone_directory: Path | None = None

    def prepare_repository(self, analysis_directory: Path, summary: Mapping[str, Any]) -> None:
        """Create the analysis-local shallow clone for remote summaries."""
        self._clone_directory = None
        _, summary_scheme = self._summary_context(summary)
        if summary_scheme not in {"http", "https", "s3"}:
            return

        analysis_path = analysis_directory.resolve()
        clone_directory = analysis_path / "clone"
        if clone_directory.is_symlink():
            raise TestInputResolutionError("Analysis clone path must not be a symbolic link.")
        if clone_directory.exists():
            if clone_directory.resolve().parent != analysis_path:
                raise TestInputResolutionError("Analysis clone path escapes its analysis directory.")
            git_metadata = clone_directory / ".git"
            completion_marker = git_metadata / "tera-clone-complete"
            if not git_metadata.is_symlink() and completion_marker.is_file() and not completion_marker.is_symlink():
                self._clone_directory = clone_directory.resolve()
                with self._repository_cache_lock:
                    self._repository_tree_cache.clear()
                return
            if (clone_directory / ".git").is_dir():
                shutil.rmtree(clone_directory)
            else:
                raise TestInputResolutionError("Analysis clone path exists but is not a Git repository.")
        if not self.git_token:
            raise TestInputResolutionError("Set GITLAB_TOKEN to clone the private GitLab project.")

        encoded_project_path = quote(self.project_path, safe="/")
        clone_url = f"{self.git_url}/{encoded_project_path}.git"
        parsed_git_url = urlsplit(self.git_url)
        auth_scope = f"http.{parsed_git_url.scheme}://{parsed_git_url.netloc}/.extraHeader"
        credentials = base64.b64encode(f"oauth2:{self.git_token}".encode()).decode("ascii")
        environment = os.environ.copy()
        for name in tuple(environment):
            if name.startswith("GIT_TRACE") or name == "GIT_CURL_VERBOSE":
                environment.pop(name)
        environment.pop("GIT_CONFIG_PARAMETERS", None)
        environment.update(
            {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": auth_scope,
                "GIT_CONFIG_VALUE_0": f"Authorization: Basic {credentials}",
                "GIT_TERMINAL_PROMPT": "0",
            }
        )
        try:
            subprocess.run(
                [
                    "git",
                    "clone",
                    "--depth",
                    "1",
                    "--filter=blob:none",
                    "--single-branch",
                    "--branch",
                    self.branch,
                    "--no-tags",
                    "--no-checkout",
                    clone_url,
                    str(clone_directory),
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
                env=environment,
            )
            test_generation_path = subprocess.run(
                ["git", "ls-tree", "-d", "--name-only", "HEAD", "--", "TestGeneration"],
                check=True,
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
                env=environment,
                cwd=clone_directory,
            ).stdout.splitlines()
            if "TestGeneration" in test_generation_path:
                subprocess.run(
                    ["git", "sparse-checkout", "init", "--no-cone"],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=self.timeout_seconds,
                    env=environment,
                    cwd=clone_directory,
                )
                subprocess.run(
                    ["git", "sparse-checkout", "set", "--no-cone", "TestGeneration/"],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=self.timeout_seconds,
                    env=environment,
                    cwd=clone_directory,
                )
            subprocess.run(
                ["git", "checkout", "HEAD"],
                check=True,
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
                env=environment,
                cwd=clone_directory,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            if clone_directory.exists() and not clone_directory.is_symlink():
                shutil.rmtree(clone_directory, ignore_errors=True)
            raise TestInputResolutionError("Cannot clone the configured GitLab repository.") from exc

        git_metadata = clone_directory / ".git"
        if not git_metadata.is_dir() or git_metadata.is_symlink():
            shutil.rmtree(clone_directory, ignore_errors=True)
            raise TestInputResolutionError("Git clone completed without creating a repository.")
        try:
            (clone_directory / ".git" / "tera-clone-complete").write_text("complete\n", encoding="utf-8")
        except OSError as exc:
            shutil.rmtree(clone_directory, ignore_errors=True)
            raise TestInputResolutionError("Cannot mark the Git clone as complete.") from exc
        self._clone_directory = clone_directory.resolve()
        with self._repository_cache_lock:
            self._repository_tree_cache.clear()

    def cleanup_repository(self, analysis_directory: Path) -> None:
        """Remove this analysis' clone after REPORT, if it exists."""
        analysis_path = analysis_directory.resolve()
        clone_directory = analysis_path / "clone"
        if clone_directory.is_symlink():
            raise TestInputResolutionError("Analysis clone path must not be a symbolic link.")
        if clone_directory.exists():
            if clone_directory.resolve().parent != analysis_path:
                raise TestInputResolutionError("Analysis clone path escapes its analysis directory.")
            if (clone_directory / ".git").is_dir():
                shutil.rmtree(clone_directory)
        self._clone_directory = None

    def load_provided_input(
        self,
        locator: str,
        phase: str,
        test: Mapping[str, Any],
    ) -> InputFile:
        """Load an explicitly supplied PREPARE file from a local path or URL."""
        if not isinstance(locator, str) or not locator.strip():
            raise TestInputResolutionError("A non-empty source locator is required.")
        scheme = _locator_scheme(locator)
        if scheme in {None, "file"}:
            retrieved = self.local_adapter.fetch_file(locator)
        elif scheme in {"http", "https"}:
            parsed = urlsplit(locator)
            git_url = urlsplit(self.git_url)
            is_configured_gitlab = (parsed.scheme, parsed.netloc) == (git_url.scheme, git_url.netloc)
            repository_path = self._gitlab_repository_path(locator) if is_configured_gitlab else None
            if repository_path is not None:
                try:
                    content = self._download_repository_file(repository_path)
                except _GitLabPathNotFound as exc:
                    raise TestInputResolutionError("Provided GitLab input was not found.") from exc
                retrieved = RetrievedSource(
                    source_locator=self._repository_web_locator(repository_path),
                    file_name=Path(repository_path).name,
                    content=content,
                )
            else:
                retrieved = self.http_adapter.fetch_file(locator)
        else:
            raise TestInputResolutionError("Provided input must be a local path or HTTP(S) URL.")

        if phase == "TEST_RUN":
            report = self._parse_test_run(retrieved.content)
            if report.get("name") != test.get("test_name"):
                raise TestInputResolutionError("Provided TestRun does not match the selected test case.")
        elif phase not in {"TEST_CASE", "DESCRIPTION"}:
            raise TestInputResolutionError(f"Unsupported provided-input phase '{phase}'.")
        return _as_input_file(retrieved.source_locator, retrieved.content)

    @staticmethod
    def _configured_paths(config: Config, key: str) -> list[str]:
        value = config.get(key, config.get(key.lower(), []))
        if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
            raise ValueError(f"{key} must be a YAML list of strings.")
        if any(not item.strip() for item in value):
            raise ValueError(f"{key} must not contain empty path entries.")
        return list(value)

    def resolve(
        self,
        test: Mapping[str, Any],
        summary: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        test_run = self.resolve_test_run(test, summary)
        test_case = self.resolve_test_case(test_run, test, summary)
        dependencies = self.resolve_test_case_dependencies(test_case)
        test_description = self.resolve_test_description(test_case, test, summary)
        return {
            "testRunReport": test_run,
            "testCase": test_case,
            "testCaseDependencies": dependencies,
            "testDescription": test_description,
        }

    def resolve_test_run(
        self,
        test: Mapping[str, Any],
        summary: Mapping[str, Any],
    ) -> InputFile | None:
        """Resolve only the TestRun report for one summary entry."""
        test_name = test.get("test_name")
        if not isinstance(test_name, str) or not test_name.strip():
            raise TestInputResolutionError("Summary test entry has no non-empty test_name for Allure matching.")

        summary_locator, summary_scheme = self._summary_context(summary)
        if summary_scheme in {"", "file"}:
            return self._find_local_test_run(test_name, summary_locator, test)
        if summary_scheme in {"http", "https"}:
            return self._find_test_run(test_name, summary_locator, test)
        return self._find_s3_test_run(test_name, summary_locator, test)

    def resolve_test_case(
        self,
        test_run: InputFile | None,
        test: Mapping[str, Any],
        summary: Mapping[str, Any],
    ) -> InputFile | None:
        """Resolve only the TestCase, using the previously resolved TestRun."""
        summary_locator, summary_scheme = self._summary_context(summary)
        if summary_scheme in {"", "file"}:
            return self._find_local_test_case(test_run, summary_locator, test)
        explicit = self._artifact_path(test.get("testCase"))
        if explicit is not None:
            return self._find_explicit_gitlab_artifact(explicit)
        return self._find_test_case(test_run.content) if test_run is not None else None

    def resolve_test_case_dependencies(self, test_case: InputFile | None) -> list[InputFile]:
        """Resolve direct TestCase imports for the TestCase preparation step."""
        dependencies, _ = self.resolve_test_case_dependencies_with_graph(test_case)
        return dependencies

    def resolve_test_case_dependencies_with_graph(
        self,
        test_case: InputFile | None,
    ) -> tuple[list[InputFile], list[dict[str, Any]]]:
        """Resolve reachable imports and their direct edges from the TestCase."""
        if test_case is None:
            return [], []
        if _locator_scheme(test_case.source_locator) in {None, "file"}:
            return self._find_local_test_case_dependencies_with_graph(test_case)
        return self._find_test_case_dependencies_with_graph(test_case)

    def resolve_test_description(
        self,
        test_case: InputFile | None,
        test: Mapping[str, Any],
        summary: Mapping[str, Any],
    ) -> InputFile | None:
        """Resolve only the TestDescription, using the previously found TestCase."""
        summary_locator, summary_scheme = self._summary_context(summary)
        explicit = self._artifact_path(test.get("testDescription"))
        if explicit is not None:
            explicit_scheme = _locator_scheme(explicit)
            if explicit_scheme in {"http", "https"}:
                parsed = urlsplit(explicit)
                git_url = urlsplit(self.git_url)
                if (parsed.scheme, parsed.netloc) != (git_url.scheme, git_url.netloc):
                    raise TestInputResolutionError(
                        "An explicit TestDescription URL must use the configured GitLab host."
                    )
                repository_path = self._gitlab_repository_path(explicit)
                if repository_path is None:
                    raise TestInputResolutionError(
                        "Explicit TestDescription URL is not a configured GitLab file locator."
                    )
                return self._download_test_description(repository_path)
            if explicit_scheme in {None, "file"}:
                path = self._local_candidate(explicit, summary_locator, self.test_design_paths)
                if path is None:
                    return None
                return _as_input_file(str(path.resolve()), self._read_local_file(path))
            raise TestInputResolutionError("Explicit TestDescription locator must be a local path or GitLab URL.")
        if summary_scheme in {"", "file"}:
            return self._find_local_test_description(test, summary_locator, test_case)
        if test_case is not None and _locator_scheme(test_case.source_locator) in {None, "file"}:
            local_description = self._find_local_test_description(test, summary_locator, test_case)
            if local_description is not None:
                return local_description
        return self._find_test_description(test, test_case)

    def _download_test_description(self, repository_path: str) -> InputFile:
        try:
            content = self._download_repository_file(repository_path)
        except _GitLabPathNotFound as exc:
            raise TestInputResolutionError(
                "Selected GitLab TestDescription disappeared before it could be downloaded."
            ) from exc
        return _as_input_file(self._repository_web_locator(repository_path), content)

    @staticmethod
    def _summary_context(summary: Mapping[str, Any]) -> tuple[str, str]:
        summary_locator = summary.get("_tera_summary_source")
        if not isinstance(summary_locator, str) or not summary_locator.strip():
            raise TestInputResolutionError("The summary source URL is unavailable for test input lookup.")
        summary_scheme = _locator_scheme(summary_locator) or ""
        if summary_scheme not in {"", "file", "http", "https", "s3"}:
            raise TestInputResolutionError(f"Unsupported summary source scheme '{summary_scheme}'.")
        return summary_locator, summary_scheme

    def _find_local_test_run(self, test_name: str, summary_locator: str, test: Mapping[str, Any]) -> InputFile | None:
        explicit = self._artifact_path(test.get("testRunReport"))
        if explicit is not None:
            explicit_scheme = _locator_scheme(explicit)
            if explicit_scheme not in {None, "file"}:
                raise TestInputResolutionError("An explicit TestRun locator for a local summary must be a local path.")
            explicit_path = self._local_candidate(explicit, summary_locator, [])
            if explicit_path is None:
                return None
            content = self._read_local_file(explicit_path)
            report = self._parse_test_run(content)
            if report.get("name") != test_name:
                return None
            return _as_input_file(str(explicit_path.resolve()), content)
        summary_path = self.local_adapter._path_from_locator(summary_locator)
        if not summary_path.is_file():
            try:
                summary_path = self.local_adapter._resolve_source(summary_path)
            except SourceAdapterError as exc:
                raise TestInputResolutionError(str(exc)) from exc
        summary_parent = summary_path.parent
        run_root = (
            summary_parent.parent
            if summary_parent.name.casefold() == "email-notification-generated"
            else summary_parent
        )
        allure_directory = run_root / "allure-results"
        if not allure_directory.is_dir():
            return None
        candidates = sorted(
            path for path in allure_directory.glob("*-result.json") if path.is_file() and not path.is_symlink()
        )
        for path in candidates:
            content = self._read_local_file(path)
            try:
                report = json.loads(content)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise TestInputResolutionError(f"Local Allure result '{path}' is not valid JSON: {exc}") from exc
            if not isinstance(report, dict):
                raise TestInputResolutionError(f"Local Allure result '{path}' must contain a JSON object.")
            if report.get("name") == test_name:
                return _as_input_file(str(path.resolve()), content)
        return None

    def _find_local_test_case(
        self,
        test_run: InputFile | None,
        summary_locator: str,
        test: Mapping[str, Any],
    ) -> InputFile | None:
        explicit = self._artifact_path(test.get("testCase"))
        if explicit is not None:
            if _locator_scheme(explicit) not in {None, "file"}:
                return None
            explicit_path = self._local_candidate(explicit, summary_locator, self.test_case_paths)
            if explicit_path is None:
                return None
            return _as_input_file(str(explicit_path.resolve()), self._read_local_file(explicit_path))
        if test_run is None:
            return None
        test_run_data = self._parse_test_run(test_run.content)
        suite_path = self._suite_path(test_run_data)
        if not suite_path:
            return None
        if Path(suite_path).is_absolute() or _locator_scheme(suite_path):
            return None
        roots = self._local_search_roots(summary_locator, self.test_case_paths)
        direct = self._local_candidate(suite_path, summary_locator, self.test_case_paths)
        if direct is not None:
            return _as_input_file(str(direct.resolve()), self._read_local_file(direct))
        normalized_suite_path = suite_path.replace("\\", "/").lstrip("/")
        local_suite_path = Path(normalized_suite_path)
        if ".." in local_suite_path.parts:
            return None
        path_matches = []
        if len(local_suite_path.parts) > 1:
            path_matches = [root / local_suite_path for root in roots if (root / local_suite_path).is_file()]
        matches = path_matches
        if not matches and len(local_suite_path.parts) == 1:
            matches = self._local_named_matches(roots, local_suite_path.name)
        if not matches:
            return None
        if len(matches) > 1:
            raise TestInputResolutionError(
                "Multiple local TestCase files named "
                f"'{PurePosixPath(normalized_suite_path).name}' were found: "
                + ", ".join(str(path) for path in matches[:10])
            )
        path = matches[0]
        return _as_input_file(str(path.resolve()), self._read_local_file(path))

    def _find_local_test_case_dependencies(self, test_case: InputFile | None) -> list[InputFile]:
        dependencies, _ = self._find_local_test_case_dependencies_with_graph(test_case)
        return dependencies

    def _find_local_test_case_dependencies_with_graph(
        self,
        test_case: InputFile | None,
    ) -> tuple[list[InputFile], list[dict[str, Any]]]:
        if test_case is None:
            return [], []
        resolved: list[InputFile] = []
        root_path = Path(test_case.source_locator).expanduser()
        if not root_path.is_absolute():
            root_path = self.project_root / root_path
        root_path = root_path.resolve()
        seen_paths = {root_path}
        pending: list[tuple[Path, bytes]] = [(root_path, test_case.content)]
        graph: dict[Path, list[Path]] = {root_path: []}
        pending_index = 0
        while pending_index < len(pending):
            importer_path, importer_content = pending[pending_index]
            pending_index += 1
            for specifier in self._extract_imports(importer_content):
                if specifier.startswith("@"):
                    continue
                candidate = self._resolve_local_import(specifier, str(importer_path))
                if candidate is None or not candidate.is_file() or candidate.is_symlink():
                    continue
                resolved_path = candidate.resolve()
                graph.setdefault(importer_path, []).append(resolved_path)
                graph.setdefault(resolved_path, [])
                if resolved_path in seen_paths:
                    continue
                seen_paths.add(resolved_path)
                content = self._read_local_file(resolved_path)
                resolved.append(_as_input_file(str(resolved_path), content))
                pending.append((resolved_path, content))
        return resolved, [
            {
                "sourceLocator": str(source_path),
                "imports": list(dict.fromkeys(str(path) for path in imported_paths)),
            }
            for source_path, imported_paths in graph.items()
        ]

    def _find_local_test_description(
        self,
        test: Mapping[str, Any],
        summary_locator: str,
        test_case: InputFile | None = None,
    ) -> InputFile | None:
        explicit = self._artifact_path(test.get("testDescription"))
        if explicit:
            if _locator_scheme(explicit) not in {None, "file"}:
                return None
            candidate = self._local_candidate(explicit, summary_locator, self.test_design_paths)
            if candidate is None:
                return None
            return _as_input_file(str(candidate.resolve()), self._read_local_file(candidate))
        if test_case is None:
            return None

        test_case_name = self._test_case_stem(test_case)
        if not test_case_name:
            return None

        roots: list[Path] = []
        for configured_path in self.test_design_paths:
            root = Path(configured_path).expanduser()
            if not root.is_absolute():
                root = self.project_root / root
            if root.is_dir():
                roots.append(root.resolve())

        matches = sorted(
            {
                candidate.resolve()
                for root in roots
                for candidate in root.rglob("*")
                if candidate.is_file()
                and not candidate.is_symlink()
                and test_case_name.casefold() in candidate.name.casefold()
                and "test-description" in candidate.name.casefold()
            },
            key=str,
        )
        if not matches:
            return None
        selected = matches[0]
        return _as_input_file(str(selected), self._read_local_file(selected))

    def _find_test_description(
        self,
        test: Mapping[str, Any],
        test_case: InputFile | None = None,
    ) -> InputFile | None:
        explicit = self._artifact_path(test.get("testDescription"))
        if explicit:
            exact_path = self._gitlab_repository_path(explicit)
            if exact_path is None:
                return None
            try:
                content = self._download_repository_file(exact_path)
            except _GitLabPathNotFound:
                return None
            return _as_input_file(self._repository_web_locator(exact_path), content)
        if test_case is None:
            return None
        if self._clone_directory is None and not self.git_token:
            raise TestInputResolutionError("Set GITLAB_TOKEN to search the private GitLab project.")

        test_case_name = self._test_case_stem(test_case)
        if not test_case_name:
            return None

        matches: set[str] = set()
        for configured_path in self.test_design_paths:
            root_path = configured_path.replace("\\", "/").strip("/")
            for entry in self._list_repository_tree(root_path):
                repository_path = entry.get("path")
                if (
                    entry.get("type") == "blob"
                    and isinstance(repository_path, str)
                    and repository_path.startswith(root_path + "/")
                    and test_case_name.casefold() in PurePosixPath(repository_path).name.casefold()
                    and "test-description" in PurePosixPath(repository_path).name.casefold()
                ):
                    matches.add(repository_path)

        if not matches:
            return None
        selected_path = min(matches)
        return self._download_test_description(selected_path)

    def _find_s3_test_run(self, test_name: str, summary_locator: str, test: Mapping[str, Any]) -> InputFile | None:
        explicit = self._artifact_path(test.get("testRunReport"))
        if explicit is not None and _locator_scheme(explicit) == "s3":
            bucket, key = self.s3_adapter._parse_locator(explicit)
            summary_bucket, _ = self.s3_adapter._parse_locator(summary_locator)
            if bucket != summary_bucket:
                raise TestInputResolutionError("S3 TestRun report must be in the summary bucket.")
            try:
                content = self.s3_adapter.get_object(bucket, key)
            except S3ObjectNotFoundError:
                return None
            except SourceAdapterError as exc:
                raise TestInputResolutionError(str(exc)) from exc
            report = self._parse_test_run(content)
            return _as_input_file(explicit, content) if report.get("name") == test_name else None
        bucket, summary_key = self.s3_adapter._parse_locator(summary_locator)
        if explicit is not None:
            if _locator_scheme(explicit) == "s3":
                raise TestInputResolutionError(
                    "An explicit TestRun locator for an S3 summary must use the same bucket key space."
                )
            if _locator_scheme(explicit):
                raise TestInputResolutionError(
                    "An explicit TestRun locator for an S3 summary must be a relative key or an S3 URI."
                )
            explicit_key = posixpath.normpath(posixpath.join(posixpath.dirname(summary_key), explicit))
            if explicit_key.startswith("../") or explicit_key == "..":
                raise TestInputResolutionError("S3 TestRun locator must stay within the summary bucket.")
            try:
                content = self.s3_adapter.get_object(bucket, explicit_key)
            except S3ObjectNotFoundError:
                return None
            except SourceAdapterError as exc:
                raise TestInputResolutionError(str(exc)) from exc
            report = self._parse_test_run(content)
            return _as_input_file(f"s3://{bucket}/{explicit_key}", content) if report.get("name") == test_name else None
        summary_parent = PurePosixPath(summary_key).parent
        run_root = (
            summary_parent.parent
            if summary_parent.name.casefold() == "email-notification-generated"
            else summary_parent
        )
        prefix = f"{run_root.as_posix().rstrip('/')}/allure-results/"
        try:
            keys = [key for key in self.s3_adapter.list_objects(bucket, prefix) if key.endswith("-result.json")]
        except SourceAdapterError as exc:
            raise TestInputResolutionError(str(exc)) from exc
        keys = [key for key in keys if key.startswith(prefix)]
        for key in sorted(keys):
            try:
                content = self.s3_adapter.get_object(bucket, key)
            except S3ObjectNotFoundError:
                continue
            except SourceAdapterError as exc:
                raise TestInputResolutionError(str(exc)) from exc
            try:
                report = json.loads(content)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise TestInputResolutionError(
                    f"S3 Allure result 's3://{bucket}/{key}' is not valid JSON: {exc}"
                ) from exc
            if isinstance(report, dict) and report.get("name") == test_name:
                return _as_input_file(f"s3://{bucket}/{key}", content)
        return None

    @staticmethod
    def _parse_test_run(content: bytes) -> dict[str, Any]:
        try:
            report = json.loads(content)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise TestInputResolutionError(f"TestRun report is not valid JSON: {exc}") from exc
        if not isinstance(report, dict):
            raise TestInputResolutionError("TestRun report must contain a JSON object.")
        return report

    @staticmethod
    def _suite_path(test_run: Mapping[str, Any]) -> str | None:
        labels = test_run.get("labels")
        if not isinstance(labels, list):
            return None
        value = next(
            (label.get("value") for label in labels if isinstance(label, dict) and label.get("name") == "suite"),
            None,
        )
        return value.strip() if isinstance(value, str) and value.strip() else None

    @staticmethod
    def _artifact_path(value: Any) -> str | None:
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, Mapping):
            path = value.get("path") or value.get("source") or value.get("url")
            return path.strip() if isinstance(path, str) and path.strip() else None
        return None

    def _gitlab_repository_path(self, locator: str) -> str | None:
        parsed = urlsplit(locator)
        git_url = urlsplit(self.git_url)
        if parsed.scheme and (parsed.scheme, parsed.netloc) != (
            git_url.scheme,
            git_url.netloc,
        ):
            return None
        path = unquote(parsed.path if parsed.scheme else locator)
        if parsed.scheme and f"/{self.project_path}/-/" not in path:
            return None
        for marker in (
            f"/{self.project_path}/-/blob/{self.branch}/",
            f"/{self.project_path}/-/raw/{self.branch}/",
        ):
            if marker in path:
                return path.partition(marker)[2]
        normalized = path.replace("\\", "/").lstrip("/")
        roots = [root.replace("\\", "/").strip("/") for root in [*self.test_case_paths, *self.test_design_paths]]
        if any(normalized == root or normalized.startswith(root + "/") for root in roots):
            return normalized
        return None

    def _local_search_roots(self, summary_locator: str, configured: list[str]) -> list[Path]:
        summary_path = self.local_adapter._path_from_locator(summary_locator)
        try:
            if not summary_path.is_file():
                summary_path = self.local_adapter._resolve_source(summary_path)
        except SourceAdapterError as exc:
            raise TestInputResolutionError(str(exc)) from exc
        summary_parent = summary_path.parent
        run_root = (
            summary_parent.parent
            if summary_parent.name.casefold() == "email-notification-generated"
            else summary_parent
        )
        roots = [run_root]
        for configured_path in configured:
            path = Path(configured_path).expanduser()
            if not path.is_absolute():
                path = self.project_root / path
            if path.is_dir():
                roots.append(path.resolve())
        return list(dict.fromkeys(path for path in roots if path.is_dir()))

    @staticmethod
    def _local_named_matches(roots: list[Path], names: str | list[str]) -> list[Path]:
        accepted = {names} if isinstance(names, str) else set(names)
        matches: set[Path] = set()
        for root in roots:
            for candidate in root.rglob("*"):
                if candidate.is_file() and not candidate.is_symlink() and candidate.name in accepted:
                    matches.add(candidate.resolve())
        return sorted(matches, key=lambda path: str(path).casefold())

    def _local_candidate(
        self,
        locator: str,
        summary_locator: str,
        configured: list[str] | None = None,
    ) -> Path | None:
        path = self.local_adapter._path_from_locator(locator)
        if path.is_absolute():
            if path.is_file() and not path.is_symlink():
                return path
            return None
        if _locator_scheme(locator) not in {None, "file"}:
            return None
        configured_paths = self.test_design_paths if configured is None else configured
        if _locator_scheme(summary_locator) in {None, "file"}:
            search_roots = self._local_search_roots(summary_locator, configured_paths)
            summary_path = self.local_adapter._path_from_locator(summary_locator)
            candidate_roots = [summary_path.parent, *search_roots]
        else:
            candidate_roots = [self.project_root]
            for configured_path in configured_paths:
                root = Path(configured_path).expanduser()
                if not root.is_absolute():
                    root = self.project_root / root
                if root.is_dir():
                    candidate_roots.append(root.resolve())
        candidate_roots = list(dict.fromkeys(root.resolve() for root in candidate_roots if root.is_dir()))
        for candidate_root in candidate_roots:
            candidate = candidate_root / locator
            try:
                candidate.resolve().relative_to(candidate_root.resolve())
            except ValueError:
                continue
            if candidate.is_file() and not candidate.is_symlink():
                return candidate
            try:
                resolved = self.local_adapter._resolve_source(candidate)
            except SourceAdapterError:
                continue
            if resolved.is_file() and not resolved.is_symlink():
                return resolved
        return None

    @staticmethod
    def _read_local_file(path: Path) -> bytes:
        try:
            return path.read_bytes()
        except OSError as exc:
            raise TestInputResolutionError(f"Cannot read local file '{path}': {exc}") from exc

    def _resolve_local_import(self, specifier: str, test_case_path: str) -> Path | None:
        normalized = specifier.replace("\\", "/")
        local_test_case_path = Path(test_case_path)
        if not local_test_case_path.is_absolute():
            local_test_case_path = self.project_root / local_test_case_path
        if normalized.startswith("."):
            base = local_test_case_path.parent / normalized
        else:
            base = self.project_root / normalized.lstrip("/")
        base = base.resolve()
        try:
            base.relative_to(self.project_root.resolve())
        except ValueError:
            return None
        if base.is_file():
            return base
        if base.suffix:
            alternatives = [base.with_suffix(ext) for ext in (".ts", ".tsx", ".js", ".jsx", ".json")]
        else:
            alternatives = [base.with_suffix(ext) for ext in (".ts", ".tsx", ".js", ".jsx", ".json")]
            alternatives.extend(base / f"index{ext}" for ext in (".ts", ".tsx", ".js", ".jsx", ".json"))
        return next((item for item in alternatives if item.is_file()), None)

    @staticmethod
    def _empty_resolved_inputs() -> dict[str, Any]:
        return {
            "testRunReport": None,
            "testCase": None,
            "testCaseDependencies": [],
            "testDescription": None,
        }

    def _find_test_run(
        self,
        test_name: str,
        summary_locator: str,
        test: Mapping[str, Any] | None = None,
    ) -> InputFile | None:
        parsed = urlsplit(summary_locator)
        summary_directory = PurePosixPath(parsed.path).parent
        run_directory = (
            summary_directory.parent
            if summary_directory.name.casefold() == "email-notification-generated"
            else summary_directory
        )
        explicit = self._artifact_path(test.get("testRunReport")) if test else None
        if explicit is not None:
            explicit_scheme = _locator_scheme(explicit)
            if explicit_scheme not in {None, "http", "https"}:
                raise TestInputResolutionError(
                    "An explicit TestRun locator for an HTTP(S) summary must be HTTP(S) or a relative URL."
                )
            explicit_url = explicit if _locator_scheme(explicit) else urljoin(summary_locator, explicit)
            explicit_parsed = urlsplit(explicit_url)
            if (explicit_parsed.scheme, explicit_parsed.netloc) != (
                parsed.scheme,
                parsed.netloc,
            ):
                raise TestInputResolutionError(
                    "An explicit TestRun locator for an HTTP(S) summary must use the same origin."
                )
            try:
                content, _ = self.http_get(explicit_url, None, self.timeout_seconds)
                report = self._parse_test_run(content)
            except _HttpPathNotFound:
                return None
            # keep the typed resolution error unwrapped
            except TestInputResolutionError:  # pylint: disable=try-except-raise
                raise
            if report.get("name") == test_name:
                return _as_input_file(explicit_url, content)
            return None
        allure_directory = run_directory / "allure-results"
        listing_locator = parsed._replace(
            path=f"{allure_directory.as_posix().rstrip('/')}/",
            query="",
            fragment="",
        ).geturl()

        listing_content, _ = self.http_get(listing_locator, None, self.timeout_seconds)
        parser = _LinkParser()
        try:
            parser.feed(listing_content.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise TestInputResolutionError(f"Cannot parse Allure directory listing '{listing_locator}': {exc}") from exc

        candidates = self._allure_candidates(listing_locator, parser.hrefs)
        for locator in candidates:
            content, _ = self.http_get(locator, None, self.timeout_seconds)
            try:
                report = json.loads(content)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise TestInputResolutionError(f"Allure result '{locator}' is not valid JSON: {exc}") from exc
            if not isinstance(report, dict):
                raise TestInputResolutionError(f"Allure result '{locator}' JSON root must be an object.")
            if report.get("name") == test_name:
                return _as_input_file(locator, content)
        return None

    @staticmethod
    def _allure_candidates(listing_locator: str, hrefs: list[str]) -> list[str]:
        listing = urlsplit(listing_locator)
        base_path = listing.path.rstrip("/") + "/"
        candidates: set[str] = set()
        for href in hrefs:
            locator = urljoin(listing_locator, href)
            parsed = urlsplit(locator)
            if (parsed.scheme, parsed.netloc) != (listing.scheme, listing.netloc):
                continue
            if not parsed.path.startswith(base_path):
                continue
            relative_path = parsed.path[len(base_path) :]
            if "/" in relative_path or relative_path in {"", ".", ".."}:
                continue
            if not PurePosixPath(relative_path).name.endswith("-result.json"):
                continue
            candidates.add(parsed._replace(query="", fragment="").geturl())
        return sorted(candidates)

    def _find_test_case(self, test_run_content: bytes) -> InputFile | None:
        try:
            test_run = json.loads(test_run_content)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise TestInputResolutionError(f"TestRun report is not valid JSON: {exc}") from exc
        labels = test_run.get("labels") if isinstance(test_run, dict) else None
        if not isinstance(labels, list):
            raise TestInputResolutionError("TestRun report has no labels array.")
        suite_name = next(
            (label.get("value") for label in labels if isinstance(label, dict) and label.get("name") == "suite"),
            None,
        )
        if not isinstance(suite_name, str) or not suite_name.strip():
            return None
        file_name = PurePosixPath(suite_name.replace("\\", "/")).name

        if self._clone_directory is None and not self.git_token:
            raise TestInputResolutionError("Set GITLAB_TOKEN to search the private GitLab project.")

        matches: list[str] = []
        for configured_path in self.test_case_paths:
            root_path = configured_path.replace("\\", "/").strip("/")
            for entry in self._list_repository_tree(root_path):
                if (
                    entry.get("type") == "blob"
                    and isinstance(entry.get("path"), str)
                    and PurePosixPath(entry["path"]).name == file_name
                    and entry["path"].startswith(root_path + "/")
                ):
                    matches.append(entry["path"])

        matches = sorted(set(matches))
        if not matches:
            return None
        if len(matches) > 1:
            raise TestInputResolutionError(
                f"Multiple GitLab TestCase files named '{file_name}' were found: " + ", ".join(matches[:10])
            )
        path = matches[0]
        try:
            content = self._download_repository_file(path)
        except _GitLabPathNotFound as exc:
            raise TestInputResolutionError(
                f"GitLab TestCase '{path}' disappeared before it could be downloaded."
            ) from exc
        web_locator = (
            self._repository_web_locator(path)
            if self._clone_directory is not None
            else (
                f"{self.git_url}/{quote(self.project_path, safe='/')}/-/blob/"
                f"{quote(self.branch, safe='')}/{quote(path, safe='/')}"
            )
        )
        return _as_input_file(web_locator, content)

    def _find_explicit_gitlab_artifact(self, locator: str) -> InputFile | None:
        if _locator_scheme(locator) not in {None, "https"}:
            return None
        repository_path = self._gitlab_repository_path(locator)
        if repository_path is None:
            return None
        try:
            content = self._download_repository_file(repository_path)
        except _GitLabPathNotFound:
            return None
        return _as_input_file(self._repository_web_locator(repository_path), content)

    def _find_test_case_dependencies(self, test_case: InputFile) -> list[InputFile]:
        dependencies, _ = self._find_test_case_dependencies_with_graph(test_case)
        return dependencies

    def _find_test_case_dependencies_with_graph(
        self,
        test_case: InputFile,
    ) -> tuple[list[InputFile], list[dict[str, Any]]]:
        repository_path = self._repository_path_from_locator(test_case.source_locator)
        if repository_path is None:
            return [], []

        resolved: list[InputFile] = []
        root_path = posixpath.normpath(repository_path)
        seen_paths = {root_path}
        pending: list[tuple[str, bytes]] = [(root_path, test_case.content)]
        graph: dict[str, list[str]] = {root_path: []}
        pending_index = 0
        while pending_index < len(pending):
            importer_path, importer_content = pending[pending_index]
            pending_index += 1
            for specifier in self._extract_imports(importer_content):
                # Scoped package names (for example, @playwright/test) are external
                # dependencies, even if a similarly named directory exists in repo.
                if specifier.startswith("@"):
                    continue
                if not specifier.startswith((".", "/")):
                    first_segment = specifier.replace("\\", "/").split("/", 1)[0]
                    if not self._repository_root_contains(first_segment):
                        continue
                base_path = self._resolve_import_path(specifier, importer_path)
                if base_path is None:
                    continue
                found_path = self._find_import_file(base_path)
                if found_path is None:
                    continue
                found_path = posixpath.normpath(found_path)
                if found_path in seen_paths:
                    graph.setdefault(importer_path, []).append(found_path)
                    continue
                try:
                    content = self._download_repository_file(found_path)
                except _GitLabPathNotFound:
                    # The file may have disappeared between tree listing and download.
                    continue
                seen_paths.add(found_path)
                graph.setdefault(importer_path, []).append(found_path)
                graph.setdefault(found_path, [])
                locator = self._repository_web_locator(found_path)
                resolved.append(_as_input_file(locator, content))
                pending.append((found_path, content))
        return resolved, [
            {
                "sourceLocator": self._repository_web_locator(source_path),
                "imports": [self._repository_web_locator(path) for path in dict.fromkeys(imported_paths)],
            }
            for source_path, imported_paths in graph.items()
        ]

    @classmethod
    def _extract_imports(cls, content: bytes) -> list[str]:
        source = content.decode("utf-8", errors="replace")
        imports: list[str] = []
        for match in cls._IMPORT_PATTERN.finditer(source):
            specifier = match.group(1).strip()
            if specifier and specifier not in imports:
                imports.append(specifier)
        return imports

    def _repository_path_from_locator(self, locator: str) -> str | None:
        path = urlsplit(locator).path
        marker = f"/-/blob/{quote(self.branch, safe='')}/"
        if marker not in path:
            return None
        _, _, repository_path = path.partition(marker)
        repository_path = unquote(repository_path).strip("/")
        return repository_path or None

    def _test_case_stem(self, test_case: InputFile) -> str:
        repository_path = self._repository_path_from_locator(test_case.source_locator)
        source_path = repository_path or test_case.source_locator
        return PurePosixPath(source_path.replace("\\", "/")).stem

    @staticmethod
    def _resolve_import_path(specifier: str, test_case_path: str) -> str | None:
        normalized_specifier = specifier.replace("\\", "/")
        if normalized_specifier.startswith("."):
            parent = str(PurePosixPath(test_case_path).parent)
            candidate = posixpath.normpath(posixpath.join(parent, normalized_specifier))
        else:
            # Non-relative aliases are interpreted from the GitLab repository root.
            candidate = posixpath.normpath(normalized_specifier.lstrip("/"))
        if candidate in {"", ".", ".."} or candidate.startswith("../"):
            return None
        return candidate

    def _find_import_file(self, base_path: str) -> str | None:
        base = PurePosixPath(base_path)
        has_extension = bool(base.suffix)
        parent = str(base.parent)
        if parent in {"", "."}:
            parent = ""
        entries = self._list_repository_tree(
            parent,
            missing_ok=True,
            recursive=False,
        )
        available = {
            entry.get("path") for entry in entries if entry.get("type") == "blob" and isinstance(entry.get("path"), str)
        }

        if has_extension:
            if base_path in available:
                return base_path
            # TypeScript commonly keeps `.js` in import specifiers while the
            # source file in the repository is `.ts`/`.tsx`.
            javascript_extension = base.suffix.casefold()
            if javascript_extension in {".js", ".jsx", ".mjs", ".cjs"}:
                stem = str(base.with_suffix(""))
                for extension in (".ts", ".tsx", ".mts", ".cts"):
                    candidate = f"{stem}{extension}"
                    if candidate in available:
                        return candidate
            return None
        for extension in self._MODULE_EXTENSIONS:
            candidate = f"{base_path}{extension}"
            if candidate in available:
                return candidate

        for extension in (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx"):
            candidate = f"{base_path}{extension}"
            for suffix in (".js", ".jsx", ".mjs", ".cjs"):
                if f"{candidate}{suffix}" in available:
                    return f"{candidate}{suffix}"

        # TypeScript also resolves a directory import to an index module.
        index_entries = self._list_repository_tree(
            base_path,
            missing_ok=True,
            recursive=False,
        )
        index_paths = {
            entry.get("path")
            for entry in index_entries
            if entry.get("type") == "blob" and isinstance(entry.get("path"), str)
        }
        for extension in self._MODULE_EXTENSIONS:
            candidate = f"{base_path}/index{extension}"
            if candidate in index_paths:
                return candidate
        return None

    def _repository_root_contains(self, name: str) -> bool:
        if not name or name in {".", ".."}:
            return False
        return any(
            entry.get("path") == name and entry.get("type") in {"tree", "blob"}
            for entry in self._list_repository_tree("", recursive=False)
        )

    def _repository_web_locator(self, path: str) -> str:
        project_path = quote(self.project_path, safe="/")
        return f"{self.git_url}/{project_path}/-/blob/{quote(self.branch, safe='')}/{quote(path, safe='/')}"

    def _list_repository_tree(
        self,
        path: str,
        *,
        missing_ok: bool = False,
        recursive: bool = True,
    ) -> list[dict[str, Any]]:
        cache_key = f"{path}\0{recursive}"
        with self._repository_cache_lock:
            cached_entries = self._repository_tree_cache.get(cache_key)
        if cached_entries is not None:
            return cached_entries
        if self._clone_directory is not None:
            directory = self._clone_path(path)
            if directory is None or not directory.is_dir():
                if missing_ok:
                    with self._repository_cache_lock:
                        self._repository_tree_cache[cache_key] = []
                    return []
                raise TestInputResolutionError(f"Cloned repository path '{path}' was not found.")
            try:
                if recursive:
                    entries: list[dict[str, Any]] = []

                    def raise_walk_error(error: OSError) -> None:
                        raise error

                    for current, directories, files in os.walk(
                        directory,
                        topdown=True,
                        onerror=raise_walk_error,
                        followlinks=False,
                    ):
                        current_path = Path(current)
                        directories[:] = [
                            name for name in directories if name != ".git" and not (current_path / name).is_symlink()
                        ]
                        entries.extend(
                            {
                                "type": "tree",
                                "path": (current_path / name).relative_to(self._clone_directory).as_posix(),
                            }
                            for name in directories
                        )
                        entries.extend(
                            {
                                "type": "blob",
                                "path": (current_path / name).relative_to(self._clone_directory).as_posix(),
                            }
                            for name in files
                            if not (current_path / name).is_symlink()
                        )
                else:
                    entries = [
                        {
                            "type": "tree" if candidate.is_dir() else "blob",
                            "path": candidate.relative_to(self._clone_directory).as_posix(),
                        }
                        for candidate in directory.iterdir()
                        if candidate.name != ".git"
                        and not candidate.is_symlink()
                        and (candidate.is_dir() or candidate.is_file())
                    ]
            except OSError as exc:
                raise TestInputResolutionError(f"Cannot list cloned repository path '{path}': {exc}") from exc
            with self._repository_cache_lock:
                self._repository_tree_cache[cache_key] = entries
            return entries
        project = quote(self.project_path, safe="")
        endpoint = f"{self.git_url}/api/v4/projects/{project}/repository/tree"
        page = 1
        api_entries: list[dict[str, Any]] = []
        while True:
            query = urlencode(
                {
                    "path": path,
                    "ref": self.branch,
                    "recursive": "true" if recursive else "false",
                    "per_page": "100",
                    "page": str(page),
                }
            )
            headers = self._git_headers()
            try:
                content, response_headers = self.http_get(f"{endpoint}?{query}", headers, self.timeout_seconds)
            except _GitLabPathNotFound:
                if missing_ok:
                    with self._repository_cache_lock:
                        self._repository_tree_cache[cache_key] = []
                    return []
                raise TestInputResolutionError(f"GitLab repository path '{path}' was not found.") from None
            try:
                page_entries = json.loads(content)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise TestInputResolutionError(f"GitLab repository tree response is not valid JSON: {exc}") from exc
            if not isinstance(page_entries, list) or any(not isinstance(entry, dict) for entry in page_entries):
                raise TestInputResolutionError("GitLab repository tree response must be an array of objects.")
            api_entries.extend(page_entries)
            next_page = self._header(response_headers, "X-Next-Page")
            if not next_page:
                with self._repository_cache_lock:
                    self._repository_tree_cache[cache_key] = api_entries
                return api_entries
            try:
                page = int(next_page)
            except ValueError as exc:
                raise TestInputResolutionError(f"GitLab returned an invalid X-Next-Page value: {next_page!r}.") from exc

    def _download_repository_file(self, path: str) -> bytes:
        if self._clone_directory is not None:
            candidate = self._clone_path(path)
            if candidate is None or not candidate.is_file() or candidate.is_symlink():
                raise _GitLabPathNotFound(path)
            return self._read_local_file(candidate)
        project = quote(self.project_path, safe="")
        file_path = quote(path, safe="")
        endpoint = (
            f"{self.git_url}/api/v4/projects/{project}/repository/files/"
            f"{file_path}/raw?{urlencode({'ref': self.branch})}"
        )
        content, _ = self.http_get(endpoint, self._git_headers(), self.timeout_seconds)
        return content

    def _clone_path(self, repository_path: str) -> Path | None:
        """Resolve a repository-relative path without following symlinks out of clone."""
        if self._clone_directory is None:
            return None
        normalized = repository_path.replace("\\", "/")
        relative = PurePosixPath(normalized)
        if relative.is_absolute() or any(part in {".", ".."} for part in relative.parts):
            return None
        candidate = self._clone_directory.joinpath(*relative.parts)
        current = self._clone_directory
        for part in relative.parts:
            current = current / part
            if current.is_symlink():
                return None
        try:
            candidate.resolve().relative_to(self._clone_directory)
        except (OSError, ValueError):
            return None
        return candidate

    def _git_headers(self) -> dict[str, str]:
        if not self.git_token:
            return {"Accept": "application/json"}
        return {"PRIVATE-TOKEN": self.git_token, "Accept": "application/json"}

    @staticmethod
    def _header(headers: Mapping[str, str], name: str) -> str:
        return next(
            (value for key, value in headers.items() if key.casefold() == name.casefold()),
            "",
        )

    @staticmethod
    def _required_string(values: Mapping[str, Any], name: str) -> str:
        value = values.get(name)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"git.{name} must be configured as a non-empty string.")
        return value.strip()

    @staticmethod
    def _http_get(
        locator: str,
        headers: Mapping[str, str] | None,
        timeout_seconds: float,
    ) -> tuple[bytes, Mapping[str, str]]:
        request = Request(locator, headers=dict(headers or {}))
        opener = build_opener(_NoRedirectHandler())
        try:
            with opener.open(request, timeout=timeout_seconds) as response:
                return response.read(), dict(response.headers.items())
        except HTTPError as exc:
            if exc.code == 404 and "/api/v4/projects/" in urlsplit(locator).path:
                raise _GitLabPathNotFound(locator) from exc
            if exc.code == 404:
                raise _HttpPathNotFound(f"HTTP source '{locator}' was not found.") from exc
            raise TestInputResolutionError(f"Cannot retrieve source '{locator}': {exc}") from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise TestInputResolutionError(f"Cannot retrieve source '{locator}': {exc}") from exc
