"""Source adapters used to retrieve summary reports from local or remote inputs."""

from __future__ import annotations

import json
import os
import posixpath
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from http.client import HTTPMessage
from pathlib import Path
from typing import IO, Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import boto3
from botocore.exceptions import BotoCoreError, ClientError


class SourceAdapterError(Exception):
    """Raised when a source cannot be resolved or read."""


class UnsupportedSourceError(SourceAdapterError):
    """Raised when no registered adapter supports a source locator."""


class _HttpObjectNotFound(SourceAdapterError):
    """Raised when an HTTP locator returns 404."""


@dataclass(frozen=True)
class RetrievedSource:
    """An input file retrieved by a source adapter.

    ``source_locator`` identifies the retrieved file: a canonical absolute
    path for a local source, or the remote URL for HTTP and S3 sources.
    """

    source_locator: str
    file_name: str
    content: bytes


class SourceAdapter(Protocol):
    """Interface implemented by local, HTTP, S3, or other source adapters."""

    def supports(self, locator: str) -> bool:
        """Return whether this adapter can handle ``locator``."""

    def fetch(self, locator: str) -> RetrievedSource:
        """Read a source file identified by ``locator``."""


_WINDOWS_DRIVE_PATH = re.compile(r"^[a-zA-Z]:[\\/]")
_SUMMARY_FILE_NAMES = frozenset(
    {
        "email-notification-results-generated",
        "email-notification-results-generated.json",
        "summary-test-run-report",
        "summary-test-run-report.json",
    }
)
_SUMMARY_FILE_STEMS = frozenset(name.removesuffix(".json") for name in _SUMMARY_FILE_NAMES)
_REMOTE_SCHEMES = frozenset({"http", "https", "s3"})


