from __future__ import annotations

import hashlib
import json
import tempfile
import threading
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest.mock import patch

from jsonschema import Draft202012Validator
from referencing import Registry, Resource
from src.core.workflow import (
    InputFile,
    StubTestInputResolver,
    WorkflowError,
    WorkflowRunner,
    _content_type_for_path,
    _locator_scheme,
)
from src.core.test_scheduler import PriorityTestScheduler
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

    def resolve_test_case_dependencies(self, test_case: InputFile | None) -> list[InputFile]:
        self.calls.append("TEST_CASE_DEPENDENCIES")
        assert test_case is not None
        key = Path(test_case.source_locator).stem
        return [InputFile(f"helpers/{key}.py", f"# helper for {key}\n".encode())]

    def resolve_test_case_dependencies_with_graph(
        self,
        test_case: InputFile | None,
    ) -> tuple[list[InputFile], list[dict[str, Any]]]:
        dependencies = self.resolve_test_case_dependencies(test_case)
        assert test_case is not None
        return dependencies, [
            {"sourceLocator": test_case.source_locator, "imports": [item.source_locator for item in dependencies]},
            *[{"sourceLocator": item.source_locator, "imports": []} for item in dependencies],
        ]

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

    def resolve_test_case_dependencies(self, test_case: InputFile | None) -> list[InputFile]:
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


