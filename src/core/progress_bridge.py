"""Persist workflow events and project them into Progress Tool state."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from src.core.workflow_events import (
    WorkflowEvent,
    WorkflowEventReporter,
    WorkflowEventType,
)

_LOGGER = logging.getLogger("tera")
_STATE_VERSION = 3
_LOCK_TIMEOUT_SECONDS = 5.0
_LOCK_STALE_SECONDS = 15.0
_PHASE_TITLES = {
    "PREPARE_SUMMARY": "Подготовка summary",
    "PROCESS_TESTS": "Очередь тестов",
    "TEST_RUN": "Загрузка отчёта TestRun",
    "TEST_CASE": "Загрузка TestCase",
    "DESCRIPTION": "Загрузка TestDescription",
    "PREPARE": "Подготовка входов теста",
    "VALIDATE_TEST_CASE": "Проверка TestCase",
    "ANALYZE_EXECUTION": "Анализ выполнения",
    "CLASSIFY_FAILURE": "Классификация ошибки",
    "PUBLISH": "Публикация результата",
    "REPORT": "Формирование Markdown-отчёта",
}


class ProgressBridgeReporter(WorkflowEventReporter):
    """Write a JSONL event journal and update Progress Tool's shared state."""

    def __init__(
        self,
        *,
        analysis_root: str | Path,
        state_path: str | Path | None = None,
        session_id: str | None = None,
    ) -> None:
        self._analysis_root = Path(analysis_root).expanduser().resolve()
        self._state_path = (
            Path(state_path).expanduser() if state_path else _default_state_path()
        )
        self._session_id = _resolve_session_id(session_id)
        self._analysis_id: str | None = None
        self._analysis_directory: Path | None = None
        self._pending_events: list[WorkflowEvent] = []
        self._test_titles: dict[str, str] = {}

    def report(self, event: WorkflowEvent) -> None:
        """Record an event without allowing bridge failures to affect TERA."""
        if event.analysis_id is not None:
            if self._analysis_id is not None and event.analysis_id != self._analysis_id:
                _LOGGER.warning(
                    "Progress bridge ignored an event for a different analysis."
                )
                return
            self._analysis_id = event.analysis_id
            if event.analysis_directory is not None:
                try:
                    self._analysis_directory = self._validated_analysis_directory(
                        event.analysis_id, event.analysis_directory
                    )
                except (OSError, ValueError) as exc:
                    _LOGGER.warning(
                        "Invalid analysis directory for workflow events (%s).",
                        type(exc).__name__,
                    )
        elif self._analysis_id is None:
            self._pending_events.append(event)
            return

        events = [*self._pending_events, event]
        self._pending_events.clear()
        for pending_event in events:
            try:
                self._append_event(pending_event)
            except Exception as exc:
                _LOGGER.warning(
                    "Cannot append workflow event to JSONL (%s); workflow continues.",
                    type(exc).__name__,
                )
            try:
                self._project_event(pending_event)
            except Exception as exc:
                _LOGGER.warning(
                    "Cannot update Progress Tool state (%s); workflow continues.",
                    type(exc).__name__,
                )

    def _append_event(self, event: WorkflowEvent) -> None:
        if self._analysis_id is None:
            return
        if "/" in self._analysis_id or "\\" in self._analysis_id:
            raise ValueError("Analysis ID cannot contain path separators.")
        try:
            if str(uuid.UUID(self._analysis_id)) != self._analysis_id:
                raise ValueError("Analysis ID must be a canonical lowercase UUID.")
        except ValueError as exc:
            raise ValueError("Analysis ID must be a canonical UUID.") from exc
        analysis_directory = self._analysis_root / self._analysis_id
        if self._analysis_directory is not None:
            analysis_directory = self._analysis_directory
        if analysis_directory.is_symlink():
            raise ValueError("Refusing to write workflow events through a symlink.")
        event_path = analysis_directory / "workflow-events.jsonl"
        if event_path.is_symlink():
            raise ValueError("Refusing to append workflow events through a symlink.")
        timestamp = event.occurred_at or datetime.now(timezone.utc)
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
        record = {
            "eventType": event.event_type.value,
            "occurredAt": timestamp.astimezone(timezone.utc).isoformat(),
            "message": event.message,
            "phase": event.phase,
            "analysisId": event.analysis_id or self._analysis_id,
            "testCaseId": event.test_case_id,
            "testIndex": event.test_index,
            "testTotal": event.test_total,
            "resultSummary": event.result_summary,
            "nextStep": event.next_step,
            "error": event.error,
        }
        line = (
            json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        with event_path.open("ab") as event_file:
            event_file.write(line)
            event_file.flush()

    def _validated_analysis_directory(
        self, analysis_id: str, directory: str
    ) -> Path:
        """Accept only the given analysis directory below the configured root."""
        candidate = Path(directory).expanduser()
        if candidate.name != analysis_id:
            raise ValueError("Analysis directory must be named after the analysis ID.")
        if candidate.is_symlink() or candidate.parent.is_symlink():
            raise ValueError("Analysis directory cannot be a symlink.")
        resolved = candidate.resolve()
        if not resolved.is_relative_to(self._analysis_root):
            raise ValueError("Analysis directory must be inside the analysis root.")
        if candidate.parent.parent.resolve() != self._analysis_root:
            raise ValueError("Analysis directory must be directly below a date directory.")
        return resolved

    def _project_event(self, event: WorkflowEvent) -> None:
        if self._analysis_id is None:
            return
        analysis_id = self._analysis_id
        root_id = _root_entry_id(analysis_id)
        root_status = "running"
        if event.event_type is WorkflowEventType.ANALYSIS_WAITING_FOR_DATA:
            root_status = "waiting"
        elif (
            event.event_type is WorkflowEventType.PHASE_FAILED
            and event.phase != "REPORT"
        ):
            root_status = "error"
        elif event.event_type is WorkflowEventType.ANALYSIS_COMPLETED:
            root_status = "done"

        updates: list[dict[str, Any]] = [
            {
                "id": root_id,
                "status": root_status,
                "title": f"Анализ TERA: {analysis_id}",
                "detail": event.message,
                "progress": 1.0 if root_status == "done" else None,
                "parentId": None,
            }
        ]

        if event.phase in {"PREPARE_SUMMARY", "PROCESS_TESTS", "PUBLISH", "REPORT"}:
            phase_id = _analysis_phase_entry_id(analysis_id, event.phase)
            phase_status = _status_for_event(event)
            if event.event_type is WorkflowEventType.PHASE_STARTED:
                progress: float | None = 0.0
            elif event.event_type is WorkflowEventType.PHASE_COMPLETED:
                progress = 1.0
            else:
                progress = None
            phase_update: dict[str, Any] = {
                "id": phase_id,
                "status": phase_status,
                "title": _PHASE_TITLES.get(event.phase, event.phase),
                "detail": event.message,
                "parentId": root_id,
            }
            if progress is not None:
                phase_update["progress"] = progress
            if event.phase == "PROCESS_TESTS" and event.test_index is not None:
                phase_update["progress"] = _queue_progress(event)
            updates.append(phase_update)

        if event.test_case_id:
            if event.event_type is WorkflowEventType.TEST_STARTED:
                self._test_titles[event.test_case_id] = event.message
            test_id = _test_entry_id(analysis_id, event.test_case_id)
            process_id = _analysis_phase_entry_id(analysis_id, "PROCESS_TESTS")
            test_status = "running"
            if event.event_type is WorkflowEventType.TEST_COMPLETED:
                test_status = "done"
            elif event.event_type is WorkflowEventType.ANALYSIS_WAITING_FOR_DATA:
                test_status = "waiting"
            elif event.event_type is WorkflowEventType.PHASE_FAILED:
                test_status = "error"
            updates.append(
                {
                    "id": test_id,
                    "status": test_status,
                    "title": self._test_titles.get(
                        event.test_case_id, f"Тест {event.test_case_id}"
                    ),
                    "detail": event.message,
                    "parentId": process_id,
                }
            )
            if event.event_type is WorkflowEventType.TEST_STARTED:
                updates.append(
                    {
                        "id": process_id,
                        "status": "running",
                        "title": _PHASE_TITLES["PROCESS_TESTS"],
                        "detail": event.message,
                        "progress": _queue_progress(event),
                        "parentId": root_id,
                    }
                )
            elif event.event_type is WorkflowEventType.TEST_COMPLETED:
                updates.append(
                    {
                        "id": process_id,
                        "status": "running",
                        "title": _PHASE_TITLES["PROCESS_TESTS"],
                        "detail": event.message,
                        "progress": _queue_progress(event),
                        "parentId": root_id,
                    }
                )

            if event.phase and event.phase not in {
                "PREPARE_SUMMARY",
                "PROCESS_TESTS",
                "PUBLISH",
                "REPORT",
            }:
                phase_id = _test_phase_entry_id(
                    analysis_id, event.test_case_id, event.phase
                )
                phase_update = {
                    "id": phase_id,
                    "status": _status_for_event(event),
                    "title": _PHASE_TITLES.get(event.phase, event.phase),
                    "detail": event.message,
                    "parentId": test_id,
                }
                if event.event_type is WorkflowEventType.PHASE_STARTED:
                    phase_update["progress"] = 0.0
                elif event.event_type is WorkflowEventType.PHASE_COMPLETED:
                    phase_update["progress"] = 1.0
                updates.append(phase_update)

            if event.event_type is WorkflowEventType.ANALYSIS_WAITING_FOR_DATA:
                updates.append(
                    {
                        "id": process_id,
                        "status": "waiting",
                        "title": _PHASE_TITLES["PROCESS_TESTS"],
                        "detail": event.message,
                        "parentId": root_id,
                    }
                )
            elif event.event_type is WorkflowEventType.PHASE_FAILED:
                updates.append(
                    {
                        "id": process_id,
                        "status": "error",
                        "title": _PHASE_TITLES["PROCESS_TESTS"],
                        "detail": event.message,
                        "parentId": root_id,
                    }
                )

        elif event.event_type is WorkflowEventType.PHASE_FAILED and event.phase:
            phase_id = _analysis_phase_entry_id(analysis_id, event.phase)
            updates.append(
                {
                    "id": phase_id,
                    "status": "error",
                    "title": _PHASE_TITLES.get(event.phase, event.phase),
                    "detail": event.message,
                    "parentId": root_id
                    if event.phase in {"PREPARE_SUMMARY", "PROCESS_TESTS", "PUBLISH", "REPORT"}
                    else _analysis_phase_entry_id(analysis_id, "PROCESS_TESTS"),
                }
            )

        self._write_state_updates(updates)

    def _write_state_updates(self, updates: list[dict[str, Any]]) -> None:
        state_path = self._state_path.absolute()
        state_path.parent.mkdir(parents=True, exist_ok=True)
        if state_path.suffix.lower() != ".json":
            raise ValueError("Progress state path must have a .json extension.")
        if state_path.is_symlink():
            raise ValueError("Refusing to write Progress Tool state through a symlink.")

        lock_path = state_path.with_name(state_path.name + ".lock")
        lock_fd = _acquire_lock(lock_path)
        try:
            state = _read_state_for_update(state_path)
            entries = state.setdefault("entries", {})
            if not isinstance(entries, dict):
                raise ValueError("Progress state entries must be a JSON object.")
            now = int(time.time() * 1000)
            for update in updates:
                entry_id = update["id"]
                key = _storage_key(entry_id, self._session_id)
                previous = entries.get(key)
                if not isinstance(previous, dict):
                    previous = {}
                status = update["status"]
                was_terminal = previous.get("status") in {"done", "error"}
                restarting = was_terminal and status in {"running", "waiting", "pending"}
                entry = {
                    **previous,
                    "id": entry_id,
                    "status": status,
                    "title": update["title"],
                    "detail": update.get("detail", None)
                    if "detail" in update
                    else previous.get("detail"),
                    "progress": update.get("progress")
                    if "progress" in update
                    else (None if restarting else previous.get("progress")),
                    "parentId": update.get("parentId", previous.get("parentId")),
                    "startedAt": now if restarting else previous.get("startedAt", now),
                    "createdAt": previous.get("createdAt", now),
                    "updatedAt": now,
                }
                if self._session_id:
                    entry["sessionId"] = self._session_id
                else:
                    entry.pop("sessionId", None)
                if status == "done" and "progress" not in update:
                    entry["progress"] = 1.0
                if status in {"running", "waiting", "pending"}:
                    entry.pop("dismissed", None)
                entries[key] = entry
                if status == "done":
                    _cascade_close_descendants(
                        entries,
                        entry_id,
                        self._session_id,
                        now,
                    )
            state["version"] = max(
                _STATE_VERSION,
                state.get("version", _STATE_VERSION)
                if isinstance(state.get("version", _STATE_VERSION), int)
                else _STATE_VERSION,
            )
            _atomic_write_json(state_path, state)
        finally:
            os.close(lock_fd)
            try:
                lock_path.unlink()
            except FileNotFoundError:
                pass


def _default_state_path() -> Path:
    configured = os.environ.get("PROGRESS_STATE_PATH")
    if configured:
        return Path(configured).expanduser()
    home = os.environ.get("HOME") or os.environ.get("USERPROFILE")
    if home:
        return Path(home).expanduser() / ".opencode-progress-state.json"
    return Path(tempfile.gettempdir()) / ".opencode-progress-state.json"


def _resolve_session_id(session_id: str | None) -> str | None:
    selected = session_id or os.environ.get("PROGRESS_SESSION_ID") or os.environ.get(
        "OPENCODE_SESSION_ID"
    )
    return selected.strip() if isinstance(selected, str) and selected.strip() else None


def _root_entry_id(analysis_id: str) -> str:
    return f"tera-analysis-{analysis_id}"


def _analysis_phase_entry_id(analysis_id: str, phase: str) -> str:
    return f"tera-{analysis_id}-{phase.lower()}"


def _test_entry_id(analysis_id: str, test_case_id: str) -> str:
    digest = hashlib.sha256(test_case_id.encode("utf-8")).hexdigest()[:16]
    return f"tera-{analysis_id}-test-{digest}"


def _test_phase_entry_id(analysis_id: str, test_case_id: str, phase: str) -> str:
    return f"{_test_entry_id(analysis_id, test_case_id)}-{phase.lower()}"


def _storage_key(entry_id: str, session_id: str | None) -> str:
    return f"{session_id}:{entry_id}" if session_id else entry_id


def _cascade_close_descendants(
    entries: dict[str, Any],
    parent_id: str,
    session_id: str | None,
    now: int,
) -> None:
    frontier = [parent_id]
    visited = {parent_id}
    for _ in range(10):
        next_frontier: list[str] = []
        for child in entries.values():
            if not isinstance(child, dict):
                continue
            if child.get("parentId") not in frontier:
                continue
            if (child.get("sessionId") or None) != session_id:
                continue
            child_id = child.get("id")
            if not isinstance(child_id, str) or child_id in visited:
                continue
            if child.get("status") in {"done", "error"}:
                continue
            child["status"] = "done"
            child["progress"] = 1.0
            child["detail"] = (
                f"{child['detail']} (auto-closed: parent {parent_id} completed)"
                if child.get("detail")
                else f"auto-closed: parent {parent_id} completed"
            )
            child["updatedAt"] = now
            child["statusUpdatedAt"] = now
            visited.add(child_id)
            next_frontier.append(child_id)
        if not next_frontier:
            return
        frontier = next_frontier


def _status_for_event(event: WorkflowEvent) -> str:
    if event.event_type is WorkflowEventType.PHASE_STARTED:
        return "running"
    if event.event_type is WorkflowEventType.PHASE_COMPLETED:
        return "done"
    if event.event_type is WorkflowEventType.PHASE_FAILED:
        return "error"
    if event.event_type is WorkflowEventType.ANALYSIS_WAITING_FOR_DATA:
        return "waiting"
    return "running"


def _queue_progress(event: WorkflowEvent) -> float | None:
    if event.test_index is None or event.test_total is None or event.test_total <= 0:
        return None
    completed = event.test_index
    if event.event_type is WorkflowEventType.TEST_STARTED:
        completed -= 1
    return min(max(completed / event.test_total, 0.0), 1.0)


def _acquire_lock(lock_path: Path) -> int:
    deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
    while True:
        try:
            return os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            try:
                if time.time() - lock_path.stat().st_mtime > _LOCK_STALE_SECONDS:
                    lock_path.unlink(missing_ok=True)
                    continue
            except FileNotFoundError:
                continue
            if time.monotonic() >= deadline:
                raise TimeoutError("Timed out waiting for the Progress Tool state lock.")
            time.sleep(0.01)


def _read_state_for_update(state_path: Path) -> dict[str, Any]:
    try:
        if state_path.is_symlink():
            raise ValueError("Refusing to write Progress Tool state through a symlink.")
        content = state_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"entries": {}, "version": _STATE_VERSION}
    if not content.strip():
        return {"entries": {}, "version": _STATE_VERSION}
    try:
        state = json.loads(content)
    except json.JSONDecodeError as exc:
        raise ValueError("Progress Tool state file is not valid JSON.") from exc
    if not isinstance(state, dict) or not isinstance(state.get("entries"), dict):
        raise ValueError("Progress Tool state file has no entries object.")
    return state


def _atomic_write_json(path: Path, state: Mapping[str, Any]) -> None:
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            json.dump(state, temporary_file, ensure_ascii=False, indent=2)
            temporary_file.write("\n")
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        os.replace(temporary_path, path)
    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass
