from __future__ import annotations

import io
import unittest
from datetime import datetime, timezone

from src.core.workflow_events import (
    ConsoleReporter,
    WorkflowEvent,
    WorkflowEventType,
    format_workflow_event,
)


class WorkflowEventsTests(unittest.TestCase):
    def test_console_reporter_writes_timestamped_event_to_stderr_stream(self) -> None:
        stream = io.StringIO()
        reporter = ConsoleReporter(stream)
        event = WorkflowEvent(
            event_type=WorkflowEventType.PHASE_COMPLETED,
            phase="TEST_RUN",
            message="TestRunReport loaded",
            result_summary="Snapshot saved",
            next_step="TEST_CASE",
            occurred_at=datetime(2026, 12, 4, 14, 20, 7, tzinfo=timezone.utc),
        )

        reporter.report(event)

        self.assertEqual(
            stream.getvalue(),
            "[14:20:07] [PREPARE] TestRunReport loaded — Snapshot saved"
            " — Следующий шаг: TEST_CASE\n",
        )

    def test_test_event_includes_queue_position(self) -> None:
        event = WorkflowEvent(
            event_type=WorkflowEventType.TEST_STARTED,
            message="TC-A",
            test_index=2,
            test_total=5,
            occurred_at=datetime(2026, 12, 4, 14, 20, 6, tzinfo=timezone.utc),
        )

        self.assertEqual(
            format_workflow_event(event), "[14:20:06] [TEST 2/5] TC-A"
        )
