from __future__ import annotations

import asyncio
import json
import tempfile
import threading
import unittest
from pathlib import Path
from typing import ClassVar
from unittest.mock import Mock, patch

from src import mcp_server


class MCPStatusTests(unittest.TestCase):
    def setUp(self) -> None:
        # cleaned up in addCleanup, not by a with block
        temporary_directory = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(temporary_directory.cleanup)
        self.analysis_root = Path(temporary_directory.name) / "analysis"
        self.analysis_id = "analysis-123"

    def _write_context(
        self,
        *,
        date_directory: str = "2026-01-15",
        analysis_id: str | None = None,
        context_analysis_id: str | None = None,
        status: str = "IN_PROGRESS",
        tests: list[dict[str, str]] | None = None,
        resume_allowed: bool = False,
    ) -> Path:
        target_analysis_id = analysis_id or self.analysis_id
        analysis_directory = self.analysis_root / date_directory / target_analysis_id
        analysis_directory.mkdir(parents=True)
        context_path = analysis_directory / "analysis-context.json"
        context_path.write_text(
            json.dumps(
                {
                    "identity": {"analysisId": context_analysis_id or target_analysis_id},
                    "status": status,
                    "tests": tests or [],
                    "resume": {"allowed": resume_allowed},
                }
            ),
            encoding="utf-8",
        )
        return context_path

    def test_status_finds_analysis_in_an_older_dated_directory(self) -> None:
        self._write_context(
            date_directory="2025-10-04",
            status="COMPLETED",
            tests=[
                {"testCaseId": "test-done", "analysisStatus": "COMPLETED"},
                {"testCaseId": "test-partial", "analysisStatus": "INSUFFICIENT_DATA"},
                {"testCaseId": "test-pending", "analysisStatus": "PENDING"},
            ],
        )
        with patch.object(mcp_server, "_ANALYSIS_ROOT", self.analysis_root):
            result = mcp_server.status(self.analysis_id)

        self.assertEqual(
            result,
            {
                "ok": True,
                "analysisId": self.analysis_id,
                "status": "COMPLETED",
                "tests": [
                    {"testCaseId": "test-done", "status": "COMPLETED"},
                    {"testCaseId": "test-partial", "status": "INSUFFICIENT_DATA"},
                ],
                "resumeAllowed": False,
                "resumeCommand": None,
            },
        )

    def test_status_reports_resume_availability_for_unfinished_analysis(self) -> None:
        self._write_context(
            status="WAITING_FOR_DATA",
            tests=[{"testCaseId": "test-a", "analysisStatus": "IN_PROGRESS"}],
            resume_allowed=True,
        )
        with patch.object(mcp_server, "_ANALYSIS_ROOT", self.analysis_root):
            result = mcp_server.status(self.analysis_id)

        self.assertEqual(result["status"], "WAITING_FOR_DATA")
        self.assertEqual(
            result["tests"],
            [{"testCaseId": "test-a", "status": "IN_PROGRESS"}],
        )
        self.assertTrue(result["resumeAllowed"])
        self.assertEqual(
            result["resumeCommand"],
            f"/tera-resume --analysis {self.analysis_id}",
        )

    def test_status_returns_not_found_when_context_does_not_exist(self) -> None:
        with patch.object(mcp_server, "_ANALYSIS_ROOT", self.analysis_root):
            result = mcp_server.status(self.analysis_id)

        self.assertEqual(
            result,
            {
                "ok": False,
                "error": {
                    "code": "ANALYSIS_NOT_FOUND",
                    "message": f"Context analysis with id:{self.analysis_id} not found.",
                },
            },
        )

    def test_status_rejects_context_with_a_different_analysis_id(self) -> None:
        self._write_context(context_analysis_id="different-analysis")
        with patch.object(mcp_server, "_ANALYSIS_ROOT", self.analysis_root):
            result = mcp_server.status(self.analysis_id)

        self.assertEqual(result["error"]["code"], "ANALYSIS_CONTEXT_INVALID")

    def test_status_rejects_invalid_analysis_id_before_search(self) -> None:
        with patch.object(mcp_server, "_ANALYSIS_ROOT", self.analysis_root):
            result = mcp_server.status("../analysis-123")

        self.assertEqual(result["error"]["code"], "INVALID_ANALYSIS_ID")

    def test_cancel_returns_context_not_found_message(self) -> None:
        with patch.object(mcp_server, "_ANALYSIS_ROOT", self.analysis_root):
            result = mcp_server.cancel(self.analysis_id)

        self.assertEqual(
            result["error"]["message"],
            f"Context analysis with id:{self.analysis_id} not found.",
        )

    def test_cancel_refuses_non_running_analysis_and_preserves_status(self) -> None:
        self._write_context(status="COMPLETED")
        with patch.object(mcp_server, "_ANALYSIS_ROOT", self.analysis_root):
            result = mcp_server.cancel(self.analysis_id)

        self.assertEqual(result["status"], "COMPLETED")
        self.assertFalse(result["cancelled"])
        self.assertEqual(result["message"], "Analysis cannot be cancelled in status COMPLETED.")

    def test_cancel_refuses_in_progress_context_not_running_in_this_process(self) -> None:
        self._write_context(status="IN_PROGRESS")
        with patch.object(mcp_server, "_ANALYSIS_ROOT", self.analysis_root):
            result = mcp_server.cancel(self.analysis_id)

        self.assertEqual(result["error"]["code"], "ANALYSIS_NOT_RUNNING")

    def test_cancel_signals_active_workflow_and_returns_final_resume_state(self) -> None:
        self._write_context(status="IN_PROGRESS", resume_allowed=False)
        completed = threading.Event()
        cancel_event = threading.Event()
        active = mcp_server._ActiveWorkflow(cancel_event, completed, threading.RLock())
        active_id = self.analysis_id
        context_path = self.analysis_root / "2026-01-15" / active_id / "analysis-context.json"

        def finish_cancellation() -> None:
            assert cancel_event.wait(timeout=1)
            state = json.loads(context_path.read_text(encoding="utf-8"))
            state["status"] = "CANCELLED"
            state["resume"]["allowed"] = True
            state["resume"].update(
                {
                    "resumeFromTestCaseId": "test-a",
                    "resumeFromStepId": "step-validate",
                }
            )
            context_path.write_text(json.dumps(state), encoding="utf-8")
            completed.set()

        worker = threading.Thread(target=finish_cancellation)
        worker.start()
        with (
            patch.object(mcp_server, "_ANALYSIS_ROOT", self.analysis_root),
            patch.dict(mcp_server._ACTIVE_WORKFLOWS, {active_id: active}),
        ):
            result = mcp_server.cancel(active_id)
        worker.join(timeout=1)

        self.assertTrue(result["cancelled"])
        self.assertEqual(result["status"], "CANCELLED")
        self.assertTrue(result["resumeAllowed"])
        self.assertEqual(result["resumeCommand"], f"/tera-resume --analysis {active_id}")


class MCPStartTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.addCleanup(mcp_server._ACTIVE_WORKFLOWS.clear)

    async def test_start_returns_after_context_creation_while_workflow_continues(self) -> None:
        class FakeContext:
            def __init__(self) -> None:
                self.messages: list[str] = []

            async def report_progress(
                self,
                progress: float,
                total: float | None = None,
                message: str | None = None,
            ) -> None:
                del progress, total
                if message is not None:
                    self.messages.append(message)

        class FakeRunner:
            def __init__(self, *, event_reporter: object, **kwargs: object) -> None:
                del event_reporter
                self.on_context_created = kwargs["on_context_created"]

            def start(self, summary_source: str) -> dict[str, str]:
                if summary_source != "summary.json":
                    raise AssertionError("Unexpected summary source")
                self.on_context_created("analysis-123", Path("analysis"))
                context_created.set()
                if not continue_workflow.wait(timeout=2):
                    raise AssertionError("Background workflow was not released")
                workflow_finished.set()
                return {"analysisId": "analysis-123", "status": "COMPLETED"}

        context_created = threading.Event()
        continue_workflow = threading.Event()
        workflow_finished = threading.Event()
        context = FakeContext()

        def lookup_status(analysis_id: str) -> dict[str, str | bool]:
            if analysis_id != "analysis-123":
                raise AssertionError("Unexpected analysis ID")
            return {"ok": True, "analysisId": analysis_id, "status": "IN_PROGRESS"}

        with (
            patch.object(mcp_server, "WorkflowRunner", FakeRunner),
            patch.object(mcp_server, "ConsoleReporter"),
            patch.object(mcp_server, "_analysis_status_response", lookup_status),
        ):
            result = await mcp_server.start("summary.json", context)  # type: ignore[arg-type]

        self.assertTrue(context_created.is_set())
        self.assertFalse(workflow_finished.is_set())
        self.assertEqual(
            result,
            {"ok": True, "analysisId": "analysis-123", "status": "IN_PROGRESS"},
        )
        self.assertEqual(context.messages, [])

        active = mcp_server._ACTIVE_WORKFLOWS["analysis-123"]
        continue_workflow.set()
        await asyncio.to_thread(active.completed.wait, 2)
        self.assertTrue(workflow_finished.is_set())

    async def test_resume_returns_after_checkpoint_while_workflow_continues(self) -> None:
        class FakeContext:
            messages: ClassVar[list[str]] = []

            async def report_progress(
                self,
                progress: float,
                total: float | None = None,
                message: str | None = None,
            ) -> None:
                del progress, total
                if message is not None:
                    self.messages.append(message)

        class FakeRunner:
            def __init__(self, *, event_reporter: object, **kwargs: object) -> None:
                del event_reporter
                self.on_resume_started = kwargs["on_resume_started"]

            def resume(self, analysis_id: str, **kwargs: str) -> dict[str, str]:
                del kwargs
                if analysis_id != "analysis-123":
                    raise AssertionError("Unexpected analysis ID")
                self.on_resume_started(analysis_id, "step-validate-test-case")
                resume_started.set()
                if not continue_workflow.wait(timeout=2):
                    raise AssertionError("Background resume was not released")
                workflow_finished.set()
                return {"analysisId": analysis_id, "status": "COMPLETED"}

        resume_started = threading.Event()
        continue_workflow = threading.Event()
        workflow_finished = threading.Event()
        context = FakeContext()

        status_reads = 0

        def lookup_status(analysis_id: str) -> dict[str, str | bool]:
            nonlocal status_reads
            if analysis_id != "analysis-123":
                raise AssertionError("Unexpected analysis ID")
            status_reads += 1
            status = "CANCELLED" if status_reads == 1 else "IN_PROGRESS"
            return {"ok": True, "analysisId": analysis_id, "status": status}

        scheduler = Mock()
        with (
            patch.object(mcp_server, "WorkflowRunner", FakeRunner),
            patch.object(mcp_server, "_analysis_status_response", lookup_status),
            patch.object(mcp_server, "get_process_test_scheduler", return_value=scheduler),
        ):
            result = await mcp_server.resume("analysis-123", context)  # type: ignore[arg-type]

        self.assertEqual(
            result,
            {
                "ok": True,
                "analysisId": "analysis-123",
                "status": "IN_PROGRESS",
                "resumed": True,
                "resumeFromStepId": "step-validate-test-case",
            },
        )
        self.assertTrue(resume_started.is_set())
        self.assertFalse(workflow_finished.is_set())
        scheduler.note_new_analysis.assert_called_once_with()

    async def test_addressed_resume_passes_selected_test_and_each_input_locator(self) -> None:
        class FakeContext:
            async def report_progress(
                self,
                progress: float,
                total: float | None = None,
                message: str | None = None,
            ) -> None:
                del progress, total, message

        captured: dict[str, str] = {}
        provided_sources = {
            "test_run_source": "C:/fixtures/test-run.json",
            "test_case_source": "https://git.example/case.ts",
            "test_description_source": "https://git.example/case.md",
        }

        class FakeRunner:
            def __init__(self, *, event_reporter: object, **kwargs: object) -> None:
                del event_reporter
                self.on_resume_started = kwargs["on_resume_started"]

            def resume(self, analysis_id: str, **kwargs: str) -> dict[str, str]:
                captured.update(kwargs)
                self.on_resume_started(analysis_id, "step-description", kwargs.get("test_case_id"))
                resume_started.set()
                if not continue_workflow.wait(timeout=2):
                    raise AssertionError("Background resume was not released")
                return {"analysisId": analysis_id, "status": "COMPLETED"}

        resume_started = threading.Event()
        continue_workflow = threading.Event()

        status_reads = 0

        def lookup_status(analysis_id: str) -> dict[str, str | bool]:
            nonlocal status_reads
            status_reads += 1
            status = "CANCELLED" if status_reads == 1 else "IN_PROGRESS"
            return {"ok": True, "analysisId": analysis_id, "status": status}

        with (
            patch.object(mcp_server, "WorkflowRunner", FakeRunner),
            patch.object(mcp_server, "_analysis_status_response", lookup_status),
        ):
            result = await mcp_server.resume(
                "analysis-123",
                FakeContext(),  # type: ignore[arg-type]
                test_case_id="case-2",
                **provided_sources,
            )

        self.assertEqual(
            captured,
            {
                "test_case_id": "case-2",
                **provided_sources,
            },
        )
        self.assertEqual(result["testCaseId"], "case-2")
        active = mcp_server._ACTIVE_WORKFLOWS["analysis-123"]
        continue_workflow.set()
        await asyncio.to_thread(active.completed.wait, 2)

    async def test_resume_refuses_in_progress_and_returns_current_status(self) -> None:
        current_status = {
            "ok": True,
            "analysisId": "analysis-123",
            "status": "IN_PROGRESS",
            "tests": [
                {"testCaseId": "test-done", "status": "COMPLETED"},
                {"testCaseId": "test-active", "status": "IN_PROGRESS"},
            ],
            "resumeAllowed": False,
            "resumeCommand": None,
        }

        class FakeContext:
            async def report_progress(
                self,
                progress: float,
                total: float | None = None,
                message: str | None = None,
            ) -> None:
                del progress, total, message

        with (
            patch.object(mcp_server, "_analysis_status_response", return_value=current_status),
            patch.object(mcp_server, "get_process_test_scheduler") as scheduler_factory,
            patch.object(mcp_server, "WorkflowRunner") as workflow_runner,
        ):
            result = await mcp_server.resume("analysis-123", FakeContext())  # type: ignore[arg-type]

        self.assertEqual(
            result,
            {
                **current_status,
                "resumed": False,
                "message": "Analysis cannot be resumed while its status is IN_PROGRESS.",
            },
        )
        scheduler_factory.return_value.note_new_analysis.assert_not_called()
        workflow_runner.assert_not_called()

    async def test_resume_requires_case_id_for_provided_input(self) -> None:
        class FakeContext:
            async def report_progress(
                self,
                progress: float,
                total: float | None = None,
                message: str | None = None,
            ) -> None:
                del progress, total, message

        with patch.object(mcp_server, "WorkflowRunner") as workflow_runner:
            result = await mcp_server.resume(
                "analysis-123",
                FakeContext(),  # type: ignore[arg-type]
                test_run_source="C:/fixtures/run.json",
            )

        self.assertEqual(result["error"]["code"], "INVALID_RESUME_INPUT")
        workflow_runner.assert_not_called()

    async def test_resume_refuses_when_another_resume_is_being_validated(self) -> None:
        active = mcp_server._ActiveWorkflow(threading.Event(), threading.Event(), threading.RLock())
        current_status = {
            "ok": True,
            "analysisId": "analysis-123",
            "status": "CANCELLED",
            "tests": [],
            "resumeAllowed": True,
            "resumeCommand": "/tera-resume --analysis analysis-123",
        }

        class FakeContext:
            async def report_progress(
                self,
                progress: float,
                total: float | None = None,
                message: str | None = None,
            ) -> None:
                del progress, total, message

        with (
            patch.dict(mcp_server._ACTIVE_WORKFLOWS, {"analysis-123": active}),
            patch.object(mcp_server, "_analysis_status_response", return_value=current_status),
            patch.object(mcp_server, "WorkflowRunner") as workflow_runner,
        ):
            result = await mcp_server.resume("analysis-123", FakeContext())  # type: ignore[arg-type]

        self.assertEqual(result["status"], "CANCELLED")
        self.assertEqual(result["tests"], [])
        self.assertFalse(result["resumed"])
        workflow_runner.assert_not_called()

    async def test_resume_returns_checkpoint_validation_error(self) -> None:
        class FakeContext:
            async def report_progress(
                self,
                progress: float,
                total: float | None = None,
                message: str | None = None,
            ) -> None:
                del progress, total, message

        class FakeRunner:
            def __init__(self, *, event_reporter: object, **kwargs: object) -> None:
                del event_reporter, kwargs

            def resume(self, analysis_id: str, **kwargs: str) -> dict[str, str]:
                del analysis_id, kwargs
                raise mcp_server.WorkflowError("saved checkpoint is invalid")

        with (
            patch.object(mcp_server, "WorkflowRunner", FakeRunner),
            patch.object(
                mcp_server,
                "_analysis_status_response",
                return_value={
                    "ok": True,
                    "analysisId": "analysis-123",
                    "status": "CANCELLED",
                    "tests": [],
                    "resumeAllowed": True,
                    "resumeCommand": "/tera-resume --analysis analysis-123",
                },
            ),
        ):
            result = await mcp_server.resume("analysis-123", FakeContext())  # type: ignore[arg-type]

        self.assertEqual(
            result,
            {
                "ok": False,
                "error": {
                    "code": "WORKFLOW_FAILED",
                    "message": "saved checkpoint is invalid",
                },
            },
        )

    async def test_start_returns_preparation_error_before_context_is_created(self) -> None:
        class FakeContext:
            async def report_progress(
                self,
                progress: float,
                total: float | None = None,
                message: str | None = None,
            ) -> None:
                del progress, total, message
                raise RuntimeError("progress unavailable")

        class FakeRunner:
            def __init__(self, *, event_reporter: object, **kwargs: object) -> None:
                del event_reporter, kwargs

            def start(self, summary_source: str) -> dict[str, str]:
                del summary_source
                raise mcp_server.WorkflowError("summary unavailable")

        with (
            patch.object(mcp_server, "WorkflowRunner", FakeRunner),
            patch.object(mcp_server, "ConsoleReporter"),
        ):
            result = await mcp_server.start("summary.json", FakeContext())  # type: ignore[arg-type]

        self.assertEqual(
            result,
            {
                "ok": False,
                "error": {
                    "code": "WORKFLOW_FAILED",
                    "message": "summary unavailable",
                },
            },
        )

    def test_open_code_session_id_is_read_from_request_metadata(self) -> None:
        class FakeContext:
            class RequestContext:
                meta: ClassVar[dict[str, str]] = {"ai.opencode/sessionID": "ses-example"}

            request_context = RequestContext()

        self.assertEqual(
            mcp_server._open_code_session_id(FakeContext()),  # type: ignore[arg-type]
            "ses-example",
        )

    def test_open_code_session_id_may_be_missing(self) -> None:
        class FakeContext:
            class RequestContext:
                meta = None

            request_context = RequestContext()

        self.assertIsNone(
            mcp_server._open_code_session_id(FakeContext())  # type: ignore[arg-type]
        )