class _HttpsDowngradeGuard(HTTPRedirectHandler):
    """Do not follow a redirect from HTTPS to unencrypted HTTP."""

    def redirect_request(
        self,
        req: Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> Request | None:
        if _locator_scheme(req.full_url) == "https" and _locator_scheme(newurl) != "https":
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _DirectoryLinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.casefold() != "a":
            return
        href = next((value for name, value in attrs if name.casefold() == "href"), None)
        if href:
            self.hrefs.append(href)


def _locator_scheme(locator: str) -> str | None:
    """Return a URI scheme without treating a Windows drive as one."""
    if _WINDOWS_DRIVE_PATH.match(locator):
        return None
    parsed = urlsplit(locator)
    return parsed.scheme.casefold() or None


class LocalSourceAdapter:
    """Read a summary JSON file or locate one within a local directory.

    Direct files are accepted as provided. For a directory, only the known
    summary report filenames are considered; an ambiguous directory is
    rejected rather than selecting an arbitrary report.
    """

    def supports(self, locator: str) -> bool:
        scheme = _locator_scheme(locator)
        return scheme is None or scheme == "file"

    def fetch_file(self, locator: str) -> RetrievedSource:
        """Read exactly one local file without applying summary discovery rules."""
        if not self.supports(locator):
            raise UnsupportedSourceError(f"Local source adapter cannot handle locator '{locator}'.")
        path = self._path_from_locator(locator)
        try:
            if not path.is_file():
                raise SourceAdapterError(f"Local source is not a file: '{path}'.")
            selected = path.resolve(strict=True)
            return RetrievedSource(str(selected), selected.name, selected.read_bytes())
        except OSError as exc:
            raise SourceAdapterError(f"Cannot read local source file '{path}': {exc}") from exc

    def fetch(self, locator: str) -> RetrievedSource:
        """Read a summary file identified by a local path or ``file`` URI.

        The returned source_locator is the canonical absolute path of the
        selected file, which may differ from the locator as passed: the
        input may use 8.3 short names, symlinks, or relative segments.
        """
        if not isinstance(locator, str) or not locator.strip():
            raise SourceAdapterError("A non-empty local source path is required.")

        path = self._path_from_locator(locator)
        selected = self._resolve_source(path)
        try:
            content = selected.read_bytes()
        except OSError as exc:
            raise SourceAdapterError(f"Cannot read local source file '{selected}': {exc}") from exc

        return RetrievedSource(
            source_locator=str(selected.resolve()),
            file_name=selected.name,
            content=content,
        )

    @staticmethod
    def _path_from_locator(locator: str) -> Path:
        if _locator_scheme(locator) == "file":
            parsed = urlsplit(locator)
            if parsed.netloc and parsed.netloc.casefold() != "localhost":
                # On Windows this is a UNC path; on other systems it is
                # represented with the conventional //host/path form.
                path_text = f"//{parsed.netloc}{unquote(parsed.path)}"
            else:
                path_text = unquote(parsed.path)
                if os.name == "nt" and re.match(r"^/[a-zA-Z]:/", path_text):
                    path_text = path_text[1:]
            return Path(path_text).expanduser()
        return Path(locator).expanduser()

    def _resolve_source(self, path: Path) -> Path:
        if path.is_file():
            return path

        if path.is_dir():
            return self._find_summary_in_directory(path)

        # A locator may omit the .json extension while the actual file has it.
        if not path.suffix:
            with_json_suffix = path.with_name(f"{path.name}.json")
            if with_json_suffix.is_file():
                return with_json_suffix

        raise SourceAdapterError(f"Local source does not exist or is not a file/directory: '{path}'.")

    @staticmethod
    def _find_summary_in_directory(directory: Path) -> Path:
        candidates: list[Path] = []

        def raise_walk_error(error: OSError) -> None:
            raise SourceAdapterError(f"Cannot search local source directory '{directory}': {error}") from error

        try:
            for current, dir_names, file_names in os.walk(
                directory,
                followlinks=False,
                onerror=raise_walk_error,
            ):
                # Do not recurse into symlinked directories.
                current_path = Path(current)
                dir_names[:] = [name for name in dir_names if not (current_path / name).is_symlink()]
                for file_name in file_names:
                    if file_name.casefold() in _SUMMARY_FILE_NAMES:
                        candidate = current_path / file_name
                        if candidate.is_file() and not candidate.is_symlink():
                            candidates.append(candidate)
        except OSError as exc:
            raise SourceAdapterError(f"Cannot search local source directory '{directory}': {exc}") from exc

        candidates.sort(key=lambda item: str(item).casefold())
        if not candidates:
            names = ", ".join(sorted(_SUMMARY_FILE_NAMES))
            raise SourceAdapterError(f"No summary report was found under '{directory}'. Expected one of: {names}.")
        if len(candidates) > 1:
            displayed = ", ".join(str(candidate) for candidate in candidates[:5])
            suffix = " ..." if len(candidates) > 5 else ""
            raise SourceAdapterError(
                f"Multiple summary reports were found under '{directory}': "
                f"{displayed}{suffix}. Pass the exact report file path."
            )
        return candidates[0]


class HttpSourceAdapter:
    """Download a file or find a known summary in an HTTP(S) directory."""

    def __init__(self, *, timeout_seconds: float = 60) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be greater than zero.")
        self.timeout_seconds = timeout_seconds

    def supports(self, locator: str) -> bool:
        parsed = urlsplit(locator)
        return parsed.scheme.casefold() in {"http", "https"} and bool(parsed.netloc)

    def fetch(self, locator: str) -> RetrievedSource:
        if not self.supports(locator):
            raise UnsupportedSourceError(f"HTTP source adapter cannot handle locator '{locator}'.")

        parsed_locator = urlsplit(locator)
        path = parsed_locator.path
        file_name = unquote(Path(path.rstrip("/")).name).casefold()
        if path.casefold().endswith(".json"):
            content, final_locator = self._download(locator)
            if not self._is_summary_json(content):
                raise SourceAdapterError(f"HTTP source '{locator}' is not a summary JSON object.")
            return self._retrieved(final_locator, content)

        if path and not path.endswith("/") and Path(path).suffix:
            raise SourceAdapterError(f"HTTP summary locator '{locator}' must be a JSON file or directory.")

        known_stem = path and not path.endswith("/") and file_name in _SUMMARY_FILE_STEMS
        if known_stem:
            try:
                content, final_locator = self._download(locator)
            except _HttpObjectNotFound:
                pass
            else:
                if self._is_summary_json(content):
                    return self._retrieved(final_locator, content)
                if final_locator.rstrip("/") == locator.rstrip("/"):
                    final_locator = final_locator.rstrip("/") + "/"
                return self._find_summary_in_directory(locator, final_locator, content)

            candidate = parsed_locator._replace(path=path + ".json").geturl()
            try:
                content, final_locator = self._download(candidate)
            except _HttpObjectNotFound:
                raise SourceAdapterError(f"No summary report was found at '{candidate}'.") from None
            if not self._is_summary_json(content):
                raise SourceAdapterError(f"HTTP source '{final_locator}' is not a summary JSON object.")
            return self._retrieved(final_locator, content)

        if path and not path.endswith("/"):
            try:
                content, final_locator = self._download(locator)
            except _HttpObjectNotFound:
                pass
            else:
                if self._is_summary_json(content):
                    return self._retrieved(final_locator, content)
                if final_locator.rstrip("/") == locator.rstrip("/"):
                    final_locator = final_locator.rstrip("/") + "/"
                return self._find_summary_in_directory(locator, final_locator, content)

        directory_locator = locator if path.endswith("/") else parsed_locator._replace(path=path + "/").geturl()
        try:
            content, final_locator = self._download(directory_locator)
        except _HttpObjectNotFound:
            raise SourceAdapterError(f"No summary report was found under HTTP source '{locator}'.") from None
        return self._find_summary_in_directory(locator, final_locator, content)

    def fetch_file(self, locator: str) -> RetrievedSource:
        """Download exactly one HTTP(S) file without summary-specific validation."""
        if not self.supports(locator):
            raise UnsupportedSourceError(f"HTTP source adapter cannot handle locator '{locator}'.")
        content, final_locator = self._download(locator)
        if not unquote(Path(urlsplit(final_locator).path.rstrip("/")).name):
            raise SourceAdapterError("HTTP source locator must identify a file.")
        return self._retrieved(final_locator, content)

    def _download(self, locator: str) -> tuple[bytes, str]:
        request = Request(locator, headers={"User-Agent": "TERA/1.0"})
        try:
            opener = build_opener(_HttpsDowngradeGuard())
            with opener.open(request, timeout=self.timeout_seconds) as response:
                final_locator = response.geturl()
                if _locator_scheme(locator) == "https" and _locator_scheme(final_locator) != "https":
                    raise SourceAdapterError("HTTPS source redirected to a non-HTTPS locator.")
                content = response.read()
                return content, final_locator
        # keep the already-typed error unwrapped
        except SourceAdapterError:  # pylint: disable=try-except-raise
            raise
        except HTTPError as exc:
            if exc.code == 404:
                raise _HttpObjectNotFound(f"HTTP source '{locator}' was not found.") from exc
            raise SourceAdapterError(f"Cannot download HTTP source '{locator}': {exc}") from exc
        except (URLError, TimeoutError, OSError, ValueError) as exc:
            raise SourceAdapterError(f"Cannot download HTTP source '{locator}': {exc}") from exc

    def _find_summary_in_directory(
        self,
        original_locator: str,
        directory_locator: str,
        initial_content: bytes,
    ) -> RetrievedSource:
        queue = [(directory_locator, initial_content, 0)]
        visited: set[str] = set()
        found: dict[str, tuple[bytes, str]] = {}
        while queue:
            current, listing_content, depth = queue.pop(0)
            normalized = current.rstrip("/") + "/"
            if normalized in visited:
                continue
            visited.add(normalized)
            parser = _DirectoryLinkParser()
            try:
                parser.feed(listing_content.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
            for href in parser.hrefs:
                target = urljoin(normalized, href)
                parsed_target = urlsplit(target)
                parsed_current = urlsplit(normalized)
                if (parsed_target.scheme, parsed_target.netloc) != (
                    parsed_current.scheme,
                    parsed_current.netloc,
                ):
                    continue
                current_path = posixpath.normpath(parsed_current.path)
                target_path = posixpath.normpath(parsed_target.path)
                if not target_path.startswith(current_path.rstrip("/") + "/"):
                    continue
                name = unquote(Path(target_path).name)
                if name.casefold() in _SUMMARY_FILE_NAMES:
                    try:
                        content, final_locator = self._download(target)
                    except _HttpObjectNotFound:
                        continue
                    if self._is_summary_json(content):
                        found[final_locator] = (content, final_locator)
                elif depth < 4 and parsed_target.path.endswith("/"):
                    try:
                        content, final_locator = self._download(target)
                    except _HttpObjectNotFound:
                        continue
                    queue.append((final_locator, content, depth + 1))

        if not found:
            raise SourceAdapterError(f"No summary report was found under HTTP source '{original_locator}'.")
        if len(found) > 1:
            locations = ", ".join(sorted(found)[:5])
            raise SourceAdapterError(f"Multiple summary reports were found under '{original_locator}': {locations}.")
        content, final_locator = next(iter(found.values()))
        return self._retrieved(final_locator, content)

    @staticmethod
    def _is_summary_json(content: bytes) -> bool:
        try:
            return isinstance(json.loads(content), dict)
        except (UnicodeDecodeError, ValueError):
            return False

    @staticmethod
    def _retrieved(selected: str, content: bytes) -> RetrievedSource:
        file_name = unquote(Path(urlsplit(selected).path).name) or "summary.json"
        return RetrievedSource(
            source_locator=selected,
            file_name=file_name,
            content=content,
        )


class S3SourceAdapter:
    """Read an S3 object or find a known summary beneath an S3 prefix."""

    def __init__(
        self,
        *,
        bucket: str | None = None,
        endpoint_url: str | None = None,
        region_name: str | None = None,
        access_key: str | None = None,
        secret_key: str | None = None,
        verify: bool | str = True,
        client: Any | None = None,
    ) -> None:
        self.default_bucket = bucket.strip() if isinstance(bucket, str) and bucket.strip() else None
        self._client = client
        self._client_options = {
            "endpoint_url": endpoint_url or None,
            "region_name": region_name or None,
            "aws_access_key_id": access_key or None,
            "aws_secret_access_key": secret_key or None,
            "verify": verify,
        }

    @property
    def client(self) -> Any:
        if self._client is None:
            self._client = boto3.client("s3", **self._client_options)
        return self._client

    def supports(self, locator: str) -> bool:
        parsed = urlsplit(locator)
        return parsed.scheme.casefold() == "s3" and bool(parsed.netloc or self.default_bucket)

    def fetch(self, locator: str) -> RetrievedSource:
        if not self.supports(locator):
            raise UnsupportedSourceError(f"S3 source adapter cannot handle '{locator}'.")
        bucket, key = self._parse_locator(locator)
        if key and not key.endswith("/"):
            if Path(key).suffix and Path(key).suffix.casefold() != ".json":
                raise SourceAdapterError(f"S3 summary locator 's3://{bucket}/{key}' must be a JSON file or directory.")
            if Path(key).suffix.casefold() == ".json":
                try:
                    content = self._get(bucket, key)
                except _S3ObjectNotFound:
                    raise SourceAdapterError(f"No summary report was found at 's3://{bucket}/{key}'.") from None
                if not self._is_summary_json(content):
                    raise SourceAdapterError(f"S3 object 's3://{bucket}/{key}' is not a summary JSON object.")
                return self._retrieved(bucket, key, content)
            if not Path(key).suffix and Path(key).name.casefold() in _SUMMARY_FILE_STEMS:
                try:
                    stem_content = self._get(bucket, key)
                except _S3ObjectNotFound:
                    stem_content = None
                if stem_content is not None:
                    if not self._is_summary_json(stem_content):
                        raise SourceAdapterError(f"S3 object 's3://{bucket}/{key}' is not a summary JSON object.")
                    return self._retrieved(bucket, key, stem_content)
                suffixed_key = f"{key}.json"
                try:
                    content = self._get(bucket, suffixed_key)
                except _S3ObjectNotFound:
                    raise SourceAdapterError(
                        f"No summary report was found at 's3://{bucket}/{suffixed_key}'."
                    ) from None
                if not self._is_summary_json(content):
                    raise SourceAdapterError(f"S3 object 's3://{bucket}/{suffixed_key}' is not a summary JSON object.")
                return self._retrieved(bucket, suffixed_key, content)
        if key and not key.endswith("/"):
            key = f"{key.rstrip('/')}/"
        prefix = key
        candidates = self._list_summary_keys(bucket, prefix)
        if not candidates:
            raise SourceAdapterError(f"No summary report was found under '{locator}'.")
        if len(candidates) > 1:
            raise SourceAdapterError(
                f"Multiple summary reports were found under '{locator}': " + ", ".join(candidates[:5])
            )
        selected = candidates[0]
        content = self._get(bucket, selected)
        if not self._is_summary_json(content):
            raise SourceAdapterError(f"S3 object 's3://{bucket}/{selected}' is not a summary JSON object.")
        return self._retrieved(bucket, selected, content)

    @staticmethod
    def _is_summary_json(content: bytes) -> bool:
        try:
            return isinstance(json.loads(content), dict)
        except (UnicodeDecodeError, ValueError):
            return False

    def _parse_locator(self, locator: str) -> tuple[str, str]:
        parsed = urlsplit(locator)
        bucket = parsed.netloc or self.default_bucket
        if not bucket:
            raise SourceAdapterError("An S3 bucket must be specified in the locator or config.")
        return bucket, unquote(parsed.path.lstrip("/"))

    def _get(self, bucket: str, key: str) -> bytes:
        try:
            response = self.client.get_object(Bucket=bucket, Key=key)
            return response["Body"].read()
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            if code in {"404", "NoSuchKey", "NotFound"}:
                raise _S3ObjectNotFound(key) from exc
            raise SourceAdapterError(f"Cannot read S3 object 's3://{bucket}/{key}': {exc}") from exc
        except (BotoCoreError, OSError, KeyError) as exc:
            raise SourceAdapterError(f"Cannot read S3 object 's3://{bucket}/{key}': {exc}") from exc

    def _list_summary_keys(self, bucket: str, prefix: str) -> list[str]:
        try:
            paginator = self.client.get_paginator("list_objects_v2")
            keys = {
                item["Key"]
                for page in paginator.paginate(Bucket=bucket, Prefix=prefix)
                for item in page.get("Contents", [])
                if isinstance(item, dict)
                and isinstance(item.get("Key"), str)
                and Path(item["Key"]).name.casefold() in _SUMMARY_FILE_NAMES
            }
        except (BotoCoreError, ClientError, KeyError, TypeError) as exc:
            raise SourceAdapterError(f"Cannot list S3 prefix 's3://{bucket}/{prefix}': {exc}") from exc
        return sorted(keys)

    def list_objects(self, bucket: str, prefix: str) -> list[str]:
        """List object keys under a prefix; errors remain distinguishable from empty results."""
        try:
            paginator = self.client.get_paginator("list_objects_v2")
            return sorted(
                {
                    item["Key"]
                    for page in paginator.paginate(Bucket=bucket, Prefix=prefix)
                    for item in page.get("Contents", [])
                    if isinstance(item, dict) and isinstance(item.get("Key"), str)
                }
            )
        except (BotoCoreError, ClientError, KeyError, TypeError) as exc:
            raise SourceAdapterError(f"Cannot list S3 prefix 's3://{bucket}/{prefix}': {exc}") from exc

    def get_object(self, bucket: str, key: str) -> bytes:
        """Fetch an object for a resolver that already selected its exact key."""
        try:
            return self._get(bucket, key)
        except _S3ObjectNotFound as exc:
            raise S3ObjectNotFoundError(f"S3 object 's3://{bucket}/{key}' was not found.") from exc

    @staticmethod
    def _retrieved(bucket: str, key: str, content: bytes) -> RetrievedSource:
        return RetrievedSource(
            source_locator=f"s3://{bucket}/{key}",
            file_name=Path(key).name,
            content=content,
        )


class _S3ObjectNotFound(Exception):
    pass


class S3ObjectNotFoundError(SourceAdapterError):
    """Raised when a selected S3 object no longer exists."""


class SourceAdapterRegistry:
    """Select a source adapter based on a locator."""

    def __init__(
        self,
        adapters: list[SourceAdapter] | None = None,
        *,
        http_timeout_seconds: float = 60,
        s3_adapter: S3SourceAdapter | None = None,
    ) -> None:
        self._adapters: list[SourceAdapter] = list(
            adapters
            if adapters is not None
            else [
                LocalSourceAdapter(),
                HttpSourceAdapter(timeout_seconds=http_timeout_seconds),
                s3_adapter if s3_adapter is not None else S3SourceAdapter(),
            ]
        )

    def register(self, adapter: SourceAdapter) -> None:
        """Register an adapter; existing adapters retain their precedence."""
        self._adapters.append(adapter)

    def fetch(self, locator: str) -> RetrievedSource:
        if not isinstance(locator, str) or not locator.strip():
            raise SourceAdapterError("A non-empty source locator is required.")

        for adapter in self._adapters:
            if adapter.supports(locator):
                return adapter.fetch(locator)

        scheme = _locator_scheme(locator)
        if scheme in _REMOTE_SCHEMES:
            raise UnsupportedSourceError(f"No source adapter is configured for '{scheme}://' locators.")
        raise UnsupportedSourceError(f"No source adapter supports locator '{locator}'.")
