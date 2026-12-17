"""Sequential Python orchestration for a TERA summary analysis."""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import mimetypes
import re
import threading
import time
import uuid
from copy import deepcopy
from concurrent.futures import CancelledError, Future
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from functools import wraps
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import yaml
from jinja2 import TemplateError
from jsonschema import Draft202012Validator
from referencing import Registry, Resource
from src.agents.llm_client import LLMClient
from src.agents.report_renderer import render_analysis_report
from src.config.config import Config
from src.core.source_ingestion import SummaryIngestionError, SummarySourceIngestor
from src.core.test_scheduler import PriorityTestScheduler, get_process_test_scheduler
from src.core.workflow_events import (
    ConsoleReporter,
    WorkflowEvent,
    WorkflowEventReporter,
    WorkflowEventType,
)
from src.sources.adapters import _locator_scheme
from src.sources.test_input_resolver import (
    AllureGitLabTestInputResolver,
    TestInputResolutionError,
)
from src.storage.local_store import LocalAnalysisStore

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_SCHEMA_ROOT = _PROJECT_ROOT / "docs" / "schemas"
_LOGGER = logging.getLogger("tera")
_ELIGIBLE_STATUSES = {"FAILED", "PARTIAL", "STOPPED"}
_INPUT_PHASES = ("TEST_RUN", "TEST_CASE", "DESCRIPTION")
_LLM_PHASES = (
    "VALIDATE_TEST_CASE",
    "ANALYZE_EXECUTION",
    "CLASSIFY_FAILURE",
)
_TEST_PHASES = (*_INPUT_PHASES, *_LLM_PHASES)
_PROMPT_FILES = {
    "VALIDATE_TEST_CASE": "validate_test_case.md",
    "ANALYZE_EXECUTION": "analyze_execution.md",
    "CLASSIFY_FAILURE": "classify_failure.md",
    "PUBLISH": "publish.md",
}
_PROMPT_FILES_WITHOUT_TEST_DESCRIPTION = {
    "ANALYZE_EXECUTION": "analyze_execution_without_description.md",
    "CLASSIFY_FAILURE": "classify_failure_without_description.md",
}
_SENSITIVE_DEBUG_KEYS = (
    "access_key",
    "api_key",
    "apikey",
    "authorization",
    "credential",
    "password",
    "secret",
    "signature",
    "sig",
    "token",
)
_FILE_CONTENT_KEYS = {
    "content",
    "contents",
    "body",
    "file_content",
    "filecontent",
    "testcase",
    "testrunreport",
    "testdescription",
}


def _is_sensitive_debug_key(key: str) -> bool:
    """Detect credential-like parameter names without matching ordinary words."""
    return any(
        re.search(rf"(?:^|[^a-z0-9]){re.escape(marker)}(?:$|[^a-z0-9])", key.casefold())
        for marker in _SENSITIVE_DEBUG_KEYS
    ) or key.casefold().replace("_", "").replace("-", "").endswith(("apikey", "accesskey"))


def _safe_debug_text(value: str) -> str:
    """Remove common inline credentials from exception diagnostics."""
    return re.sub(
        r"(?i)\b(api[_-]?key|access[_-]?key|token|secret|password|authorization|signature)\s*[:=]\s*([^&\s,;]+)",
        r"\1=<redacted>",
        value,
    )


def _safe_debug_reference(value: str) -> str:
    """Keep file references useful in logs without exposing URL credentials."""
    parts = urlsplit(value)
    if not parts.scheme or not parts.netloc:
        return value
    query = urlencode(
        [
            (
                key,
                "<redacted>" if _is_sensitive_debug_key(key) else item,
            )
            for key, item in parse_qsl(parts.query, keep_blank_values=True)
        ]
    )
    hostname = parts.hostname or ""
    try:
        port = parts.port
    except ValueError:
        port = None
    if port is not None:
        hostname = f"{hostname}:{port}"
    return urlunsplit((parts.scheme, hostname, parts.path, query, parts.fragment))


def _debug_value(value: Any, *, key: str | None = None) -> Any:
    """Create a detailed log representation while omitting file contents/secrets."""
    normalized_key = key.casefold() if key else ""
    if _is_sensitive_debug_key(normalized_key):
        return "<redacted>"
    if normalized_key in {"summary", "summaryentry", "summarycontent"}:
        return "<summary file content omitted>"
    if isinstance(value, InputFile):
        locator = _safe_debug_reference(value.source_locator)
        return {
            "fileName": Path(urlsplit(locator).path).name or Path(locator).name,
            "sourceLocator": locator,
            "content": f"<omitted: {len(value.content)} bytes>",
        }
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, bytes):
        return f"<binary content omitted: {len(value)} bytes>"
    if isinstance(value, str):
        if normalized_key in _FILE_CONTENT_KEYS:
            return f"<content omitted: {len(value)} characters>"
        parts = urlsplit(value)
        if (
            normalized_key in {"source_locator", "sourceref", "ref", "uri", "url"}
            or normalized_key.endswith("path")
            or (parts.scheme and parts.netloc)
        ):
            return _safe_debug_reference(value)
        return value
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        references = value.get("inputRefs")
        if isinstance(references, Mapping):
            for reference in references.values():
                if isinstance(reference, str):
                    parts = urlsplit(reference)
                    return {
                        "fileName": Path(parts.path).name or Path(reference).name,
                        "sourceLocator": _safe_debug_reference(reference),
                        "content": f"<omitted: {len(value)} fields>",
                    }
        for child_key, child_value in value.items():
            name = str(child_key)
            if normalized_key in {"inputs", "contents"} and isinstance(child_value, str):
                result[name] = f"<file content omitted: {len(child_value)} characters>"
            elif normalized_key in {"inputrefs", "refs"}:
                if isinstance(child_value, str):
                    result[name] = _safe_debug_reference(child_value)
                elif isinstance(child_value, (list, tuple)):
                    result[name] = [
                        _safe_debug_reference(item) if isinstance(item, str) else _debug_value(item)
                        for item in child_value
                    ]
                else:
                    result[name] = _debug_value(child_value)
            else:
                result[name] = _debug_value(child_value, key=name)
        return result
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_debug_value(item) for item in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return f"<{type(value).__name__}>"


def _trace_workflow_method(method: Callable[..., Any]) -> Callable[..., Any]:
    """Log a workflow method's description, inputs, outcome, and duration."""
    signature = inspect.signature(method)
    description = inspect.getdoc(method) or "Описание метода отсутствует."
    trace_logger = _LOGGER
    if not method.__module__.startswith("src.core.workflow"):
        trace_logger = logging.getLogger("tera.collaborator")

    @wraps(method)
    def traced(*args: Any, **kwargs: Any) -> Any:
        if not trace_logger.isEnabledFor(logging.DEBUG):
            return method(*args, **kwargs)
        bound = signature.bind(*args, **kwargs)
        bound.apply_defaults()
        parameters = {name: _debug_value(value, key=name) for name, value in bound.arguments.items() if name != "self"}
        instance = bound.arguments.get("self")
        workflow_context: dict[str, Any] = {}
        if instance is not None:
            for attribute, label in (
                ("_active_phase_name", "phase"),
                ("_active_test_case_id", "testCaseId"),
            ):
                thread_context = getattr(instance, "_thread_context", None)
                thread_name = "phase_name" if attribute == "_active_phase_name" else "test_case_id"
                context_value = getattr(thread_context, thread_name, None) or getattr(instance, attribute, None)
                if context_value is not None:
                    workflow_context[label] = context_value
        trace_logger.debug(
            "Метод %s.%s: начало; описание=%s; контекст=%s; параметры=%s",
            method.__qualname__.split(".")[0],
            method.__name__,
            description,
            json.dumps(workflow_context, ensure_ascii=False),
            json.dumps(parameters, ensure_ascii=False, default=str),
        )
        started_at = time.perf_counter()
        try:
            result = method(*args, **kwargs)
        except Exception as exc:
            trace_logger.debug(
                "Метод %s завершился исключением типа %s: %s; прошло %.6f с.",
                method.__qualname__,
                type(exc).__name__,
                _safe_debug_text(str(exc)),
                time.perf_counter() - started_at,
            )
            raise
        trace_logger.debug(
            "Метод %s завершён через %.6f с; возвращаемые данные=%s",
            method.__qualname__,
            time.perf_counter() - started_at,
            json.dumps(_debug_value(result), ensure_ascii=False, default=str),
        )
        return result

    return traced


def _trace_workflow_methods(workflow_class: type[Any]) -> type[Any]:
    """Wrap workflow methods uniformly without changing their call contracts."""
    for name, member in tuple(vars(workflow_class).items()):
        if isinstance(member, staticmethod):
            setattr(
                workflow_class,
                name,
                staticmethod(_trace_workflow_method(member.__func__)),
            )
        elif inspect.isfunction(member):
            setattr(workflow_class, name, _trace_workflow_method(member))
        elif isinstance(member, property):
            getter = _trace_workflow_method(member.fget) if member.fget is not None else None
            setter = _trace_workflow_method(member.fset) if member.fset is not None else None
            deleter = _trace_workflow_method(member.fdel) if member.fdel is not None else None
            setattr(workflow_class, name, property(getter, setter, deleter, member.__doc__))
    return workflow_class


def _call_logged_method(
    method: Callable[..., Any],
    *args: Any,
    argument_names: tuple[str, ...] | None = None,
) -> Any:
    """Trace a collaborator call using the same safe method logging as the workflow."""
    if argument_names is None:
        return _trace_workflow_method(method)(*args)
    return _trace_workflow_method(method)(**dict(zip(argument_names, args, strict=True)))


def _is_markdown_report(value: str) -> bool:
    lines = [line.strip() for line in value.splitlines() if line.strip()]
    has_heading = any(line.startswith("#") for line in lines)
    has_table_header = any("|" in line for line in lines)
    has_table_separator = any(
        "|" in line and all(character in "|:- " for character in line) and "-" in line for line in lines
    )
    return has_heading and has_table_header and has_table_separator


class WorkflowError(Exception):
    """Raised when the analysis cannot be prepared or executed."""


class _CancellationRequested(Exception):
    """Internal control flow for cooperative workflow cancellation."""


class _TestCaseProcessingError(Exception):
    """An input or analysis failure isolated to one test case."""


@dataclass(frozen=True)
class InputFile:
    """A source file returned by a test-input resolver."""

    source_locator: str
    content: bytes


class TestInputResolver(Protocol):
    """Resolve test inputs as sequential PREPARE steps."""

    def resolve_test_run(self, test: Mapping[str, Any], summary: Mapping[str, Any]) -> InputFile | None:
        """Resolve the TestRun report for one test."""

    def resolve_test_case(
        self,
        test_run: InputFile | None,
        test: Mapping[str, Any],
        summary: Mapping[str, Any],
    ) -> InputFile | None:
        """Resolve the TestCase using the TestRun report."""

    def resolve_test_case_dependencies(self, test_case: InputFile | None) -> list[InputFile]:
        """Resolve direct TestCase dependencies; this step is optional."""

    def resolve_test_description(
        self,
        test_case: InputFile | None,
        test: Mapping[str, Any],
        summary: Mapping[str, Any],
    ) -> InputFile | None:
        """Resolve the TestDescription using the TestCase."""


