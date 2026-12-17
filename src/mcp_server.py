"""Thin MCP transport adapter for TERA Core operations."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import Context, MCPServer
from src.core.logging_config import configure_logging
from src.core.progress_bridge import ProgressBridgeReporter
from src.core.test_scheduler import get_process_test_scheduler
from src.core.workflow import WorkflowError, WorkflowRunner
from src.core.workflow_events import (
    ConsoleReporter,
    WorkflowEvent,
    WorkflowEventReporter,
    format_workflow_event,
)

# try:
#     from mcp.server.fastmcp import FastMCP
# except ImportError as exc:  # pragma: no cover - dependency/runtime guard
#     raise RuntimeError(
#         "The MCP Python SDK is required to run the TERA MCP server."
#     ) from exc

# mcp = FastMCP("tera")


mcp = MCPServer("tera")
_LOGGER = logging.getLogger("tera")
_ANALYSIS_ROOT = Path(__file__).resolve().parents[1] / "analysis"
_ANALYSIS_CONTEXT_FILENAME = "analysis-context.json"
_ACTIVE_WORKFLOWS_LOCK = threading.Lock()


@dataclass
class _ActiveWorkflow:
    cancel_event: threading.Event
    completed: threading.Event
    cancellation_lock: threading.RLock
    context_created: threading.Event = field(default_factory=threading.Event)
    analysis_id: str | None = None
    resume_from_step_id: str | None = None
    resume_from_test_case_id: str | None = None
    startup_error: Exception | None = None


_ACTIVE_WORKFLOWS: dict[str, _ActiveWorkflow] = {}
_BACKGROUND_WORKFLOW_TASKS: set[asyncio.Task[dict[str, Any]]] = set()


def _thread_pool_size() -> int:
    """Load the configured process-wide test worker limit."""
    from src.config.config import Config  # pylint: disable=import-outside-toplevel

    return Config().thread_pool_size()


def _register_active_workflow(analysis_id: str, active_workflow: _ActiveWorkflow) -> None:
    with _ACTIVE_WORKFLOWS_LOCK:
        _ACTIVE_WORKFLOWS[analysis_id] = active_workflow


def _finish_active_workflow(active_workflow: _ActiveWorkflow) -> None:
    with _ACTIVE_WORKFLOWS_LOCK:
        stale_ids = [analysis_id for analysis_id, active in _ACTIVE_WORKFLOWS.items() if active is active_workflow]
        for analysis_id in stale_ids:
            del _ACTIVE_WORKFLOWS[analysis_id]
    active_workflow.completed.set()


def _track_background_workflow(
    task: asyncio.Task[dict[str, Any]],
) -> None:
    """Keep a detached workflow task alive and consume any eventual exception."""
    _BACKGROUND_WORKFLOW_TASKS.add(task)

    def finished(completed_task: asyncio.Task[dict[str, Any]]) -> None:
        _BACKGROUND_WORKFLOW_TASKS.discard(completed_task)
        if completed_task.cancelled():
            return
        try:
            error = completed_task.exception()
        except asyncio.CancelledError:
            return
        if error is not None:
            _LOGGER.error(
                "Background workflow failed (%s).",
                type(error).__name__,
            )

    task.add_done_callback(finished)


class _MCPWorkflowReporter:
    """Relay workflow events to stderr, persistent bridges, and optional MCP progress."""

    def __init__(
        self,
        *,
        event_queue: asyncio.Queue[WorkflowEvent | None] | None,
        event_loop: asyncio.AbstractEventLoop | None,
        progress_reporter: WorkflowEventReporter,
    ) -> None:
        self._console = ConsoleReporter()
        self._progress_reporter = progress_reporter
        self._event_queue = event_queue
        self._event_loop = event_loop

    def report(self, event: WorkflowEvent) -> None:
        try:
            self._console.report(event)
        # the console must not fail the analysis
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            _LOGGER.warning(
                "Console reporter failed (%s); workflow continues.",
                type(exc).__name__,
            )
        try:
            self._progress_reporter.report(event)
        # the progress bridge must not fail the analysis
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            _LOGGER.warning(
                "Progress bridge failed (%s); workflow continues.",
                type(exc).__name__,
            )
        if self._event_queue is not None and self._event_loop is not None:
            try:
                self._event_loop.call_soon_threadsafe(self._event_queue.put_nowait, event)
            except RuntimeError as exc:
                _LOGGER.warning(
                    "MCP progress queue is unavailable (%s); workflow continues.",
                    type(exc).__name__,
                )


def _run_workflow(
    summary_source: str,
    reporter: WorkflowEventReporter,
    active_workflow: _ActiveWorkflow,
) -> dict[str, Any]:
    """Run a workflow in a worker thread and expose its saved-context boundary."""
    try:
        scheduler = get_process_test_scheduler(_thread_pool_size())
        runner = WorkflowRunner(
            event_reporter=reporter,
            cancel_event=active_workflow.cancel_event,
            cancellation_lock=active_workflow.cancellation_lock,
            on_context_created=lambda analysis_id, _directory: _mark_context_created(active_workflow, analysis_id),
            test_scheduler=scheduler,
        )
        return runner.start(summary_source)
    except Exception as exc:
        with active_workflow.cancellation_lock:
            if not active_workflow.context_created.is_set():
                active_workflow.startup_error = exc
        raise
    finally:
        active_workflow.context_created.set()
        _finish_active_workflow(active_workflow)


def _mark_context_created(
    active_workflow: _ActiveWorkflow,
    analysis_id: str,
) -> None:
    """Signal that Core has durably created the initial analysis context."""
    with active_workflow.cancellation_lock:
        active_workflow.analysis_id = analysis_id
        _register_active_workflow(analysis_id, active_workflow)
    active_workflow.context_created.set()


def _run_resume(
    analysis_id: str,
    reporter: WorkflowEventReporter,
    active_workflow: _ActiveWorkflow,
    test_case_id: str | None = None,
    test_run_source: str | None = None,
    test_case_source: str | None = None,
    test_description_source: str | None = None,
) -> dict[str, Any]:
    """Resume a workflow in the background and signal after resume is persisted."""
    try:

        def _on_resume_started(resumed_id: str, step_id: str, selected_test_id: str | None = None) -> None:
            _mark_resume_started(active_workflow, resumed_id, step_id, selected_test_id)

        runner = WorkflowRunner(
            event_reporter=reporter,
            cancel_event=active_workflow.cancel_event,
            cancellation_lock=active_workflow.cancellation_lock,
            on_resume_started=_on_resume_started,
            test_scheduler=get_process_test_scheduler(_thread_pool_size()),
        )
        resume_options: dict[str, str] = {}
        if test_case_id is not None:
            resume_options["test_case_id"] = test_case_id
        if test_run_source is not None:
            resume_options["test_run_source"] = test_run_source
        if test_case_source is not None:
            resume_options["test_case_source"] = test_case_source
        if test_description_source is not None:
            resume_options["test_description_source"] = test_description_source
        return runner.resume(analysis_id, **resume_options)
    except Exception as exc:
        with active_workflow.cancellation_lock:
            if not active_workflow.context_created.is_set():
                active_workflow.startup_error = exc
        raise
    finally:
        active_workflow.context_created.set()
        _finish_active_workflow(active_workflow)


def _mark_resume_started(
    active_workflow: _ActiveWorkflow,
    analysis_id: str,
    resume_from_step_id: str,
    resume_from_test_case_id: str | None = None,
) -> None:
    """Register the resumed workflow after Core persists its IN_PROGRESS state."""
    with active_workflow.cancellation_lock:
        active_workflow.analysis_id = analysis_id
        active_workflow.resume_from_step_id = resume_from_step_id
        active_workflow.resume_from_test_case_id = resume_from_test_case_id
        _register_active_workflow(analysis_id, active_workflow)
    active_workflow.context_created.set()


def _progress_message(event: WorkflowEvent) -> str:
    return format_workflow_event(event)


def _open_code_session_id(ctx: Context) -> str | None:
    """Read OpenCode's opaque per-tool-call session ID from MCP metadata."""
    try:
        metadata = ctx.request_context.meta
    except (AttributeError, ValueError):
        return None
    if not isinstance(metadata, Mapping):
        return None
    session_id = metadata.get("ai.opencode/sessionID")
    return session_id if isinstance(session_id, str) and session_id else None


