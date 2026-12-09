from __future__ import annotations

import json
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from typing import Any, Mapping

from src.core.workflow import (
    InputFile,
    StubTestInputResolver,
    WorkflowError,
    WorkflowRunner,
)
from src.core.workflow_events import WorkflowEvent, WorkflowEventType


def _evidence(ref: str, evidence_id: str) -> dict[str, Any]:
    return {
        "evidenceId": evidence_id,
        "sourceRef": ref,
        "location": "file",
    }


class FakeResolver:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def resolve(
        self,
        test: Mapping[str, Any],
        summary: Mapping[str, Any],
    ) -> Mapping[str, InputFile | None]:
        del summary
        key = str(test["test_name"])
        return {
            "testRunReport": InputFile(
                f"reports/{key}.json",
                json.dumps({"name": key, "status": test["status"]}).encode(),
            ),
            "testCase": InputFile(
                f"tests/{key}.py",
                f"def test_{key}(): pass\n".encode(),
            ),
            "testCaseDependencies": [
                InputFile(
                    f"helpers/{key}.py",
                    f"# helper for {key}\n".encode(),
                )
            ],
            "testDescription": InputFile(
                f"descriptions/{key}.md",
                f"# {key}\nMust pass.\n".encode(),
            ),
        }

    def resolve_test_run(
        self,
        test: Mapping[str, Any],
        summary: Mapping[str, Any],
    ) -> InputFile:
        del summary
        self.calls.append("TEST_RUN")
        key = str(test["test_name"])
        return InputFile(
            f"reports/{key}.json",
            json.dumps({"name": key, "status": test["status"]}).encode(),
        )

    def resolve_test_case(
        self,
        test_run: InputFile | None,
        test: Mapping[str, Any],
        summary: Mapping[str, Any],
    ) -> InputFile:
        del summary
        self.calls.append("TEST_CASE")
        assert test_run is not None
        key = str(test["test_name"])
        assert json.loads(test_run.content)["name"] == key
        return InputFile(f"tests/{key}.py", f"def test_{key}(): pass\n".encode())

    def resolve_test_case_dependencies(
        self, test_case: InputFile | None
    ) -> list[InputFile]:
        self.calls.append("TEST_CASE_DEPENDENCIES")
        assert test_case is not None
        key = Path(test_case.source_locator).stem
        return [InputFile(f"helpers/{key}.py", f"# helper for {key}\n".encode())]

    def resolve_test_description(
        self,
        test_case: InputFile | None,
        test: Mapping[str, Any],
        summary: Mapping[str, Any],
    ) -> InputFile:
        del summary
        self.calls.append("DESCRIPTION")
        assert test_case is not None
        key = str(test["test_name"])
        assert test_case.content == f"def test_{key}(): pass\n".encode()
        return InputFile(f"descriptions/{key}.md", f"# {key}\nMust pass.\n".encode())


class TwoInputResolver:
    def resolve(
        self,
        test: Mapping[str, Any],
        summary: Mapping[str, Any],
    ) -> Mapping[str, InputFile | None]:
        del summary
        name = str(test["test_name"])
        report = {
            "name": name,
            "labels": [{"name": "suite", "value": "CreateRca.spec.ts"}],
        }
        return {
            "testRunReport": InputFile(
                "https://results.example.test/allure-results/run-result.json",
                json.dumps(report).encode(),
            ),
            "testCase": InputFile(
                "https://git.example.test/project/TestScenario/CreateRca.spec.ts",
                b"test source",
            ),
            "testCaseDependencies": [
                InputFile(
                    "https://git.example.test/project/SharedRuntime/TagHelper.ts",
                    b"export const TagHelper = {};",
                )
            ],
            "testDescription": None,
        }

    def resolve_test_run(
        self,
        test: Mapping[str, Any],
        summary: Mapping[str, Any],
    ) -> InputFile:
        del summary
        name = str(test["test_name"])
        report = {
            "name": name,
            "labels": [{"name": "suite", "value": "CreateRca.spec.ts"}],
        }
        return InputFile(
            "https://results.example.test/allure-results/run-result.json",
            json.dumps(report).encode(),
        )

    def resolve_test_case(
        self,
        test_run: InputFile | None,
        test: Mapping[str, Any],
        summary: Mapping[str, Any],
    ) -> InputFile:
        del summary
        assert test_run is not None
        assert json.loads(test_run.content)["name"] == test["test_name"]
        return InputFile(
            "https://git.example.test/project/TestScenario/CreateRca.spec.ts",
            b"test source",
        )

    def resolve_test_case_dependencies(
        self, test_case: InputFile | None
    ) -> list[InputFile]:
        assert test_case is not None
        return [
            InputFile(
                "https://git.example.test/project/SharedRuntime/TagHelper.ts",
                b"export const TagHelper = {};",
            )
        ]

    def resolve_test_description(
        self,
        test_case: InputFile | None,
        test: Mapping[str, Any],
        summary: Mapping[str, Any],
    ) -> None:
        del test_case, test, summary
        return None