class FakeLLM:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.prompts: list[tuple[str, str]] = []
        self.text_calls: list[tuple[str, dict[str, Any]]] = []

    def send(
        self,
        prompt: str,
        context: Mapping[str, Any] | str,
        *,
        step_type: str | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> str:
        assert response_format is not None
        assert response_format["type"] == "json_schema"
        assert isinstance(context, Mapping)
        self.calls.append((str(step_type), dict(context)))
        self.prompts.append((str(step_type), prompt))
        stage = step_type
        stage_context = context if stage == "VALIDATE_TEST_CASE" else context["context"]
        if stage != "VALIDATE_TEST_CASE":
            assert context["prompt"] == prompt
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
            tasks = stage_context["currentState"]["tasks"]
            for item in stage_context["committedResults"]:
                if item.get("analysisStatus") in {"IN_PROGRESS", "FAILED", "PENDING"}:
                    result_item = dict(item)
                else:
                    result_item = {
                        "testCaseId": item["testCaseId"],
                        "testCasePath": item["testCasePath"],
                        "analysisStatus": item.get("analysisStatus", "COMPLETED"),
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
                results.append(result_item)
            test_results_by_id = {item["testCaseId"]: item for item in results}
            for task in tasks:
                test_result = test_results_by_id[task["testCaseId"]]
                test_result["recommendations"].append(
                    {
                        "priority": "HIGH",
                        "action": task["reason"],
                        "reason": task["reason"],
                        "evidenceRefs": task["evidenceRefs"],
                        "actionType": task["actionType"],
                        "expectedOutcome": "The task is completed using its prepared request.",
                        "taskRef": task["taskId"],
                        "ref": None,
                    }
                )
            result = {
                "schemaVersion": "1.0",
                "analysisId": stage_context["analysisId"],
                "analysisDate": stage_context["analysisDate"],
                "testRunExecutionId": stage_context["testRunExecutionId"],
                "analysisStatus": stage_context.get("targetAnalysisStatus", "COMPLETED"),
                "tasks": [dict(task) for task in tasks],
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


class WorkflowRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        # cleaned up in addCleanup, not by a with block
        self.temporary_directory = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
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

    def _runner(
        self,
        resolver: Any,
        llm: FakeLLM,
        *,
        continue_if_test_description_not_found: bool = False,
        thread_pool_size: int = 1,
        test_scheduler: PriorityTestScheduler | None = None,
    ) -> WorkflowRunner:
        project_name = (
            "configured-project-enabled" if continue_if_test_description_not_found else "configured-project-default"
        )
        project_root = self.root / project_name
        config_path = project_root / "config" / "config.yaml"
        config_path.parent.mkdir(parents=True, exist_ok=True)
        flag = "true" if continue_if_test_description_not_found else "false"
        config_path.write_text(
            f"cloud_enable: false\nworkflow:\n  thread_pool_size: {thread_pool_size}\n"
            f"  continue_if_test_description_not_found: {flag}\n",
            encoding="utf-8",
        )
        return WorkflowRunner(
            analysis_root=self.root / "analysis",
            project_root=project_root,
            input_resolver=resolver,
            llm_client=llm,
            test_scheduler=test_scheduler,
        )

    def test_parallel_test_jobs_keep_phase_order_and_wait_before_publish(self) -> None:
        class OverlappingLLM(FakeLLM):
            def __init__(self) -> None:
                super().__init__()
                self.lock = threading.Lock()
                self.active_analyses = 0
                self.max_active_analyses = 0
                self.overlap_started = threading.Event()
                self.release_analyses = threading.Event()
                self.publish_started_after_classification = False
                self.classified = 0

            def send(
                self,
                prompt: str,
                context: Mapping[str, Any] | str,
                *,
                step_type: str | None = None,
                response_format: dict[str, Any] | None = None,
            ) -> str:
                if step_type == "ANALYZE_EXECUTION":
                    with self.lock:
                        self.active_analyses += 1
                        self.max_active_analyses = max(self.max_active_analyses, self.active_analyses)
                        if self.active_analyses >= 2:
                            self.overlap_started.set()
                    try:
                        assert self.release_analyses.wait(timeout=10)
                        return super().send(
                            prompt,
                            context,
                            step_type=step_type,
                            response_format=response_format,
                        )
                    finally:
                        with self.lock:
                            self.active_analyses -= 1
                if step_type == "CLASSIFY_FAILURE":
                    result = super().send(
                        prompt,
                        context,
                        step_type=step_type,
                        response_format=response_format,
                    )
                    with self.lock:
                        self.classified += 1
                    return result
                if step_type == "PUBLISH":
                    with self.lock:
                        self.publish_started_after_classification = self.classified == 3
                return super().send(
                    prompt,
                    context,
                    step_type=step_type,
                    response_format=response_format,
                )

        llm = OverlappingLLM()
        events: list[WorkflowEvent] = []
        scheduler = PriorityTestScheduler(max_workers=2)
        runner = self._runner(FakeResolver(), llm, thread_pool_size=2, test_scheduler=scheduler)
        runner.event_reporter = events.append
        result_box: list[dict[str, Any]] = []
        error_box: list[BaseException] = []

        def run_workflow() -> None:
            try:
                result_box.append(runner.start(str(self.summary)))
            except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
                error_box.append(exc)

        workflow_thread = threading.Thread(target=run_workflow)
        workflow_thread.start()
        self.assertTrue(llm.overlap_started.wait(timeout=10))
        llm.release_analyses.set()
        workflow_thread.join(timeout=30)

        self.assertFalse(workflow_thread.is_alive())
        self.assertEqual(error_box, [])
        self.assertEqual(result_box[0]["status"], "COMPLETED")
        self.assertEqual(llm.max_active_analyses, 2)
        self.assertTrue(llm.publish_started_after_classification)
        completed_classifications = [
            event
            for event in events
            if event.event_type is WorkflowEventType.PHASE_COMPLETED and event.phase == "CLASSIFY_FAILURE"
        ]
        publish_request_index = next(
            index
            for index, event in enumerate(events)
            if event.event_type is WorkflowEventType.LLM_REQUEST_STARTED and event.phase == "PUBLISH"
        )
        self.assertEqual(len(completed_classifications), 3)
        self.assertEqual(
            sum(
                event.event_type is WorkflowEventType.PHASE_COMPLETED and event.phase == "CLASSIFY_FAILURE"
                for event in events[:publish_request_index]
            ),
            3,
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
        self.assertFalse(
            any(
                event.phase == "REPORT" and event.event_type is WorkflowEventType.LLM_REQUEST_STARTED
                for event in events
            )
        )
        self.assertEqual(event_types[-1], WorkflowEventType.ANALYSIS_COMPLETED)
        analysis_directory = Path(result["analysisDirectory"])
        state = json.loads((analysis_directory / "analysis-context.json").read_text(encoding="utf-8"))
        self.assertFalse(any("event" in key.lower() for key in state))

        completed_event = next(
            event
            for event in events
            if event.event_type is WorkflowEventType.PHASE_COMPLETED and event.phase == "VALIDATE_TEST_CASE"
        )
        test_state = state["tests"][0]
        validate_step = next(
            step for step in test_state["workflow"]["steps"] if step["stepType"] == "VALIDATE_TEST_CASE"
        )
        self.assertTrue((analysis_directory / validate_step["resultRef"]).is_file())
        self.assertEqual(completed_event.result_summary, "Результат: NOT_PERFORMED")

    def test_remote_repository_is_prepared_before_tests_and_removed_after_report(self) -> None:
        class FailOnceAnalysisLLM(FakeLLM):
            def __init__(self) -> None:
                super().__init__()
                self.failed = False

            def send(self, *args: Any, **kwargs: Any) -> str:
                if kwargs.get("step_type") == "ANALYZE_EXECUTION" and not self.failed:
                    self.failed = True
                    raise ValueError("temporary analysis failure")
                return super().send(*args, **kwargs)

        class TrackingResolver(FakeResolver):
            def __init__(self) -> None:
                super().__init__()
                self.lifecycle: list[str] = []
                self.summary_scheme: str | None = None
                self.clone_present_after_cleanup: list[bool] = []

            def prepare_repository(self, analysis_directory: Path, summary: Mapping[str, Any]) -> None:
                self.lifecycle.append("prepare")
                self.summary_scheme = _locator_scheme(str(summary.get("_tera_summary_source", "")))
                (analysis_directory / "clone").mkdir()

            def resolve_test_run(self, test: Mapping[str, Any], summary: Mapping[str, Any]) -> InputFile:
                self.lifecycle.append("test_run")
                return super().resolve_test_run(test, summary)

            def resolve_test_case(
                self,
                test_run: InputFile | None,
                test: Mapping[str, Any],
                summary: Mapping[str, Any],
            ) -> InputFile:
                self.lifecycle.append("test_case")
                return super().resolve_test_case(test_run, test, summary)

            def cleanup_repository(self, analysis_directory: Path) -> None:
                self.lifecycle.append("cleanup")
                clone_directory = analysis_directory / "clone"
                self.clone_present_after_cleanup.append(clone_directory.exists())
                if clone_directory.exists():
                    clone_directory.rmdir()

        self.summary_data["test_details"] = [{"status": "FAILED", "test_name": "TC-A"}]
        self.summary.write_text(json.dumps(self.summary_data), encoding="utf-8")
        resolver = TrackingResolver()
        runner = self._runner(resolver, FailOnceAnalysisLLM())
        original_ingest = runner.ingestor.ingest

        def ingest_remote(source: str) -> dict[str, Any]:
            prepared = original_ingest(source)
            prepared["summarySource"] = "https://results.example.test/summary.json"
            manifest_path = Path(prepared["analysisDirectory"]) / prepared["manifestRef"]
            manifest = json.loads(manifest_path.read_bytes())
            manifest["sources"][0]["sourceLocator"] = prepared["summarySource"]
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            return prepared

        runner.ingestor.ingest = ingest_remote  # type: ignore[method-assign]

        result = runner.start(str(self.summary))

        self.assertEqual(result["status"], "PARTIAL")
        self.assertEqual(resolver.lifecycle[0:3], ["prepare", "test_run", "test_case"])
        self.assertEqual(resolver.lifecycle[-1], "cleanup")
        self.assertEqual(resolver.clone_present_after_cleanup, [True])

        resumed = runner.resume(result["analysisId"])

        self.assertEqual(resumed["status"], "COMPLETED")
        self.assertEqual(resolver.lifecycle.count("prepare"), 1)
        self.assertEqual(resolver.lifecycle.count("cleanup"), 2)
        self.assertEqual(resolver.clone_present_after_cleanup, [True, False])

    def test_remote_repository_is_preserved_until_waiting_input_is_resumed(self) -> None:
        class WaitingResolver(FakeResolver):
            clone_existed_at_cleanup = False

            def __init__(self) -> None:
                super().__init__()
                self.lifecycle: list[str] = []
                self.missing = True

            def prepare_repository(self, analysis_directory: Path, summary: Mapping[str, Any]) -> None:
                del summary
                self.lifecycle.append("prepare")
                (analysis_directory / "clone").mkdir(exist_ok=True)

            def resolve_test_run(
                self,
                test: Mapping[str, Any],
                summary: Mapping[str, Any],
            ) -> InputFile:
                self.lifecycle.append("test_run")
                if self.missing:
                    self.missing = False
                    return None
                return super().resolve_test_run(test, summary)

            def load_provided_input(
                self,
                locator: str,
                phase: str,
                test: Mapping[str, Any],
            ) -> InputFile:
                del locator, phase
                self.lifecycle.append("provided_test_run")
                key = str(test["test_name"])
                return InputFile(f"reports/{key}.json", json.dumps({"name": key}).encode())

            def cleanup_repository(self, analysis_directory: Path) -> None:
                self.lifecycle.append("cleanup")
                clone_directory = analysis_directory / "clone"
                self.clone_existed_at_cleanup = clone_directory.exists()
                if clone_directory.exists():
                    clone_directory.rmdir()

        self.summary_data["test_details"] = [{"status": "FAILED", "test_name": "TC-A"}]
        self.summary.write_text(json.dumps(self.summary_data), encoding="utf-8")
        resolver = WaitingResolver()
        runner = self._runner(resolver, FakeLLM())
        original_ingest = runner.ingestor.ingest

        def ingest_remote(source: str) -> dict[str, Any]:
            prepared = original_ingest(source)
            prepared["summarySource"] = "https://results.example.test/summary.json"
            manifest_path = Path(prepared["analysisDirectory"]) / prepared["manifestRef"]
            manifest = json.loads(manifest_path.read_bytes())
            manifest["sources"][0]["sourceLocator"] = prepared["summarySource"]
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            return prepared

        runner.ingestor.ingest = ingest_remote  # type: ignore[method-assign]

        result = runner.start(str(self.summary))

        self.assertEqual(result["status"], "WAITING_FOR_DATA")
        analysis_directory = Path(result["analysisDirectory"])
        self.assertTrue((analysis_directory / "clone").is_dir())
        self.assertEqual(resolver.lifecycle, ["prepare", "test_run"])

        resumed = runner.resume(result["analysisId"], test_case_id="TC-A", test_run_source=str(self.summary))

        self.assertEqual(resumed["status"], "COMPLETED")
        self.assertEqual(resolver.lifecycle.count("prepare"), 2)
        self.assertIn("provided_test_run", resolver.lifecycle)
        self.assertEqual(resolver.lifecycle[-1], "cleanup")
        self.assertFalse((analysis_directory / "clone").exists())
        self.assertTrue(resolver.clone_existed_at_cleanup)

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
            event for event in events if event.event_type is WorkflowEventType.ANALYSIS_WAITING_FOR_DATA
        )
        state = json.loads((Path(result["analysisDirectory"]) / "analysis-context.json").read_text(encoding="utf-8"))
        self.assertEqual(state["status"], "WAITING_FOR_DATA")
        self.assertEqual(waiting_event.phase, "TEST_RUN")

    def test_phase_failure_emits_failure_event_after_state_is_recorded(self) -> None:
        class FailingValidationLLM(FakeLLM):
            def send(self, *args: Any, **kwargs: Any) -> str:
                if kwargs.get("step_type") == "VALIDATE_TEST_CASE":
                    raise ValueError("sensitive model payload")
                return super().send(*args, **kwargs)

        events: list[WorkflowEvent] = []
        runner = WorkflowRunner(
            analysis_root=self.root / "analysis",
            project_root=Path(__file__).resolve().parents[1],
            input_resolver=FakeResolver(),
            llm_client=FailingValidationLLM(),
            event_reporter=events.append,
        )

        result = runner.start(str(self.summary))

        failure_event = next(event for event in events if event.event_type is WorkflowEventType.PHASE_FAILED)
        state = json.loads((Path(result["analysisDirectory"]) / "analysis-context.json").read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "PARTIAL")
        self.assertEqual(state["status"], "PARTIAL")
        self.assertTrue(state["resume"]["allowed"])
        self.assertEqual(failure_event.phase, "VALIDATE_TEST_CASE")
        self.assertEqual(failure_event.error, "TEST_CASE_FAILED")
        self.assertNotIn("sensitive model payload", failure_event.message)
        self.assertNotIn("sensitive model payload", failure_event.error or "")

    def test_test_case_dependency_resolution_error_is_saved_on_the_case(self) -> None:
        class FailingDependencyResolver(FakeResolver):
            def resolve_test_case_dependencies(self, test_case: InputFile | None) -> list[InputFile]:
                del test_case
                raise OSError("dependency source unavailable")

        self.summary_data["test_details"] = [{"status": "FAILED", "test_name": "TC-A"}]
        self.summary.write_text(json.dumps(self.summary_data), encoding="utf-8")
        result = self._runner(FailingDependencyResolver(), FakeLLM()).start(str(self.summary))
        state = json.loads((Path(result["analysisDirectory"]) / "analysis-context.json").read_text(encoding="utf-8"))
        test_state = state["tests"][0]
        failed_test_case_step = next(
            step for step in test_state["workflow"]["steps"] if step["stepType"] == "TEST_CASE"
        )

        self.assertEqual(result["status"], "PARTIAL")
        self.assertEqual(test_state["analysisStatus"], "FAILED")
        self.assertEqual(test_state["error"]["code"], "TEST_CASE_FAILED")
        self.assertIn("TEST_CASE failed: TestCase dependency resolution failed.", test_state["error"]["message"])
        self.assertEqual(failed_test_case_step["stepStatus"], "FAILED")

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
        initial_result = runner.start(str(self.summary))
        self.assertEqual(initial_result["status"], "PARTIAL")
        state_path = next(next((self.root / "analysis").iterdir()).iterdir()) / "analysis-context.json"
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
        stages = [stage for stage, _ in llm.calls]
        self.assertEqual(stages.count("VALIDATE_TEST_CASE"), 3)
        self.assertEqual(stages.count("ANALYZE_EXECUTION"), 3)
        self.assertEqual(stages.count("CLASSIFY_FAILURE"), 3)
        self.assertEqual(stages.count("PUBLISH"), 2)

    def test_resume_reuses_saved_dependency_graph_when_validation_retries(self) -> None:
        class FailFirstValidationLLM(FakeLLM):
            def __init__(self) -> None:
                super().__init__()
                self.failed = False

            def send(self, *args: Any, **kwargs: Any) -> str:
                if kwargs.get("step_type") == "VALIDATE_TEST_CASE" and not self.failed:
                    self.failed = True
                    raise ValueError("temporary validation failure")
                return super().send(*args, **kwargs)

        llm = FailFirstValidationLLM()
        runner = self._runner(FakeResolver(), llm)
        initial_result = runner.start(str(self.summary))
        self.assertEqual(initial_result["status"], "PARTIAL")
        analysis_directory = Path(initial_result["analysisDirectory"])
        state = json.loads((analysis_directory / "analysis-context.json").read_text(encoding="utf-8"))
        test_case_step = next(
            step for step in state["tests"][0]["workflow"]["steps"] if step["stepType"] == "TEST_CASE"
        )
        saved_graph = test_case_step["output"]["dependency_map"]

        resumed_result = runner.resume(initial_result["analysisId"], test_case_id="TC-A")

        self.assertEqual(resumed_result["status"], "COMPLETED")
        resumed_request = next(
            context
            for stage, context in llm.calls
            if stage == "VALIDATE_TEST_CASE" and context["context"]["testCaseId"] == "TC-A"
        )
        self.assertEqual(resumed_request["dependency_map"], saved_graph)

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
        context_path = Path(waiting_result["analysisDirectory"]) / "analysis-context.json"
        waiting_state = json.loads(context_path.read_text(encoding="utf-8"))
        waiting_test = waiting_state["tests"][0]
        waiting_test_run_step = next(
            step for step in waiting_test["workflow"]["steps"] if step["stepType"] == "TEST_RUN"
        )
        waiting_started_at = waiting_test_run_step["startedAt"]

        llm = FakeLLM()
        resume_runner = WorkflowRunner(
            analysis_root=analysis_root,
            project_root=Path(__file__).resolve().parents[1],
            input_resolver=FakeResolver(),
            llm_client=llm,
        )
        resumed_started_at = "2026-12-13T12:00:00Z"
        with patch("src.core.workflow._utc_now", return_value=resumed_started_at):
            result = resume_runner.resume(waiting_result["analysisId"])

        self.assertEqual(result["status"], "COMPLETED")
        self.assertTrue(result["resumed"])
        self.assertEqual([stage for stage, _ in llm.calls].count("PUBLISH"), 1)
        resumed_state = json.loads(context_path.read_text(encoding="utf-8"))
        resumed_test_run_step = next(
            step for step in resumed_state["tests"][0]["workflow"]["steps"] if step["stepType"] == "TEST_RUN"
        )
        self.assertNotEqual(waiting_started_at, resumed_test_run_step["startedAt"])
        self.assertEqual(resumed_test_run_step["startedAt"], resumed_started_at)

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
        state = json.loads((analysis_directory / "analysis-context.json").read_text(encoding="utf-8"))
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
        self.assertIn("validationResult", llm.calls[1][1]["context"])
        self.assertEqual(
            llm.calls[1][1]["context"]["validationResult"],
            {"matrix": []},
        )
        self.assertIn("executionAnalysis", llm.calls[2][1]["context"])
        self.assertEqual(
            llm.calls[2][1]["context"]["executionAnalysis"]["analysis"]["executionSummary"],
            "The test execution is captured in the report.",
        )
        self.assertEqual(len(llm.calls[-1][1]["context"]["committedResults"]), 3)
        schema_root = Path(__file__).resolve().parents[1] / "docs" / "schemas"
        schema_documents = {
            path.name: json.loads(path.read_text(encoding="utf-8")) for path in schema_root.glob("*.schema.json")
        }
        registry = Registry()
        for schema_name, schema_document in schema_documents.items():
            registry = registry.with_resource(schema_name, Resource.from_contents(schema_document))
        request_schemas = {
            "ANALYZE_EXECUTION": "analyze-execution-request.schema.json",
            "CLASSIFY_FAILURE": "classify-failure-request.schema.json",
            "PUBLISH": "publish-request.schema.json",
        }
        for stage, request in llm.calls:
            if stage in request_schemas:
                Draft202012Validator(schema_documents[request_schemas[stage]], registry=registry).validate(request)
                self.assertEqual(request["prompt"], next(text for name, text in llm.prompts if name == stage))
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
            next(file for file in llm.calls[0][1]["files"] if file["role"] == "TEST_CASE_DEPENDENCY")["content"],
            "# helper for TC-A\n",
        )
        self.assertEqual(
            llm.calls[0][1]["dependency_map"][0]["imports"],
            [file["source_ref"] for file in llm.calls[0][1]["files"] if file["role"] == "TEST_CASE_DEPENDENCY"],
        )
        self.assertEqual(
            {node["source_ref"] for node in llm.calls[0][1]["dependency_map"]},
            {
                file["source_ref"]
                for file in llm.calls[0][1]["files"]
                if file["role"] in {"TEST_CASE", "TEST_CASE_DEPENDENCY"}
            },
        )
        self.assertEqual(llm.calls[0][1]["prompt"], llm.prompts[0][1])
        self.assertEqual(
            {file["role"]: file["type"] for file in llm.calls[0][1]["files"]},
            {
                "TEST_CASE": "text/x-python",
                "TEST_DESCRIPTION": "text/markdown",
                "TEST_RUN_REPORT": "application/json",
                "TEST_CASE_DEPENDENCY": "text/x-python",
            },
        )
        request_schema = json.loads(
            (Path(__file__).resolve().parents[1] / "docs/schemas/validate-test-case-request.schema.json").read_text(
                encoding="utf-8"
            )
        )
        input_manifest_schema = json.loads(
            (Path(__file__).resolve().parents[1] / "docs/schemas/input-manifest.schema.json").read_text(
                encoding="utf-8"
            )
        )
        registry = Registry().with_resource("input-manifest.schema.json", Resource.from_contents(input_manifest_schema))
        Draft202012Validator(request_schema, registry=registry).validate(llm.calls[0][1])

    def test_validate_test_case_content_type_uses_text_plain_for_unknown_extension(self) -> None:
        self.assertEqual(_content_type_for_path("tests/unknown.tera"), "text/plain")

    def test_state_result_and_phase_files_are_persisted(self) -> None:
        llm = FakeLLM()
        result = self._runner(FakeResolver(), llm).start(str(self.summary))
        analysis_directory = Path(result["analysisDirectory"])

        state = json.loads((analysis_directory / "analysis-context.json").read_text(encoding="utf-8"))
        manifest = json.loads((analysis_directory / "inputs" / "manifest.json").read_text(encoding="utf-8"))
        saved_result = json.loads((analysis_directory / "analysis_result.json").read_text(encoding="utf-8"))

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
                self.assertIn(test_steps[step_index - 1]["resultRef"], step["inputRefs"])
        self.assertEqual(saved_result, result["analysisResult"])
        self.assertEqual(saved_result["analysisDate"], analysis_directory.parent.name)
        self.assertEqual(saved_result["analysisId"], result["analysisId"])
        self.assertEqual(len(llm.text_calls), 0)
        report_path = analysis_directory / "analysis_report.md"
        self.assertTrue(report_path.is_file())
        report_content = report_path.read_text(encoding="utf-8")
        self.assertIn(
            f"# TERA Analysis Report — {saved_result['analysisId']} — {saved_result['analysisDate']}",
            report_content,
        )
        self.assertIn("| Test case | Analysis status | Validation status | Failure category |", report_content)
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

    def test_report_render_failure_preserves_published_result(self) -> None:
        llm = FakeLLM()
        events: list[WorkflowEvent] = []
        runner = WorkflowRunner(
            analysis_root=self.root / "analysis",
            project_root=Path(__file__).resolve().parents[1],
            input_resolver=FakeResolver(),
            llm_client=llm,
            event_reporter=events.append,
        )

        with patch("src.core.workflow.render_analysis_report", side_effect=ValueError("bad report template")):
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
        self.assertFalse(
            any(
                event.phase == "REPORT" and event.event_type is WorkflowEventType.LLM_REQUEST_STARTED
                for event in events
            )
        )
        self.assertEqual(len(llm.text_calls), 0)
        self.assertEqual(
            len(
                [
                    event
                    for event in events
                    if event.phase == "REPORT" and event.event_type is WorkflowEventType.PHASE_FAILED
                ]
            ),
            1,
        )

    def test_resume_retries_only_report_after_publish_commit(self) -> None:
        llm = FakeLLM()
        runner = self._runner(FakeResolver(), llm)

        with patch("src.core.workflow.render_analysis_report", side_effect=ValueError("temporary render failure")):
            result = runner.start(str(self.summary))

        analysis_directory = Path(result["analysisDirectory"])
        state = json.loads((analysis_directory / "analysis-context.json").read_text(encoding="utf-8"))
        self.assertTrue(state["resume"]["allowed"])
        self.assertEqual(state["resume"]["resumeFromStepId"], "step-report")
        before_publish_calls = [stage for stage, _ in llm.calls].count("PUBLISH")

        resumed = runner.resume(result["analysisId"])

        self.assertTrue(resumed["resumed"])
        self.assertEqual(resumed["status"], "COMPLETED")
        self.assertEqual(
            [stage for stage, _ in llm.calls].count("PUBLISH"),
            before_publish_calls,
        )
        self.assertEqual(len(llm.text_calls), 0)

    def test_stub_resolver_waits_and_saves_checkpoint_without_llm(self) -> None:
        llm = FakeLLM()
        result = self._runner(StubTestInputResolver(), llm).start(str(self.summary))

        self.assertEqual(result["status"], "WAITING_FOR_DATA")
        self.assertEqual([stage for stage, _ in llm.calls], ["PUBLISH"])
        state = json.loads((Path(result["analysisDirectory"]) / "analysis-context.json").read_text(encoding="utf-8"))
        self.assertEqual(state["status"], "WAITING_FOR_DATA")
        self.assertEqual(state["queue"]["currentIndex"], 0)
        self.assertEqual(state["tests"][0]["workflow"]["steps"][0]["stepType"], "TEST_RUN")
        self.assertEqual(
            state["tests"][0]["workflow"]["steps"][0]["stepStatus"],
            "WAITING_FOR_DATA",
        )

    def test_input_error_is_isolated_and_queue_publishes_partial(self) -> None:
        class OneFailureResolver(FakeResolver):
            def resolve_test_run(
                self,
                test: Mapping[str, Any],
                summary: Mapping[str, Any],
            ) -> InputFile:
                if test["test_name"] == "TC-A":
                    raise ValueError("temporary source error")
                return super().resolve_test_run(test, summary)

        result = self._runner(OneFailureResolver(), FakeLLM()).start(str(self.summary))
        context_path = Path(result["analysisDirectory"]) / "analysis-context.json"
        state = json.loads(context_path.read_text(encoding="utf-8"))

        self.assertEqual(result["status"], "PARTIAL")
        self.assertEqual(
            [(item["testCaseId"], item["analysisStatus"]) for item in result["analysisResult"]["testResults"]],
            [("TC-A", "FAILED"), ("TC-B", "COMPLETED"), ("TC-C", "COMPLETED")],
        )
        self.assertEqual(state["status"], "PARTIAL")
        self.assertEqual(state["progress"]["completedTests"], 2)
        self.assertEqual(state["queue"]["currentIndex"], 0)
        self.assertEqual(state["resume"]["resumeFromTestCaseId"], "TC-A")

    def test_addressed_resume_only_processes_selected_case_and_republishes(self) -> None:
        class TwoFailureResolver(FakeResolver):
            def __init__(self) -> None:
                super().__init__()
                self.fail_once_for = {"TC-A", "TC-B"}

            def resolve_test_run(
                self,
                test: Mapping[str, Any],
                summary: Mapping[str, Any],
            ) -> InputFile:
                if test["test_name"] in self.fail_once_for:
                    self.fail_once_for.remove(test["test_name"])
                    raise ValueError("temporary source error")
                return super().resolve_test_run(test, summary)

        resolver = TwoFailureResolver()
        llm = FakeLLM()
        runner = self._runner(resolver, llm)
        initial = runner.start(str(self.summary))
        self.assertEqual(initial["status"], "PARTIAL")
        previous_publish_count = [stage for stage, _ in llm.calls].count("PUBLISH")

        resumed = runner.resume(initial["analysisId"], test_case_id="TC-A")

        state = json.loads((Path(initial["analysisDirectory"]) / "analysis-context.json").read_text(encoding="utf-8"))
        self.assertEqual(resumed["status"], "PARTIAL")
        self.assertEqual([stage for stage, _ in llm.calls].count("PUBLISH"), previous_publish_count + 1)
        self.assertEqual(state["progress"]["completedTests"], 2)
        self.assertEqual(
            [item["analysisStatus"] for item in resumed["analysisResult"]["testResults"]],
            ["COMPLETED", "FAILED", "COMPLETED"],
        )
        self.assertEqual(state["resume"]["resumeFromTestCaseId"], "TC-B")

    def test_addressed_resume_rejects_nonexistent_case_before_changing_state(self) -> None:
        runner = self._runner(FakeResolver(), FakeLLM())
        initial = runner.start(str(self.summary))
        state_path = Path(initial["analysisDirectory"]) / "analysis-context.json"
        original_state = state_path.read_bytes()

        with self.assertRaisesRegex(WorkflowError, "is not in the saved analysis queue"):
            runner.resume(initial["analysisId"], test_case_id="not-in-queue")

        self.assertEqual(state_path.read_bytes(), original_state)

    def test_addressed_resume_saves_separate_numbered_report_for_selected_case(self) -> None:
        class MissingFirstTest(FakeResolver):
            def __init__(self) -> None:
                super().__init__()
                self.missing = {"TC-A", "TC-B"}

            def resolve_test_run(
                self,
                test: Mapping[str, Any],
                summary: Mapping[str, Any],
            ) -> InputFile | None:
                if test["test_name"] in self.missing:
                    return None
                return super().resolve_test_run(test, summary)

        resolver = MissingFirstTest()
        llm = FakeLLM()
        runner = self._runner(resolver, llm)
        initial = runner.start(str(self.summary))
        self.assertEqual(initial["status"], "WAITING_FOR_DATA")
        analysis_directory = Path(initial["analysisDirectory"])
        original_report = (analysis_directory / "analysis_report.md").read_bytes()
        resolver.missing.remove("TC-A")
        resumed = runner.resume(initial["analysisId"], test_case_id="TC-A")

        report_path = analysis_directory / "analysis_report_resume_001.md"
        self.assertTrue(report_path.is_file())
        self.assertEqual((analysis_directory / "analysis_report.md").read_bytes(), original_report)
        resume_report = report_path.read_text(encoding="utf-8")
        self.assertIn("TC-A", resume_report)
        self.assertNotIn("TC-B", resume_report)
        context_artifacts = json.loads((analysis_directory / "analysis-context.json").read_text(encoding="utf-8"))[
            "artifacts"
        ]
        report_artifacts = [
            artifact
            for artifact in context_artifacts
            if artifact["artifactType"] == "FINAL_REPORT" and artifact["ref"].startswith("analysis_report_resume_")
        ]
        self.assertEqual(len(report_artifacts), 1)
        self.assertEqual(report_artifacts[0]["testCaseId"], "TC-A")
        self.assertEqual(resumed["status"], "WAITING_FOR_DATA")
        resolver.missing.remove("TC-B")
        second_resume = runner.resume(initial["analysisId"], test_case_id="TC-B")
        self.assertEqual(second_resume["status"], "COMPLETED")
        self.assertTrue((analysis_directory / "analysis_report_resume_002.md").is_file())
        self.assertEqual((analysis_directory / "analysis_report.md").read_bytes(), original_report)

    def test_addressed_report_render_failure_retries_without_replacing_original_report(self) -> None:
        class MissingFirstTest(FakeResolver):
            def __init__(self) -> None:
                super().__init__()
                self.missing = True

            def resolve_test_run(
                self,
                test: Mapping[str, Any],
                summary: Mapping[str, Any],
            ) -> InputFile | None:
                if test["test_name"] == "TC-A" and self.missing:
                    return None
                return super().resolve_test_run(test, summary)

        resolver = MissingFirstTest()
        llm = FakeLLM()
        runner = self._runner(resolver, llm)
        initial = runner.start(str(self.summary))
        analysis_directory = Path(initial["analysisDirectory"])
        original_report = (analysis_directory / "analysis_report.md").read_bytes()
        resolver.missing = False
        with patch("src.core.workflow.render_analysis_report", side_effect=ValueError("temporary render failure")):
            first_resume = runner.resume(initial["analysisId"], test_case_id="TC-A")
        state_path = analysis_directory / "analysis-context.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertTrue(state["resume"]["allowed"])
        self.assertEqual(state["resume"]["reportTestCaseId"], "TC-A")
        self.assertEqual((analysis_directory / "analysis_report.md").read_bytes(), original_report)
        self.assertEqual(first_resume["status"], "COMPLETED")

        retry = runner.resume(initial["analysisId"], test_case_id="TC-A")

        self.assertEqual(retry["status"], "COMPLETED")
        self.assertEqual((analysis_directory / "analysis_report.md").read_bytes(), original_report)
        self.assertTrue((analysis_directory / "analysis_report_resume_001.md").is_file())
        self.assertEqual(
            [path.name for path in analysis_directory.glob("analysis_report_resume_*.md")],
            ["analysis_report_resume_001.md"],
        )

    def test_addressed_resume_can_supply_multiple_sequential_input_files(self) -> None:
        class MissingInputsResolver(FakeResolver):
            def resolve_test_run(
                self,
                test: Mapping[str, Any],
                summary: Mapping[str, Any],
            ) -> InputFile | None:
                del test, summary
                return None

            def resolve_test_case(self, test_run, test, summary):
                del test_run, test, summary
                raise AssertionError("Provided TestCase should be used")

            def resolve_test_case_dependencies(self, test_case):
                del test_case
                return []

            def load_provided_input(self, locator: str, phase: str, test: Mapping[str, Any]) -> InputFile:
                self.calls.append(phase)
                if phase == "TEST_RUN":
                    return InputFile(locator, json.dumps({"name": test["test_name"]}).encode())
                return InputFile(locator, f"provided {phase}".encode())

        self.summary_data["test_details"] = [{"status": "FAILED", "test_name": "TC-A"}]
        self.summary.write_text(json.dumps(self.summary_data), encoding="utf-8")
        resolver = MissingInputsResolver()
        llm = FakeLLM()
        runner = self._runner(resolver, llm)
        initial = runner.start(str(self.summary))

        resumed = runner.resume(
            initial["analysisId"],
            test_case_id="TC-A",
            test_run_source="C:/fixtures/run.json",
            test_case_source="C:/fixtures/case.ts",
            test_description_source="C:/fixtures/description.md",
        )

        self.assertEqual(resumed["status"], "COMPLETED")
        self.assertEqual(resolver.calls, ["TEST_RUN", "TEST_CASE", "DESCRIPTION"])
        state = json.loads((Path(initial["analysisDirectory"]) / "analysis-context.json").read_text(encoding="utf-8"))
        self.assertEqual(
            [step["stepStatus"] for step in state["tests"][0]["workflow"]["steps"][:3]],
            ["COMPLETED", "COMPLETED", "COMPLETED"],
        )

    def test_addressed_resume_accepts_each_individual_input_source(self) -> None:
        class MissingOnePhaseResolver(FakeResolver):
            def __init__(self, missing_phase: str) -> None:
                super().__init__()
                self.missing_phase = missing_phase

            def resolve_test_run(self, test, summary):
                return None if self.missing_phase == "TEST_RUN" else super().resolve_test_run(test, summary)

            def resolve_test_case(self, test_run, test, summary):
                if self.missing_phase == "TEST_CASE":
                    return None
                return super().resolve_test_case(test_run, test, summary)

            def resolve_test_description(self, test_case, test, summary):
                if self.missing_phase == "DESCRIPTION":
                    return None
                return super().resolve_test_description(test_case, test, summary)

            def load_provided_input(self, locator: str, phase: str, test: Mapping[str, Any]) -> InputFile:
                if phase == "TEST_RUN":
                    return InputFile(locator, json.dumps({"name": test["test_name"], "status": "FAILED"}).encode())
                if phase == "TEST_CASE":
                    return InputFile(locator, f"def test_{test['test_name']}(): pass\n".encode())
                return InputFile(locator, f"# {test['test_name']}\nMust pass.\n".encode())

        source_arguments = {
            "TEST_RUN": ("test_run_source", "C:/fixtures/run.json"),
            "TEST_CASE": ("test_case_source", "C:/fixtures/case.py"),
            "DESCRIPTION": ("test_description_source", "C:/fixtures/description.md"),
        }
        self.summary_data["test_details"] = [{"status": "FAILED", "test_name": "TC-A"}]
        self.summary.write_text(json.dumps(self.summary_data), encoding="utf-8")

        for missing_phase, (argument_name, locator) in source_arguments.items():
            with self.subTest(phase=missing_phase):
                resolver = MissingOnePhaseResolver(missing_phase)
                runner = self._runner(resolver, FakeLLM())
                initial = runner.start(str(self.summary))
                self.assertEqual(initial["status"], "WAITING_FOR_DATA")
                resumed = runner.resume(
                    initial["analysisId"],
                    test_case_id="TC-A",
                    **{argument_name: locator},
                )
                self.assertEqual(resumed["status"], "COMPLETED")
                analysis_directory = Path(initial["analysisDirectory"])
                manifest = json.loads((analysis_directory / "inputs" / "manifest.json").read_text(encoding="utf-8"))
                self.assertTrue(
                    any(source["sourceLocator"] == locator for source in manifest["sources"]),
                )

    def test_ordinary_resume_only_report_does_not_rerun_publish(self) -> None:
        llm = FakeLLM()
        runner = self._runner(FakeResolver(), llm)
        with patch("src.core.workflow.render_analysis_report", side_effect=ValueError("temporary render failure")):
            result = runner.start(str(self.summary))
        publish_count = [stage for stage, _ in llm.calls].count("PUBLISH")

        resumed = runner.resume(result["analysisId"])

        self.assertEqual(resumed["status"], "COMPLETED")
        self.assertEqual([stage for stage, _ in llm.calls].count("PUBLISH"), publish_count)

    def test_two_resolved_files_are_saved_while_description_is_missing(self) -> None:
        self.summary_data["test_details"] = [{"status": "FAILED", "test_name": "TC-A"}]
        self.summary.write_text(json.dumps(self.summary_data), encoding="utf-8")
        llm = FakeLLM()

        result = self._runner(TwoInputResolver(), llm).start(str(self.summary))

        analysis_directory = Path(result["analysisDirectory"])
        state = json.loads((analysis_directory / "analysis-context.json").read_text(encoding="utf-8"))
        manifest = json.loads((analysis_directory / "inputs" / "manifest.json").read_text(encoding="utf-8"))
        test_state = state["tests"][0]

        self.assertEqual(result["status"], "WAITING_FOR_DATA")
        self.assertEqual([stage for stage, _ in llm.calls], ["PUBLISH"])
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
        dependency_sources = [item for item in manifest["sources"] if item["sourceKind"] == "TEST_CASE_DEPENDENCY"]
        self.assertEqual(len(dependency_sources), 1)
        self.assertTrue((analysis_directory / dependency_sources[0]["snapshotRef"]).is_file())
        self.assertEqual(len(test_state["inputs"]["testCaseDependencies"]), 1)
        self.assertEqual(
            len(state["inputs"]["tests"]["TC-A"]["hashes"]["testCaseDependencies"]),
            1,
        )

    def test_ordinary_prompts_are_used_when_test_description_is_found(self) -> None:
        self.summary_data["test_details"] = [{"status": "FAILED", "test_name": "TC-A"}]
        self.summary.write_text(json.dumps(self.summary_data), encoding="utf-8")
        llm = FakeLLM()

        result = self._runner(
            FakeResolver(),
            llm,
            continue_if_test_description_not_found=True,
        ).start(str(self.summary))

        self.assertEqual(result["status"], "COMPLETED")
        self.assertEqual(
            [stage for stage, _ in llm.calls],
            ["VALIDATE_TEST_CASE", "ANALYZE_EXECUTION", "CLASSIFY_FAILURE", "PUBLISH"],
        )
        self.assertNotIn("специальный этап TERA", llm.prompts[1][1])
        self.assertNotIn("специальный этап TERA", llm.prompts[2][1])

    def test_missing_description_skips_validation_and_continues_analysis_when_enabled(self) -> None:
        class HypothesisLLM(FakeLLM):
            def send(
                self,
                prompt: str,
                context: Mapping[str, Any] | str,
                *,
                step_type: str | None = None,
                response_format: dict[str, Any] | None = None,
            ) -> str:
                response = json.loads(
                    super().send(
                        prompt,
                        context,
                        step_type=step_type,
                        response_format=response_format,
                    )
                )
                if step_type == "CLASSIFY_FAILURE":
                    response["output"]["diagnosis"]["alternativeHypotheses"] = [
                        {
                            "category": "SOLUTION_ISSUE",
                            "summary": "A service-side issue remains a possibility.",
                            "evidenceRefs": [],
                        }
                    ]
                return json.dumps(response)

        self.summary_data["test_details"] = [{"status": "FAILED", "test_name": "TC-A"}]
        self.summary.write_text(json.dumps(self.summary_data), encoding="utf-8")
        llm = HypothesisLLM()
        runner = self._runner(TwoInputResolver(), llm, continue_if_test_description_not_found=True)

        result = runner.start(str(self.summary))

        analysis_directory = Path(result["analysisDirectory"])
        state = json.loads((analysis_directory / "analysis-context.json").read_text(encoding="utf-8"))
        test_state = state["tests"][0]
        steps = test_state["workflow"]["steps"]
        steps_by_type = {step["stepType"]: step for step in steps}
        published = json.loads((analysis_directory / "analysis_result.json").read_text(encoding="utf-8"))
        test_result = published["testResults"][0]

        self.assertEqual(result["status"], "COMPLETED")
        self.assertEqual(test_state["analysisStatus"], "COMPLETED")
        self.assertEqual(test_result["validation"], {"status": "NOT_PERFORMED", "coverage": None})
        self.assertEqual(steps_by_type["DESCRIPTION"]["stepStatus"], "SKIPPED")
        self.assertEqual(steps_by_type["VALIDATE_TEST_CASE"]["stepStatus"], "SKIPPED")
        self.assertEqual(steps_by_type["VALIDATE_TEST_CASE"]["output"], {"matrix": []})
        self.assertTrue((analysis_directory / steps_by_type["DESCRIPTION"]["resultRef"]).is_file())
        self.assertTrue((analysis_directory / steps_by_type["VALIDATE_TEST_CASE"]["resultRef"]).is_file())
        self.assertEqual(
            [stage for stage, _ in llm.calls],
            ["ANALYZE_EXECUTION", "CLASSIFY_FAILURE", "PUBLISH"],
        )
        description_result = json.loads(
            (analysis_directory / steps_by_type["DESCRIPTION"]["resultRef"]).read_text(encoding="utf-8")
        )
        validation_result = json.loads(
            (analysis_directory / steps_by_type["VALIDATE_TEST_CASE"]["resultRef"]).read_text(encoding="utf-8")
        )
        self.assertEqual(description_result["stepStatus"], "SKIPPED")
        self.assertEqual(description_result["output"], {"inputRefs": []})
        self.assertTrue(description_result["stepCommitted"])
        self.assertEqual(validation_result["stepStatus"], "SKIPPED")
        self.assertEqual(validation_result["output"], {"matrix": []})
        self.assertTrue(validation_result["stepCommitted"])
        self.assertEqual(
            test_result["diagnosis"]["alternativeHypotheses"][0]["summary"],
            "A service-side issue remains a possibility.",
        )
        description_tasks = [task for task in state["tasks"] if task["actionType"] == "GENERATE_DESCRIPTION"]
        self.assertEqual(len(description_tasks), 1)
        description_task = description_tasks[0]
        self.assertEqual(description_task["taskType"], "TEST_DESCRIPTION_GENERATION")
        self.assertEqual(description_task["category"], None)
        self.assertEqual(description_task["evidenceRefs"], [])
        self.assertTrue((analysis_directory / description_task["requestRef"]).is_file())
        self.assertEqual(published["tasks"], state["tasks"])
        self.assertIn(
            description_task["taskId"],
            (analysis_directory / "analysis_report.md").read_text(encoding="utf-8"),
        )
        self.assertEqual(llm.calls[0][1]["context"]["validationResult"], {"matrix": []})
        self.assertIn("специальный этап TERA `ANALYZE_EXECUTION`", llm.prompts[0][1])
        self.assertIn("специальный этап TERA `CLASSIFY_FAILURE`", llm.prompts[1][1])
        self.assertIn("один шаг TERA: PUBLISH", llm.prompts[2][1])
        self.assertNotIn("специальный этап TERA", llm.prompts[2][1])
        self.assertIn("test source", llm.calls[0][1]["context"]["inputs"]["testCase"])
        self.assertEqual(json.loads(llm.calls[0][1]["context"]["inputs"]["testRunReport"])["name"], "TC-A")

    def test_not_validated_and_solution_issue_create_context_and_report_tasks(self) -> None:
        evidence_refs = [
            _evidence(f"inputs/tests/TC-A/testRunReport/{index}.json", f"evidence-task-{index:03d}")
            for index in range(18)
        ]

        class TaskLLM(FakeLLM):
            def send(
                self,
                prompt: str,
                context: Mapping[str, Any] | str,
                *,
                step_type: str | None = None,
                response_format: dict[str, Any] | None = None,
            ) -> str:
                response = json.loads(
                    super().send(
                        prompt,
                        context,
                        step_type=step_type,
                        response_format=response_format,
                    )
                )
                if step_type == "VALIDATE_TEST_CASE":
                    response["output"]["matrix"] = [
                        {
                            "requirementId": "REQ-001",
                            "criterion": "ASSERTIONS",
                            "mandatory": True,
                            "severity": "MAJOR",
                            "requirement": {
                                "source": "TestDescription",
                                "description": "The response status is asserted.",
                                "sourceRefs": [
                                    {
                                        "file": "inputs/tests/TC-A/testDescription/TC-A.md",
                                        "startLine": 1,
                                        "endLine": 1,
                                    }
                                ],
                            },
                            "testCaseImplementation": {"description": "The test does not assert the status."},
                            "testCaseRefs": [{"file": "inputs/tests/TC-A/testCase/TC-A.py"}],
                            "expectedBehavior": "HTTP 200",
                            "actualBehavior": {"status": "AVAILABLE", "description": "No status assertion."},
                            "matchStatus": "MISMATCH",
                            "evidenceRefs": evidence_refs,
                            "reasoning": "The mandatory response assertion is missing.",
                            "missingInformation": [],
                        }
                    ]
                elif step_type == "CLASSIFY_FAILURE":
                    response["output"]["diagnosis"] = {
                        "failureCategory": "SOLUTION_ISSUE",
                        "rootCause": {
                            "summary": "The service returned an unexpected server error.",
                            "confidence": 0.9,
                            "status": "SUPPORTED",
                        },
                        "confirmedCauses": [],
                        "evidenceRefs": evidence_refs,
                        "alternativeHypotheses": [],
                    }
                elif step_type == "PUBLISH":
                    if "Сохраняй `currentState.tasks` в `analysisResult.tasks`" not in prompt:
                        raise AssertionError("PUBLISH prompt must preserve saved task fields.")
                    for task in response["output"]["analysisResult"]["tasks"]:
                        task["evidenceRefs"].append(
                            _evidence("inputs/tests/TC-A/testRunReport/llm-added.json", "evidence-llm-added")
                        )
                return json.dumps(response)

        self.summary_data["test_details"] = [{"status": "FAILED", "test_name": "TC-A"}]
        self.summary.write_text(json.dumps(self.summary_data), encoding="utf-8")
        result = self._runner(FakeResolver(), TaskLLM()).start(str(self.summary))

        analysis_directory = Path(result["analysisDirectory"])
        state = json.loads((analysis_directory / "analysis-context.json").read_text(encoding="utf-8"))
        published = json.loads((analysis_directory / "analysis_result.json").read_text(encoding="utf-8"))
        self.assertEqual(
            {task["actionType"] for task in state["tasks"]},
            {"REPAIR_TEST", "TRIAGE_SOLUTION_ISSUE"},
        )
        self.assertEqual(published["tasks"], state["tasks"])
        repair = next(task for task in state["tasks"] if task["actionType"] == "REPAIR_TEST")
        triage = next(task for task in state["tasks"] if task["actionType"] == "TRIAGE_SOLUTION_ISSUE")
        self.assertEqual(repair["category"], "AUTO_TEST_ISSUE")
        self.assertEqual(repair["reason"], "The mandatory response assertion is missing.")
        self.assertEqual(repair["evidenceRefs"], evidence_refs)
        self.assertEqual(triage["evidenceRefs"], evidence_refs)
        for task in (repair, triage):
            self.assertEqual(
                task["request"]["context"]["testDescriptionPath"],
                "descriptions/TC-A.md",
            )
            self.assertNotIn("testDescription", task["request"]["context"])
            self.assertNotIn("Must pass.", json.dumps(task["request"]))
        self.assertEqual(triage["category"], "SOLUTION_ISSUE")
        self.assertEqual(triage["request"]["context"]["evidenceRefs"], evidence_refs)
        self.assertTrue((analysis_directory / triage["requestRef"]).is_file())
        self.assertEqual(
            json.loads((analysis_directory / triage["requestRef"]).read_text(encoding="utf-8")),
            triage["request"],
        )
        report = (analysis_directory / "analysis_report.md").read_text(encoding="utf-8")
        self.assertIn(repair["taskId"], report)
        self.assertIn(triage["taskId"], report)

    def test_multiple_issues_do_not_create_solution_triage_task(self) -> None:
        evidence_a = _evidence("inputs/tests/TC-A/testRunReport/run.json", "evidence-multiple-001")
        evidence_b = _evidence("inputs/tests/TC-A/testCase/TC-A.py", "evidence-multiple-002")

        class MultipleIssueLLM(FakeLLM):
            def send(self, prompt: str, context: Mapping[str, Any] | str, **kwargs: Any) -> str:
                response = json.loads(super().send(prompt, context, **kwargs))
                if kwargs.get("step_type") == "CLASSIFY_FAILURE":
                    response["output"]["diagnosis"] = {
                        "failureCategory": "MULTIPLE_ISSUES",
                        "rootCause": None,
                        "confirmedCauses": [
                            {
                                "category": "AUTO_TEST_ISSUE",
                                "summary": "A test issue.",
                                "evidenceRefs": [evidence_a],
                            },
                            {
                                "category": "SOLUTION_ISSUE",
                                "summary": "A solution issue.",
                                "evidenceRefs": [evidence_b],
                            },
                        ],
                        "evidenceRefs": [evidence_a, evidence_b],
                        "alternativeHypotheses": [],
                    }
                return json.dumps(response)

        self.summary_data["test_details"] = [{"status": "FAILED", "test_name": "TC-A"}]
        self.summary.write_text(json.dumps(self.summary_data), encoding="utf-8")
        result = self._runner(FakeResolver(), MultipleIssueLLM()).start(str(self.summary))
        state = json.loads((Path(result["analysisDirectory"]) / "analysis-context.json").read_text(encoding="utf-8"))

        self.assertFalse(any(task["actionType"] == "TRIAGE_SOLUTION_ISSUE" for task in state["tasks"]))

    def test_resume_reuses_skipped_description_and_validation_steps(self) -> None:
        class FailFirstAnalysisLLM(FakeLLM):
            def __init__(self) -> None:
                super().__init__()
                self.failed = False

            def send(self, *args: Any, **kwargs: Any) -> str:
                if kwargs.get("step_type") == "ANALYZE_EXECUTION" and not self.failed:
                    self.failed = True
                    raise ValueError("temporary LLM failure")
                return super().send(*args, **kwargs)

        self.summary_data["test_details"] = [{"status": "FAILED", "test_name": "TC-A"}]
        self.summary.write_text(json.dumps(self.summary_data), encoding="utf-8")
        llm = FailFirstAnalysisLLM()
        runner = self._runner(TwoInputResolver(), llm, continue_if_test_description_not_found=True)
        initial_result = runner.start(str(self.summary))
        self.assertEqual(initial_result["status"], "PARTIAL")
        state_path = next(next((self.root / "analysis").iterdir()).iterdir()) / "analysis-context.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        analysis_id = state["identity"]["analysisId"]
        calls_before_resume = [stage for stage, _ in llm.calls]

        result = runner.resume(analysis_id)

        self.assertEqual(result["status"], "COMPLETED")
        self.assertEqual(
            [stage for stage, _ in llm.calls],
            calls_before_resume + ["ANALYZE_EXECUTION", "CLASSIFY_FAILURE", "PUBLISH"],
        )
        resumed_state = json.loads(state_path.read_text(encoding="utf-8"))
        description_tasks = [task for task in resumed_state["tasks"] if task["actionType"] == "GENERATE_DESCRIPTION"]
        self.assertEqual(len(description_tasks), 1)
        self.assertEqual(
            [step["stepStatus"] for step in resumed_state["tests"][0]["workflow"]["steps"][:5]],
            ["COMPLETED", "COMPLETED", "SKIPPED", "SKIPPED", "COMPLETED"],
        )

    def test_resume_rejects_skipped_steps_when_continuation_is_disabled(self) -> None:
        class FailFirstAnalysisLLM(FakeLLM):
            def __init__(self) -> None:
                super().__init__()
                self.failed = False

            def send(self, *args: Any, **kwargs: Any) -> str:
                if kwargs.get("step_type") == "ANALYZE_EXECUTION" and not self.failed:
                    self.failed = True
                    raise ValueError("temporary LLM failure")
                return super().send(*args, **kwargs)

        self.summary_data["test_details"] = [{"status": "FAILED", "test_name": "TC-A"}]
        self.summary.write_text(json.dumps(self.summary_data), encoding="utf-8")
        llm = FailFirstAnalysisLLM()
        project_root = self.root / "continuation-disabled-project"
        config_path = project_root / "config" / "config.yaml"
        config_path.parent.mkdir(parents=True)
        config_path.write_text(
            "cloud_enable: false\nworkflow:\n  continue_if_test_description_not_found: true\n",
            encoding="utf-8",
        )
        runner = WorkflowRunner(
            analysis_root=self.root / "analysis",
            project_root=project_root,
            input_resolver=TwoInputResolver(),
            llm_client=llm,
        )
        initial_result = runner.start(str(self.summary))
        self.assertEqual(initial_result["status"], "PARTIAL")
        state_path = next(next((self.root / "analysis").iterdir()).iterdir()) / "analysis-context.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        analysis_id = state["identity"]["analysisId"]
        config_path.write_text(
            "cloud_enable: false\nworkflow:\n  continue_if_test_description_not_found: false\n",
            encoding="utf-8",
        )
        disabled_runner = WorkflowRunner(
            analysis_root=self.root / "analysis",
            project_root=project_root,
            input_resolver=TwoInputResolver(),
            llm_client=llm,
        )
        state["runContext"]["configHash"] = disabled_runner._file_hash(config_path)
        state_path.write_text(json.dumps(state), encoding="utf-8")

        with self.assertRaisesRegex(WorkflowError, "Skipped workflow steps require"):
            disabled_runner.resume(analysis_id)

    def test_resume_accepts_legacy_config_hash_when_continuation_uses_default_false(self) -> None:
        class FailFirstAnalysisLLM(FakeLLM):
            def __init__(self) -> None:
                super().__init__()
                self.failed = False

            def send(self, *args: Any, **kwargs: Any) -> str:
                if kwargs.get("step_type") == "ANALYZE_EXECUTION" and not self.failed:
                    self.failed = True
                    raise ValueError("temporary LLM failure")
                return super().send(*args, **kwargs)

        self.summary_data["test_details"] = [{"status": "FAILED", "test_name": "TC-A"}]
        self.summary.write_text(json.dumps(self.summary_data), encoding="utf-8")
        project_root = self.root / "legacy-config-project"
        config_path = project_root / "config" / "config.yaml"
        config_path.parent.mkdir(parents=True)
        legacy_config = "cloud_enable: false\n"
        config_path.write_text(legacy_config, encoding="utf-8")
        llm = FailFirstAnalysisLLM()
        runner = WorkflowRunner(
            analysis_root=self.root / "analysis",
            project_root=project_root,
            input_resolver=FakeResolver(),
            llm_client=llm,
        )
        initial_result = runner.start(str(self.summary))
        self.assertEqual(initial_result["status"], "PARTIAL")
        state_path = next(next((self.root / "analysis").iterdir()).iterdir()) / "analysis-context.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        legacy_hash = "sha256:" + hashlib.sha256(config_path.read_bytes()).hexdigest()
        state["runContext"]["configHash"] = legacy_hash
        state_path.write_text(json.dumps(state), encoding="utf-8")
        config_path.write_text(
            legacy_config + "workflow:\n  continue_if_test_description_not_found: false\n",
            encoding="utf-8",
        )
        normalized_config = config_path.read_bytes().replace(
            b"workflow:\r\n  continue_if_test_description_not_found: false\r\n",
            b"",
        )
        normalized_config = normalized_config.replace(
            b"workflow:\n  continue_if_test_description_not_found: false\n",
            b"",
        )
        self.assertEqual("sha256:" + hashlib.sha256(normalized_config).hexdigest(), legacy_hash)

        resumed = runner.resume(state["identity"]["analysisId"])

        self.assertEqual(resumed["status"], "COMPLETED")

    def test_resume_ignores_thread_pool_size_change(self) -> None:
        class FailFirstAnalysisLLM(FakeLLM):
            failed = False

            def send(self, *args: Any, **kwargs: Any) -> str:
                if kwargs.get("step_type") == "ANALYZE_EXECUTION" and not self.failed:
                    self.failed = True
                    raise ValueError("temporary LLM failure")
                return super().send(*args, **kwargs)

        self.summary_data["test_details"] = [{"status": "FAILED", "test_name": "TC-A"}]
        self.summary.write_text(json.dumps(self.summary_data), encoding="utf-8")
        project_root = self.root / "pool-config-project"
        config_path = project_root / "config" / "config.yaml"
        config_path.parent.mkdir(parents=True)
        config_path.write_text("cloud_enable: false\nworkflow:\n  thread_pool_size: 1\n", encoding="utf-8")
        llm = FailFirstAnalysisLLM()
        runner = WorkflowRunner(
            analysis_root=self.root / "analysis",
            project_root=project_root,
            input_resolver=FakeResolver(),
            llm_client=llm,
        )
        started = runner.start(str(self.summary))
        config_path.write_text("cloud_enable: false\nworkflow:\n  thread_pool_size: 4\n", encoding="utf-8")

        resumed = runner.resume(started["analysisId"])

        self.assertEqual(resumed["status"], "COMPLETED")

    def test_source_resolution_errors_are_not_treated_as_missing_description(self) -> None:
        class ErrorResolver(TwoInputResolver):
            def resolve_test_description(
                self,
                test_case: InputFile | None,
                test: Mapping[str, Any],
                summary: Mapping[str, Any],
            ) -> None:
                del test_case, test, summary
                raise RuntimeError("source access denied")

        self.summary_data["test_details"] = [{"status": "FAILED", "test_name": "TC-A"}]
        self.summary.write_text(json.dumps(self.summary_data), encoding="utf-8")
        runner = self._runner(ErrorResolver(), FakeLLM(), continue_if_test_description_not_found=True)

        result = runner.start(str(self.summary))
        self.assertEqual(result["status"], "PARTIAL")
        self.assertEqual(result["analysisResult"]["testResults"][0]["analysisStatus"], "FAILED")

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

            def resolve_test_description(
                self,
                test_case: InputFile | None,
                test: Mapping[str, Any],
                summary: Mapping[str, Any],
            ) -> InputFile:
                raise AssertionError("DESCRIPTION must not run without a TestCase")

        self.summary_data["test_details"] = [{"status": "FAILED", "test_name": "TC-A"}]
        self.summary.write_text(json.dumps(self.summary_data), encoding="utf-8")
        resolver = MissingTestCaseResolver()
        llm = FakeLLM()

        result = self._runner(resolver, llm).start(str(self.summary))

        state = json.loads((Path(result["analysisDirectory"]) / "analysis-context.json").read_text(encoding="utf-8"))
        steps = state["tests"][0]["workflow"]["steps"]
        self.assertEqual(result["status"], "WAITING_FOR_DATA")
        self.assertEqual(resolver.calls, ["TEST_RUN", "TEST_CASE"])
        self.assertEqual(
            [step["stepStatus"] for step in steps[:3]],
            ["COMPLETED", "WAITING_FOR_DATA", "PENDING"],
        )
        self.assertIsNone(state["checkpoint"]["activeStepId"])
        self.assertEqual(state["resume"]["resumeFromStepId"], steps[1]["stepId"])
        self.assertEqual([stage for stage, _ in llm.calls], ["PUBLISH"])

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