def _core_not_implemented(operation: str) -> dict[str, Any]:
    """Return an explicit stub response until Core use cases are implemented."""
    return {
        "ok": False,
        "error": {
            "code": "CORE_NOT_IMPLEMENTED",
            "message": f"Python Core use case '{operation}' is not implemented yet.",
        },
    }


def _status_error(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "error": {"code": code, "message": message}}


def _analysis_context_path(analysis_id: str) -> Path | dict[str, Any]:
    """Locate one analysis context under any dated analysis directory."""
    if (
        not analysis_id
        or analysis_id in {".", ".."}
        or "/" in analysis_id
        or "\\" in analysis_id
        or "\x00" in analysis_id
    ):
        return _status_error("INVALID_ANALYSIS_ID", "Invalid analysisId.")

    matches: list[Path] = []
    try:
        date_directories = tuple(_ANALYSIS_ROOT.iterdir())
    except FileNotFoundError:
        date_directories = ()
    except OSError:
        return _status_error(
            "ANALYSIS_CONTEXT_UNAVAILABLE",
            "Analysis contexts could not be accessed.",
        )

    for date_directory in date_directories:
        if date_directory.is_symlink() or not date_directory.is_dir():
            continue
        try:
            if date.fromisoformat(date_directory.name).isoformat() != date_directory.name:
                continue
        except ValueError:
            continue

        analysis_directory = date_directory / analysis_id
        if analysis_directory.is_symlink() or not analysis_directory.is_dir():
            continue
        context_path = analysis_directory / _ANALYSIS_CONTEXT_FILENAME
        if context_path.is_symlink() or not context_path.is_file():
            continue
        matches.append(context_path)

    if not matches:
        return _status_error(
            "ANALYSIS_NOT_FOUND",
            f"Context analysis with id:{analysis_id} not found.",
        )
    if len(matches) > 1:
        return _status_error(
            "ANALYSIS_CONTEXT_AMBIGUOUS",
            f"Multiple analysis contexts found for id:{analysis_id}.",
        )
    return matches[0]


def _analysis_status_response(analysis_id: str) -> dict[str, Any]:
    context_path = _analysis_context_path(analysis_id)
    if isinstance(context_path, dict):
        return context_path

    try:
        context = json.loads(context_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return _status_error(
            "ANALYSIS_CONTEXT_INVALID",
            f"Analysis context for id:{analysis_id} could not be read.",
        )

    if not isinstance(context, dict):
        return _status_error(
            "ANALYSIS_CONTEXT_INVALID",
            f"Analysis context for id:{analysis_id} is invalid.",
        )
    identity = context.get("identity")
    analysis_status = context.get("status")
    tests = context.get("tests")
    resume_state = context.get("resume")
    if (
        not isinstance(identity, dict)
        or identity.get("analysisId") != analysis_id
        or not isinstance(analysis_status, str)
        or not isinstance(tests, list)
        or not isinstance(resume_state, dict)
        or not isinstance(resume_state.get("allowed"), bool)
    ):
        return _status_error(
            "ANALYSIS_CONTEXT_INVALID",
            f"Analysis context for id:{analysis_id} is invalid.",
        )

    analyzed_tests: list[dict[str, str]] = []
    for test in tests:
        if not isinstance(test, dict):
            return _status_error(
                "ANALYSIS_CONTEXT_INVALID",
                f"Analysis context for id:{analysis_id} is invalid.",
            )
        test_case_id = test.get("testCaseId")
        test_status = test.get("analysisStatus")
        if not isinstance(test_case_id, str) or not isinstance(test_status, str):
            return _status_error(
                "ANALYSIS_CONTEXT_INVALID",
                f"Analysis context for id:{analysis_id} is invalid.",
            )
        if test_status != "PENDING":
            analyzed_tests.append({"testCaseId": test_case_id, "status": test_status})

    resume_allowed = resume_state["allowed"]
    return {
        "ok": True,
        "analysisId": analysis_id,
        "status": analysis_status,
        "tests": analyzed_tests,
        "resumeAllowed": resume_allowed,
        "resumeCommand": (f"/tera-resume --analysis {analysis_id}" if resume_allowed else None),
    }


def _cancel_status_response(analysis_id: str) -> dict[str, Any]:
    """Read cancellation state without waiting on the workflow commit lock."""
    context_path = _analysis_context_path(analysis_id)
    if isinstance(context_path, dict):
        return context_path
    try:
        context = json.loads(context_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return _status_error(
            "ANALYSIS_CONTEXT_INVALID",
            f"Analysis context for id:{analysis_id} could not be read.",
        )
    if (
        not isinstance(context, dict)
        or not isinstance(context.get("identity"), dict)
        or context["identity"].get("analysisId") != analysis_id
        or not isinstance(context.get("status"), str)
    ):
        return _status_error(
            "ANALYSIS_CONTEXT_INVALID",
            f"Analysis context for id:{analysis_id} is invalid.",
        )
    return {"ok": True, "status": context["status"]}


@mcp.tool()
async def start(summary_source: str, ctx: Context) -> dict[str, Any]:
    """Start an analysis and return after its initial context is persisted."""
    get_process_test_scheduler(_thread_pool_size()).note_new_analysis()
    active_workflow = _ActiveWorkflow(threading.Event(), threading.Event(), threading.RLock())
    reporter: WorkflowEventReporter = _MCPWorkflowReporter(
        event_queue=None,
        event_loop=None,
        progress_reporter=ProgressBridgeReporter(
            analysis_root=Path(__file__).resolve().parents[1] / "analysis",
            session_id=_open_code_session_id(ctx),
        ),
    )
    workflow_task = asyncio.create_task(
        asyncio.to_thread(
            _run_workflow,
            summary_source,
            reporter,
            active_workflow,
        )
    )
    _track_background_workflow(workflow_task)
    await asyncio.to_thread(active_workflow.context_created.wait)

    if active_workflow.startup_error is not None:
        try:
            await workflow_task
        except WorkflowError as exc:
            return {
                "ok": False,
                "error": {"code": "WORKFLOW_FAILED", "message": str(exc)},
            }
        # the caller receives a structured error below
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            _LOGGER.warning("Analysis startup failed (%s).", type(exc).__name__)
            return {
                "ok": False,
                "error": {
                    "code": "WORKFLOW_FAILED",
                    "message": "Analysis could not be prepared.",
                },
            }

    analysis_id = active_workflow.analysis_id
    if analysis_id is None:
        return {
            "ok": False,
            "error": {"code": "WORKFLOW_FAILED", "message": "Analysis context was not created."},
        }

    status_response = _analysis_status_response(analysis_id)
    if not status_response.get("ok"):
        return status_response
    return {
        "ok": True,
        "analysisId": analysis_id,
        "status": status_response["status"],
    }


@mcp.tool()
async def resume(
    analysis_id: str,
    ctx: Context,
    test_case_id: str | None = None,
    test_run_source: str | None = None,
    test_case_source: str | None = None,
    test_description_source: str | None = None,
) -> dict[str, Any]:
    """Resume in the background and return after its checkpoint is persisted."""
    supplied_sources = [
        source for source in (test_run_source, test_case_source, test_description_source) if source is not None
    ]
    if supplied_sources and test_case_id is None:
        return _status_error(
            "INVALID_RESUME_INPUT",
            "test_case_id is required when providing a test input source.",
        )
    if any(not isinstance(source, str) or not source.strip() for source in supplied_sources):
        return _status_error("INVALID_RESUME_INPUT", "Provided test input source must not be empty.")
    scheduler = get_process_test_scheduler(_thread_pool_size())
    with _ACTIVE_WORKFLOWS_LOCK:
        current_status = _analysis_status_response(analysis_id)
        if not current_status.get("ok"):
            return current_status
        if current_status["status"] == "IN_PROGRESS":
            return {
                **current_status,
                "resumed": False,
                "message": "Analysis cannot be resumed while its status is IN_PROGRESS.",
            }
        existing_workflow = _ACTIVE_WORKFLOWS.get(analysis_id)
        if existing_workflow is not None and not existing_workflow.completed.is_set():
            return {
                **current_status,
                "resumed": False,
                "message": "Another workflow operation is already active for this analysis.",
            }
        # Promote incumbent test work only once this resume is accepted.
        scheduler.note_new_analysis()
        active_workflow = _ActiveWorkflow(threading.Event(), threading.Event(), threading.RLock())
        _ACTIVE_WORKFLOWS[analysis_id] = active_workflow

    reporter: WorkflowEventReporter = _MCPWorkflowReporter(
        event_queue=None,
        event_loop=None,
        progress_reporter=ProgressBridgeReporter(
            analysis_root=Path(__file__).resolve().parents[1] / "analysis",
            session_id=_open_code_session_id(ctx),
        ),
    )
    workflow_task = asyncio.create_task(
        asyncio.to_thread(
            _run_resume,
            analysis_id,
            reporter,
            active_workflow,
            test_case_id,
            test_run_source,
            test_case_source,
            test_description_source,
        )
    )
    _track_background_workflow(workflow_task)
    await asyncio.to_thread(active_workflow.context_created.wait)

    if active_workflow.startup_error is not None:
        try:
            await workflow_task
        except WorkflowError as exc:
            return {
                "ok": False,
                "error": {"code": "WORKFLOW_FAILED", "message": str(exc)},
            }
        # the caller receives a structured error below
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            _LOGGER.warning("Analysis resume validation failed (%s).", type(exc).__name__)
            return _status_error("WORKFLOW_FAILED", "Analysis could not be resumed.")

    if active_workflow.analysis_id is None:
        try:
            result = await workflow_task
        except WorkflowError as exc:
            return {
                "ok": False,
                "error": {"code": "WORKFLOW_FAILED", "message": str(exc)},
            }
        return {"ok": True, **result}

    status_response = _analysis_status_response(analysis_id)
    if not status_response.get("ok"):
        return status_response
    response = {
        "ok": True,
        "analysisId": analysis_id,
        "status": status_response["status"],
        "resumed": True,
        "resumeFromStepId": active_workflow.resume_from_step_id,
    }
    if active_workflow.resume_from_test_case_id is not None:
        response["testCaseId"] = active_workflow.resume_from_test_case_id
    return response


@mcp.tool()
def status(analysis_id: str) -> dict[str, Any]:
    """Read an analysis status and processed tests from its saved context."""
    return _analysis_status_response(analysis_id)


@mcp.tool()
def cancel(analysis_id: str) -> dict[str, Any]:
    """Cancel an analysis according to its lifecycle rules."""
    with _ACTIVE_WORKFLOWS_LOCK:
        active_workflow = _ACTIVE_WORKFLOWS.get(analysis_id)
    if active_workflow is None:
        current = _cancel_status_response(analysis_id)
        if not current.get("ok"):
            return current
        status_value = current["status"]
        if status_value != "IN_PROGRESS":
            status_response = _analysis_status_response(analysis_id)
            return {
                **status_response,
                "cancelled": False,
                "message": f"Analysis cannot be cancelled in status {status_value}.",
            }
        return _status_error(
            "ANALYSIS_NOT_RUNNING",
            f"Analysis {analysis_id} has status IN_PROGRESS but is not running in this MCP process.",
        )

    with active_workflow.cancellation_lock:
        current = _cancel_status_response(analysis_id)
        if not current.get("ok"):
            return current
        status_value = current["status"]
        if status_value != "IN_PROGRESS":
            return {
                **_analysis_status_response(analysis_id),
                "cancelled": False,
                "message": f"Analysis cannot be cancelled in status {status_value}.",
            }
        active_workflow.cancel_event.set()
    scheduler = get_process_test_scheduler(_thread_pool_size())
    scheduler.cancel_analysis(analysis_id)
    active_workflow.completed.wait()
    final_status = _analysis_status_response(analysis_id)
    if not final_status.get("ok"):
        return final_status
    return {
        **final_status,
        "cancelled": final_status["status"] == "CANCELLED",
        "message": (
            "Analysis was cancelled."
            if final_status["status"] == "CANCELLED"
            else f"Analysis finished with status {final_status['status']} before cancellation took effect."
        ),
    }


@mcp.tool()
def provide_description(analysis_id: str, source: str) -> dict[str, Any]:
    """Provide a TestDescription locator to an analysis waiting for data."""
    del analysis_id, source
    return _core_not_implemented("provide_description")


@mcp.tool()
def continue_with_fallback(analysis_id: str) -> dict[str, Any]:
    """Continue an analysis with its explicitly requested fallback search."""
    del analysis_id
    return _core_not_implemented("continue_with_fallback")


@mcp.tool()
def resolve_task(
    analysis_id: str,
    task_id: str,
    decision: str,
) -> dict[str, Any]:
    """Apply a user decision to a published task."""
    del analysis_id, task_id, decision
    return _core_not_implemented("resolve_task")


def main() -> None:
    """Run the MCP server over stdio."""
    configure_logging()
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