class FakeLLM:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.text_calls: list[tuple[str, dict[str, Any]]] = []

    def send(
        self,
        prompt: str,
        context: Mapping[str, Any] | str,
        *,
        step_type: str | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> str:
        del prompt
        assert response_format is not None
        assert response_format["type"] == "json_schema"
        assert isinstance(context, Mapping)
        self.calls.append((str(step_type), dict(context)))
        stage = step_type
        if stage == "VALIDATE_TEST_CASE":
            response = {
                "stepType": stage,
                "output": {"matrix": []},
                "evidenceRefs": [],
                "missingInformation": [],
            }
        elif stage == "ANALYZE_EXECUTION":
            response = {
                "stepType": stage,
                "output": {
                    "analysis": {
                        "executionSummary": "The test execution is captured in the report.",
                        "firstSignificantDeviation": None,
                    }
                },
                "evidenceRefs": [],
                "missingInformation": [],
            }
        elif stage == "CLASSIFY_FAILURE":
            response = {
                "stepType": stage,
                "output": {
                    "diagnosis": {
                        "failureCategory": "UNKNOWN",
                        "rootCause": None,
                        "confirmedCauses": [],
                        "evidenceRefs": [],
                        "alternativeHypotheses": [],
                    }
                },
                "evidenceRefs": [],
                "missingInformation": [],
            }
        elif stage == "PUBLISH":
            results = []
            for item in context["committedResults"]:
                results.append(
                    {
                        "testCaseId": item["testCaseId"],
                        "testCasePath": item["testCasePath"],
                        "analysisStatus": "COMPLETED",
                        "validation": item["validation"],
                        "diagnosis": item["diagnosis"],
                        "flakyAssessment": {
                            "status": "NOT_ASSESSED",
                            "evidenceRefs": [],
                        },
                        "recommendations": [],
                        "missingInformation": item["missingInformation"],
                        "nextAction": None,
                        "runs": item["runs"],
                    }
                )
            result = {
                "schemaVersion": "1.0",
                "analysisId": context["analysisId"],
                "testRunExecutionId": context["testRunExecutionId"],
                "analysisStatus": "COMPLETED",
                "tasks": [],
                "nextAction": None,
                "missingInformation": [],
                "testResults": results,
            }
            response = {
                "stepType": stage,
                "output": {"analysisResult": result},
                "evidenceRefs": [],
                "missingInformation": [],
            }
        else:
            raise AssertionError(f"Unexpected stage: {stage}")
        return json.dumps(response)

    def send_text(self, prompt: str, context: Mapping[str, Any] | str) -> str:
        assert isinstance(context, Mapping)
        self.text_calls.append((prompt, dict(context)))
        return (
            "# Отчёт TERA\n\n"
            "Статус: COMPLETED\n\n"
            "| Тест | Статус | Проверка | Категория | Причина |\n"
            "|---|---|---|---|---|\n"
            "| TC-A | COMPLETED | NOT_PERFORMED | UNKNOWN | — |\n"
        )


class FailingReportLLM(FakeLLM):
    def __init__(self, failures: int = 2) -> None:
        super().__init__()
        self.failures = failures

    def send_text(self, prompt: str, context: Mapping[str, Any] | str) -> str:
        if self.failures:
            self.failures -= 1
            raise ValueError("report model unavailable")
        return super().send_text(prompt, context)


class WorkflowRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.root = Path(self.temporary_directory.name)
        self.summary = self.root / "email-notification-results-generated.json"
        self.summary_data = {
            "execution_info": {
                "testRunExecutionId": "execution-test-001",
                "timestamp": "2026-12-04 10:11:12 UTC",
            },
            "test_details": [
                {"status": "FAILED", "test_name": "TC-A"},
                {"status": "PASSED", "test_name": "TC-P"},
                {"status": "PARTIAL", "test_name": "TC-B"},
                {"status": "STOPPED", "test_name": "TC-C"},
            ],
        }
        self.summary.write_text(json.dumps(self.summary_data), encoding="utf-8")

    def _runner(self, resolver: Any, llm: FakeLLM) -> WorkflowRunner:
        return WorkflowRunner(
            analysis_root=self.root / "analysis",
            project_root=Path(__file__).resolve().parents[1],
            input_resolver=resolver,
            llm_client=llm,
        )

    def test_progress_events_are_emitted_after_commits_without_state_fields(self) -> None:
        events: list[WorkflowEvent] = []
        runner = WorkflowRunner(
            analysis_root=self.root / "analysis",
            project_root=Path(__file__).resolve().parents[1],
            input_resolver=FakeResolver(),
            llm_client=FakeLLM(),
            event_reporter=events.append,
        )

        result = runner.start(str(self.summary))

        self.assertEqual(result["status"], "COMPLETED")
        event_types = [event.event_type for event in events]
        self.assertEqual(event_types[0], WorkflowEventType.ANALYSIS_STARTED)
        self.assertIn(WorkflowEventType.LLM_REQUEST_STARTED, event_types)
        self.assertEqual(event_types[-1], WorkflowEventType.ANALYSIS_COMPLETED)
        analysis_directory = Path(result["analysisDirectory"])
        state = json.loads(
            (analysis_directory / "analysis-context.json").read_text(encoding="utf-8")
        )
        self.assertFalse(any("event" in key.lower() for key in state))

        completed_event = next(
            event
            for event in events
            if event.event_type is WorkflowEventType.PHASE_COMPLETED
            and event.phase == "VALIDATE_TEST_CASE"
        )
        test_state = state["tests"][0]
        validate_step = next(
            step
            for step in test_state["workflow"]["steps"]
            if step["stepType"] == "VALIDATE_TEST_CASE"
        )
        self.assertTrue((analysis_directory / validate_step["resultRef"]).is_file())
        self.assertEqual(completed_event.result_summary, "Результат: NOT_PERFORMED")

    def test_reporter_failure_does_not_interrupt_analysis(self) -> None:
        class FailingReporter:
            def report(self, event: WorkflowEvent) -> None:
                del event
                raise RuntimeError("display unavailable")

        runner = WorkflowRunner(
            analysis_root=self.root / "analysis",
            project_root=Path(__file__).resolve().parents[1],
            input_resolver=FakeResolver(),
            llm_client=FakeLLM(),
            event_reporter=FailingReporter(),
        )

        self.assertEqual(runner.start(str(self.summary))["status"], "COMPLETED")

    def test_waiting_for_data_emits_event_after_checkpoint_is_saved(self) -> None:
        events: list[WorkflowEvent] = []
        runner = WorkflowRunner(
            analysis_root=self.root / "analysis",
            project_root=Path(__file__).resolve().parents[1],
            input_resolver=StubTestInputResolver(),
            llm_client=FakeLLM(),
            event_reporter=events.append,
        )

        result = runner.start(str(self.summary))

        self.assertEqual(result["status"], "WAITING_FOR_DATA")
        waiting_event = next(
            event
            for event in events
            if event.event_type is WorkflowEventType.ANALYSIS_WAITING_FOR_DATA
        )
        state = json.loads(
            (Path(result["analysisDirectory"]) / "analysis-context.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(state["status"], "WAITING_FOR_DATA")
        self.assertEqual(waiting_event.phase, "TEST_RUN")

    def test_phase_failure_emits_failure_event_after_state_is_recorded(self) -> None:
        class FailingLLM:
            def send(self, *args: Any, **kwargs: Any) -> str:
                del args, kwargs
                raise ValueError("sensitive model payload")

        events: list[WorkflowEvent] = []
        runner = WorkflowRunner(
            analysis_root=self.root / "analysis",
            project_root=Path(__file__).resolve().parents[1],
            input_resolver=FakeResolver(),
            llm_client=FailingLLM(),  # type: ignore[arg-type]
            event_reporter=events.append,
        )

        with self.assertRaises(WorkflowError):
            runner.start(str(self.summary))

        failure_event = next(
            event
            for event in events
            if event.event_type is WorkflowEventType.PHASE_FAILED
        )
        date_directory = next((self.root / "analysis").iterdir())
        analysis_directory = next(date_directory.iterdir())
        state = json.loads(
            (analysis_directory / "analysis-context.json").read_text(encoding="utf-8")
        )
        self.assertEqual(state["status"], "FAILED")
        self.assertTrue(state["resume"]["allowed"])
        self.assertEqual(failure_event.phase, "VALIDATE_TEST_CASE")
        self.assertNotIn("sensitive model payload", failure_event.message)
        self.assertNotIn("sensitive model payload", failure_event.error or "")

    def test_resume_retries_first_uncommitted_step_without_repeating_committed_work(self) -> None:
        class FailFirstAnalysisLLM(FakeLLM):
            def __init__(self) -> None:
                super().__init__()
                self.failed = False

            def send(self, *args: Any, **kwargs: Any) -> str:
                if kwargs.get("step_type") == "ANALYZE_EXECUTION" and not self.failed:
                    self.failed = True
                    raise ValueError("temporary LLM failure")
                return super().send(*args, **kwargs)

        llm = FailFirstAnalysisLLM()
        runner = self._runner(FakeResolver(), llm)
        with self.assertRaises(WorkflowError):
            runner.start(str(self.summary))
        state_path = (
            next(next((self.root / "analysis").iterdir()).iterdir())
            / "analysis-context.json"
        )
        state = json.loads(state_path.read_text(encoding="utf-8"))
        analysis_id = state["identity"]["analysisId"]
        self.assertEqual(
            state["resume"]["resumeFromStepId"],
            "step-0001-analyze_execution",
        )

        result = runner.resume(analysis_id)

        self.assertEqual(result["status"], "COMPLETED")
        self.assertTrue(result["resumed"])
        self.assertEqual(result["resumeFromStepId"], "step-0001-analyze_execution")
        self.assertEqual(
            [stage for stage, _ in llm.calls],
            [
                "VALIDATE_TEST_CASE",
                "ANALYZE_EXECUTION",
                "CLASSIFY_FAILURE",
                "VALIDATE_TEST_CASE",
                "ANALYZE_EXECUTION",
                "CLASSIFY_FAILURE",
                "VALIDATE_TEST_CASE",
                "ANALYZE_EXECUTION",
                "CLASSIFY_FAILURE",
                "PUBLISH",
            ],
        )

    def test_resume_reuses_input_wait_checkpoint_with_available_resolver(self) -> None:
        analysis_root = self.root / "analysis"
        waiting_runner = WorkflowRunner(
            analysis_root=analysis_root,
            project_root=Path(__file__).resolve().parents[1],
            input_resolver=StubTestInputResolver(),
            llm_client=FakeLLM(),
        )
        waiting_result = waiting_runner.start(str(self.summary))
        self.assertEqual(waiting_result["status"], "WAITING_FOR_DATA")

        llm = FakeLLM()
        resume_runner = WorkflowRunner(
            analysis_root=analysis_root,
            project_root=Path(__file__).resolve().parents[1],
            input_resolver=FakeResolver(),
            llm_client=llm,
        )
        result = resume_runner.resume(waiting_result["analysisId"])

        self.assertEqual(result["status"], "COMPLETED")
        self.assertTrue(result["resumed"])
        self.assertEqual([stage for stage, _ in llm.calls].count("PUBLISH"), 1)

    def test_resume_uses_checkpoint_even_when_lifecycle_status_is_cancelled(self) -> None:
        analysis_root = self.root / "analysis"
        runner = WorkflowRunner(
            analysis_root=analysis_root,
            project_root=Path(__file__).resolve().parents[1],
            input_resolver=StubTestInputResolver(),
            llm_client=FakeLLM(),
        )
        waiting_result = runner.start(str(self.summary))
        context_path = Path(waiting_result["analysisDirectory"]) / "analysis-context.json"
        state = json.loads(context_path.read_text(encoding="utf-8"))
        state["status"] = "CANCELLED"
        context_path.write_text(json.dumps(state), encoding="utf-8")

        resume_runner = WorkflowRunner(
            analysis_root=analysis_root,
            project_root=Path(__file__).resolve().parents[1],
            input_resolver=FakeResolver(),
            llm_client=FakeLLM(),
        )
        result = resume_runner.resume(waiting_result["analysisId"])

        self.assertEqual(result["status"], "COMPLETED")
        self.assertTrue(result["resumed"])

    def test_cancel_after_llm_response_does_not_commit_active_step_and_can_resume(self) -> None:
        cancel_event = threading.Event()

        class CancelAfterFirstResponseLLM(FakeLLM):
            cancelled = False

            def send(self, *args: Any, **kwargs: Any) -> str:
                response = super().send(*args, **kwargs)
                if not self.cancelled:
                    self.cancelled = True
                    cancel_event.set()
                return response

        llm = CancelAfterFirstResponseLLM()
        runner = WorkflowRunner(
            analysis_root=self.root / "analysis",
            project_root=Path(__file__).resolve().parents[1],
            input_resolver=FakeResolver(),
            llm_client=llm,
            cancel_event=cancel_event,
        )

        result = runner.start(str(self.summary))

        self.assertEqual(result["status"], "CANCELLED")
        self.assertTrue(result["resumeAllowed"])
        self.assertEqual(result["resumeFromStepId"], "step-0001-validate_test_case")
        context_path = Path(result["analysisDirectory"]) / "analysis-context.json"
        state = json.loads(context_path.read_text(encoding="utf-8"))
        first_step = state["tests"][0]["workflow"]["steps"][3]
        self.assertFalse(first_step["stepCommitted"])
        self.assertEqual(first_step["stepStatus"], "IN_PROGRESS")
        self.assertEqual(state["checkpoint"]["lastCompletedStepId"], "step-0001-description")
        self.assertEqual([stage for stage, _ in llm.calls], ["VALIDATE_TEST_CASE"])

        resume_runner = WorkflowRunner(
            analysis_root=self.root / "analysis",
            project_root=Path(__file__).resolve().parents[1],
            input_resolver=FakeResolver(),
            llm_client=llm,
        )
        resumed = resume_runner.resume(result["analysisId"])

        self.assertEqual(resumed["status"], "COMPLETED")
        self.assertEqual([stage for stage, _ in llm.calls].count("VALIDATE_TEST_CASE"), 4)

    def test_resume_rejects_modified_saved_snapshot(self) -> None:
        llm = FakeLLM()
        runner = self._runner(StubTestInputResolver(), llm)
        result = runner.start(str(self.summary))
        analysis_directory = Path(result["analysisDirectory"])
        state = json.loads(
            (analysis_directory / "analysis-context.json").read_text(encoding="utf-8")
        )
        summary_ref = state["inputs"]["summaryTestRunReport"]["ref"]
        (analysis_directory / summary_ref).write_text("{}", encoding="utf-8")

        with self.assertRaisesRegex(WorkflowError, "hash mismatch"):
            runner.resume(result["analysisId"])

    def test_queue_filters_statuses_and_preserves_source_order(self) -> None:
        llm = FakeLLM()
        resolver = FakeResolver()
        result = self._runner(resolver, llm).start(str(self.summary))

        self.assertEqual(result["status"], "COMPLETED")
        self.assertEqual(
            [item["testCaseId"] for item in result["analysisResult"]["testResults"]],
            ["TC-A", "TC-B", "TC-C"],
        )
        self.assertEqual(
            [stage for stage, _ in llm.calls],
            [
                "VALIDATE_TEST_CASE",
                "ANALYZE_EXECUTION",
                "CLASSIFY_FAILURE",
                "VALIDATE_TEST_CASE",
                "ANALYZE_EXECUTION",
                "CLASSIFY_FAILURE",
                "VALIDATE_TEST_CASE",
                "ANALYZE_EXECUTION",
                "CLASSIFY_FAILURE",
                "PUBLISH",
            ],
        )
        self.assertIn("validationResult", llm.calls[1][1])
        self.assertEqual(
            llm.calls[1][1]["validationResult"],
            {"matrix": []},
        )
        self.assertIn("executionAnalysis", llm.calls[2][1])
        self.assertEqual(
            llm.calls[2][1]["executionAnalysis"]["analysis"]["executionSummary"],
            "The test execution is captured in the report.",
        )
        self.assertEqual(len(llm.calls[-1][1]["committedResults"]), 3)
        self.assertEqual(
            resolver.calls,
            [
                phase
                for _ in range(3)
                for phase in (
                    "TEST_RUN",
                    "TEST_CASE",
                    "TEST_CASE_DEPENDENCIES",
                    "DESCRIPTION",
                )
            ],
        )
        self.assertEqual(
            llm.calls[0][1]["inputs"]["testCaseDependencies"][0]["content"],
            "# helper for TC-A\n",
        )

    def test_state_result_and_phase_files_are_persisted(self) -> None:
        llm = FakeLLM()
        result = self._runner(FakeResolver(), llm).start(str(self.summary))
        analysis_directory = Path(result["analysisDirectory"])

        state = json.loads(
            (analysis_directory / "analysis-context.json").read_text(encoding="utf-8")
        )
        manifest = json.loads(
            (analysis_directory / "inputs" / "manifest.json").read_text(
                encoding="utf-8"
            )
        )
        saved_result = json.loads(
            (analysis_directory / "analysis_result.json").read_text(encoding="utf-8")
        )

        self.assertEqual(state["queue"]["order"], ["TC-A", "TC-B", "TC-C"])
        self.assertEqual(state["status"], "COMPLETED")
        test_steps = state["tests"][0]["workflow"]["steps"]
        self.assertEqual(
            [step["stepType"] for step in test_steps],
            [
                "TEST_RUN",
                "TEST_CASE",
                "DESCRIPTION",
                "VALIDATE_TEST_CASE",
                "ANALYZE_EXECUTION",
                "CLASSIFY_FAILURE",
            ],
        )
        self.assertTrue(all(step["stepStatus"] == "COMPLETED" for step in test_steps))
        self.assertEqual(test_steps[1]["dependencies"], [test_steps[0]["stepId"]])
        self.assertEqual(test_steps[2]["dependencies"], [test_steps[1]["stepId"]])
        for step_index, step in enumerate(test_steps):
            self.assertTrue((analysis_directory / step["resultRef"]).is_file())
            if step_index:
                self.assertIn(
                    test_steps[step_index - 1]["resultRef"], step["inputRefs"]
                )
        self.assertEqual(saved_result, result["analysisResult"])
        self.assertEqual(len(llm.text_calls), 1)
        self.assertEqual(
            llm.text_calls[0][1]["analysisResult"],
            saved_result,
        )
        report_path = analysis_directory / "analysis_report.md"
        self.assertTrue(report_path.is_file())
        self.assertIn("# Отчёт TERA", report_path.read_text(encoding="utf-8"))
        self.assertEqual(
            [step["stepType"] for step in state["orchestration"]["steps"]],
            ["PREPARE_SUMMARY", "PROCESS_TESTS", "PUBLISH", "REPORT"],
        )
        self.assertEqual(state["orchestration"]["steps"][3]["stepStatus"], "COMPLETED")
        self.assertEqual(
            sum(source["sourceKind"] == "TEST_CASE" for source in manifest["sources"]),
            3,
        )
        self.assertTrue((analysis_directory / "steps" / "step-publish.json").is_file())
        self.assertIn("Analysis status: COMPLETED", result["display"])

    def test_report_failure_retries_once_and_preserves_published_result(self) -> None:
        llm = FailingReportLLM()
        events: list[WorkflowEvent] = []
        runner = WorkflowRunner(
            analysis_root=self.root / "analysis",
            project_root=Path(__file__).resolve().parents[1],
            input_resolver=FakeResolver(),
            llm_client=llm,
            event_reporter=events.append,
        )

        result = runner.start(str(self.summary))

        analysis_directory = Path(result["analysisDirectory"])
        state = json.loads((analysis_directory / "analysis-context.json").read_text(encoding="utf-8"))
        saved_result = json.loads((analysis_directory / "analysis_result.json").read_text(encoding="utf-8"))
        report_step = state["orchestration"]["steps"][3]
        self.assertEqual(result["status"], "COMPLETED")
        self.assertEqual(saved_result, result["analysisResult"])
        self.assertEqual(state["status"], "COMPLETED")
        self.assertEqual(report_step["stepStatus"], "FAILED")
        self.assertEqual(report_step["error"]["code"], "REPORT_GENERATION_FAILED")
        self.assertFalse((analysis_directory / "analysis_report.md").exists())
        self.assertEqual(
            len(
                [
                    event
                    for event in events
                    if event.phase == "REPORT"
                    and event.event_type is WorkflowEventType.LLM_REQUEST_STARTED
                ]
            ),
            1,
        )
        self.assertEqual(llm.failures, 0)
        self.assertEqual(len(llm.text_calls), 0)
        self.assertEqual(
            len(
                [
                    event
                    for event in events
                    if event.phase == "REPORT"
                    and event.event_type is WorkflowEventType.PHASE_FAILED
                ]
            ),
            1,
        )

    def test_report_validation_failure_retries_without_republishing(self) -> None:
        class InvalidThenValidReportLLM(FakeLLM):
            def __init__(self) -> None:
                super().__init__()
                self.attempts = 0

            def send_text(self, prompt: str, context: Mapping[str, Any] | str) -> str:
                self.attempts += 1
                if self.attempts == 1:
                    return "plain text without report structure"
                return super().send_text(prompt, context)

        llm = InvalidThenValidReportLLM()
        result = self._runner(FakeResolver(), llm).start(str(self.summary))

        analysis_directory = Path(result["analysisDirectory"])
        state = json.loads((analysis_directory / "analysis-context.json").read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "COMPLETED")
        self.assertEqual(llm.attempts, 2)
        self.assertEqual([stage for stage, _ in llm.calls].count("PUBLISH"), 1)
        self.assertEqual(state["orchestration"]["steps"][3]["stepStatus"], "COMPLETED")
        self.assertTrue((analysis_directory / "analysis_report.md").is_file())

    def test_resume_retries_only_report_after_publish_commit(self) -> None:
        llm = FailingReportLLM()
        runner = self._runner(FakeResolver(), llm)

        result = runner.start(str(self.summary))

        analysis_directory = Path(result["analysisDirectory"])
        state = json.loads(
            (analysis_directory / "analysis-context.json").read_text(encoding="utf-8")
        )
        self.assertTrue(state["resume"]["allowed"])
        self.assertEqual(state["resume"]["resumeFromStepId"], "step-report")
        llm.failures = 0
        before_publish_calls = [stage for stage, _ in llm.calls].count("PUBLISH")

        resumed = runner.resume(result["analysisId"])

        self.assertTrue(resumed["resumed"])
        self.assertEqual(resumed["status"], "COMPLETED")
        self.assertEqual(
            [stage for stage, _ in llm.calls].count("PUBLISH"),
            before_publish_calls,
        )
        self.assertEqual(len(llm.text_calls), 1)

    def test_stub_resolver_waits_and_saves_checkpoint_without_llm(self) -> None:
        llm = FakeLLM()
        result = self._runner(StubTestInputResolver(), llm).start(str(self.summary))

        self.assertEqual(result["status"], "WAITING_FOR_DATA")
        self.assertEqual(llm.calls, [])
        state = json.loads(
            (Path(result["analysisDirectory"]) / "analysis-context.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(state["status"], "WAITING_FOR_DATA")
        self.assertEqual(state["queue"]["currentIndex"], 0)
        self.assertEqual(
            state["tests"][0]["workflow"]["steps"][0]["stepType"], "TEST_RUN"
        )
        self.assertEqual(
            state["tests"][0]["workflow"]["steps"][0]["stepStatus"],
            "WAITING_FOR_DATA",
        )

    def test_two_resolved_files_are_saved_while_description_is_missing(self) -> None:
        self.summary_data["test_details"] = [
            {"status": "FAILED", "test_name": "TC-A"}
        ]
        self.summary.write_text(json.dumps(self.summary_data), encoding="utf-8")
        llm = FakeLLM()

        result = self._runner(TwoInputResolver(), llm).start(str(self.summary))

        analysis_directory = Path(result["analysisDirectory"])
        state = json.loads(
            (analysis_directory / "analysis-context.json").read_text(encoding="utf-8")
        )
        manifest = json.loads(
            (analysis_directory / "inputs" / "manifest.json").read_text(
                encoding="utf-8"
            )
        )
        test_state = state["tests"][0]

        self.assertEqual(result["status"], "WAITING_FOR_DATA")
        self.assertEqual(llm.calls, [])
        self.assertEqual(
            [step["stepType"] for step in test_state["workflow"]["steps"][:3]],
            ["TEST_RUN", "TEST_CASE", "DESCRIPTION"],
        )
        self.assertEqual(
            [step["stepStatus"] for step in test_state["workflow"]["steps"][:3]],
            ["COMPLETED", "COMPLETED", "WAITING_FOR_DATA"],
        )
        self.assertEqual(
            test_state["checkpoint"]["resumeFromStepId"],
            test_state["workflow"]["steps"][2]["stepId"],
        )
        self.assertIsNotNone(test_state["inputs"]["testRunReport"])
        self.assertIsNotNone(test_state["inputs"]["testCase"])
        self.assertIsNone(test_state["inputs"]["testDescription"])
        self.assertEqual(
            {item["sourceKind"] for item in manifest["sources"]},
            {
                "SUMMARY_TEST_RUN_REPORT",
                "TEST_RUN_REPORT",
                "TEST_CASE",
                "TEST_CASE_DEPENDENCY",
            },
        )
        dependency_sources = [
            item
            for item in manifest["sources"]
            if item["sourceKind"] == "TEST_CASE_DEPENDENCY"
        ]
        self.assertEqual(len(dependency_sources), 1)
        self.assertTrue(
            (analysis_directory / dependency_sources[0]["snapshotRef"]).is_file()
        )
        self.assertEqual(
            len(test_state["inputs"]["testCaseDependencies"]), 1
        )
        self.assertEqual(
            len(
                state["inputs"]["tests"]["TC-A"]["hashes"][
                    "testCaseDependencies"
                ]
            ),
            1,
        )
        self.assertEqual(
            result["status"], "WAITING_FOR_DATA"
        )

    def test_missing_test_case_waits_at_test_case_step(self) -> None:
        class MissingTestCaseResolver(FakeResolver):
            def resolve_test_case(
                self,
                test_run: InputFile | None,
                test: Mapping[str, Any],
                summary: Mapping[str, Any],
            ) -> None:
                del test, summary
                self.calls.append("TEST_CASE")
                assert test_run is not None
                return None

            def resolve_test_description(
                self,
                test_case: InputFile | None,
                test: Mapping[str, Any],
                summary: Mapping[str, Any],
            ) -> InputFile:
                raise AssertionError("DESCRIPTION must not run without a TestCase")

        self.summary_data["test_details"] = [
            {"status": "FAILED", "test_name": "TC-A"}
        ]
        self.summary.write_text(json.dumps(self.summary_data), encoding="utf-8")
        resolver = MissingTestCaseResolver()
        llm = FakeLLM()

        result = self._runner(resolver, llm).start(str(self.summary))

        state = json.loads(
            (Path(result["analysisDirectory"]) / "analysis-context.json").read_text(
                encoding="utf-8"
            )
        )
        steps = state["tests"][0]["workflow"]["steps"]
        self.assertEqual(result["status"], "WAITING_FOR_DATA")
        self.assertEqual(resolver.calls, ["TEST_RUN", "TEST_CASE"])
        self.assertEqual(
            [step["stepStatus"] for step in steps[:3]],
            ["COMPLETED", "WAITING_FOR_DATA", "PENDING"],
        )
        self.assertEqual(state["checkpoint"]["activeStepId"], steps[1]["stepId"])
        self.assertEqual(llm.calls, [])

    def test_duplicate_test_names_get_stable_distinct_queue_keys(self) -> None:
        self.summary_data["test_details"] = [
            {"status": "FAILED", "test_name": "same"},
            {"status": "FAILED", "test_name": "same"},
        ]
        self.summary.write_text(json.dumps(self.summary_data), encoding="utf-8")
        llm = FakeLLM()

        result = self._runner(FakeResolver(), llm).start(str(self.summary))

        self.assertEqual(
            [item["testCaseId"] for item in result["analysisResult"]["testResults"]],
            ["same", "same#2"],
        )


if __name__ == "__main__":
    unittest.main()
