"""Internal progress events and human-readable workflow reporting."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Protocol, TextIO


class WorkflowEventType(str, Enum):
    """Progress event types; these are not analysis-state statuses."""

    ANALYSIS_STARTED = "ANALYSIS_STARTED"
    PHASE_STARTED = "PHASE_STARTED"
    PHASE_COMPLETED = "PHASE_COMPLETED"
    PHASE_FAILED = "PHASE_FAILED"
    ARTIFACT_CREATED = "ARTIFACT_CREATED"
    LLM_REQUEST_STARTED = "LLM_REQUEST_STARTED"
    LLM_RESPONSE_RECEIVED = "LLM_RESPONSE_RECEIVED"
    TEST_STARTED = "TEST_STARTED"
    TEST_COMPLETED = "TEST_COMPLETED"
    ANALYSIS_WAITING_FOR_DATA = "ANALYSIS_WAITING_FOR_DATA"
    ANALYSIS_COMPLETED = "ANALYSIS_COMPLETED"
    ANALYSIS_CANCELLED = "ANALYSIS_CANCELLED"


@dataclass(frozen=True)
class WorkflowEvent:
    """A user-displayable update emitted by the workflow orchestrator."""

    event_type: WorkflowEventType
    message: str
    phase: str | None = None
    analysis_id: str | None = None
    test_case_id: str | None = None
    test_index: int | None = None
    test_total: int | None = None
    result_summary: str | None = None
    next_step: str | None = None
    error: str | None = None
    occurred_at: datetime | None = None
    analysis_directory: str | None = None


class WorkflowEventReporter(Protocol):
    """Render workflow events without influencing workflow execution."""

    def report(self, event: WorkflowEvent) -> None:
        """Display one event to the user."""


def format_workflow_event(event: WorkflowEvent) -> str:
    """Format one event as a concise, single-line human-readable message."""
    timestamp = event.occurred_at or datetime.now().astimezone()
    prefix = timestamp.strftime("[%H:%M:%S]")
    message = " ".join(event.message.split())
    if event.event_type is WorkflowEventType.TEST_STARTED:
        position = (
            f"{event.test_index}/{event.test_total}"
            if event.test_index is not None and event.test_total is not None
            else "?/?"
        )
        line = f"{prefix} [TEST {position}] {message}"
    elif event.phase:
        visible_phase = (
            "PREPARE"
            if event.phase in {"TEST_RUN", "TEST_CASE", "DESCRIPTION"}
            else event.phase
        )
        line = f"{prefix} [{visible_phase}] {message}"
    else:
        line = f"{prefix} {message}"
    details = [line]
    if event.result_summary:
        details.append(" ".join(event.result_summary.split()))
    if event.next_step:
        details.append(f"Следующий шаг: {' '.join(event.next_step.split())}")
    if event.error:
        details.append(" ".join(event.error.split()))
    return " — ".join(details)


class ConsoleReporter:
    """Write concise workflow progress to stderr, keeping stdout protocol-safe."""

    def __init__(self, stream: TextIO | None = None) -> None:
        self._stream = stream

    def report(self, event: WorkflowEvent) -> None:
        stream = self._stream if self._stream is not None else sys.stderr
        stream.write(f"{format_workflow_event(event)}\n")
        stream.flush()