class StubTestInputResolver:
    """Placeholder lookup implementation; no test-file search is performed."""

    def resolve(
        self,
        test: Mapping[str, Any],
        summary: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        del test, summary
        return {
            "testRunReport": None,
            "testCase": None,
            "testDescription": None,
            "testCaseDependencies": [],
        }

    def resolve_test_run(self, test: Mapping[str, Any], summary: Mapping[str, Any]) -> InputFile | None:
        del test, summary
        # mypy requires an explicit return for a non-None return type
        return None  # pylint: disable=useless-return

    def resolve_test_case(
        self,
        test_run: InputFile | None,
        test: Mapping[str, Any],
        summary: Mapping[str, Any],
    ) -> InputFile | None:
        del test_run, test, summary
        # mypy requires an explicit return for a non-None return type
        return None  # pylint: disable=useless-return

    def resolve_test_case_dependencies(self, test_case: InputFile | None) -> list[InputFile]:
        del test_case
        return []

    def resolve_test_description(
        self,
        test_case: InputFile | None,
        test: Mapping[str, Any],
        summary: Mapping[str, Any],
    ) -> InputFile | None:
        del test_case, test, summary
        # mypy requires an explicit return for a non-None return type
        return None  # pylint: disable=useless-return


class LLMStageClient(Protocol):
    """Small interface implemented by the production and test LLM clients."""

    def send(
        self,
        prompt: str,
        context: Mapping[str, Any] | str,
        *,
        step_type: str | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> str:
        """Call one stage and return its typed JSON envelope."""

    def send_text(self, prompt: str, context: Mapping[str, Any] | str) -> str:
        """Call a text-only stage such as REPORT."""


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _sha256(content: bytes) -> str:
    return f"sha256:{hashlib.sha256(content).hexdigest()}"


def _load_schema_registry() -> Registry:
    registry = Registry()
    for path in _SCHEMA_ROOT.glob("*.schema.json"):
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise WorkflowError(f"Cannot load schema '{path.name}': {exc}") from exc
        registry = registry.with_resource(path.name, Resource.from_contents(document))
    return registry


def _validate_schema(value: Any, schema_name: str, registry: Registry) -> None:
    try:
        schema = json.loads((_SCHEMA_ROOT / schema_name).read_text(encoding="utf-8"))
        errors = list(Draft202012Validator(schema, registry=registry).iter_errors(value))
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        raise WorkflowError(f"Cannot validate against '{schema_name}': {exc}") from exc
    if errors:
        details = "; ".join(f"/{'/'.join(map(str, error.absolute_path))}: {error.message}" for error in errors[:5])
        raise WorkflowError(f"Value does not match {schema_name}: {details}")


def _as_text(content: bytes) -> str:
    return content.decode("utf-8", errors="replace")


def _content_type_for_path(path: str) -> str:
    """Return the MIME type inferred from a file extension, with a text fallback."""
    content_type, _ = mimetypes.guess_type(path, strict=False)
    return content_type or "text/plain"


def _display_result(result: Mapping[str, Any]) -> str:
    """Render the machine result as a concise user-facing summary."""
    lines = [
        f"Analysis status: {result.get('analysisStatus', 'UNKNOWN')}",
        f"Tests analyzed: {len(result.get('testResults', []))}",
    ]
    for item in result.get("testResults", []):
        diagnosis = item.get("diagnosis") or {}
        cause = diagnosis.get("rootCause") or {}
        lines.append(
            f"- {item.get('testCaseId', '(unknown test)')}: {item.get('analysisStatus', 'UNKNOWN')}; "
            f"validation {(item.get('validation') or {}).get('status', 'UNKNOWN')}; "
            f"category {diagnosis.get('failureCategory', 'UNKNOWN')}"
        )
        if cause.get("summary"):
            lines.append(f"  Root cause: {cause['summary']}")
        for recommendation in item.get("recommendations", []):
            action = recommendation.get("action")
            if action:
                lines.append(f"  Recommendation: {action}")
    return "\n".join(lines)


@_trace_workflow_methods
class WorkflowRunner:
    """Prepare, execute, checkpoint, and publish one sequential analysis."""

    def __init__(
        self,
        *,
        analysis_root: str | Path | None = None,
        project_root: str | Path | None = None,
        ingestor: SummarySourceIngestor | None = None,
        input_resolver: TestInputResolver | None = None,
        llm_client: LLMStageClient | None = None,
        cancel_event: threading.Event | None = None,
        cancellation_lock: Any | None = None,
        on_analysis_id: Callable[[str], None] | None = None,
        on_context_created: Callable[[str, Path], None] | None = None,
        on_resume_started: Callable[[str, str, str | None], None] | None = None,
        event_reporter: (WorkflowEventReporter | Callable[[WorkflowEvent], None] | None) = None,
        test_scheduler: PriorityTestScheduler | None = None,
    ) -> None:
        self.project_root = Path(project_root or _PROJECT_ROOT).expanduser().resolve()
        self.analysis_root = Path(analysis_root or self.project_root / "analysis").expanduser().resolve()
        self.ingestor = ingestor or SummarySourceIngestor(analysis_root=self.analysis_root)
        self.continue_if_test_description_not_found = False
        self.thread_pool_size = 1
        config_path = self.project_root / "config" / "config.yaml"
        if input_resolver is None or config_path.is_file():
            try:
                config = Config(config_path)
                self.continue_if_test_description_not_found = config.continue_if_test_description_not_found()
                self.thread_pool_size = config.thread_pool_size()
                if input_resolver is None:
                    input_resolver = AllureGitLabTestInputResolver(config)
            except (OSError, ValueError, yaml.YAMLError, TestInputResolutionError) as exc:
                raise WorkflowError(f"Cannot configure test input resolver: {exc}") from exc
        self.input_resolver = input_resolver
        self.llm_client = llm_client
        self._llm_client_lock = threading.Lock()
        self.cancel_event = cancel_event if cancel_event is not None else threading.Event()
        self.cancellation_lock = cancellation_lock if cancellation_lock is not None else threading.RLock()
        self.on_analysis_id = on_analysis_id
        self.on_context_created = on_context_created
        self.on_resume_started = on_resume_started
        self.event_reporter = event_reporter if event_reporter is not None else ConsoleReporter()
        self._active_phase_name: str | None = None
        self._active_test_case_id: str | None = None
        self._thread_context = threading.local()
        self._state_lock = threading.RLock()
        self._test_scheduler = test_scheduler or get_process_test_scheduler(self.thread_pool_size)
        self._registry = _load_schema_registry()

    def start(self, summary_source: str) -> dict[str, Any]:
        """Ingest a summary and run its workflow until completion or a wait."""
        _LOGGER.info("Analysis workflow started.")
        self._emit_event(WorkflowEventType.ANALYSIS_STARTED, "Начат анализ summary.")
        self._emit_event(
            WorkflowEventType.PHASE_STARTED,
            "Подготовка анализа началась.",
            phase="PREPARE_SUMMARY",
        )
        try:
            prepared = _call_logged_method(self.ingestor.ingest, summary_source)
            self._emit_event(
                WorkflowEventType.ARTIFACT_CREATED,
                f"Snapshot summary и manifest сохранены. Analysis ID: {prepared['analysisId']}",
                phase="PREPARE_SUMMARY",
                analysis_id=str(prepared["analysisId"]),
                analysis_directory=str(prepared["analysisDirectory"]),
            )
            return self._run_prepared(prepared)
        except (SummaryIngestionError, WorkflowError) as exc:
            _LOGGER.warning("Analysis workflow failed (%s).", type(exc).__name__)
            self._emit_event(
                WorkflowEventType.PHASE_FAILED,
                "Фаза завершилась ошибкой; подробности записаны в журнал.",
                phase=self._active_phase_name,
                analysis_id=(str(prepared["analysisId"]) if "prepared" in locals() else None),
                test_case_id=self._active_test_case_id,
                error="Подробности записаны в журнал.",
            )
            raise WorkflowError(str(exc)) from exc

    def resume(
        self,
        analysis_id: str,
        *,
        test_case_id: str | None = None,
        test_run_source: str | None = None,
        test_case_source: str | None = None,
        test_description_source: str | None = None,
    ) -> dict[str, Any]:
        """Resume all pending work, or only the selected test case."""
        provided_sources = {
            phase: source
            for phase, source in (
                ("TEST_RUN", test_run_source),
                ("TEST_CASE", test_case_source),
                ("DESCRIPTION", test_description_source),
            )
            if source is not None
        }
        if provided_sources and test_case_id is None:
            raise WorkflowError("test_case_id is required when providing a test input source.")
        if test_case_id is not None and not test_case_id.strip():
            raise WorkflowError("test_case_id must not be empty.")
        if any(not source.strip() for source in provided_sources.values()):
            raise WorkflowError("Provided test input source must not be empty.")
        try:
            SummarySourceIngestor._validate_analysis_id(analysis_id)
        except SummaryIngestionError as exc:
            raise WorkflowError(str(exc)) from exc

        analysis_directory = self._find_analysis_directory(analysis_id)
        store = LocalAnalysisStore(analysis_directory)
        try:
            state = json.loads(store.read_bytes("analysis-context.json"))
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WorkflowError("Cannot read the saved analysis context.") from exc
        _validate_schema(state, "analysis-context.schema.json", self._registry)
        if state.get("identity", {}).get("analysisId") != analysis_id:
            raise WorkflowError("Saved analysis context has a different analysisId.")

        self._validate_resume_context(store, state)
        if state["orchestration"]["steps"][0]["stepCommitted"]:
            try:
                prepared_step = json.loads(store.read_bytes(state["orchestration"]["steps"][0]["resultRef"]))
            except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise WorkflowError("Cannot read committed PREPARE_SUMMARY step.") from exc
            _validate_schema(prepared_step, "step-result.schema.json", self._registry)
            if prepared_step != state["orchestration"]["steps"][0]:
                raise WorkflowError("Committed PREPARE_SUMMARY step is inconsistent.")
        summary_ref = state["inputs"]["summaryTestRunReport"]["ref"]
        if state["orchestration"]["steps"][0].get("inputRefs") != [summary_ref, state["inputs"]["manifestRef"]]:
            raise WorkflowError("PREPARE_SUMMARY inputs do not match the saved state.")
        try:
            summary_bytes = store.read_bytes(summary_ref)
            summary = json.loads(summary_bytes)
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WorkflowError("Cannot read the saved summary snapshot.") from exc
        if not isinstance(summary, dict):
            raise WorkflowError("Saved summary snapshot must be a JSON object.")
        manifest_ref = state["inputs"]["manifestRef"]
        try:
            manifest = json.loads(store.read_bytes(manifest_ref))
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WorkflowError("Cannot read the saved input manifest.") from exc
        if not isinstance(manifest, dict) or manifest.get("analysisId") != analysis_id:
            raise WorkflowError("Saved input manifest has a different analysisId.")
        summary["_tera_summary_source"] = self._summary_source(manifest)
        self._validate_resume_snapshots(store, manifest, state)
        if _sha256(summary_bytes) != state["inputs"]["summaryTestRunReport"]["hash"]:
            raise WorkflowError("Saved summary snapshot hash does not match its checkpoint.")

        tests = self._eligible_tests(summary, analysis_id)
        queue_order = [test["testCaseId"] for test in tests]
        if queue_order != state["queue"].get("order"):
            raise WorkflowError("Saved queue does not match the summary snapshot.")
        if len(state["tests"]) != len(tests):
            raise WorkflowError("Saved test state does not match the summary queue.")

        report_retry_for_case = (
            test_case_id is not None
            and state.get("resume", {}).get("reportTestCaseId") == test_case_id
            and not state["orchestration"]["steps"][3].get("stepCommitted")
        )
        if test_case_id is not None:
            selected_state = next(
                (item for item in state["tests"] if item["testCaseId"] == test_case_id),
                None,
            )
            if selected_state is None:
                raise WorkflowError(f"Test case '{test_case_id}' is not in the saved analysis queue.")
            if (
                all(step.get("stepCommitted") for step in selected_state["workflow"]["steps"])
                and not report_retry_for_case
            ):
                raise WorkflowError(f"Test case '{test_case_id}' has no uncommitted step to resume.")
            if test_description_source is not None:
                description_locator = test_description_source.strip()
                scheme = _locator_scheme(description_locator) or ""
                if scheme not in {"", "file", "http", "https"}:
                    raise WorkflowError("TestDescription source must be a local path or HTTPS GitLab URL.")
                if scheme == "http":
                    raise WorkflowError("TestDescription locator must not use HTTP.")
                if scheme == "https":
                    configured_host = None
                    resolver_config = getattr(self.input_resolver, "git_url", None)
                    if isinstance(resolver_config, str):
                        configured_host = urlsplit(resolver_config)
                    source_host = urlsplit(description_locator)
                    if configured_host is None or (source_host.scheme, source_host.netloc) != (
                        configured_host.scheme,
                        configured_host.netloc,
                    ):
                        raise WorkflowError("TestDescription URL must use the configured GitLab host.")
                description_step = selected_state["workflow"]["steps"][_INPUT_PHASES.index("DESCRIPTION")]
                if description_step.get("stepCommitted"):
                    raise WorkflowError(
                        f"TestDescription for test case '{test_case_id}' is already"
                        " committed and cannot be replaced during resume."
                    )
                source = description_locator
                if not source:
                    raise WorkflowError("TestDescription source must not be empty.")
                selected_test = next(test for test in tests if test["testCaseId"] == test_case_id)
                selected_entry = selected_test["summaryEntry"]
                selected_entry = dict(selected_entry)
                selected_entry["testDescription"] = source
                selected_test["summaryEntry"] = selected_entry
        else:
            selected_state = None

        if report_retry_for_case:
            next_step = state["orchestration"]["steps"][3]
        else:
            next_step = (
                next(step for step in selected_state["workflow"]["steps"] if not step.get("stepCommitted"))
                if selected_state is not None
                else self._next_uncommitted_step(state)
            )
        if next_step is None:
            self._validate_reusable_steps(store, state)
            return self._completed_resume_result(analysis_directory, state, store)

        self._validate_reusable_steps(store, state)
        if state["orchestration"]["steps"][2]["stepCommitted"] and next_step.get("testCaseId") is not None:
            self._invalidate_publication(state)
        if test_case_id is not None and not report_retry_for_case:
            state["resume"].pop("reportTestCaseId", None)
        resume = state["resume"]
        resume["allowed"] = True
        resume["reason"] = "Resume starts from the first uncommitted workflow step."
        resume["resumeFromTestCaseId"] = next_step.get("testCaseId")
        resume["resumeFromStepId"] = next_step["stepId"]
        resume["lastResumeAt"] = _utc_now()
        if test_case_id is not None:
            state_test = next(item for item in state["tests"] if item["testCaseId"] == test_case_id)
            state_test["analysisStatus"] = "IN_PROGRESS"
            state_test["workflow"]["planStatus"] = "ACTIVE"
            state_test["error"] = None
            for item in state_test["workflow"]["steps"]:
                if not item["stepCommitted"]:
                    item["stepStatus"] = "PENDING"
                    item["completedAt"] = None
                    item["error"] = None
                    item["missingInformation"] = []
                break
        elif next_step.get("testCaseId") is not None:
            state_test = next(item for item in state["tests"] if item["testCaseId"] == next_step["testCaseId"])
            state_test["analysisStatus"] = "IN_PROGRESS"
            state_test["workflow"]["planStatus"] = "ACTIVE"
            state_test["error"] = None
            for item in state_test["workflow"]["steps"]:
                if not item["stepCommitted"]:
                    item["stepStatus"] = "PENDING"
                    item["completedAt"] = None
                    item["error"] = None
                    item["missingInformation"] = []
                break
        state["status"] = "IN_PROGRESS"
        state["error"] = None

        prepared = {
            "analysisId": analysis_id,
            "analysisDirectory": str(analysis_directory),
            "summaryRef": summary_ref,
            "summarySource": self._summary_source(manifest),
            "summaryHash": state["inputs"]["summaryTestRunReport"]["hash"],
            "manifestRef": manifest_ref,
        }
        if next_step.get("stepType") != "REPORT":
            self._emit_event(
                WorkflowEventType.ANALYSIS_STARTED,
                "Возобновлено выполнение анализа с первого незакоммиченного шага.",
                analysis_id=analysis_id,
                analysis_directory=str(analysis_directory),
                phase=next_step["stepType"],
                next_step=next_step["stepType"],
            )
        with self.cancellation_lock:
            self._raise_if_cancel_requested()
            if self.on_analysis_id is not None:
                self.on_analysis_id(analysis_id)
            with self._state_lock:
                self._write_state(store, state)
        if self.on_resume_started is not None:
            self.on_resume_started(
                analysis_id,
                str(next_step["stepId"]),
                test_case_id,
            )
        test_input_sources = {test_case_id: provided_sources} if test_case_id is not None and provided_sources else None
        report_case_id = (
            test_case_id
            if test_case_id is not None and next_step.get("testCaseId") is not None
            else state.get("resume", {}).get("reportTestCaseId")
        )
        report_retry_for_case = (
            report_case_id is not None
            and next_step.get("stepType") == "REPORT"
            and state.get("resume", {}).get("reportTestCaseId") == report_case_id
        )
        result = self._run_prepared(
            prepared,
            existing_state=state,
            selected_test_case_id=report_case_id if report_retry_for_case else test_case_id,
            test_input_sources=test_input_sources,
            report_test_case_id=report_case_id,
        )
        result["resumed"] = True
        result["resumeFromStepId"] = next_step["stepId"]
        return result

    @staticmethod
    def _invalidate_publication(state: dict[str, Any]) -> None:
        """Allow a resumed test to replace its previous interim publication."""
        publish_step, report_step = state["orchestration"]["steps"][2:4]
        for step in (publish_step, report_step):
            step["stepStatus"] = "PENDING"
            step["startedAt"] = None
            step["completedAt"] = None
            step["error"] = None
            step["output"] = {}
            step["findings"] = []
            step["stepCommitted"] = False
        publish_step["resultRef"] = None
        report_step["resultRef"] = None
        state["artifacts"] = [
            artifact
            for artifact in state["artifacts"]
            if artifact.get("artifactId")
            not in {"artifact-publish-step", "artifact-analysis-result", "artifact-analysis-report"}
        ]

    def _find_analysis_directory(self, analysis_id: str) -> Path:
        """Find the unique dated directory for an analysis ID."""
        try:
            date_directories = tuple(self.analysis_root.iterdir())
        except OSError as exc:
            raise WorkflowError("Analysis storage could not be accessed.") from exc
        matches: list[Path] = []
        for date_directory in date_directories:
            if date_directory.is_symlink() or not date_directory.is_dir():
                continue
            try:
                if date.fromisoformat(date_directory.name).isoformat() != date_directory.name:
                    continue
            except ValueError:
                continue
            candidate = date_directory / analysis_id
            if candidate.is_symlink() or not candidate.is_dir():
                continue
            if (candidate / "analysis-context.json").is_file():
                matches.append(candidate)
        if not matches:
            raise WorkflowError(f"Context analysis with id:{analysis_id} not found.")
        if len(matches) != 1:
            raise WorkflowError(f"Multiple analysis contexts found for id:{analysis_id}.")
        return matches[0]

    def _validate_resume_context(self, store: LocalAnalysisStore, state: Mapping[str, Any]) -> None:
        """Reject resumes when the runtime contract differs from the saved run."""
        run_context = state.get("runContext")
        if not isinstance(run_context, Mapping):
            raise WorkflowError("Saved run context is invalid.")
        expected = {
            "CLOUD_ENABLE": self._cloud_enabled(),
            "configHash": self._resume_config_hash(self.project_root / "config" / "config.yaml"),
            "opencodeHash": self._file_hash(self.project_root / "opencode.json"),
            "schemaVersion": "1.0",
        }
        saved_config_hash = run_context.get("configHash")
        current_config_hash = expected["configHash"]
        current_config_path = self.project_root / "config" / "config.yaml"
        accepted_config_hashes = {current_config_hash}
        accepted_config_hashes.add(self._file_hash(current_config_path))
        try:
            legacy_config_content = current_config_path.read_bytes()
        except OSError:
            legacy_config_content = b""
        legacy_config_content = re.sub(
            rb"(?m)^workflow:\r?\n  continue_if_test_description_not_found: false\r?\n",
            b"",
            legacy_config_content,
        )
        accepted_config_hashes.add(_sha256(legacy_config_content))
        if (
            run_context.get("CLOUD_ENABLE") != expected["CLOUD_ENABLE"]
            or saved_config_hash not in accepted_config_hashes
            or run_context.get("opencodeHash") != expected["opencodeHash"]
            or run_context.get("schemaVersion") != expected["schemaVersion"]
        ):
            raise WorkflowError("Current run context differs from the saved analysis.")
        if not isinstance(state.get("checkpoint"), Mapping):
            raise WorkflowError("Saved checkpoint is invalid.")
        if store.analysis_directory.is_symlink() or not store.analysis_directory.is_relative_to(self.analysis_root):
            raise WorkflowError("Analysis directory must not be a symbolic link.")

    def _validate_resume_snapshots(
        self,
        store: LocalAnalysisStore,
        manifest: Mapping[str, Any],
        state: Mapping[str, Any],
    ) -> None:
        """Verify every persisted input snapshot against its manifest hash."""
        _validate_schema(manifest, "input-manifest.schema.json", self._registry)
        sources = manifest.get("sources")
        if not isinstance(sources, list):
            raise WorkflowError("Saved input manifest has no valid sources list.")
        if manifest.get("analysisId") != state["identity"]["analysisId"]:
            raise WorkflowError("Saved manifest analysisId does not match state.")
        for source in sources:
            if not isinstance(source, Mapping):
                raise WorkflowError("Saved input manifest contains an invalid source.")
            ref = source.get("snapshotRef")
            expected_hash = source.get("sourceHash")
            if not isinstance(ref, str) or not isinstance(expected_hash, str):
                raise WorkflowError("Saved input manifest contains an invalid snapshot reference.")
            try:
                actual_hash = _sha256(store.read_bytes(ref))
            except ValueError as exc:
                raise WorkflowError(f"Cannot verify saved input snapshot '{ref}'.") from exc
            if actual_hash != expected_hash:
                raise WorkflowError(f"Saved input snapshot hash mismatch for '{ref}'.")

        references: set[str] = set()
        for test_state in state["tests"]:
            input_record = state["inputs"]["tests"][test_state["testCaseId"]]
            for input_name in (
                "testCase",
                "testDescription",
                "testRunReport",
                "testCaseDependencies",
            ):
                if test_state["inputs"][input_name] != input_record[input_name]:
                    raise WorkflowError(
                        f"Saved {input_name} references disagree for test '{test_state['testCaseId']}'."
                    )
            for step in test_state["workflow"]["steps"]:
                if not step.get("stepCommitted"):
                    continue
                for ref in step.get("output", {}).get("inputRefs", []):
                    if isinstance(ref, str):
                        references.add(ref)
            for input_name in ("testCase", "testDescription", "testRunReport"):
                ref = input_record[input_name]
                if ref is not None:
                    references.add(ref)
            references.update(input_record["testCaseDependencies"])
        sources_by_ref = {source["snapshotRef"]: source for source in sources if isinstance(source, Mapping)}
        for ref in references:
            source = sources_by_ref.get(ref)
            if not isinstance(source, Mapping):
                raise WorkflowError(f"Committed input snapshot '{ref}' is absent from manifest.")
            try:
                actual_hash = _sha256(store.read_bytes(ref))
            except ValueError as exc:
                raise WorkflowError(f"Cannot verify committed input snapshot '{ref}'.") from exc
            if actual_hash != source["sourceHash"]:
                raise WorkflowError(f"Committed input snapshot hash mismatch for '{ref}'.")

    @staticmethod
    def _summary_source(manifest: Mapping[str, Any]) -> str:
        sources = manifest.get("sources")
        if isinstance(sources, list):
            for source in sources:
                if (
                    isinstance(source, Mapping)
                    and source.get("sourceKind") == "SUMMARY_TEST_RUN_REPORT"
                    and isinstance(source.get("sourceLocator"), str)
                ):
                    return str(source["sourceLocator"])
        return ""

    def _next_uncommitted_step(self, state: Mapping[str, Any]) -> dict[str, Any] | None:
        """Return the first uncommitted step in workflow order, independent of status."""
        resume_test_case_id = state.get("resume", {}).get("resumeFromTestCaseId")
        if isinstance(resume_test_case_id, str):
            selected_test = next(
                (item for item in state.get("tests", []) if item.get("testCaseId") == resume_test_case_id),
                None,
            )
            if selected_test is not None:
                for step in selected_test.get("workflow", {}).get("steps", []):
                    if not step.get("stepCommitted"):
                        return step
        for test_state in state.get("tests", []):
            if not isinstance(test_state, Mapping):
                raise WorkflowError("Saved test state is invalid.")
            for step in test_state.get("workflow", {}).get("steps", []):
                if not step.get("stepCommitted"):
                    return step
        for step in state.get("orchestration", {}).get("steps", []):
            if step.get("stepType") == "PUBLISH" and not step.get("stepCommitted"):
                return step
        for step in state.get("orchestration", {}).get("steps", []):
            if step.get("stepType") == "REPORT" and not step.get("stepCommitted"):
                return step
        return None

    def _validate_reusable_steps(self, store: LocalAnalysisStore, state: Mapping[str, Any]) -> None:
        """Validate committed step files before reusing their outputs."""
        steps = [step for test_state in state["tests"] for step in test_state["workflow"]["steps"]] + list(
            state["orchestration"]["steps"]
        )
        for step in steps:
            if not step.get("stepCommitted"):
                continue
            ref = step.get("resultRef")
            if not isinstance(ref, str):
                raise WorkflowError(f"Committed step '{step['stepId']}' has no result ref.")
            try:
                saved_step = json.loads(store.read_bytes(ref))
            except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise WorkflowError(f"Cannot read committed step '{step['stepId']}'.") from exc
            _validate_schema(saved_step, "step-result.schema.json", self._registry)
            if (
                isinstance(saved_step, Mapping)
                and saved_step.get("stepType") in {"DESCRIPTION", "VALIDATE_TEST_CASE"}
                and saved_step.get("stepStatus") == "SKIPPED"
                and not self.continue_if_test_description_not_found
            ):
                raise WorkflowError("Skipped workflow steps require the TestDescription continuation setting.")
            skipped_step_allowed = (
                self.continue_if_test_description_not_found
                and isinstance(saved_step, Mapping)
                and saved_step.get("stepType") in {"DESCRIPTION", "VALIDATE_TEST_CASE"}
                and saved_step.get("stepStatus") == "SKIPPED"
            )
            if (
                not isinstance(saved_step, dict)
                or saved_step.get("stepId") != step.get("stepId")
                or saved_step.get("stepType") != step.get("stepType")
                or (saved_step.get("stepStatus") != "COMPLETED" and not skipped_step_allowed)
                or saved_step.get("stepCommitted") is not True
                or saved_step.get("output") != step.get("output")
                or saved_step != step
            ):
                raise WorkflowError(f"Committed step '{step['stepId']}' is inconsistent.")

        for test_state in state["tests"]:
            test_steps = test_state["workflow"]["steps"]
            description_step = test_steps[_INPUT_PHASES.index("DESCRIPTION")]
            validation_step = test_steps[len(_INPUT_PHASES)]
            if description_step.get("stepStatus") == "SKIPPED":
                if validation_step.get("stepStatus") != "SKIPPED":
                    raise WorkflowError("Skipped DESCRIPTION must have a skipped VALIDATE_TEST_CASE step.")
                if test_state.get("validation") != {"status": "NOT_PERFORMED", "coverage": None}:
                    raise WorkflowError("Skipped validation status is inconsistent.")
            elif validation_step.get("stepStatus") == "SKIPPED":
                raise WorkflowError("VALIDATE_TEST_CASE cannot be skipped when DESCRIPTION is available.")

        publish_step = state["orchestration"]["steps"][2]
        if publish_step.get("stepCommitted"):
            try:
                saved_result = json.loads(store.read_bytes("analysis_result.json"))
            except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise WorkflowError("Cannot read committed PUBLISH result.") from exc
            _validate_schema(saved_result, "analysis-result.schema.json", self._registry)
            expected_result = publish_step.get("output", {}).get("analysisResult")
            if saved_result != expected_result:
                raise WorkflowError("Committed PUBLISH result is inconsistent.")
        report_step = state["orchestration"]["steps"][3]
        if report_step.get("stepCommitted"):
            report_ref = report_step.get("output", {}).get("reportRef")
            if not isinstance(report_ref, str):
                raise WorkflowError("Committed REPORT step has no report reference.")
            try:
                store.read_bytes(report_ref)
            except ValueError as exc:
                raise WorkflowError("Committed REPORT artifact is unavailable.") from exc
            try:
                report_content = json.loads(store.read_bytes(report_step["resultRef"]))
            except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise WorkflowError("Cannot read committed REPORT step.") from exc
            _validate_schema(report_content, "step-result.schema.json", self._registry)
            if report_content != report_step:
                raise WorkflowError("Committed REPORT step is inconsistent.")

    def _load_committed_input_step(
        self,
        *,
        store: LocalAnalysisStore,
        manifest: Mapping[str, Any],
        test_state: Mapping[str, Any],
        phase: str,
    ) -> dict[str, Any]:
        """Load committed input snapshots into the resolver/LLM context shape."""
        input_name = {
            "TEST_RUN": "testRunReport",
            "TEST_CASE": "testCase",
            "DESCRIPTION": "testDescription",
        }[phase]
        step_index = _INPUT_PHASES.index(phase)
        step = test_state["workflow"]["steps"][step_index]
        if phase == "DESCRIPTION" and step.get("stepStatus") == "SKIPPED":
            return {"resolved": {}, "contents": {}, "refs": []}
        manifest_sources = manifest.get("sources", [])
        sources_by_ref = {
            source.get("snapshotRef"): source for source in manifest_sources if isinstance(source, Mapping)
        }
        if phase == "TEST_CASE":
            refs = [
                ref
                for ref in [
                    test_state["inputs"].get("testCase"),
                    *test_state["inputs"].get("testCaseDependencies", []),
                ]
                if isinstance(ref, str)
            ]
        else:
            input_ref = test_state["inputs"].get(input_name)
            refs = [input_ref] if isinstance(input_ref, str) else []
        if not refs:
            raise WorkflowError(f"Committed input step '{step['stepId']}' has no snapshots.")

        loaded_files: dict[str, InputFile] = {}
        contents: dict[str, Any] = {}
        for ref in refs:
            source = sources_by_ref.get(ref)
            if not isinstance(source, Mapping):
                raise WorkflowError(f"Snapshot '{ref}' is missing from the input manifest.")
            try:
                content = store.read_bytes(ref)
            except ValueError as exc:
                raise WorkflowError(f"Cannot read saved input snapshot '{ref}'.") from exc
            locator = source.get("sourceLocator")
            if not isinstance(locator, str):
                raise WorkflowError(f"Snapshot '{ref}' has no source locator.")
            loaded_files[ref] = InputFile(locator, content)

        if phase == "TEST_CASE":
            test_case_ref = test_state["inputs"].get("testCase")
            if not isinstance(test_case_ref, str) or test_case_ref not in loaded_files:
                try:
                    test_case_content = store.read_bytes(str(test_case_ref))
                except ValueError as exc:
                    raise WorkflowError("Cannot load the committed TestCase snapshot.") from exc
                test_case_source = sources_by_ref.get(test_case_ref)
                if not isinstance(test_case_source, Mapping):
                    raise WorkflowError("TestCase snapshot is missing from the input manifest.")
                loaded_files[test_case_ref] = InputFile(str(test_case_source["sourceLocator"]), test_case_content)
            input_file = loaded_files[test_case_ref]
            dependency_refs = test_state["inputs"].get("testCaseDependencies", [])
            dependencies = [
                {
                    "sourceRef": ref,
                    "sourceLocator": loaded_files[ref].source_locator,
                    "content": _as_text(loaded_files[ref].content),
                }
                for ref in dependency_refs
                if isinstance(ref, str) and ref in loaded_files
            ]
            contents["testCase"] = _as_text(input_file.content)
            contents["testCaseDependencies"] = dependencies
            contents["inputPaths"] = {
                "testCase": input_file.source_locator,
                "testCaseDependencies": {item["sourceRef"]: item["sourceLocator"] for item in dependencies},
            }
            loaded_files["testCase"] = input_file
        else:
            ref = test_state["inputs"].get(input_name)
            if not isinstance(ref, str) or ref not in loaded_files:
                raise WorkflowError(f"Committed {input_name} snapshot is unavailable.")
            input_file = loaded_files[ref]
            contents[input_name] = _as_text(input_file.content)
            contents.setdefault("inputPaths", {})[input_name] = input_file.source_locator
            loaded_files[input_name] = input_file
        return {"resolved": loaded_files, "contents": contents, "refs": refs}

    def _committed_test_result(self, test_state: Mapping[str, Any]) -> dict[str, Any]:
        """Rebuild the PUBLISH input from committed per-test outputs."""
        steps = test_state["workflow"]["steps"]
        outputs: dict[str, dict[str, Any]] = {}
        evidence_by_stage: dict[str, list[dict[str, Any]]] = {}
        for stage in _LLM_PHASES:
            step = next(item for item in steps if item["stepType"] == stage)
            output = step.get("output")
            if not isinstance(output, dict):
                raise WorkflowError(f"Committed {stage} step has invalid output.")
            outputs[stage] = output
            evidence_by_stage[stage] = step.get("evidenceRefs", [])
        validation = test_state["validation"]
        analysis = outputs["ANALYZE_EXECUTION"]["analysis"]
        diagnosis = outputs["CLASSIFY_FAILURE"]["diagnosis"]
        deviation = analysis.get("firstSignificantDeviation")
        all_evidence: list[dict[str, Any]] = []
        for stage in _LLM_PHASES:
            all_evidence.extend(evidence_by_stage.get(stage, []))
        all_evidence.extend(diagnosis.get("evidenceRefs", []))
        return {
            "testCaseId": test_state["testCaseId"],
            "testCasePath": test_state["testCasePath"],
            "analysisStatus": "COMPLETED",
            "validation": validation,
            "diagnosis": {
                "failureCategory": diagnosis["failureCategory"],
                "rootCause": diagnosis["rootCause"],
                "confirmedCauses": diagnosis["confirmedCauses"],
                "expectedBehavior": deviation.get("expectedBehavior") if deviation else None,
                "actualBehavior": deviation.get("actualBehavior") if deviation else None,
                "evidenceRefs": self._unique_evidence(all_evidence),
                "alternativeHypotheses": diagnosis["alternativeHypotheses"],
            },
            "analysis": analysis,
            "runs": test_state["runs"],
            "missingInformation": self._merge_missing(
                *[
                    steps[stage_index]["missingInformation"]
                    for stage_index in range(len(_INPUT_PHASES), len(_TEST_PHASES))
                ]
            ),
        }

    def _ensure_test_tasks(
        self,
        *,
        store: LocalAnalysisStore,
        state: dict[str, Any],
        test_state: Mapping[str, Any],
        execution_id: str,
    ) -> None:
        """Создаёт и сохраняет предусмотренные правилами задачи для завершённого теста."""
        steps = test_state["workflow"]["steps"]
        step_by_type = {step["stepType"]: step for step in steps}
        validation = test_state["validation"]
        diagnosis_output = step_by_type["CLASSIFY_FAILURE"].get("output", {}).get("diagnosis", {})
        if not isinstance(diagnosis_output, Mapping):
            diagnosis_output = {}
        analysis_id = str(state["identity"]["analysisId"])
        test_case_id = str(test_state["testCaseId"])
        task_specs: list[dict[str, Any]] = []

        if validation.get("status") == "NOT_VALIDATED":
            matrix = step_by_type["VALIDATE_TEST_CASE"].get("output", {}).get("matrix", [])
            mismatches = [
                row
                for row in matrix
                if row.get("mandatory") is True and row.get("matchStatus") in {"MISMATCH", "PARTIAL_MATCH"}
            ]
            mismatch_reason = "; ".join(
                str(row.get("reasoning", "")).strip() for row in mismatches if row.get("reasoning")
            )
            reason = str(mismatch_reason or "Mandatory TestDescription requirements do not match the TestCase.")
            evidence = self._unique_evidence(
                [reference for row in mismatches for reference in row.get("evidenceRefs", [])]
                + list(step_by_type["VALIDATE_TEST_CASE"].get("evidenceRefs", []))
            )
            task_specs.append(
                {
                    "actionType": "REPAIR_TEST",
                    "category": "AUTO_TEST_ISSUE",
                    "channel": "ISSUE",
                    "taskType": "AUTOTEST_FIX",
                    "targetAgent": "TestGenerationAgent",
                    "reason": reason,
                    "evidenceRefs": evidence,
                    "description": (
                        "Investigate and repair the TestCase because it does not conform to its TestDescription."
                    ),
                    "failureSummary": reason,
                }
            )

        description_step = step_by_type["DESCRIPTION"]
        if self.continue_if_test_description_not_found and description_step.get("stepStatus") == "SKIPPED":
            task_specs.append(
                {
                    "actionType": "GENERATE_DESCRIPTION",
                    "category": None,
                    "channel": "STORAGE",
                    "taskType": "TEST_DESCRIPTION_GENERATION",
                    "targetAgent": "TestDesignGenerationAgent",
                    "approvalStatus": "PENDING",
                    "reason": (
                        "No TestDescription was found; the workflow setting permits analysis to continue "
                        "and a generation task is prepared."
                    ),
                    "evidenceRefs": [],
                    "description": "Generate a TestDescription for the existing TestCase.",
                    "testCasePath": test_state.get("testCasePath"),
                    "testRunReportUrl": self._test_run_source_locator(store, test_state),
                }
            )

        if diagnosis_output.get("failureCategory") == "SOLUTION_ISSUE":
            root_cause = diagnosis_output.get("rootCause")
            reason = (
                str(root_cause.get("summary"))
                if isinstance(root_cause, Mapping) and root_cause.get("summary")
                else "The failure was classified as a confirmed SOLUTION_ISSUE."
            )
            task_specs.append(
                {
                    "actionType": "TRIAGE_SOLUTION_ISSUE",
                    "category": "SOLUTION_ISSUE",
                    "channel": "STORAGE",
                    "taskType": "TRIAGE_SOLUTION_ISSUE",
                    "reason": reason,
                    "evidenceRefs": list(diagnosis_output.get("evidenceRefs", [])),
                    "description": "Triage the confirmed solution issue identified by the test analysis.",
                    "failureSummary": reason,
                }
            )

        existing_keys = {(task.get("testCaseId"), task.get("actionType")) for task in state["tasks"]}
        new_tasks: list[dict[str, Any]] = []
        test_case_path = test_state.get("testCasePath")
        for spec in task_specs:
            action_type = str(spec["actionType"])
            if (test_case_id, action_type) in existing_keys:
                continue
            task_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"tera:{analysis_id}:{test_case_id}:{action_type}"))
            created_at = _utc_now()
            request: dict[str, Any] = {
                "taskId": task_id,
                "taskType": spec["taskType"],
                "description": spec["description"],
                "timestamp": created_at,
                "context": {
                    "testCaseId": test_case_id,
                    "testRunExecutionId": execution_id,
                },
            }
            if action_type in {"REPAIR_TEST", "TRIAGE_SOLUTION_ISSUE"}:
                if not isinstance(test_case_path, str) or not test_case_path:
                    raise WorkflowError(f"Cannot create {action_type}: TestCase path is unavailable.")
                test_description_path = test_state.get("testDescriptionPath")
                request["context"].update(
                    {
                        "testCasePath": test_case_path,
                        "failureSummary": spec["failureSummary"],
                        "testDescriptionPath": test_description_path or None,
                    }
                )
                if action_type == "TRIAGE_SOLUTION_ISSUE":
                    request["context"]["evidenceRefs"] = spec["evidenceRefs"]
            if action_type == "GENERATE_DESCRIPTION":
                request["context"].update(
                    {
                        "testRunReportUrl": spec["testRunReportUrl"],
                        "testSourceUrl": self._external_url(spec["testCasePath"]),
                    }
                )

            request_ref: str | None = None
            if spec["channel"] == "STORAGE":
                request_ref = f"tasks/{task_id}.request.json"
            _validate_schema(request, "request.schema.json", self._registry)
            if request_ref is not None:
                store.write_json(request_ref, request)

            task = {
                "taskId": task_id,
                "testCaseId": test_case_id,
                "actionType": action_type,
                "channel": spec["channel"],
                "category": spec["category"],
                "reason": spec["reason"],
                "evidenceRefs": spec["evidenceRefs"],
                "request": request,
                "requestRef": request_ref,
                "createdAt": created_at,
            }
            for field in (
                "taskType",
                "targetAgent",
                "approvalStatus",
            ):
                if field in spec:
                    task[field] = spec[field]
            if action_type == "REPAIR_TEST":
                task.update(
                    {
                        "approvalStatus": "PENDING",
                        "issueCreationStatus": "NOT_REQUESTED",
                        "issueCreationError": None,
                        "issueUrl": None,
                        "issueId": None,
                        "issueTitle": None,
                    }
                )
            state["tasks"].append(task)
            new_tasks.append(task)
            existing_keys.add((test_case_id, action_type))

        if new_tasks:
            with self.cancellation_lock:
                self._raise_if_cancel_requested()
                self._write_state(store, state)

    def _completed_resume_result(
        self,
        analysis_directory: Path,
        state: Mapping[str, Any],
        store: LocalAnalysisStore,
    ) -> dict[str, Any]:
        """Return the saved published result when there is no pending step."""
        try:
            result = json.loads(store.read_bytes("analysis_result.json"))
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WorkflowError("Analysis has no resumable step or saved result.") from exc
        _validate_schema(result, "analysis-result.schema.json", self._registry)
        return {
            "analysisId": state["identity"]["analysisId"],
            "status": state["status"],
            "analysisDirectory": str(analysis_directory),
            "stateRef": "analysis-context.json",
            "resultRef": "analysis_result.json",
            "analysisResult": result,
            "display": _display_result(result),
            "resumed": False,
        }

    def _emit_event(
        self,
        event_type: WorkflowEventType,
        message: str,
        *,
        phase: str | None = None,
        analysis_id: str | None = None,
        analysis_directory: str | None = None,
        test_case_id: str | None = None,
        test_index: int | None = None,
        test_total: int | None = None,
        result_summary: str | None = None,
        next_step: str | None = None,
        error: str | None = None,
    ) -> None:
        """Publish best-effort progress without coupling it to workflow success."""
        if phase is not None:
            if getattr(self._thread_context, "test_case_id", None) is None:
                self._active_phase_name = phase
            else:
                self._thread_context.phase_name = phase
        event = WorkflowEvent(
            event_type=event_type,
            message=message,
            phase=phase,
            analysis_id=analysis_id,
            analysis_directory=analysis_directory,
            test_case_id=test_case_id,
            test_index=test_index,
            test_total=test_total,
            result_summary=result_summary,
            next_step=next_step,
            error=error,
        )
        _LOGGER.debug(
            "Workflow event: %s",
            json.dumps(
                _debug_value(event.__dict__),
                ensure_ascii=False,
                default=str,
            ),
        )
        try:
            if callable(self.event_reporter):
                self.event_reporter(event)
            else:
                self.event_reporter.report(event)
        # a broken reporter must not fail the analysis
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            _LOGGER.warning(
                "Workflow event reporter failed (%s); workflow continues.",
                type(exc).__name__,
            )

    def _run_prepared(
        self,
        prepared: Mapping[str, Any],
        *,
        existing_state: dict[str, Any] | None = None,
        selected_test_case_id: str | None = None,
        test_input_sources: Mapping[str, Mapping[str, str]] | None = None,
        report_test_case_id: str | None = None,
    ) -> dict[str, Any]:
        analysis_id = str(prepared["analysisId"])
        analysis_directory = Path(str(prepared["analysisDirectory"]))
        store = LocalAnalysisStore(analysis_directory)
        summary_ref = str(prepared["summaryRef"])
        try:
            summary_bytes = store.read_bytes(summary_ref)
            summary = json.loads(summary_bytes)
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WorkflowError(f"Cannot read prepared summary snapshot: {exc}") from exc
        if not isinstance(summary, dict):
            raise WorkflowError("Summary JSON root must be an object.")
        summary["_tera_summary_source"] = str(prepared.get("summarySource", ""))

        now = _utc_now()
        execution_id = self._execution_id(summary, str(prepared["summaryHash"]))
        tests = self._eligible_tests(summary, analysis_id)
        if test_input_sources:
            for test in tests:
                supplied = test_input_sources.get(test["testCaseId"])
                if supplied:
                    test["providedInputSources"] = dict(supplied)
        _LOGGER.info("Analysis prepared with %d eligible test(s).", len(tests))
        if existing_state is None:
            state = self._initial_state(
                prepared=prepared,
                summary_bytes=summary_bytes,
                tests=tests,
                execution_id=execution_id,
                now=now,
            )
        else:
            state = existing_state
            if len(state["tests"]) != len(tests):
                raise WorkflowError("Saved test state does not match the summary queue.")
            state["error"] = None
            state["resume"]["allowed"] = False
            state["resume"]["reason"] = None
            if selected_test_case_id is None:
                state["resume"]["resumeFromTestCaseId"] = None
                state["resume"]["resumeFromStepId"] = None
            else:
                selected_state = next(item for item in state["tests"] if item["testCaseId"] == selected_test_case_id)
                selected_step = next(
                    (step for step in selected_state["workflow"]["steps"] if not step["stepCommitted"]),
                    None,
                )
                state["resume"]["allowed"] = selected_step is not None
                state["resume"]["reason"] = (
                    "Addressed resume is processing the selected test case." if selected_step is not None else None
                )
                state["resume"]["resumeFromTestCaseId"] = selected_test_case_id if selected_step else None
                state["resume"]["resumeFromStepId"] = selected_step["stepId"] if selected_step else None
            report_only = (
                state["orchestration"]["steps"][2]["stepCommitted"]
                and not state["orchestration"]["steps"][3]["stepCommitted"]
            )
            if report_only:
                state["status"] = "COMPLETED"
                state["error"] = None
            elif not state["orchestration"]["steps"][2]["stepCommitted"]:
                process_step = state["orchestration"]["steps"][1]
                process_step["stepStatus"] = "IN_PROGRESS"
                process_step["completedAt"] = None
                process_step["error"] = None
            state["orchestration"]["planStatus"] = "ACTIVE"
        state_tests_by_id = {item["testCaseId"]: item for item in state["tests"]}
        with self.cancellation_lock:
            if self.on_analysis_id is not None:
                self.on_analysis_id(analysis_id)
            self._write_state(store, state)
        if existing_state is None and self.on_context_created is not None:
            self.on_context_created(analysis_id, analysis_directory)
        self._emit_event(
            WorkflowEventType.PHASE_COMPLETED,
            f"Состояние анализа создано; тестов в очереди: {len(tests)}.",
            phase="PREPARE_SUMMARY",
            analysis_id=analysis_id,
            result_summary=f"Тестов в очереди: {len(tests)}",
            next_step="PROCESS_TESTS" if tests else "PUBLISH",
        )
        try:
            repository_preparer = getattr(self.input_resolver, "prepare_repository", None)
            summary_scheme = _locator_scheme(str(prepared.get("summarySource", "")))
            needs_test_processing = any(
                any(not step.get("stepCommitted") for step in test_state["workflow"]["steps"][: len(_INPUT_PHASES)])
                and (selected_test_case_id is None or test_state["testCaseId"] == selected_test_case_id)
                for test_state in state["tests"]
            )
            remote_summary = summary_scheme in {"http", "https", "s3"}
            if callable(repository_preparer) and needs_test_processing and remote_summary:
                self._active_phase_name = "PREPARE"
                self._emit_event(
                    WorkflowEventType.PHASE_STARTED,
                    "Клонирование репозитория для подготовки входов.",
                    phase="PREPARE",
                    analysis_id=analysis_id,
                    next_step="TEST_RUN / TEST_CASE / DESCRIPTION",
                )
                repository_preparer(analysis_directory, summary)  # pylint: disable=not-callable
                self._emit_event(
                    WorkflowEventType.PHASE_COMPLETED,
                    "Репозиторий подготовлен для поиска входных файлов.",
                    phase="PREPARE",
                    analysis_id=analysis_id,
                    result_summary="Shallow clone создан или восстановлен.",
                    next_step="PROCESS_TESTS",
                )
            self._emit_event(
                WorkflowEventType.PHASE_STARTED,
                "Начата обработка очереди тестов с ограниченным числом параллельных задач.",
                phase="PROCESS_TESTS",
                analysis_id=analysis_id,
                result_summary=f"Тестов в очереди: {len(tests)}",
                next_step="Первый тест" if tests else "PUBLISH",
            )
            futures: list[Future[None]] = []
            for index, test in enumerate(tests):
                test_state = state_tests_by_id[test["testCaseId"]]
                if selected_test_case_id is not None and test["testCaseId"] != selected_test_case_id:
                    continue
                if all(step["stepCommitted"] for step in test_state["workflow"]["steps"]):
                    test["committedResult"] = self._committed_test_result(test_state)
                    test_state["analysisStatus"] = "COMPLETED"
                    test_state["workflow"]["planStatus"] = "COMPLETED"
                    continue
                task_state = deepcopy(state)
                task_test_state = next(item for item in task_state["tests"] if item["testCaseId"] == test["testCaseId"])
                task_test = deepcopy(test)

                def test_job(
                    index: int = index,
                    task: dict[str, Any] = task_test,
                    local_state: dict[str, Any] = task_state,
                    local_test_state: dict[str, Any] = task_test_state,
                ) -> None:
                    self._process_test_job(
                        store=store,
                        state=local_state,
                        test=task,
                        test_state=local_test_state,
                        summary=summary,
                        test_index=index,
                        test_total=len(tests),
                    )

                futures.append(
                    self._test_scheduler.submit(
                        analysis_id,
                        test_job,
                    )
                )

            job_errors: list[BaseException] = []
            for future in futures:
                try:
                    future.result()
                except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
                    # Wait for every submitted job before leaving the barrier.
                    job_errors.append(exc)
            if futures and not any(isinstance(error, CancelledError) for error in job_errors):
                try:
                    persisted_state = json.loads(store.read_bytes("analysis-context.json"))
                except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise WorkflowError("Cannot reload analysis state after parallel test processing.") from exc
                state.clear()
                state.update(persisted_state)
                state_tests_by_id = {item["testCaseId"]: item for item in state["tests"]}
            if any(isinstance(error, (_CancellationRequested, CancelledError)) for error in job_errors):
                raise _CancellationRequested
            if job_errors:
                raise job_errors[0]
            for index, test in enumerate(tests):
                test_state = state_tests_by_id[test["testCaseId"]]
                if all(step.get("stepCommitted") for step in test_state["workflow"]["steps"]):
                    test["committedResult"] = self._committed_test_result(test_state)
                    with self._state_lock:
                        self._ensure_test_tasks(
                            store=store,
                            state=state,
                            test_state=test_state,
                            execution_id=execution_id,
                        )
                else:
                    test["committedResult"] = (
                        None
                        if all(step.get("stepStatus") == "PENDING" for step in test_state["workflow"]["steps"])
                        else self._incomplete_test_result(test, test_state)
                    )

            unfinished_tests = [
                test_state
                for test_state in state["tests"]
                if not all(step.get("stepCommitted") for step in test_state["workflow"]["steps"])
            ]
            waiting_for_data = any(
                any(step.get("stepStatus") == "WAITING_FOR_DATA" for step in test_state["workflow"]["steps"])
                for test_state in unfinished_tests
            )
            target_status = "WAITING_FOR_DATA" if waiting_for_data else "PARTIAL" if unfinished_tests else "COMPLETED"
            for test in tests:
                test_state = state_tests_by_id[test["testCaseId"]]
                if all(step.get("stepCommitted") for step in test_state["workflow"]["steps"]):
                    test["committedResult"] = self._committed_test_result(test_state)
                else:
                    test["committedResult"] = (
                        None
                        if all(step.get("stepStatus") == "PENDING" for step in test_state["workflow"]["steps"])
                        else self._incomplete_test_result(test, test_state)
                    )
            publish_tests = [
                test for test in tests if target_status == "COMPLETED" or test["committedResult"] is not None
            ]
            if unfinished_tests:
                state["queue"]["currentIndex"] = min(item["executionOrder"] - 1 for item in unfinished_tests)
                state["progress"]["currentTestId"] = None
                state["progress"]["currentStepId"] = None
                state["progress"]["completedTests"] = sum(
                    all(step.get("stepCommitted") for step in item["workflow"]["steps"]) for item in state["tests"]
                )
                first_pending_test = min(unfinished_tests, key=lambda item: item["executionOrder"])
                first_pending = next(
                    step for step in first_pending_test["workflow"]["steps"] if not step["stepCommitted"]
                )
                state["resume"] = {
                    "allowed": True,
                    "reason": "One or more test cases have an uncommitted step.",
                    "resumeFromTestCaseId": first_pending["testCaseId"],
                    "resumeFromStepId": first_pending["stepId"],
                    "lastResumeAt": state["resume"].get("lastResumeAt"),
                    "invalidatedSteps": [],
                }
                state["checkpoint"]["activeTestCaseId"] = None
                state["checkpoint"]["activeStepId"] = None
                state["orchestration"]["steps"][1]["stepStatus"] = "IN_PROGRESS"
                state["orchestration"]["steps"][1]["completedAt"] = None
                state["orchestration"]["planStatus"] = "PAUSED"
                state["status"] = target_status
                self._write_state(store, state)

            publish_step = state["orchestration"]["steps"][2]
            publish_was_committed = bool(publish_step["stepCommitted"])
            if publish_was_committed:
                result = publish_step["output"]["analysisResult"]
                result_ref = "analysis_result.json"
                try:
                    saved_result = json.loads(store.read_bytes(result_ref))
                except ValueError:
                    saved_result = None
                if saved_result is None:
                    _validate_schema(result, "analysis-result.schema.json", self._registry)
                    result_ref = store.write_json(result_ref, result)
                else:
                    _validate_schema(saved_result, "analysis-result.schema.json", self._registry)
                    if saved_result != result:
                        raise WorkflowError("Committed PUBLISH result is inconsistent.")
                with self.cancellation_lock:
                    self._raise_if_cancel_requested()
                    self._finish_publish_state(
                        store=store,
                        state=state,
                        publish_step=publish_step,
                        result_ref=result_ref,
                        target_status=str(result.get("analysisStatus", target_status)),
                    )
            else:
                result = self._publish(
                    store=store,
                    state=state,
                    tests=publish_tests,
                    execution_id=execution_id,
                    analysis_id=analysis_id,
                    analysis_date=analysis_directory.parent.name,
                    target_status=target_status,
                )
                result_ref = "analysis_result.json"
            if not publish_was_committed:
                self._emit_event(
                    WorkflowEventType.PHASE_COMPLETED,
                    "Результат публикации сохранён.",
                    phase="PUBLISH",
                    analysis_id=analysis_id,
                    result_summary="Итоговый результат и состояние сохранены.",
                    next_step="REPORT",
                )
            report_ref: str | None = None
            report: str | None = None
            report_step = state["orchestration"]["steps"][3]
            report_was_committed = bool(report_step["stepCommitted"])
            if report_was_committed:
                try:
                    report_ref = str(report_step["output"]["reportRef"])
                    report = _as_text(store.read_bytes(report_ref))
                except ValueError:
                    report = None
                    report_ref = None
            else:
                try:
                    report = self._generate_report(
                        store=store,
                        state=state,
                        analysis_id=analysis_id,
                        analysis_directory=analysis_directory,
                        test_case_id=report_test_case_id,
                    )
                except _CancellationRequested:
                    raise
                # the JSON result is kept and REPORT can be retried
                except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
                    _LOGGER.warning(
                        "REPORT generation failed (%s); analysis result is preserved.",
                        type(exc).__name__,
                    )
                    report = None
                    self._fail_report_step(state, "REPORT_GENERATION_FAILED")
                    self._allow_report_resume(state, test_case_id=report_test_case_id)
                    with self.cancellation_lock:
                        self._raise_if_cancel_requested()
                        self._write_state(store, state)
                    self._emit_event(
                        WorkflowEventType.PHASE_FAILED,
                        "Markdown-отчёт не создан; итоговый JSON-результат сохранён.",
                        phase="REPORT",
                        analysis_id=analysis_id,
                        error="REPORT_GENERATION_FAILED",
                    )

            if report is not None and not report_was_committed:
                committed_report_step = json.loads(json.dumps(report_step))
                try:
                    with self.cancellation_lock:
                        self._raise_if_cancel_requested()
                        report_ref = (
                            self._next_resume_report_ref(store)
                            if report_test_case_id is not None
                            else "analysis_report.md"
                        )
                        report_ref = store.write_bytes(report_ref, report.encode("utf-8"))
                        report_step["stepStatus"] = "COMPLETED"
                        report_step["completedAt"] = _utc_now()
                        report_step["resultRef"] = "steps/step-report.json"
                        report_step["output"] = {"reportRef": report_ref}
                        report_step["findings"] = ["Markdown-отчёт сохранён."]
                        report_step["stepCommitted"] = True
                        store.write_json(report_step["resultRef"], report_step)
                        report_artifact_id = (
                            f"artifact-analysis-report-{Path(report_ref).stem.removeprefix('analysis_report_resume_')}"
                            if report_test_case_id is not None
                            else "artifact-analysis-report"
                        )
                        state["artifacts"].append(
                            self._artifact(
                                artifact_id=report_artifact_id,
                                artifact_type="FINAL_REPORT",
                                ref=report_ref,
                                test_case_id=report_test_case_id,
                                producer=report_step["stepId"],
                            )
                        )
                        self._write_state(store, state)
                # the JSON result is kept and REPORT can be retried
                except Exception as exc:  # pylint: disable=broad-exception-caught
                    try:
                        state.clear()
                        state.update(json.loads(store.read_bytes("analysis-context.json")))
                    except (OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError):
                        state["orchestration"]["steps"][3] = committed_report_step
                    _LOGGER.warning(
                        "Cannot save analysis report (%s); analysis result is preserved.",
                        type(exc).__name__,
                    )
                    self._fail_report_step(state, "REPORT_SAVE_FAILED")
                    self._allow_report_resume(state, test_case_id=report_test_case_id)
                    with self.cancellation_lock:
                        if self.cancel_event.is_set():
                            raise _CancellationRequested from exc
                        self._write_state(store, state)
                    report = None
                    report_ref = None
                    self._emit_event(
                        WorkflowEventType.PHASE_FAILED,
                        "Markdown-отчёт не сохранён; итоговый JSON-результат сохранён.",
                        phase="REPORT",
                        analysis_id=analysis_id,
                        error="REPORT_SAVE_FAILED",
                    )

            if report_step.get("stepCommitted"):
                state["resume"].pop("reportTestCaseId", None)

            try:
                with self.cancellation_lock:
                    self._raise_if_cancel_requested()
                    state["progress"]["currentStepId"] = None
                    state["checkpoint"]["activeStepId"] = None
                    state["orchestration"]["planStatus"] = "COMPLETED" if target_status == "COMPLETED" else "PAUSED"
                    self._write_state(store, state)
                if report_step["stepStatus"] == "FAILED":
                    self._allow_report_resume(state, test_case_id=report_test_case_id)
                    with self.cancellation_lock:
                        self._raise_if_cancel_requested()
                        self._write_state(store, state)
                if report_ref:
                    self._emit_event(
                        WorkflowEventType.PHASE_COMPLETED,
                        "Markdown-отчёт сохранён.",
                        phase="REPORT",
                        analysis_id=analysis_id,
                        result_summary="Отчёт готов к доставке в OpenCode.",
                        next_step="ANALYSIS_COMPLETED",
                    )
            # the published result stays committed
            except Exception as exc:  # pylint: disable=broad-exception-caught
                if isinstance(exc, _CancellationRequested):
                    raise
                _LOGGER.warning(
                    "Cannot finalize report state (%s); published result is preserved.",
                    type(exc).__name__,
                )
                if report_ref:
                    self._fail_report_step(state, "REPORT_STATE_SAVE_FAILED")
                    self._allow_report_resume(state, test_case_id=report_test_case_id)
                    report = None
                    report_ref = None
            repository_cleanup = getattr(self.input_resolver, "cleanup_repository", None)
            pending_input_steps = any(
                not step.get("stepCommitted")
                for test_state in state["tests"]
                for step in test_state["workflow"]["steps"][: len(_INPUT_PHASES)]
            )
            if callable(repository_cleanup) and remote_summary and not pending_input_steps:
                try:
                    repository_cleanup(analysis_directory)  # pylint: disable=not-callable
                except (OSError, ValueError, TestInputResolutionError) as cleanup_error:
                    _LOGGER.warning(
                        "Cannot remove analysis clone after REPORT (%s).",
                        type(cleanup_error).__name__,
                    )
            _LOGGER.info("Analysis workflow completed.")
            if target_status == "COMPLETED":
                self._emit_event(
                    WorkflowEventType.ANALYSIS_COMPLETED,
                    "Анализ завершён.",
                    analysis_id=analysis_id,
                    result_summary=(
                        "Результат и Markdown-отчёт сохранены."
                        if report_ref
                        else "Результат сохранён; Markdown-отчёт недоступен."
                    ),
                    next_step="Готово",
                )
            return {
                "analysisId": analysis_id,
                "status": target_status,
                "analysisDirectory": str(analysis_directory),
                "stateRef": "analysis-context.json",
                "resultRef": result_ref,
                "analysisResult": result,
                "display": _display_result(result),
            }
        except _CancellationRequested:
            self._active_phase_name = "CANCEL"
            try:
                persisted_state = json.loads(store.read_bytes("analysis-context.json"))
            except (OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise WorkflowError("Cannot restore the last committed state after cancellation.") from exc
            state.clear()
            state.update(persisted_state)
            self._record_cancellation(store, state)
            self._emit_event(
                WorkflowEventType.ANALYSIS_CANCELLED,
                "Анализ отменён; committed результаты и checkpoint сохранены.",
                analysis_id=analysis_id,
                phase=self._active_phase_name,
                test_case_id=self._active_test_case_id,
                next_step=state["resume"].get("resumeFromStepId"),
            )
            return {
                "analysisId": analysis_id,
                "status": "CANCELLED",
                "analysisDirectory": str(analysis_directory),
                "stateRef": "analysis-context.json",
                "resumeAllowed": state["resume"]["allowed"],
                "resumeFromStepId": state["resume"]["resumeFromStepId"],
                "display": "Analysis cancelled; committed results are preserved.",
            }
        except Exception as exc:
            _LOGGER.warning("Analysis workflow failed (%s).", type(exc).__name__)
            if not (state.get("status") == "COMPLETED" and self._active_phase_name == "REPORT"):
                self._record_failure(store, state, exc)
            if isinstance(exc, WorkflowError):
                raise
            raise WorkflowError(f"Workflow failed: {exc}") from exc

    def _record_test_case_error(
        self,
        store: LocalAnalysisStore,
        state: dict[str, Any],
        test: Mapping[str, Any],
        test_state: dict[str, Any],
        exc: Exception,
    ) -> None:
        """Persist a recoverable per-test failure without stopping the queue."""
        with self._state_lock:
            persisted_state = json.loads(store.read_bytes("analysis-context.json"))
            persisted_test = next(
                item for item in persisted_state["tests"] if item["testCaseId"] == test_state["testCaseId"]
            )
            test_state.clear()
            test_state.update(persisted_test)
        now = _utc_now()
        current_step_id = test_state["progress"].get("currentStepId")
        step = next(
            (item for item in test_state["workflow"]["steps"] if item["stepId"] == current_step_id),
            next((item for item in test_state["workflow"]["steps"] if not item["stepCommitted"]), None),
        )
        if step is None:
            raise WorkflowError(f"No uncommitted step remains for test case '{test['testCaseId']}'.")
        if isinstance(exc, _TestCaseProcessingError):
            detail = _safe_debug_text(str(exc))[:500]
        elif isinstance(exc, TestInputResolutionError):
            detail = "Test input resolution failed."
        else:
            detail = "Test case processing failed."
        safe_message = f"{step['stepType']} failed: {detail}"
        step["stepStatus"] = "FAILED"
        step["completedAt"] = now
        step["error"] = {"code": "TEST_CASE_FAILED", "message": safe_message}
        test_state["analysisStatus"] = "FAILED"
        test_state["workflow"]["planStatus"] = "FAILED"
        test_state["workflow"]["updatedAt"] = now
        test_state["error"] = {"code": "TEST_CASE_FAILED", "message": safe_message}
        test_state["progress"]["currentStepId"] = None
        test_state["checkpoint"]["resumeFromStepId"] = step["stepId"]
        state["progress"]["currentStepId"] = None
        state["progress"]["currentTestId"] = None
        state["progress"]["completedTests"] = sum(
            all(item.get("stepCommitted") for item in case["workflow"]["steps"]) for case in state["tests"]
        )
        self._set_checkpoint(state, None, None, now=now)
        state["orchestration"]["steps"][1]["stepStatus"] = "IN_PROGRESS"
        state["orchestration"]["steps"][1]["error"] = None
        with self._state_lock:
            latest = json.loads(store.read_bytes("analysis-context.json"))
            latest_test = next(item for item in latest["tests"] if item["testCaseId"] == test_state["testCaseId"])
            latest_test.clear()
            latest_test.update(deepcopy(test_state))
            latest["progress"]["completedTests"] = sum(
                all(item.get("stepCommitted") for item in case["workflow"]["steps"]) for case in latest["tests"]
            )
            unfinished = [
                case
                for case in latest["tests"]
                if not all(item.get("stepCommitted") for item in case["workflow"]["steps"])
            ]
            latest["queue"]["currentIndex"] = min(
                (case["executionOrder"] - 1 for case in unfinished),
                default=len(latest["queue"]["order"]),
            )
            if unfinished:
                first_unfinished = min(unfinished, key=lambda case: case["executionOrder"])
                latest["resume"] = {
                    "allowed": True,
                    "reason": "One or more test cases have an uncommitted step.",
                    "resumeFromTestCaseId": first_unfinished["testCaseId"],
                    "resumeFromStepId": next(
                        item["stepId"] for item in first_unfinished["workflow"]["steps"] if not item["stepCommitted"]
                    ),
                    "lastResumeAt": latest["resume"].get("lastResumeAt"),
                    "invalidatedSteps": [],
                }
            self._write_state_unlocked(store, latest)
        self._emit_event(
            WorkflowEventType.PHASE_FAILED,
            f"Ошибка обработки тест-кейса {test['testCaseId']}; очередь продолжается.",
            phase=str(step["stepType"]),
            analysis_id=str(state["identity"]["analysisId"]),
            test_case_id=str(test["testCaseId"]),
            error="TEST_CASE_FAILED",
            next_step="Следующий тест очереди",
        )

    def _incomplete_test_result(
        self,
        test: Mapping[str, Any],
        test_state: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Build the schema-defined interim result for one uncommitted test."""
        steps = test_state["workflow"]["steps"]
        missing = self._merge_missing(
            *[step.get("missingInformation", []) for step in steps if isinstance(step, Mapping)]
        )
        for step in steps:
            if step.get("stepStatus") == "WAITING_FOR_DATA":
                missing = self._merge_missing(missing, step.get("missingInformation", []))
            elif step.get("stepStatus") == "FAILED":
                missing = self._merge_missing(
                    missing,
                    [
                        {
                            "item": step.get("stepType", "test input"),
                            "reason": (step.get("error") or {}).get("message", "Test case processing failed."),
                            "required": True,
                            "correlationId": None,
                        }
                    ],
                )
        has_started_step = any(step.get("stepStatus") != "PENDING" for step in steps)
        return {
            "testCaseId": test["testCaseId"],
            "testCasePath": test_state.get("testCasePath"),
            "analysisStatus": (
                "FAILED"
                if any(step.get("stepStatus") == "FAILED" for step in steps)
                else "IN_PROGRESS"
                if has_started_step
                else "PENDING"
            ),
            "validation": dict(test_state.get("validation", {"status": "NOT_PERFORMED", "coverage": None})),
            "diagnosis": None,
            "flakyAssessment": {"status": "NOT_ASSESSED", "evidenceRefs": []},
            "recommendations": [],
            "missingInformation": missing,
            "nextAction": None,
            "runs": test_state["runs"],
        }

    @staticmethod
    def _execution_id(summary: Mapping[str, Any], summary_hash: str) -> str:
        """Определяет идентификатор запуска тестов из summary или его хеша."""
        execution_info = summary.get("execution_info")
        if isinstance(execution_info, dict):
            for key in ("testRunExecutionId", "test_run_execution_id", "execution_id"):
                value = execution_info.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        return f"summary-{summary_hash.removeprefix('sha256:')[:32]}"

    @staticmethod
    def _test_identity(item: Mapping[str, Any]) -> str | None:
        """Находит идентификатор теста в записи summary."""
        for key in ("testCaseId", "test_case_id", "test_name", "name"):
            value = item.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    def _eligible_tests(
        self,
        summary: Mapping[str, Any],
        analysis_id: str,
    ) -> list[dict[str, Any]]:
        """Формирует упорядоченную очередь тестов, подходящих для анализа."""
        details = summary.get("test_details")
        if not isinstance(details, list):
            raise WorkflowError("Summary field 'test_details' must be an array.")
        tests: list[dict[str, Any]] = []
        occurrences: dict[str, int] = {}
        for source_index, item in enumerate(details):
            if not isinstance(item, dict):
                raise WorkflowError(f"Summary test_details[{source_index}] must be an object.")
            status = str(item.get("status", "")).upper()
            if status not in _ELIGIBLE_STATUSES:
                continue
            identity = self._test_identity(item)
            if identity is None:
                raise WorkflowError(f"Eligible summary entry at index {source_index} has no test identifier.")
            occurrence = occurrences.get(identity, 0) + 1
            occurrences[identity] = occurrence
            test_case_id = identity if occurrence == 1 else f"{identity}#{occurrence}"
            run_id = next(
                (
                    str(item[key])
                    for key in ("runId", "run_id", "uuid")
                    if item.get(key) is not None and str(item[key]).strip()
                ),
                str(uuid.uuid5(uuid.NAMESPACE_URL, f"{analysis_id}:{source_index}:{identity}")),
            )
            tests.append(
                {
                    "testCaseId": test_case_id,
                    "testName": identity,
                    "status": status,
                    "sourceIndex": source_index,
                    "summaryEntry": item,
                    "run": {
                        "runId": run_id,
                        "status": status,
                        "timestamp": self._execution_timestamp(summary),
                    },
                }
            )
        return tests

    @staticmethod
    def _execution_timestamp(summary: Mapping[str, Any]) -> str:
        """Преобразует временную метку запуска к формату UTC."""
        execution_info = summary.get("execution_info")
        if isinstance(execution_info, dict):
            value = execution_info.get("timestamp") or execution_info.get("execution_date")
            if isinstance(value, str) and value.strip():
                text = value.strip().removesuffix(" UTC").replace(" ", "T", 1)
                try:
                    parsed = datetime.fromisoformat(text)
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=UTC)
                    return parsed.astimezone(UTC).isoformat().replace("+00:00", "Z")
                except ValueError:
                    pass
        return _utc_now()

    def _initial_state(
        self,
        *,
        prepared: Mapping[str, Any],
        summary_bytes: bytes,
        tests: list[dict[str, Any]],
        execution_id: str,
        now: str,
    ) -> dict[str, Any]:
        """Создаёт исходное состояние анализа и записи шагов очереди."""
        analysis_id = str(prepared["analysisId"])
        summary_ref = str(prepared["summaryRef"])
        manifest_ref = str(prepared["manifestRef"])
        queue_ids = [test["testCaseId"] for test in tests]
        test_states: list[dict[str, Any]] = []
        input_tests: dict[str, Any] = {}
        for order, test in enumerate(tests, start=1):
            test_id = test["testCaseId"]
            steps: list[dict[str, Any]] = []
            for phase_index, phase in enumerate(_TEST_PHASES, start=1):
                step = self._new_step(
                    step_id=f"step-{order:04d}-{phase.lower()}",
                    step_type=phase,
                    test_case_id=test_id,
                    order=phase_index,
                    status="IN_PROGRESS" if phase_index == 1 else "PENDING",
                )
                if phase_index > 1:
                    step["dependencies"] = [steps[-1]["stepId"]]
                steps.append(step)
            test_states.append(
                {
                    "testCaseId": test_id,
                    "testCasePath": None,
                    "testDescriptionPath": "",
                    "executionStatus": test["status"],
                    "executionOrder": order,
                    "analysisStatus": "PENDING",
                    "validation": {"status": "NOT_PERFORMED", "coverage": None},
                    "inputs": {
                        "testCase": None,
                        "testDescription": None,
                        "testRunReport": None,
                        "testCaseDependencies": [],
                    },
                    "workflow": {
                        "workflowId": f"{analysis_id}:{test_id}",
                        "planStatus": "ACTIVE",
                        "updatedAt": now,
                        "steps": steps,
                    },
                    "checkpoint": {
                        "checkpointId": f"checkpoint-{order:04d}-0",
                        "createdAt": now,
                        "testCaseId": test_id,
                        "lastCompletedStepId": None,
                        "resumeFromStepId": steps[0]["stepId"],
                    },
                    "progress": {
                        "totalSteps": len(steps),
                        "completedSteps": 0,
                        "currentStepId": steps[0]["stepId"],
                        "lastUpdatedAt": now,
                    },
                    "runs": [test["run"]],
                    "error": None,
                }
            )
            input_tests[test_id] = {
                "testCase": None,
                "testDescription": None,
                "testRunReport": None,
                "testCaseDependencies": [],
                "hashes": {
                    "testCase": None,
                    "testDescription": None,
                    "testRunReport": None,
                    "testCaseDependencies": [],
                },
            }

        root_steps = [
            self._new_step(
                step_id="step-prepare-summary",
                step_type="PREPARE_SUMMARY",
                test_case_id=None,
                order=1,
                status="COMPLETED",
                result_ref="steps/step-prepare-summary.json",
                input_refs=[summary_ref, manifest_ref],
                started_at=now,
                completed_at=now,
                committed=True,
                output={"queuedTestIds": queue_ids},
            ),
            self._new_step(
                step_id="step-process-tests",
                step_type="PROCESS_TESTS",
                test_case_id=None,
                order=2,
                status="IN_PROGRESS" if tests else "COMPLETED",
                dependencies=["step-prepare-summary"],
                started_at=now,
                completed_at=None if tests else now,
            ),
            self._new_step(
                step_id="step-publish",
                step_type="PUBLISH",
                test_case_id=None,
                order=3,
                status="PENDING",
                dependencies=["step-process-tests"],
            ),
            self._new_step(
                step_id="step-report",
                step_type="REPORT",
                test_case_id=None,
                order=4,
                status="PENDING",
                dependencies=["step-publish"],
            ),
        ]
        config_hash = self._resume_config_hash(self.project_root / "config" / "config.yaml")
        opencode_hash = self._file_hash(self.project_root / "opencode.json")
        cloud_enabled = self._cloud_enabled()
        state: dict[str, Any] = {
            "schemaVersion": "1.0",
            "identity": {
                "analysisId": analysis_id,
                "testRunExecutionId": execution_id,
            },
            "status": "IN_PROGRESS",
            "createdAt": now,
            "updatedAt": now,
            "queue": {"order": queue_ids, "currentIndex": 0},
            "progress": {
                "totalTests": len(tests),
                "completedTests": 0,
                "currentTestId": queue_ids[0] if queue_ids else None,
                "currentStepId": (test_states[0]["workflow"]["steps"][0]["stepId"] if test_states else None),
                "lastUpdatedAt": now,
            },
            "checkpoint": {
                "checkpointId": f"checkpoint-{analysis_id}-0",
                "createdAt": now,
                "activeTestCaseId": queue_ids[0] if queue_ids else None,
                "activeStepId": (test_states[0]["workflow"]["steps"][0]["stepId"] if test_states else "step-publish"),
                "lastCompletedStepId": "step-prepare-summary",
            },
            "orchestration": {
                "workflowId": analysis_id,
                "planStatus": "ACTIVE",
                "updatedAt": now,
                "steps": root_steps,
            },
            "tests": test_states,
            "inputs": {
                "manifestRef": manifest_ref,
                "summaryTestRunReport": {
                    "ref": summary_ref,
                    "capturedAt": now,
                    "hash": str(prepared["summaryHash"]),
                },
                "tests": input_tests,
            },
            "artifacts": [
                self._artifact(
                    artifact_id="artifact-summary-step",
                    artifact_type="STEP_RESULT",
                    ref="steps/step-prepare-summary.json",
                    test_case_id=None,
                    producer="step-prepare-summary",
                    created_at=now,
                )
            ],
            "tasks": [],
            "runContext": {
                "CLOUD_ENABLE": cloud_enabled,
                "configHash": config_hash,
                "opencodeHash": opencode_hash,
                "schemaVersion": "1.0",
            },
            "resume": {
                "allowed": False,
                "reason": None,
                "resumeFromTestCaseId": None,
                "resumeFromStepId": None,
                "lastResumeAt": None,
                "invalidatedSteps": [],
            },
            "error": None,
        }
        summary_step = root_steps[0]
        LocalAnalysisStore(Path(str(prepared["analysisDirectory"]))).write_json(
            str(summary_step["resultRef"]), summary_step
        )
        if len(summary_bytes) == 0:
            raise WorkflowError("Summary snapshot is empty.")
        _validate_schema(state, "analysis-context.schema.json", self._registry)
        return state

    @staticmethod
    def _new_step(
        *,
        step_id: str,
        step_type: str,
        test_case_id: str | None,
        order: int,
        status: str = "PENDING",
        dependencies: list[str] | None = None,
        result_ref: str | None = None,
        input_refs: list[str] | None = None,
        started_at: str | None = None,
        completed_at: str | None = None,
        committed: bool = False,
        output: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Создаёт запись состояния одного шага workflow."""
        return {
            "stepId": step_id,
            "testCaseId": test_case_id,
            "stepType": step_type,
            "stepStatus": status,
            "startedAt": started_at,
            "completedAt": completed_at,
            "order": order,
            "dependencies": dependencies or [],
            "resultRef": result_ref,
            "inputRefs": input_refs or [],
            "output": output or {},
            "evidenceRefs": [],
            "findings": [],
            "missingInformation": [],
            "error": None,
            "stepCommitted": committed,
        }

    @staticmethod
    def _artifact(
        *,
        artifact_id: str,
        artifact_type: str,
        ref: str,
        test_case_id: str | None,
        producer: str,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        """Создаёт запись артефакта, связанного с анализом."""
        return {
            "artifactId": artifact_id,
            "artifactType": artifact_type,
            "ref": ref,
            "testCaseId": test_case_id,
            "createdAt": created_at or _utc_now(),
            "producerStepId": producer,
        }

    def _prepare_test_inputs(
        self,
        *,
        store: LocalAnalysisStore,
        state: dict[str, Any],
        summary: Mapping[str, Any],
        test: dict[str, Any],
        test_state: dict[str, Any],
        provided_sources: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """Получает, сохраняет и регистрирует входные файлы теста."""
        contents: dict[str, Any] = {}
        manifest_ref = str(state["inputs"]["manifestRef"])
        try:
            manifest = json.loads(store.read_bytes(manifest_ref))
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WorkflowError("Cannot load the input manifest while preparing a test.") from exc
        manifest_sources_to_add: list[dict[str, Any]] = []
        used_refs: list[str] = []
        test_key = self._safe_test_key(test["testCaseId"])
        input_record = state["inputs"]["tests"][test["testCaseId"]]
        methods = {
            "TEST_RUN": "resolve_test_run",
            "TEST_CASE": "resolve_test_case",
            "DESCRIPTION": "resolve_test_description",
        }
        input_names = {
            "TEST_RUN": "testRunReport",
            "TEST_CASE": "testCase",
            "DESCRIPTION": "testDescription",
        }
        source_kinds = {
            "TEST_RUN": "TEST_RUN_REPORT",
            "TEST_CASE": "TEST_CASE",
            "DESCRIPTION": "TEST_DESCRIPTION",
        }
        resolved_inputs: dict[str, InputFile | None] = {}
        previous_step: dict[str, Any] | None = None

        for step_index, phase in enumerate(_INPUT_PHASES):
            self._raise_if_cancel_requested()
            step = test_state["workflow"]["steps"][step_index]
            if step.get("stepCommitted"):
                resolved_inputs_for_step = self._load_committed_input_step(
                    store=store,
                    manifest=manifest,
                    test_state=test_state,
                    phase=phase,
                )
                resolved_inputs.update(resolved_inputs_for_step["resolved"])
                loaded_contents = resolved_inputs_for_step["contents"]
                input_paths = contents.setdefault("inputPaths", {})
                input_paths.update(loaded_contents.pop("inputPaths", {}))
                contents.update(loaded_contents)
                used_refs.extend(resolved_inputs_for_step["refs"])
                previous_step = step
                continue

            self._thread_context.phase_name = phase
            self._emit_event(
                WorkflowEventType.PHASE_STARTED,
                {
                    "TEST_RUN": "Загрузка отчёта TestRun.",
                    "TEST_CASE": "Загрузка TestCase и его зависимостей.",
                    "DESCRIPTION": "Загрузка TestDescription.",
                }[phase],
                phase=phase,
                analysis_id=str(state["identity"]["analysisId"]),
                test_case_id=test["testCaseId"],
                next_step="Получить и сохранить входной snapshot",
            )
            step["stepStatus"] = "IN_PROGRESS"
            step["startedAt"] = _utc_now()
            step["completedAt"] = None
            step["error"] = None
            step["missingInformation"] = []
            step["inputRefs"] = (
                [previous_step["resultRef"]]
                if previous_step is not None and isinstance(previous_step.get("resultRef"), str)
                else ([str(state["inputs"]["summaryTestRunReport"]["ref"])] if phase == "TEST_RUN" else [])
            )
            test_state["progress"]["currentStepId"] = step["stepId"]
            state["progress"]["currentStepId"] = step["stepId"]
            self._set_checkpoint(state, test["testCaseId"], step["stepId"], now=_utc_now())
            with self.cancellation_lock:
                self._raise_if_cancel_requested()
                self._write_state(store, state)

            resolver_method = getattr(self.input_resolver, methods[phase], None)
            if not callable(resolver_method):
                raise WorkflowError(f"Input resolver does not implement {methods[phase]}().")
            try:
                provided_locator = (provided_sources or {}).get(phase)
                load_provided = getattr(self.input_resolver, "load_provided_input", None)
                if provided_locator is not None:
                    if not callable(load_provided):
                        raise WorkflowError("Input resolver does not support explicitly provided files.")
                    source_file = _call_logged_method(
                        load_provided,
                        provided_locator,
                        phase,
                        test["summaryEntry"],
                        argument_names=("locator", "phase", "test"),
                    )
                elif phase == "TEST_RUN":
                    source_file = _call_logged_method(
                        resolver_method,
                        test["summaryEntry"],
                        summary,
                        argument_names=("test", "summary"),
                    )
                elif phase == "TEST_CASE":
                    test_run = resolved_inputs.get("testRunReport")
                    source_file = (
                        _call_logged_method(
                            resolver_method,
                            test_run,
                            test["summaryEntry"],
                            summary,
                            argument_names=("test_run", "test", "summary"),
                        )
                        if test_run is not None
                        else None
                    )
                else:
                    test_case = resolved_inputs.get("testCase")
                    source_file = (
                        _call_logged_method(
                            resolver_method,
                            test_case,
                            test["summaryEntry"],
                            summary,
                            argument_names=("test_case", "test", "summary"),
                        )
                        if test_case is not None
                        else None
                    )
            except _CancellationRequested:
                raise
            except Exception as exc:  # resolver failures belong to this test only
                raise _TestCaseProcessingError("Test input resolution failed.") from exc
            self._raise_if_cancel_requested()
            input_name = input_names[phase]
            if source_file is None:
                if phase == "DESCRIPTION" and self.continue_if_test_description_not_found:
                    input_refs = (
                        [previous_step["resultRef"]]
                        if previous_step is not None and isinstance(previous_step.get("resultRef"), str)
                        else []
                    )
                    self._commit_skipped_test_step(
                        store=store,
                        state=state,
                        test=test,
                        test_state=test_state,
                        step_index=step_index,
                        output={"inputRefs": []},
                        input_refs=input_refs,
                    )
                    self._emit_event(
                        WorkflowEventType.PHASE_SKIPPED,
                        "TestDescription не найден; шаг пропущен настройкой workflow.",
                        phase=phase,
                        analysis_id=str(state["identity"]["analysisId"]),
                        test_case_id=test["testCaseId"],
                        result_summary="TestDescription отсутствует.",
                        next_step="VALIDATE_TEST_CASE",
                    )
                    previous_step = step
                    continue
                missing = [
                    {
                        "item": input_name,
                        "reason": "The test input resolver did not provide this file.",
                        "required": True,
                        "correlationId": None,
                    }
                ]
                return {
                    "missing": missing,
                    "waitingStep": step,
                    "contents": contents,
                }
            self._raise_if_cancel_requested()
            if not isinstance(source_file, InputFile):
                raise _TestCaseProcessingError(f"Input resolver returned an invalid {input_name} value.")

            file_name = Path(source_file.source_locator.replace("\\", "/")).name
            if not file_name or file_name in {".", ".."}:
                file_name = f"{input_name}.txt"
            ref = f"inputs/tests/{test_key}/{input_name}/{file_name}"
            store.write_bytes(ref, source_file.content)
            snapshot_content = store.read_bytes(ref)
            resolved_inputs[input_name] = InputFile(source_file.source_locator, snapshot_content)
            digest = _sha256(source_file.content)
            manifest_sources_to_add.append(
                {
                    "sourceKind": source_kinds[phase],
                    "sourceLocator": source_file.source_locator,
                    "snapshotRef": ref,
                    "sourceHash": digest,
                }
            )
            input_record[input_name] = ref
            input_record["hashes"][input_name] = digest
            test_state["inputs"][input_name] = ref
            contents[input_name] = _as_text(snapshot_content)
            contents.setdefault("inputPaths", {})[input_name] = source_file.source_locator
            used_refs.append(ref)
            if phase == "TEST_CASE":
                test_state["testCasePath"] = source_file.source_locator
                graph_method = getattr(self.input_resolver, "resolve_test_case_dependencies_with_graph", None)
                dependency_method = getattr(self.input_resolver, "resolve_test_case_dependencies", None)
                try:
                    if callable(graph_method):
                        dependencies, dependency_graph = _call_logged_method(
                            graph_method,
                            resolved_inputs[input_name],
                            argument_names=("test_case",),
                        )
                    elif callable(dependency_method):
                        dependencies = _call_logged_method(
                            dependency_method,
                            resolved_inputs[input_name],
                            argument_names=("test_case",),
                        )
                        dependency_graph = None
                    else:
                        raise WorkflowError("Input resolver does not implement resolve_test_case_dependencies().")
                except _CancellationRequested:
                    raise
                except Exception as exc:  # resolver failures belong to this test only
                    raise _TestCaseProcessingError("TestCase dependency resolution failed.") from exc
                self._raise_if_cancel_requested()
                if not isinstance(dependencies, (list, tuple)) or any(
                    not isinstance(item, InputFile) for item in dependencies
                ):
                    raise _TestCaseProcessingError("Input resolver returned invalid TestCase dependencies.")
                if dependency_graph is not None and (
                    not isinstance(dependency_graph, list)
                    or any(not isinstance(node, Mapping) for node in dependency_graph)
                ):
                    raise _TestCaseProcessingError("Input resolver returned an invalid TestCase dependency graph.")
                dependency_refs: list[str] = []
                dependency_hashes: list[str] = []
                dependency_contents: list[dict[str, str]] = []
                for dependency_index, dependency in enumerate(dependencies):
                    dependency_name = (
                        Path(dependency.source_locator.replace("\\", "/")).name
                        or f"dependency-{dependency_index:04d}.txt"
                    )
                    dependency_ref = (
                        f"inputs/tests/{test_key}/testCaseDependencies/{dependency_index:04d}/{dependency_name}"
                    )
                    store.write_bytes(dependency_ref, dependency.content)
                    dependency_hash = _sha256(dependency.content)
                    manifest_sources_to_add.append(
                        {
                            "sourceKind": "TEST_CASE_DEPENDENCY",
                            "sourceLocator": dependency.source_locator,
                            "snapshotRef": dependency_ref,
                            "sourceHash": dependency_hash,
                        }
                    )
                    used_refs.append(dependency_ref)
                    dependency_refs.append(dependency_ref)
                    dependency_hashes.append(dependency_hash)
                    dependency_contents.append(
                        {
                            "sourceRef": dependency_ref,
                            "sourceLocator": dependency.source_locator,
                            "content": _as_text(dependency.content),
                        }
                    )
                locator_to_ref = {
                    source_file.source_locator: ref,
                    **{
                        dependency.source_locator: dependency_ref
                        for dependency, dependency_ref in zip(dependencies, dependency_refs, strict=True)
                    },
                }
                if not dependency_graph:
                    dependency_graph = [
                        {
                            "sourceLocator": source_file.source_locator,
                            "imports": [dependency.source_locator for dependency in dependencies],
                        }
                    ]
                    dependency_graph.extend(
                        {"sourceLocator": dependency.source_locator, "imports": []} for dependency in dependencies
                    )
                resolved_dependency_map: list[dict[str, Any]] = []
                for node in dependency_graph:
                    source_locator = node.get("sourceLocator")
                    imports = node.get("imports")
                    if not isinstance(source_locator, str) or not isinstance(imports, list):
                        raise _TestCaseProcessingError("Input resolver returned an invalid TestCase dependency graph.")
                    source_ref = locator_to_ref.get(source_locator)
                    import_refs = [locator_to_ref.get(locator) for locator in imports]
                    if source_ref is None or any(reference is None for reference in import_refs):
                        raise _TestCaseProcessingError("TestCase dependency graph references an unsaved file.")
                    resolved_dependency_map.append(
                        {
                            "source_ref": source_ref,
                            "imports": list(dict.fromkeys(str(reference) for reference in import_refs)),
                        }
                    )
                input_record["testCaseDependencies"] = dependency_refs
                input_record["hashes"]["testCaseDependencies"] = dependency_hashes
                test_state["inputs"]["testCaseDependencies"] = dependency_refs
                contents["testCaseDependencies"] = dependency_contents
                contents["inputPaths"]["testCaseDependencies"] = {
                    item["sourceRef"]: item["sourceLocator"] for item in dependency_contents
                }
                test_case_step_output = {
                    "inputRefs": list(used_refs),
                    "dependency_map": resolved_dependency_map,
                }
            elif phase == "DESCRIPTION":
                test_state["testDescriptionPath"] = source_file.source_locator

            if previous_step is not None:
                step["dependencies"] = [previous_step["stepId"]]
            step["inputRefs"] = list(dict.fromkeys([*step["inputRefs"], *used_refs]))
            step["output"] = test_case_step_output if phase == "TEST_CASE" else {"inputRefs": list(used_refs)}
            step["stepStatus"] = "COMPLETED"
            step["completedAt"] = _utc_now()
            step["resultRef"] = f"steps/{step['stepId']}.json"
            test_state["checkpoint"]["lastCompletedStepId"] = step["stepId"]
            test_state["progress"]["completedSteps"] = step_index + 1
            test_state["workflow"]["updatedAt"] = _utc_now()
            next_step = test_state["workflow"]["steps"][step_index + 1]
            next_step["dependencies"] = [step["stepId"]]
            test_state["progress"]["currentStepId"] = next_step["stepId"]
            test_state["checkpoint"]["resumeFromStepId"] = next_step["stepId"]
            state["progress"]["currentStepId"] = next_step["stepId"]
            self._set_checkpoint(
                state,
                test["testCaseId"],
                next_step["stepId"],
                now=_utc_now(),
            )
            state["checkpoint"]["lastCompletedStepId"] = step["stepId"]
            state["orchestration"]["steps"][0]["inputRefs"] = list(
                dict.fromkeys(
                    [
                        *state["orchestration"]["steps"][0]["inputRefs"],
                        manifest_ref,
                    ]
                )
            )
            with self.cancellation_lock, self._state_lock:
                if self.cancel_event.is_set():
                    raise _CancellationRequested
                try:
                    manifest = json.loads(store.read_bytes(manifest_ref))
                except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise WorkflowError("Cannot reload the shared input manifest.") from exc
                manifest_sources = manifest.get("sources")
                if not isinstance(manifest_sources, list):
                    raise WorkflowError("The shared input manifest has no sources list.")
                known_refs = {source.get("snapshotRef") for source in manifest_sources if isinstance(source, Mapping)}
                manifest_sources.extend(
                    source for source in manifest_sources_to_add if source["snapshotRef"] not in known_refs
                )
                _validate_schema(manifest, "input-manifest.schema.json", self._registry)
                store.write_json(manifest_ref, manifest)
                step["stepCommitted"] = True
                store.write_json(step["resultRef"], step)
                state["artifacts"].append(
                    self._artifact(
                        artifact_id=f"artifact-{step['stepId']}",
                        artifact_type="STEP_RESULT",
                        ref=step["resultRef"],
                        test_case_id=test["testCaseId"],
                        producer=step["stepId"],
                    )
                )
                self._write_state(store, state)
            self._emit_event(
                WorkflowEventType.PHASE_COMPLETED,
                {
                    "TEST_RUN": "TestRunReport загружен и сохранён.",
                    "TEST_CASE": "TestCase и зависимости загружены и сохранены.",
                    "DESCRIPTION": "TestDescription загружен и сохранён.",
                }[phase],
                phase=phase,
                analysis_id=str(state["identity"]["analysisId"]),
                test_case_id=test["testCaseId"],
                result_summary=f"Сохранённых входов: {len(used_refs)}",
                next_step=(_INPUT_PHASES[step_index + 1] if step_index + 1 < len(_INPUT_PHASES) else _LLM_PHASES[0]),
            )
            previous_step = step

        return {"missing": [], "waitingStep": None, "contents": contents}

    def _process_test_job(
        self,
        *,
        store: LocalAnalysisStore,
        state: dict[str, Any],
        test: dict[str, Any],
        test_state: dict[str, Any],
        summary: Mapping[str, Any],
        test_index: int,
        test_total: int,
    ) -> None:
        """Prepare and analyze one test, committing only its own checkpoint data."""
        test_case_id = str(test["testCaseId"])
        self._thread_context.test_case_id = test_case_id
        self._thread_context.phase_name = "PROCESS_TESTS"
        try:
            self._raise_if_cancel_requested()
            state["queue"]["currentIndex"] = min(state["queue"]["currentIndex"], test_index)
            state["status"] = "IN_PROGRESS"
            test_state["analysisStatus"] = "IN_PROGRESS"
            test_state["error"] = None
            test_state["workflow"]["planStatus"] = "ACTIVE"
            state["orchestration"]["steps"][1]["stepStatus"] = "IN_PROGRESS"
            state["orchestration"]["steps"][1]["startedAt"] = (
                state["orchestration"]["steps"][1]["startedAt"] or _utc_now()
            )
            state["orchestration"]["steps"][1]["completedAt"] = None
            with self.cancellation_lock, self._state_lock:
                self._raise_if_cancel_requested()
                try:
                    persisted = json.loads(store.read_bytes("analysis-context.json"))
                except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise WorkflowError("Cannot read shared analysis state before starting a test.") from exc
                latest_test = next(
                    (item for item in persisted["tests"] if item["testCaseId"] == test_case_id),
                    None,
                )
                if latest_test is None:
                    raise WorkflowError(f"Cannot find test state for '{test_case_id}'.")
                state.clear()
                state.update(persisted)
                state_test = next(item for item in state["tests"] if item["testCaseId"] == test_case_id)
                test_state = state_test
                state_test["analysisStatus"] = "IN_PROGRESS"
                state_test["error"] = None
                state_test["workflow"]["planStatus"] = "ACTIVE"
                state["status"] = "IN_PROGRESS"
                state["progress"]["currentTestId"] = test_case_id
                state["progress"]["currentStepId"] = state_test["progress"].get("currentStepId")
                state["queue"]["currentIndex"] = min(state["queue"]["currentIndex"], test_index)
                self._set_checkpoint(state, test_case_id, state_test["progress"].get("currentStepId"), now=_utc_now())
                self._write_state(store, state)
            self._emit_event(
                WorkflowEventType.TEST_STARTED,
                str(test["testName"]),
                analysis_id=str(state["identity"]["analysisId"]),
                test_case_id=test_case_id,
                test_index=test_index + 1,
                test_total=test_total,
                next_step="PREPARE",
            )
            self._emit_event(
                WorkflowEventType.PHASE_STARTED,
                "Начата подготовка входов теста.",
                phase="PREPARE",
                analysis_id=str(state["identity"]["analysisId"]),
                test_case_id=test_case_id,
                next_step="TEST_RUN",
            )

            try:
                inputs = self._prepare_test_inputs(
                    store=store,
                    state=state,
                    summary=summary,
                    test=test,
                    test_state=test_state,
                    provided_sources=test.get("providedInputSources", {}),
                )
            except (_TestCaseProcessingError, TestInputResolutionError) as exc:
                self._record_test_case_error(store, state, test, test_state, exc)
                self._thread_context.phase_name = str(test_state["workflow"]["steps"][-1]["stepType"])
                return
            self._raise_if_cancel_requested()
            if inputs["missing"]:
                _LOGGER.warning("Analysis paused because required test inputs are unavailable.")
                self._wait_for_data(
                    store=store,
                    state=state,
                    test_state=test_state,
                    test=test,
                    step=inputs["waitingStep"],
                    missing=inputs["missing"],
                )
                missing_step = inputs["waitingStep"]
                self._thread_context.phase_name = str(missing_step["stepType"])
                self._emit_event(
                    WorkflowEventType.ANALYSIS_WAITING_FOR_DATA,
                    "Ожидаются обязательные входные данные: " + ", ".join(item["item"] for item in inputs["missing"]),
                    phase=missing_step["stepType"],
                    analysis_id=str(state["identity"]["analysisId"]),
                    test_case_id=test_case_id,
                    next_step="Предоставить недостающие данные",
                )
                return

            state["orchestration"]["steps"][1]["inputRefs"] = list(
                dict.fromkeys(
                    [
                        *state["orchestration"]["steps"][1]["inputRefs"],
                        *(
                            step["resultRef"]
                            for step in test_state["workflow"]["steps"][: len(_INPUT_PHASES)]
                            if isinstance(step.get("resultRef"), str)
                        ),
                        *(
                            ref
                            for value in test_state["inputs"].values()
                            for ref in (value if isinstance(value, list) else [value])
                            if isinstance(ref, str)
                        ),
                    ]
                )
            )
            try:
                committed = self._execute_test(
                    store=store,
                    state=state,
                    test=test,
                    test_state=test_state,
                    inputs=inputs["contents"],
                )
            except _TestCaseProcessingError as exc:
                self._record_test_case_error(store, state, test, test_state, exc)
                self._thread_context.phase_name = str(test_state["workflow"]["steps"][-1]["stepType"])
                return

            with self.cancellation_lock:
                self._raise_if_cancel_requested()
                test["committedResult"] = committed
                test_state["analysisStatus"] = "COMPLETED"
                test_state["workflow"]["planStatus"] = "COMPLETED"
                test_state["workflow"]["updatedAt"] = _utc_now()
                self._write_state(store, state)
            self._emit_event(
                WorkflowEventType.TEST_COMPLETED,
                "Анализ теста завершён.",
                analysis_id=str(state["identity"]["analysisId"]),
                test_case_id=test_case_id,
                test_index=test_index + 1,
                test_total=test_total,
                next_step="PUBLISH" if test_index + 1 == test_total else "Следующий тест",
            )
        finally:
            self._thread_context.test_case_id = None
            self._thread_context.phase_name = None

    def _commit_skipped_test_step(
        self,
        *,
        store: LocalAnalysisStore,
        state: dict[str, Any],
        test: Mapping[str, Any],
        test_state: dict[str, Any],
        step_index: int,
        output: dict[str, Any],
        input_refs: list[str],
    ) -> None:
        """Persist an intentional skipped step as a committed resume checkpoint."""
        steps = test_state["workflow"]["steps"]
        step = steps[step_index]
        now = _utc_now()
        step["stepStatus"] = "SKIPPED"
        step["startedAt"] = step["startedAt"] or now
        step["completedAt"] = now
        step["error"] = None
        step["missingInformation"] = []
        step["inputRefs"] = list(dict.fromkeys(input_refs))
        step["output"] = output
        step["evidenceRefs"] = []
        step["findings"] = []
        step["stepCommitted"] = True
        step["resultRef"] = f"steps/{step['stepId']}.json"

        previous_step = steps[step_index - 1] if step_index > 0 else None
        step["dependencies"] = [previous_step["stepId"]] if previous_step is not None else []
        next_step = steps[step_index + 1] if step_index + 1 < len(steps) else None
        test_state["checkpoint"]["lastCompletedStepId"] = step["stepId"]
        test_state["progress"]["completedSteps"] = step_index + 1
        test_state["progress"]["lastUpdatedAt"] = now
        test_state["workflow"]["updatedAt"] = now
        if next_step is not None:
            next_step["dependencies"] = [step["stepId"]]
            test_state["progress"]["currentStepId"] = next_step["stepId"]
            test_state["checkpoint"]["resumeFromStepId"] = next_step["stepId"]
            state["progress"]["currentStepId"] = next_step["stepId"]
            checkpoint_step_id: str | None = next_step["stepId"]
        else:
            test_state["progress"]["currentStepId"] = None
            test_state["checkpoint"]["resumeFromStepId"] = None
            state["progress"]["currentStepId"] = None
            checkpoint_step_id = None
        self._set_checkpoint(state, str(test["testCaseId"]), checkpoint_step_id, now=now)
        state["checkpoint"]["lastCompletedStepId"] = step["stepId"]
        with self.cancellation_lock, self._state_lock:
            self._raise_if_cancel_requested()
            store.write_json(step["resultRef"], step)
            state["artifacts"].append(
                self._artifact(
                    artifact_id=f"artifact-{step['stepId']}",
                    artifact_type="STEP_RESULT",
                    ref=step["resultRef"],
                    test_case_id=str(test["testCaseId"]),
                    producer=step["stepId"],
                )
            )
            self._write_state(store, state)

    def _skip_test_case_validation(
        self,
        *,
        store: LocalAnalysisStore,
        state: dict[str, Any],
        test: Mapping[str, Any],
        test_state: dict[str, Any],
        step_index: int,
        previous_ref: str,
    ) -> None:
        """Commit an empty validation result when TestDescription is unavailable."""
        input_refs = [
            ref
            for item in test_state["inputs"].values()
            for ref in (item if isinstance(item, list) else [item])
            if isinstance(ref, str)
        ]
        input_refs.append(previous_ref)
        self._commit_skipped_test_step(
            store=store,
            state=state,
            test=test,
            test_state=test_state,
            step_index=step_index,
            output={"matrix": []},
            input_refs=input_refs,
        )

    def _wait_for_data(
        self,
        *,
        store: LocalAnalysisStore,
        state: dict[str, Any],
        test_state: dict[str, Any],
        test: Mapping[str, Any],
        step: dict[str, Any],
        missing: list[dict[str, Any]],
    ) -> None:
        """Сохраняет состояние ожидания отсутствующих входов теста."""
        with self.cancellation_lock, self._state_lock:
            self._raise_if_cancel_requested()
            self._set_waiting_for_data_state(
                store=store,
                state=state,
                test_state=test_state,
                test=test,
                step=step,
                missing=missing,
            )

    def _set_waiting_for_data_state(
        self,
        *,
        store: LocalAnalysisStore,
        state: dict[str, Any],
        test_state: dict[str, Any],
        test: Mapping[str, Any],
        step: dict[str, Any],
        missing: list[dict[str, Any]],
    ) -> None:
        """Persist the required-input wait state once cancellation is excluded."""
        now = _utc_now()
        step["stepStatus"] = "WAITING_FOR_DATA"
        step["completedAt"] = None
        step["missingInformation"] = missing
        step["output"] = {"missingInputs": [item["item"] for item in missing]}
        test_state["progress"]["currentStepId"] = step["stepId"]
        test_state["progress"]["lastUpdatedAt"] = now
        test_state["checkpoint"]["resumeFromStepId"] = step["stepId"]
        test_state["analysisStatus"] = "IN_PROGRESS"
        test_state["workflow"]["planStatus"] = "ACTIVE"
        test_state["workflow"]["updatedAt"] = now
        state["status"] = "WAITING_FOR_DATA"
        state["updatedAt"] = now
        state["orchestration"]["steps"][1]["stepStatus"] = "IN_PROGRESS"
        state["progress"]["currentTestId"] = test["testCaseId"]
        state["progress"]["currentStepId"] = None
        state["progress"]["lastUpdatedAt"] = now
        state["resume"] = {
            "allowed": True,
            "reason": "Required test inputs have not yet been resolved.",
            "resumeFromTestCaseId": test["testCaseId"],
            "resumeFromStepId": step["stepId"],
            "lastResumeAt": None,
            "invalidatedSteps": [],
        }
        state["checkpoint"].update(
            {
                "checkpointId": f"checkpoint-{test_state['executionOrder']:04d}-input-waiting",
                "createdAt": now,
                "activeTestCaseId": None,
                "activeStepId": None,
                "lastCompletedStepId": test_state["checkpoint"].get("lastCompletedStepId"),
            }
        )
        state["progress"]["currentTestId"] = None
        unfinished_tests = [
            case for case in state["tests"] if not all(item.get("stepCommitted") for item in case["workflow"]["steps"])
        ]
        if unfinished_tests:
            first_unfinished = min(unfinished_tests, key=lambda case: case["executionOrder"])
            state["resume"]["resumeFromTestCaseId"] = first_unfinished["testCaseId"]
            state["resume"]["resumeFromStepId"] = next(
                item["stepId"] for item in first_unfinished["workflow"]["steps"] if not item["stepCommitted"]
            )
        self._write_state(store, state)

    def _execute_test(
        self,
        *,
        store: LocalAnalysisStore,
        state: dict[str, Any],
        test: dict[str, Any],
        test_state: dict[str, Any],
        inputs: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Выполняет три LLM-фазы анализа одного теста и собирает результат."""
        outputs: dict[str, dict[str, Any]] = {}
        evidence_by_stage: dict[str, list[dict[str, Any]]] = {}
        stage_offset = len(_INPUT_PHASES)
        previous_ref = test_state["workflow"]["steps"][stage_offset - 1]["resultRef"]
        for stage_index, stage in enumerate(_LLM_PHASES, start=stage_offset):
            self._raise_if_cancel_requested()
            step = test_state["workflow"]["steps"][stage_index]
            if step.get("stepCommitted"):
                output = step.get("output")
                if not isinstance(output, dict):
                    raise WorkflowError(f"Committed {stage} step has invalid output.")
                outputs[stage] = output
                evidence_by_stage[stage] = step.get("evidenceRefs", [])
                previous_ref = step["resultRef"]
                continue

            description_step = test_state["workflow"]["steps"][_INPUT_PHASES.index("DESCRIPTION")]
            if stage == "VALIDATE_TEST_CASE" and description_step.get("stepStatus") == "SKIPPED":
                self._thread_context.phase_name = stage
                self._skip_test_case_validation(
                    store=store,
                    state=state,
                    test=test,
                    test_state=test_state,
                    step_index=stage_index,
                    previous_ref=previous_ref,
                )
                outputs[stage] = {"matrix": []}
                evidence_by_stage[stage] = []
                previous_ref = step["resultRef"]
                self._emit_event(
                    WorkflowEventType.PHASE_SKIPPED,
                    "VALIDATE_TEST_CASE пропущена: отсутствует TestDescription.",
                    phase=stage,
                    analysis_id=str(state["identity"]["analysisId"]),
                    test_case_id=test["testCaseId"],
                    result_summary="Результат валидации: NOT_PERFORMED",
                    next_step="ANALYZE_EXECUTION",
                )
                continue

            self._thread_context.phase_name = stage
            self._emit_event(
                WorkflowEventType.PHASE_STARTED,
                "Начата фаза анализа.",
                phase=stage,
                analysis_id=str(state["identity"]["analysisId"]),
                test_case_id=test["testCaseId"],
                next_step="Отправить запрос к LLM",
            )
            step["stepStatus"] = "IN_PROGRESS"
            step["startedAt"] = _utc_now()
            step["completedAt"] = None
            step["error"] = None
            step["inputRefs"] = [
                ref
                for ref in [
                    *(
                        ref
                        for item in test_state["inputs"].values()
                        for ref in (item if isinstance(item, list) else [item])
                    ),
                    previous_ref,
                ]
                if isinstance(ref, str)
            ]
            test_state["progress"]["currentStepId"] = step["stepId"]
            state["progress"]["currentStepId"] = step["stepId"]
            self._set_checkpoint(state, test["testCaseId"], step["stepId"], now=_utc_now())
            with self.cancellation_lock, self._state_lock:
                self._raise_if_cancel_requested()
                self._write_state(store, state)

            context = self._stage_context(
                stage=stage,
                analysis_id=state["identity"]["analysisId"],
                execution_id=state["identity"]["testRunExecutionId"],
                test=test,
                test_state=test_state,
                inputs=inputs,
                prior_outputs=outputs,
                prior_evidence=evidence_by_stage,
            )
            use_test_case_based_prompt = (
                self.continue_if_test_description_not_found and description_step.get("stepStatus") == "SKIPPED"
            )
            self._emit_event(
                WorkflowEventType.LLM_REQUEST_STARTED,
                "Отправляется запрос к LLM.",
                phase=stage,
                analysis_id=str(state["identity"]["analysisId"]),
                test_case_id=test["testCaseId"],
            )
            try:
                response = self._call_stage(
                    stage,
                    context,
                    test_description_missing=use_test_case_based_prompt,
                )
            except _CancellationRequested:
                raise
            except Exception as exc:  # LLM stage failures are isolated to this test
                raise _TestCaseProcessingError(f"{stage} failed.") from exc
            self._raise_if_cancel_requested()
            self._emit_event(
                WorkflowEventType.LLM_RESPONSE_RECEIVED,
                "Ответ LLM получен; выполняется проверка.",
                phase=stage,
                analysis_id=str(state["identity"]["analysisId"]),
                test_case_id=test["testCaseId"],
            )
            try:
                output = response["output"]
                if stage == "VALIDATE_TEST_CASE":
                    _validate_schema(
                        output.get("matrix"),
                        "conformance-matrix.schema.json",
                        self._registry,
                    )
                    test_state["validation"] = self._aggregate_validation(output["matrix"])
                    step_output = {"matrix": output["matrix"]}
                elif stage == "ANALYZE_EXECUTION":
                    _validate_schema(
                        output.get("analysis"),
                        "execution-analysis.schema.json",
                        self._registry,
                    )
                    step_output = {"analysis": output["analysis"]}
                else:
                    _validate_schema(
                        output.get("diagnosis"),
                        "failure-diagnosis.schema.json",
                        self._registry,
                    )
                    step_output = {"diagnosis": output["diagnosis"]}
            except Exception as exc:  # response parsing/validation failures belong to this test
                raise _TestCaseProcessingError(f"Invalid {stage} response.") from exc
            self._raise_if_cancel_requested()
            with self.cancellation_lock, self._state_lock:
                self._raise_if_cancel_requested()
                outputs[stage] = step_output
                evidence_by_stage[stage] = response.get("evidenceRefs", [])
                step["output"] = step_output
                step["evidenceRefs"] = response.get("evidenceRefs", [])
                step["missingInformation"] = response.get("missingInformation", [])
                step["findings"] = [step_output]
                step["stepStatus"] = "COMPLETED"
                step["completedAt"] = _utc_now()
                step["stepCommitted"] = True
                step["resultRef"] = f"steps/{step['stepId']}.json"
                store.write_json(step["resultRef"], step)
                test_state["workflow"]["updatedAt"] = _utc_now()
                test_state["progress"]["completedSteps"] = stage_index + 1
                test_state["progress"]["lastUpdatedAt"] = _utc_now()
                test_state["checkpoint"]["lastCompletedStepId"] = step["stepId"]
                state["checkpoint"]["lastCompletedStepId"] = step["stepId"]
                next_step = (
                    test_state["workflow"]["steps"][stage_index + 1] if stage_index + 1 < len(_TEST_PHASES) else None
                )
                test_state["checkpoint"]["resumeFromStepId"] = next_step["stepId"] if next_step else None
                if next_step:
                    next_step["dependencies"] = [step["stepId"]]
                    test_state["progress"]["currentStepId"] = next_step["stepId"]
                else:
                    test_state["progress"]["currentStepId"] = None
                state["artifacts"].append(
                    self._artifact(
                        artifact_id=f"artifact-{step['stepId']}",
                        artifact_type="STEP_RESULT",
                        ref=step["resultRef"],
                        test_case_id=test["testCaseId"],
                        producer=step["stepId"],
                    )
                )
                previous_ref = step["resultRef"]
                self._write_state(store, state)
            result_summary = None
            if stage == "VALIDATE_TEST_CASE":
                result_summary = f"Результат: {test_state['validation']['status']}"
            elif stage == "ANALYZE_EXECUTION":
                execution_summary = step_output["analysis"].get("executionSummary")
                if isinstance(execution_summary, str) and execution_summary.strip():
                    compact_summary = " ".join(execution_summary.split())
                    result_summary = compact_summary[:157] + "..." if len(compact_summary) > 160 else compact_summary
            elif stage == "CLASSIFY_FAILURE":
                result_summary = f"Категория: {step_output['diagnosis']['failureCategory']}"
            next_llm_index = stage_index - stage_offset + 1
            self._emit_event(
                WorkflowEventType.PHASE_COMPLETED,
                "Фаза завершена; результат и checkpoint сохранены.",
                phase=stage,
                analysis_id=str(state["identity"]["analysisId"]),
                test_case_id=test["testCaseId"],
                result_summary=result_summary,
                next_step=(
                    _LLM_PHASES[next_llm_index] if next_llm_index < len(_LLM_PHASES) else "Следующий тест или PUBLISH"
                ),
            )

        validation = test_state["validation"]
        analysis = outputs["ANALYZE_EXECUTION"]["analysis"]
        diagnosis = outputs["CLASSIFY_FAILURE"]["diagnosis"]
        deviation = analysis.get("firstSignificantDeviation")
        all_evidence: list[dict[str, Any]] = []
        for stage in _LLM_PHASES:
            all_evidence.extend(evidence_by_stage.get(stage, []))
        all_evidence.extend(diagnosis.get("evidenceRefs", []))
        return {
            "testCaseId": test["testCaseId"],
            "testCasePath": test_state["testCasePath"],
            "validation": validation,
            "diagnosis": {
                "failureCategory": diagnosis["failureCategory"],
                "rootCause": diagnosis["rootCause"],
                "confirmedCauses": diagnosis["confirmedCauses"],
                "expectedBehavior": (deviation.get("expectedBehavior") if deviation else None),
                "actualBehavior": (deviation.get("actualBehavior") if deviation else None),
                "evidenceRefs": self._unique_evidence(all_evidence),
                "alternativeHypotheses": diagnosis["alternativeHypotheses"],
            },
            "analysis": analysis,
            "runs": test_state["runs"],
            "missingInformation": self._merge_missing(
                *[
                    test_state["workflow"]["steps"][stage_index]["missingInformation"]
                    for stage_index in range(len(_INPUT_PHASES), len(_TEST_PHASES))
                ]
            ),
        }

    @staticmethod
    def _stage_context(
        *,
        stage: str,
        analysis_id: str,
        execution_id: str,
        test: Mapping[str, Any],
        test_state: Mapping[str, Any],
        inputs: Mapping[str, Any],
        prior_outputs: Mapping[str, dict[str, Any]],
        prior_evidence: Mapping[str, list[dict[str, Any]]],
    ) -> dict[str, Any]:
        """Формирует контекст запроса конкретной LLM-фазы."""
        context: dict[str, Any] = {
            "analysisId": analysis_id,
            "testRunExecutionId": execution_id,
            "testCaseId": test["testCaseId"],
            "test_name": test["testName"],
            "executionStatus": test["status"],
            "testCasePath": test_state["testCasePath"],
            "testDescriptionPath": test_state["testDescriptionPath"],
            "inputs": {key: value for key, value in inputs.items() if key != "inputPaths"},
            "inputRefs": dict(test_state["inputs"]),
            "runs": test_state["runs"],
        }
        if stage in {"ANALYZE_EXECUTION", "CLASSIFY_FAILURE"}:
            context["validation"] = test_state["validation"]
            context["validationResult"] = prior_outputs.get("VALIDATE_TEST_CASE")
            context["validationEvidence"] = prior_evidence.get("VALIDATE_TEST_CASE", [])
        if stage == "VALIDATE_TEST_CASE":
            test_case_step = next(step for step in test_state["workflow"]["steps"] if step["stepType"] == "TEST_CASE")
            context["dependencyMap"] = test_case_step.get("output", {}).get("dependency_map", [])
            context["inputPaths"] = dict(inputs.get("inputPaths", {}))
        if stage == "CLASSIFY_FAILURE":
            context["executionAnalysis"] = prior_outputs.get("ANALYZE_EXECUTION")
            context["priorEvidence"] = dict(prior_evidence)
        return context

    def _call_stage(
        self,
        stage: str,
        context: Mapping[str, Any],
        *,
        test_description_missing: bool = False,
    ) -> dict[str, Any]:
        """Load a phase prompt, call the LLM, and validate its typed response."""
        if self.llm_client is None:
            with self._llm_client_lock:
                if self.llm_client is None:
                    try:
                        self.llm_client = LLMClient()
                    except Exception as exc:
                        raise WorkflowError(f"Cannot initialize LLM client: {exc}") from exc
        prompt_file = (
            _PROMPT_FILES_WITHOUT_TEST_DESCRIPTION.get(stage, _PROMPT_FILES[stage])
            if test_description_missing
            else _PROMPT_FILES[stage]
        )
        prompt_path = _PROJECT_ROOT / "src" / "agents" / "prompts" / prompt_file
        try:
            prompt = prompt_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise WorkflowError(f"Cannot read prompt for {stage}: {exc}") from exc
        request_context: Mapping[str, Any] | str = context
        if stage == "VALIDATE_TEST_CASE":
            request_context = self._build_validate_test_case_request(prompt, context)
        else:
            request_context = self._build_stage_request(stage, prompt, context)
        try:
            response_text = self.llm_client.send(
                prompt,
                request_context,
                step_type=stage,
                response_format=LLMClient.structured_output_format(stage),
            )
            self._raise_if_cancel_requested()
            response = json.loads(response_text)
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            raise WorkflowError(f"LLM stage {stage} failed: {exc}") from exc
        if not isinstance(response, dict):
            raise WorkflowError(f"LLM stage {stage} did not return an object.")
        try:
            LLMClient._validate_response(response, stage)
        except (ValueError, OSError, json.JSONDecodeError) as exc:
            raise WorkflowError(f"Invalid {stage} response: {exc}") from exc
        return response

    @staticmethod
    def _build_stage_request(stage: str, prompt: str, context: Mapping[str, Any]) -> dict[str, Any]:
        """Build and validate the schema-backed input payload for an LLM stage."""
        schema_names = {
            "ANALYZE_EXECUTION": "analyze-execution-request.schema.json",
            "CLASSIFY_FAILURE": "classify-failure-request.schema.json",
            "PUBLISH": "publish-request.schema.json",
        }
        schema_name = schema_names.get(stage)
        if schema_name is None:
            raise WorkflowError(f"No request schema is configured for LLM stage {stage}.")
        request = {"prompt": prompt, "context": dict(context)}
        _validate_schema(request, schema_name, _load_schema_registry())
        return request

    @staticmethod
    def _build_validate_test_case_request(prompt: str, context: Mapping[str, Any]) -> dict[str, Any]:
        """Build and validate the schema-backed VALIDATE_TEST_CASE input payload."""
        inputs = context.get("inputs")
        input_refs = context.get("inputRefs")
        if not isinstance(inputs, Mapping) or not isinstance(input_refs, Mapping):
            raise WorkflowError("VALIDATE_TEST_CASE context has invalid inputs or refs.")

        files: list[dict[str, Any]] = []
        input_roles = (("testCase", "TEST_CASE"), ("testDescription", "TEST_DESCRIPTION"))
        known_refs: set[str] = set()
        for input_name, role in input_roles:
            content = inputs.get(input_name)
            source_ref = input_refs.get(input_name)
            if not isinstance(content, str) or not isinstance(source_ref, str):
                raise WorkflowError(f"VALIDATE_TEST_CASE is missing '{input_name}' content or ref.")
            file_path = str(
                context.get("inputPaths", {}).get(
                    input_name,
                    context.get("testCasePath" if input_name == "testCase" else "testDescriptionPath", source_ref),
                )
            )
            files.append(
                {
                    "path": file_path,
                    "type": _content_type_for_path(file_path),
                    "source_ref": source_ref,
                    "role": role,
                    "content": content,
                }
            )
            known_refs.add(str(source_ref))

        test_case_ref = input_refs.get("testCase")
        dependency_refs = input_refs.get("testCaseDependencies", [])
        if not isinstance(test_case_ref, str) or not isinstance(dependency_refs, list):
            raise WorkflowError("VALIDATE_TEST_CASE has invalid TestCase refs.")

        dependencies = inputs.get("testCaseDependencies", [])
        if not isinstance(dependencies, list):
            raise WorkflowError("VALIDATE_TEST_CASE dependencies must be an array.")
        dependency_paths = context.get("inputPaths", {}).get("testCaseDependencies", {})
        for dependency in dependencies:
            if not isinstance(dependency, Mapping):
                raise WorkflowError("VALIDATE_TEST_CASE dependency entry is invalid.")
            source_ref = dependency.get("sourceRef")
            locator = dependency.get("sourceLocator")
            content = dependency.get("content")
            if not all(isinstance(value, str) for value in (source_ref, locator, content)):
                raise WorkflowError("VALIDATE_TEST_CASE dependency is missing its ref, path, or content.")
            file_path = str(dependency_paths.get(source_ref, locator))
            files.append(
                {
                    "path": file_path,
                    "type": _content_type_for_path(file_path),
                    "source_ref": source_ref,
                    "role": "TEST_CASE_DEPENDENCY",
                    "content": content,
                }
            )
            known_refs.add(str(source_ref))

        test_run_content = inputs.get("testRunReport")
        test_run_ref = input_refs.get("testRunReport")
        if test_run_content is not None or test_run_ref is not None:
            if not isinstance(test_run_content, str) or not isinstance(test_run_ref, str):
                raise WorkflowError("VALIDATE_TEST_CASE has incomplete TestRunReport content or ref.")
            file_path = str(context.get("inputPaths", {}).get("testRunReport", test_run_ref))
            files.append(
                {
                    "path": file_path,
                    "type": _content_type_for_path(file_path),
                    "source_ref": test_run_ref,
                    "role": "TEST_RUN_REPORT",
                    "content": test_run_content,
                }
            )
            known_refs.add(test_run_ref)

        file_refs = [file["source_ref"] for file in files]
        if len(file_refs) != len(set(file_refs)):
            raise WorkflowError("VALIDATE_TEST_CASE files contain duplicate refs.")
        code_refs = {file["source_ref"] for file in files if file["role"] in {"TEST_CASE", "TEST_CASE_DEPENDENCY"}}
        dependency_file_refs = {file["source_ref"] for file in files if file["role"] == "TEST_CASE_DEPENDENCY"}
        if len(dependency_refs) != len(set(dependency_refs)) or set(dependency_refs) != dependency_file_refs:
            raise WorkflowError("VALIDATE_TEST_CASE dependency refs do not match its dependency files.")

        dependency_map = context.get("dependencyMap")
        if not isinstance(dependency_map, list):
            raise WorkflowError("VALIDATE_TEST_CASE dependency map must be an array.")
        if not dependency_map:
            dependency_refs = [item["source_ref"] for item in files if item["role"] == "TEST_CASE_DEPENDENCY"]
            dependency_map = [
                {"source_ref": test_case_ref, "imports": dependency_refs},
                *[{"source_ref": source_ref, "imports": []} for source_ref in dependency_refs],
            ]

        request_context: dict[str, Any] = {
            key: context[key]
            for key in (
                "analysisId",
                "testRunExecutionId",
                "testCaseId",
                "test_name",
                "executionStatus",
                "testCasePath",
                "testDescriptionPath",
                "runs",
            )
        }
        request_context["inputRefs"] = {
            "testCase": test_case_ref,
            "testDescription": input_refs.get("testDescription"),
            "testRunReport": test_run_ref,
            "testCaseDependencies": dependency_refs,
        }
        if "testRunReport" not in known_refs:
            request_context["inputRefs"]["testRunReport"] = None
        request: dict[str, Any] = {
            "prompt": prompt,
            "context": request_context,
            "dependency_map": dependency_map,
            "files": files,
        }
        _validate_schema(request, "validate-test-case-request.schema.json", _load_schema_registry())
        for node in dependency_map:
            if not isinstance(node, Mapping):
                raise WorkflowError("VALIDATE_TEST_CASE dependency map node is invalid.")
            source_ref = node.get("source_ref")
            imports = node.get("imports")
            if not isinstance(source_ref, str) or source_ref not in code_refs or not isinstance(imports, list):
                raise WorkflowError("VALIDATE_TEST_CASE dependency map references an unknown file.")
            if any(not isinstance(reference, str) or reference not in code_refs for reference in imports):
                raise WorkflowError("VALIDATE_TEST_CASE dependency map imports an unknown file.")
        dependency_node_refs = [node["source_ref"] for node in dependency_map]
        if len(dependency_node_refs) != len(set(dependency_node_refs)):
            raise WorkflowError("VALIDATE_TEST_CASE dependency map contains duplicate nodes.")
        if set(dependency_node_refs) != {
            file["source_ref"] for file in files if file["role"] in {"TEST_CASE", "TEST_CASE_DEPENDENCY"}
        }:
            raise WorkflowError("VALIDATE_TEST_CASE dependency map does not cover its code files.")
        return request

    def _raise_if_cancel_requested(self) -> None:
        """Stop at a safe boundary without committing the active step."""
        with self.cancellation_lock:
            if self.cancel_event.is_set():
                raise _CancellationRequested

    def _finish_publish_state(
        self,
        *,
        store: LocalAnalysisStore,
        state: dict[str, Any],
        publish_step: dict[str, Any],
        result_ref: str,
        target_status: str = "COMPLETED",
    ) -> None:
        """Persist the committed publication as the analysis completion point."""
        if not publish_step["stepCommitted"]:
            raise WorkflowError("PUBLISH did not commit its result.")
        if not any(artifact.get("artifactId") == "artifact-analysis-result" for artifact in state["artifacts"]):
            state["artifacts"].append(
                self._artifact(
                    artifact_id="artifact-analysis-result",
                    artifact_type="FINAL_REPORT",
                    ref=result_ref,
                    test_case_id=None,
                    producer="step-publish",
                )
            )
        state["status"] = target_status
        if target_status == "COMPLETED":
            state["queue"]["currentIndex"] = len(state["queue"]["order"])
        else:
            unfinished_orders = [
                test_state["executionOrder"]
                for test_state in state["tests"]
                if not all(step.get("stepCommitted") for step in test_state["workflow"]["steps"])
            ]
            state["queue"]["currentIndex"] = min(unfinished_orders, default=len(state["queue"]["order"]) + 1) - 1
        state["progress"]["currentTestId"] = None
        state["progress"]["currentStepId"] = None
        state["progress"]["completedTests"] = sum(
            all(step.get("stepCommitted") for step in test_state["workflow"]["steps"]) for test_state in state["tests"]
        )
        state["orchestration"]["planStatus"] = "COMPLETED" if target_status == "COMPLETED" else "PAUSED"
        state["orchestration"]["steps"][1]["stepStatus"] = (
            "COMPLETED" if target_status == "COMPLETED" else "IN_PROGRESS"
        )
        state["orchestration"]["steps"][1]["completedAt"] = _utc_now() if target_status == "COMPLETED" else None
        state["orchestration"]["steps"][2]["stepStatus"] = "COMPLETED"
        state["checkpoint"]["activeTestCaseId"] = None
        state["checkpoint"]["activeStepId"] = None
        state["checkpoint"]["lastCompletedStepId"] = "step-publish"
        with self.cancellation_lock:
            self._raise_if_cancel_requested()
            self._write_state(store, state)

    def _generate_report(
        self,
        *,
        store: LocalAnalysisStore,
        state: dict[str, Any],
        analysis_id: str,
        analysis_directory: Path,
        test_case_id: str | None = None,
    ) -> str:
        """Generate a Markdown report from the committed, schema-valid result."""
        report_step = state["orchestration"]["steps"][3]
        report_step["stepStatus"] = "IN_PROGRESS"
        report_step["startedAt"] = _utc_now()
        report_step["inputRefs"] = ["analysis_result.json"]
        report_step["output"] = {}
        report_step["findings"] = []
        report_step["error"] = None
        report_step["stepCommitted"] = False
        report_step["completedAt"] = None
        state["progress"]["currentStepId"] = report_step["stepId"]
        state["checkpoint"]["activeStepId"] = report_step["stepId"]
        state["checkpoint"]["lastCompletedStepId"] = "step-publish"
        self._active_phase_name = "REPORT"
        self._write_state(store, state)
        self._emit_event(
            WorkflowEventType.PHASE_STARTED,
            "Начато формирование Markdown-отчёта.",
            phase="REPORT",
            analysis_id=analysis_id,
            next_step="Проверить analysis_result.json и сформировать отчёт через шаблон",
        )

        try:
            result_bytes = store.read_bytes("analysis_result.json")
            published_result = json.loads(result_bytes)
        except (OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WorkflowError("Cannot read the published analysis result for REPORT.") from exc
        _validate_schema(published_result, "analysis-result.schema.json", self._registry)
        if not isinstance(published_result, dict):
            raise WorkflowError("Published analysis result must be a JSON object.")
        if published_result.get("analysisId") != analysis_id:
            raise WorkflowError("Published analysis result has a different analysisId.")
        if published_result.get("analysisDate") != analysis_directory.parent.name:
            raise WorkflowError("Published analysis result has a different analysisDate.")
        if test_case_id is not None:
            report_tests = [
                item for item in published_result.get("testResults", []) if item.get("testCaseId") == test_case_id
            ]
            if not report_tests:
                raise WorkflowError("Published result does not contain the resumed test case.")
            published_result = {**published_result, "testResults": report_tests}

        try:
            self._raise_if_cancel_requested()
            report = render_analysis_report(published_result)
            self._raise_if_cancel_requested()
        except (OSError, ValueError, TypeError, KeyError, TemplateError) as exc:
            raise WorkflowError("REPORT rendering failed.") from exc
        if not _is_markdown_report(report):
            raise WorkflowError("Rendered REPORT does not contain the required Markdown structure.")
        return report

    @staticmethod
    def _next_resume_report_ref(store: LocalAnalysisStore) -> str:
        """Return the next unused, analysis-local report filename for addressed resume."""
        indices: set[int] = set()
        candidates = [*store.analysis_directory.glob("analysis_report_resume_*.md")]
        try:
            state = json.loads(store.read_bytes("analysis-context.json"))
        except (OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError):
            state = {}
        if isinstance(state, Mapping):
            orchestration = state.get("orchestration")
            steps = orchestration.get("steps") if isinstance(orchestration, Mapping) else None
            report_step = steps[3] if isinstance(steps, list) and len(steps) > 3 else {}
            report_output = report_step.get("output") if isinstance(report_step, Mapping) else None
            report_ref = report_output.get("reportRef") if isinstance(report_output, Mapping) else None
            if isinstance(report_ref, str):
                candidates.append(store.analysis_directory / report_ref)
        for path in candidates:
            match = re.fullmatch(r"analysis_report_resume_(\d+)\.md", path.name)
            if match:
                indices.add(int(match.group(1)))
        return f"analysis_report_resume_{max(indices, default=0) + 1:03d}.md"

    @staticmethod
    def _fail_report_step(state: dict[str, Any], code: str) -> None:
        """Отмечает шаг отчёта как завершившийся ошибкой."""
        report_step = state["orchestration"]["steps"][3]
        report_step["stepStatus"] = "FAILED"
        report_step["completedAt"] = _utc_now()
        report_step["resultRef"] = None
        report_step["output"] = {}
        report_step["findings"] = []
        report_step["error"] = {
            "code": code,
            "message": "Markdown-отчёт недоступен; итоговый JSON-результат сохранён.",
        }
        report_step["stepCommitted"] = False

    @staticmethod
    def _allow_report_resume(state: dict[str, Any], *, test_case_id: str | None = None) -> None:
        """Expose the first uncommitted REPORT step as the resume point."""
        report_step = state["orchestration"]["steps"][3]
        state["resume"] = {
            "allowed": True,
            "reason": "The published result is committed; REPORT can be retried.",
            "resumeFromTestCaseId": None,
            "resumeFromStepId": report_step["stepId"],
            "lastResumeAt": state.get("resume", {}).get("lastResumeAt"),
            "invalidatedSteps": [],
        }
        if test_case_id is not None:
            state["resume"]["reportTestCaseId"] = test_case_id

    @staticmethod
    def _aggregate_validation(matrix: list[dict[str, Any]]) -> dict[str, Any]:
        """Агрегирует матрицу соответствия в итоговую сводку проверки."""
        if not matrix:
            return {"status": "NOT_PERFORMED", "coverage": None}
        mandatory = [row for row in matrix if row.get("mandatory") is True]
        if any(row.get("matchStatus") in {"MISMATCH", "PARTIAL_MATCH"} for row in mandatory):
            status = "NOT_VALIDATED"
        elif any(row.get("matchStatus") == "NOT_VERIFIABLE" for row in matrix) or any(
            row.get("mandatory") is None for row in matrix
        ):
            status = "INCONCLUSIVE"
        elif (
            mandatory
            and all(row.get("matchStatus") in {"MATCH", "NOT_APPLICABLE"} for row in mandatory)
            or not mandatory
            and all(row.get("matchStatus") in {"MATCH", "NOT_APPLICABLE"} for row in matrix)
        ):
            status = "VALIDATED"
        else:
            status = "INCONCLUSIVE"
        applicable = [row for row in matrix if row.get("matchStatus") != "NOT_APPLICABLE"]
        if not applicable:
            coverage = 1.0
        else:
            verified_count = sum(row.get("matchStatus") in {"MATCH", "MISMATCH", "PARTIAL_MATCH"} for row in applicable)
            coverage = verified_count / len(applicable)
        return {"status": status, "coverage": coverage}

    def _publish(
        self,
        *,
        store: LocalAnalysisStore,
        state: dict[str, Any],
        tests: list[dict[str, Any]],
        execution_id: str,
        analysis_id: str,
        analysis_date: str,
        target_status: str = "COMPLETED",
    ) -> dict[str, Any]:
        """Публикует агрегированный итог анализа через LLM-фазу PUBLISH."""
        self._active_phase_name = "PUBLISH"
        publish_step = state["orchestration"]["steps"][2]
        process_step = state["orchestration"]["steps"][1]
        process_step["stepStatus"] = "COMPLETED" if target_status == "COMPLETED" else "IN_PROGRESS"
        process_step["completedAt"] = _utc_now() if target_status == "COMPLETED" else None
        publish_step["stepStatus"] = "IN_PROGRESS"
        publish_step["startedAt"] = _utc_now()
        publish_step["completedAt"] = None
        publish_step["error"] = None
        publish_step["output"] = {}
        publish_step["findings"] = []
        publish_step["stepCommitted"] = False
        publish_step["inputRefs"] = [
            step["resultRef"]
            for test_state in state["tests"]
            for step in test_state["workflow"]["steps"]
            if step["resultRef"]
        ]
        state["progress"]["currentTestId"] = None
        state["progress"]["currentStepId"] = publish_step["stepId"]
        state["checkpoint"]["activeTestCaseId"] = None
        state["checkpoint"]["activeStepId"] = publish_step["stepId"]
        self._write_state(store, state)
        self._active_phase_name = "PROCESS_TESTS"
        self._emit_event(
            WorkflowEventType.PHASE_COMPLETED,
            "Обработка очереди тестов завершена.",
            phase="PROCESS_TESTS",
            analysis_id=analysis_id,
            next_step="PUBLISH",
        )
        self._active_phase_name = "PUBLISH"
        self._emit_event(
            WorkflowEventType.PHASE_STARTED,
            "Начата сборка итогового результата.",
            phase="PUBLISH",
            analysis_id=analysis_id,
            next_step="Отправить запрос к LLM",
        )
        context = {
            "analysisId": analysis_id,
            "analysisDate": analysis_date,
            "testRunExecutionId": execution_id,
            "targetAnalysisStatus": target_status,
            "committedResults": [test["committedResult"] for test in tests if test.get("committedResult") is not None],
            "currentState": {
                "tasks": state["tasks"],
                "missingInformation": [],
                "queueOrder": state["queue"]["order"],
            },
        }
        self._emit_event(
            WorkflowEventType.LLM_REQUEST_STARTED,
            "Отправляется запрос PUBLISH к LLM.",
            phase="PUBLISH",
            analysis_id=analysis_id,
        )
        self._raise_if_cancel_requested()
        response = self._call_stage("PUBLISH", context)
        self._raise_if_cancel_requested()
        self._emit_event(
            WorkflowEventType.LLM_RESPONSE_RECEIVED,
            "Ответ PUBLISH получен; выполняется проверка.",
            phase="PUBLISH",
            analysis_id=analysis_id,
        )
        output = response.get("output")
        result = output.get("analysisResult") if isinstance(output, dict) else None
        if not isinstance(result, dict):
            raise WorkflowError("PUBLISH output.analysisResult must be an object.")
        result["tasks"] = json.loads(json.dumps(state["tasks"]))
        _validate_schema(result, "analysis-result.schema.json", self._registry)
        if result.get("analysisId") != analysis_id:
            raise WorkflowError("PUBLISH returned a different analysisId.")
        if result.get("testRunExecutionId") != execution_id:
            raise WorkflowError("PUBLISH returned a different testRunExecutionId.")
        if result.get("analysisDate") != analysis_date:
            raise WorkflowError("PUBLISH returned a different analysisDate.")
        if result.get("analysisStatus") != target_status:
            raise WorkflowError(f"PUBLISH did not return the requested {target_status} status.")
        expected_ids = [test["testCaseId"] for test in tests]
        result_ids = [item["testCaseId"] for item in result["testResults"]]
        if result_ids != expected_ids:
            raise WorkflowError("PUBLISH testResults must preserve the eligible queue order and IDs.")
        self._validate_published_tasks(result, state["tasks"])
        self._raise_if_cancel_requested()
        with self.cancellation_lock:
            self._raise_if_cancel_requested()
            publish_step["output"] = {"analysisResult": result}
            publish_step["findings"] = [result]
            publish_step["evidenceRefs"] = response.get("evidenceRefs", [])
            publish_step["missingInformation"] = response.get("missingInformation", [])
            publish_step["stepStatus"] = "COMPLETED"
            publish_step["completedAt"] = _utc_now()
            publish_step["resultRef"] = "steps/step-publish.json"
            publish_step["stepCommitted"] = True
            store.write_json(publish_step["resultRef"], publish_step)
            result_ref = store.write_json("analysis_result.json", result)
            state["artifacts"].append(
                self._artifact(
                    artifact_id="artifact-publish-step",
                    artifact_type="STEP_RESULT",
                    ref=publish_step["resultRef"],
                    test_case_id=None,
                    producer=publish_step["stepId"],
                )
            )
            self._finish_publish_state(
                store=store,
                state=state,
                publish_step=publish_step,
                result_ref=result_ref,
                target_status=target_status,
            )
        return result

    @staticmethod
    def _unique_evidence(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Удаляет повторяющиеся ссылки на подтверждающие данные."""
        result: list[dict[str, Any]] = []
        seen: set[tuple[Any, Any, Any]] = set()
        for item in items:
            key = (item.get("evidenceId"), item.get("sourceRef"), item.get("location"))
            if key not in seen:
                seen.add(key)
                result.append(item)
        return result

    @staticmethod
    def _validate_published_tasks(result: Mapping[str, Any], state_tasks: list[dict[str, Any]]) -> None:
        """Проверяет, что PUBLISH сохраняет задачи Core и связывает рекомендации с ними."""
        published_tasks = result.get("tasks", [])
        state_by_id = {task["taskId"]: task for task in state_tasks}
        published_by_id = {task["taskId"]: task for task in published_tasks}
        if set(published_by_id) != set(state_by_id):
            raise WorkflowError("PUBLISH tasks must preserve all and only tasks saved in analysis-context.")

        for task_id, expected in state_by_id.items():
            actual = published_by_id[task_id]
            for field, value in expected.items():
                if field in {"issueCreationStatus", "issueCreationError", "issueUrl", "issueId", "issueTitle"}:
                    continue
                if actual.get(field) != value:
                    raise WorkflowError(f"PUBLISH changed task {task_id} field {field}.")

        recommendations_by_ref: dict[str, list[tuple[str, dict[str, Any]]]] = {}
        for test_result in result.get("testResults", []):
            for recommendation in test_result.get("recommendations", []):
                task_ref = recommendation.get("taskRef")
                if isinstance(task_ref, str):
                    recommendations_by_ref.setdefault(task_ref, []).append((test_result["testCaseId"], recommendation))
        if set(recommendations_by_ref) != set(state_by_id):
            raise WorkflowError("PUBLISH task-backed recommendations must reference all and only saved tasks.")
        for task_id, task in state_by_id.items():
            recommendations = recommendations_by_ref.get(task_id, [])
            if len(recommendations) != 1:
                raise WorkflowError(f"Task {task_id} must have exactly one task-backed recommendation.")
            recommendation_test_case_id, recommendation = recommendations[0]
            if (
                recommendation.get("actionType") != task["actionType"]
                or recommendation_test_case_id != task["testCaseId"]
            ):
                raise WorkflowError(f"Recommendation for task {task_id} has inconsistent action or testCaseId.")

    @staticmethod
    def _test_run_source_locator(store: LocalAnalysisStore, test_state: Mapping[str, Any]) -> str | None:
        """Получает внешний locator TestRunReport из сохранённого manifest."""
        input_ref = test_state.get("inputs", {}).get("testRunReport")
        if not isinstance(input_ref, str):
            return None
        try:
            manifest = json.loads(store.read_bytes("inputs/manifest.json"))
        except (OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WorkflowError("Cannot read the input manifest for task creation.") from exc
        for source in manifest.get("sources", []):
            if source.get("snapshotRef") == input_ref:
                locator = source.get("sourceLocator")
                return locator if isinstance(locator, str) and locator.startswith(("http://", "https://")) else None
        return None

    @staticmethod
    def _external_url(locator: Any) -> str | None:
        """Оставляет только внешние HTTP(S) URL для URI-полей task request."""
        return locator if isinstance(locator, str) and locator.startswith(("http://", "https://")) else None

    @staticmethod
    def _merge_missing(*arrays: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Объединяет списки недостающей информации без дубликатов."""
        merged: list[dict[str, Any]] = []
        seen: set[tuple[Any, Any]] = set()
        for items in arrays:
            for item in items:
                key = (item.get("item"), item.get("reason"))
                if key not in seen:
                    seen.add(key)
                    merged.append(item)
        return merged

    @staticmethod
    def _safe_test_key(test_case_id: str) -> str:
        """Строит безопасное имя каталога для идентификатора теста."""
        slug = re.sub(r"[^A-Za-z0-9._-]+", "_", test_case_id).strip("._-")[:48]
        suffix = hashlib.sha256(test_case_id.encode("utf-8")).hexdigest()[:12]
        return f"{slug or 'test'}-{suffix}"

    @staticmethod
    def _file_hash(path: Path) -> str:
        """Вычисляет SHA-256 файла конфигурации или пустого значения."""
        try:
            content = path.read_bytes()
        except OSError:
            content = b""
        return _sha256(content)

    @staticmethod
    def _resume_config_hash(path: Path) -> str:
        """Hash config while excluding the operational process-wide thread limit."""
        try:
            content = path.read_bytes()
        except OSError:
            content = b""
        lines = content.splitlines(keepends=True)
        normalized: list[bytes] = []
        index = 0
        while index < len(lines):
            line = lines[index]
            if re.match(rb"^workflow:[ \t]*(?:\r?\n)?$", line):
                section = [line]
                index += 1
                while index < len(lines) and (not lines[index].strip() or lines[index][:1] in b" \t#"):
                    candidate = lines[index]
                    if not re.match(rb"^[ \t]+thread_pool_size[ \t]*:", candidate):
                        section.append(candidate)
                    index += 1
                if any(item.strip() and not item.lstrip().startswith(b"#") for item in section[1:]):
                    normalized.extend(section)
                continue
            normalized.append(line)
            index += 1
        return _sha256(b"".join(normalized))

    def _cloud_enabled(self) -> bool:
        """Читает режим хранения CLOUD_ENABLE из конфигурации проекта."""
        path = self.project_root / "config" / "config.yaml"
        try:
            values = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            return False
        value = values.get("CLOUD_ENABLE", values.get("cloud_enable", False))
        return value if isinstance(value, bool) else False

    def _set_checkpoint(
        self,
        state: dict[str, Any],
        test_case_id: str | None,
        step_id: str | None,
        *,
        now: str,
    ) -> None:
        """Обновляет временные метки и позицию восстановления checkpoint."""
        state["updatedAt"] = now
        state["progress"]["lastUpdatedAt"] = now
        state["checkpoint"].update(
            {
                "checkpointId": f"checkpoint-{len(state['artifacts']):04d}-{uuid.uuid4().hex[:8]}",
                "createdAt": now,
                "activeTestCaseId": test_case_id,
                "activeStepId": step_id,
                "lastCompletedStepId": state["checkpoint"].get("lastCompletedStepId"),
            }
        )

    def _write_state(self, store: LocalAnalysisStore, state: dict[str, Any]) -> None:
        """Проверяет схему и сохраняет актуальное состояние анализа."""
        state["updatedAt"] = _utc_now()
        state["progress"]["lastUpdatedAt"] = state["updatedAt"]
        state["orchestration"]["updatedAt"] = state["updatedAt"]
        _validate_schema(state, "analysis-context.schema.json", self._registry)
        with self._state_lock:
            test_case_id = getattr(self._thread_context, "test_case_id", None)
            if not isinstance(test_case_id, str):
                store.write_json("analysis-context.json", state)
                return
            current_test_state = next(
                (item for item in state["tests"] if item["testCaseId"] == test_case_id),
                None,
            )
            if current_test_state is not None:
                state["checkpoint"]["lastCompletedStepId"] = current_test_state["checkpoint"].get("lastCompletedStepId")
            try:
                latest = json.loads(store.read_bytes("analysis-context.json"))
            except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise WorkflowError("Cannot read shared analysis state while saving a test checkpoint.") from exc
            latest_test = next(
                (item for item in latest["tests"] if item["testCaseId"] == test_case_id),
                None,
            )
            local_test = next(
                (item for item in state["tests"] if item["testCaseId"] == test_case_id),
                None,
            )
            if latest_test is None or local_test is None:
                raise WorkflowError(f"Cannot find test state for '{test_case_id}'.")
            latest_test.clear()
            latest_test.update(deepcopy(local_test))
            latest["inputs"]["tests"][test_case_id] = deepcopy(state["inputs"]["tests"][test_case_id])
            test_artifacts = [artifact for artifact in state["artifacts"] if artifact.get("testCaseId") == test_case_id]
            latest["artifacts"] = list(
                {
                    artifact["artifactId"]: artifact
                    for artifact in [
                        *latest["artifacts"],
                        *test_artifacts,
                    ]
                }.values()
            )
            latest["tasks"] = [
                *[task for task in latest["tasks"] if task.get("testCaseId") != test_case_id],
                *deepcopy([task for task in state["tasks"] if task.get("testCaseId") == test_case_id]),
            ]
            process_step = latest["orchestration"]["steps"][1]
            process_step["inputRefs"] = list(
                dict.fromkeys(
                    [
                        *process_step["inputRefs"],
                        *(
                            step["resultRef"]
                            for step in local_test["workflow"]["steps"]
                            if isinstance(step.get("resultRef"), str) and step.get("stepCommitted")
                        ),
                    ]
                )
            )
            waiting_test = any(step.get("stepStatus") == "WAITING_FOR_DATA" for step in local_test["workflow"]["steps"])
            if state["checkpoint"].get("activeTestCaseId") == test_case_id:
                latest["checkpoint"]["activeTestCaseId"] = test_case_id
                latest["checkpoint"]["activeStepId"] = state["checkpoint"].get("activeStepId")
                latest["checkpoint"]["lastCompletedStepId"] = state["checkpoint"].get("lastCompletedStepId")
                latest["checkpoint"]["checkpointId"] = state["checkpoint"].get("checkpointId")
                latest["checkpoint"]["createdAt"] = state["checkpoint"].get("createdAt")
                if all(step.get("stepCommitted") for step in local_test["workflow"]["steps"]) or waiting_test:
                    latest["checkpoint"]["activeTestCaseId"] = None
                    latest["checkpoint"]["activeStepId"] = None
                if not waiting_test and not all(step.get("stepCommitted") for step in local_test["workflow"]["steps"]):
                    latest["queue"]["currentIndex"] = min(
                        latest["queue"]["currentIndex"], local_test["executionOrder"] - 1
                    )
            latest["progress"]["currentTestId"] = None
            latest["progress"]["currentStepId"] = None
            latest["progress"]["completedTests"] = sum(
                all(step.get("stepCommitted") for step in persisted_test["workflow"]["steps"])
                for persisted_test in latest["tests"]
            )
            latest["status"] = "IN_PROGRESS"
            self._write_state_unlocked(store, latest)
            state["artifacts"] = deepcopy(latest["artifacts"])

    def _write_state_unlocked(self, store: LocalAnalysisStore, state: dict[str, Any]) -> None:
        """Write a validated state while the per-analysis state lock is held."""
        state["updatedAt"] = _utc_now()
        state["progress"]["lastUpdatedAt"] = state["updatedAt"]
        state["orchestration"]["updatedAt"] = state["updatedAt"]
        _validate_schema(state, "analysis-context.schema.json", self._registry)
        store.write_json("analysis-context.json", state)

    def _record_cancellation(self, store: LocalAnalysisStore, state: dict[str, Any]) -> None:
        """Persist cancellation while keeping the first uncommitted step resumable."""
        next_step = self._next_uncommitted_step(state)
        state["status"] = "CANCELLED"
        state["error"] = None
        state["orchestration"]["planStatus"] = "CANCELLED"
        state["resume"] = {
            "allowed": next_step is not None,
            "reason": ("The analysis was cancelled before this step was committed." if next_step is not None else None),
            "resumeFromTestCaseId": (next_step.get("testCaseId") if next_step is not None else None),
            "resumeFromStepId": (next_step.get("stepId") if next_step is not None else None),
            "lastResumeAt": state.get("resume", {}).get("lastResumeAt"),
            "invalidatedSteps": [],
        }
        active_test_id = next_step.get("testCaseId") if next_step is not None else None
        state["checkpoint"]["activeTestCaseId"] = active_test_id
        state["checkpoint"]["activeStepId"] = next_step.get("stepId") if next_step is not None else None
        state["progress"]["currentTestId"] = active_test_id
        state["progress"]["currentStepId"] = next_step.get("stepId") if next_step is not None else None
        if active_test_id is not None:
            assert next_step is not None
            active_test = next(test for test in state["tests"] if test["testCaseId"] == active_test_id)
            active_test["analysisStatus"] = "IN_PROGRESS"
            active_test["workflow"]["planStatus"] = "ACTIVE"
            active_test["progress"]["currentStepId"] = next_step["stepId"]
            active_test["checkpoint"]["resumeFromStepId"] = next_step["stepId"]
        elif next_step is not None:
            state["progress"]["currentStepId"] = next_step["stepId"]
        self._write_state(store, state)

    def _record_failure(
        self,
        store: LocalAnalysisStore,
        state: dict[str, Any],
        exc: Exception,
    ) -> None:
        """Фиксирует ошибку workflow в состоянии анализа и активном шаге."""
        now = _utc_now()
        state["status"] = "FAILED"
        state["error"] = {"code": "WORKFLOW_FAILED", "message": str(exc)}
        state["updatedAt"] = now
        state["orchestration"]["planStatus"] = "FAILED"
        active_test_id = state.get("progress", {}).get("currentTestId")
        active_test = next(
            (item for item in state.get("tests", []) if item.get("testCaseId") == active_test_id),
            None,
        )
        current_step_id = state.get("progress", {}).get("currentStepId")
        if active_test is not None:
            active_test["analysisStatus"] = "FAILED"
            active_test["workflow"]["planStatus"] = "FAILED"
            active_test["error"] = {
                "code": "WORKFLOW_FAILED",
                "message": str(exc),
            }
            for step in active_test["workflow"]["steps"]:
                if step["stepId"] == current_step_id and not step["stepCommitted"]:
                    step["stepStatus"] = "FAILED"
                    step["completedAt"] = now
                    step["error"] = {
                        "code": "WORKFLOW_FAILED",
                        "message": str(exc),
                    }
                    break
        root_active_step = next(
            (step for step in state["orchestration"]["steps"] if step["stepId"] == current_step_id),
            state["orchestration"]["steps"][1],
        )
        root_active_step["stepStatus"] = "FAILED"
        root_active_step["completedAt"] = now
        root_active_step["error"] = {
            "code": "WORKFLOW_FAILED",
            "message": str(exc),
        }
        next_step = self._next_uncommitted_step(state)
        state["resume"] = {
            "allowed": next_step is not None,
            "reason": ("The workflow stopped before this step was committed." if next_step is not None else None),
            "resumeFromTestCaseId": (next_step.get("testCaseId") if next_step is not None else None),
            "resumeFromStepId": (next_step.get("stepId") if next_step is not None else None),
            "lastResumeAt": state.get("resume", {}).get("lastResumeAt"),
            "invalidatedSteps": [],
        }
        if next_step is None:
            state["status"] = "FAILED"
            state["error"] = {
                "code": "WORKFLOW_FAILED",
                "message": "No uncommitted step remains after the workflow error.",
            }
        try:
            self._write_state(store, state)
        # the original failure is more important than the state write
        except Exception:  # noqa: BLE001,S110  # pylint: disable=broad-exception-caught
            # Preserve the original exception if a secondary state write fails.
            pass
