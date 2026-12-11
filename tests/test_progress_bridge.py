from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from src.core.progress_bridge import ProgressBridgeReporter
from src.core.workflow_events import WorkflowEvent, WorkflowEventType


class ProgressBridgeReporterTests(unittest.TestCase):
    def setUp(self) -> None:
        # cleaned up in addCleanup, not by a with block
        self.temp_dir = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.root = Path(self.temp_dir.name)
        self.analysis_root = self.root / "analysis"
        self.state_path = self.root / "progress-state.json"
        self.analysis_id = "12345678-1234-5678-1234-567812345678"
        self.analysis_directory = self.analysis_root / "2026-12-04" / self.analysis_id
        self.analysis_directory.mkdir(parents=True)
        self.reporter = ProgressBridgeReporter(
            analysis_root=self.analysis_root,
            state_path=self.state_path,
            session_id="ses-test",
        )

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_journals_events_and_projects_phases_tests_and_queue_progress(self) -> None:
        events = [
            WorkflowEvent(
                WorkflowEventType.ANALYSIS_STARTED,
                "Анализ начат.",
                occurred_at=datetime(2026, 12, 4, tzinfo=timezone.utc),
            ),
            WorkflowEvent(
                WorkflowEventType.PHASE_STARTED,
                "Начата обработка очереди.",
                phase="PROCESS_TESTS",
                analysis_id=self.analysis_id,
                analysis_directory=str(self.analysis_directory),
                occurred_at=datetime(2026, 12, 4, tzinfo=timezone.utc),
            ),
            WorkflowEvent(
                WorkflowEventType.TEST_STARTED,
                "Проверка входа A",
                analysis_id=self.analysis_id,
                analysis_directory=str(self.analysis_directory),
                test_case_id="test/A",
                test_index=2,
                test_total=4,
                occurred_at=datetime(2026, 12, 4, tzinfo=timezone.utc),
            ),
        ]
        for event in events:
            self.reporter.report(event)

        journal = (self.analysis_directory / "workflow-events.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(journal), len(events))
        self.assertEqual(json.loads(journal[0])["eventType"], "ANALYSIS_STARTED")
        self.assertEqual(json.loads(journal[0])["analysisId"], self.analysis_id)

        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["version"], 3)
        root = state["entries"][f"ses-test:tera-analysis-{self.analysis_id}"]
        queue = state["entries"][f"ses-test:tera-{self.analysis_id}-process_tests"]
        test = next(value for value in state["entries"].values() if value.get("title") == "Проверка входа A")
        self.assertEqual(root["status"], "running")
        self.assertEqual(queue["progress"], 0.25)
        self.assertEqual(test["parentId"], queue["id"])
        self.assertEqual(test["sessionId"], "ses-test")

    def test_completion_marks_analysis_and_children_done(self) -> None:
        self.reporter.report(
            WorkflowEvent(
                WorkflowEventType.ANALYSIS_STARTED,
                "Анализ начат.",
                analysis_id=self.analysis_id,
            )
        )
        self.reporter.report(
            WorkflowEvent(
                WorkflowEventType.PHASE_STARTED,
                "Публикация начата.",
                phase="PUBLISH",
                analysis_id=self.analysis_id,
            )
        )
        self.reporter.report(
            WorkflowEvent(
                WorkflowEventType.ANALYSIS_COMPLETED,
                "Анализ завершён.",
                analysis_id=self.analysis_id,
            )
        )

        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        root = state["entries"][f"ses-test:tera-analysis-{self.analysis_id}"]
        publish = state["entries"][f"ses-test:tera-{self.analysis_id}-publish"]
        self.assertEqual(root["status"], "done")
        self.assertEqual(root["progress"], 1.0)
        self.assertEqual(publish["status"], "done")
        self.assertEqual(publish["progress"], 1.0)

    def test_report_failure_marks_only_report_phase_as_error(self) -> None:
        for event in (
            WorkflowEvent(
                WorkflowEventType.ANALYSIS_STARTED,
                "Анализ начат.",
                analysis_id=self.analysis_id,
                analysis_directory=str(self.analysis_directory),
            ),
            WorkflowEvent(
                WorkflowEventType.PHASE_FAILED,
                "Markdown-отчёт недоступен.",
                phase="REPORT",
                analysis_id=self.analysis_id,
                error="REPORT_GENERATION_FAILED",
            ),
        ):
            self.reporter.report(event)

        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        root = state["entries"][f"ses-test:tera-analysis-{self.analysis_id}"]
        report = state["entries"][f"ses-test:tera-{self.analysis_id}-report"]
        self.assertEqual(root["status"], "running")
        self.assertEqual(report["status"], "error")
        self.assertEqual(report["title"], "Формирование Markdown-отчёта")

    def test_skipped_phase_is_projected_as_completed_progress(self) -> None:
        self.reporter.report(
            WorkflowEvent(
                WorkflowEventType.PHASE_SKIPPED,
                "DESCRIPTION отсутствует.",
                phase="DESCRIPTION",
                analysis_id=self.analysis_id,
                test_case_id="test/A",
            )
        )

        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        phase = next(
            entry
            for entry in state["entries"].values()
            if entry.get("title") == "Загрузка TestDescription"
        )
        self.assertEqual(phase["status"], "done")
        self.assertEqual(phase["progress"], 1.0)

    def test_updates_preserve_unrelated_sessions_and_entries(self) -> None:
        self.state_path.write_text(
            json.dumps(
                {
                    "version": 3,
                    "entries": {
                        "ses-other:task": {
                            "id": "task",
                            "sessionId": "ses-other",
                            "status": "running",
                            "title": "Existing task",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        self.reporter.report(
            WorkflowEvent(
                WorkflowEventType.ANALYSIS_STARTED,
                "Анализ начат.",
                analysis_id=self.analysis_id,
            )
        )

        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertIn("ses-other:task", state["entries"])
        self.assertIn(f"ses-test:tera-analysis-{self.analysis_id}", state["entries"])

    def test_invalid_existing_state_is_not_overwritten(self) -> None:
        self.state_path.write_text("not-json", encoding="utf-8")
        self.reporter.report(
            WorkflowEvent(
                WorkflowEventType.ANALYSIS_STARTED,
                "Анализ начат.",
                analysis_id=self.analysis_id,
            )
        )
        self.assertEqual(self.state_path.read_text(encoding="utf-8"), "not-json")


if __name__ == "__main__":
    unittest.main()
