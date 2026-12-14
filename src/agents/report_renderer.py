"""Render the final analysis report from the validated result JSON."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from html import escape
from pathlib import Path
from typing import Any

from jinja2 import Environment, StrictUndefined

_TEMPLATE_PATH = Path(__file__).with_name("templates") / "analysis_report.md.j2"
_MISSING_VALUE = "—"
_ENVIRONMENT_PLACEHOLDER = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}")


def render_analysis_report(analysis_result: Mapping[str, Any]) -> str:
    """Render a Russian Markdown report using only published result fields."""
    template_text = _TEMPLATE_PATH.read_text(encoding="utf-8")
    environment = Environment(
        autoescape=False,
        undefined=StrictUndefined,
        keep_trailing_newline=True,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    template = environment.from_string(template_text)
    test_results = analysis_result.get("testResults", [])
    tasks = analysis_result.get("tasks", [])
    rows = [_report_row(item, tasks) for item in test_results]
    return (
        template.render(
            analysis_id=_cell(analysis_result.get("analysisId")),
            analysis_date=_cell(analysis_result.get("analysisDate")),
            analysis_status=_cell(analysis_result.get("analysisStatus")),
            test_count=len(test_results),
            test_results=rows,
        ).rstrip()
        + "\n"
    )


def _report_row(
    test_result: Mapping[str, Any],
    tasks: list[Mapping[str, Any]],
) -> dict[str, str]:
    diagnosis = test_result.get("diagnosis")
    if not isinstance(diagnosis, Mapping):
        diagnosis = {}

    root_cause = diagnosis.get("rootCause")
    if isinstance(root_cause, Mapping) and root_cause.get("summary"):
        cause = _cell(root_cause["summary"])
    else:
        confirmed_causes = diagnosis.get("confirmedCauses", [])
        cause = _list_cell(
            [f"{_cell(item.get('category', ''))} — {_cell(item.get('summary', ''))}" for item in confirmed_causes]
        )

    status = _cell(test_result.get("analysisStatus"))
    if test_result.get("analysisStatus") != "COMPLETED":
        status = f"{status} (test analysis not completed)"

    validation = test_result.get("validation")
    validation_status = validation.get("status") if isinstance(validation, Mapping) else None
    alternatives = diagnosis.get("alternativeHypotheses", [])
    recommendations = test_result.get("recommendations", [])
    recommendation_items = [
        " — ".join(
            str(item[field]) if item[field] is not None else _MISSING_VALUE
            for field in ("priority", "action", "reason")
            if field in item
        )
        for item in recommendations
    ]
    test_case_id = test_result.get("testCaseId")
    missing_information = test_result.get("missingInformation", [])
    related_tasks = [task for task in tasks if task.get("testCaseId") == test_case_id]
    return {
        "test_case_id": _cell(test_result.get("testCaseId")),
        "analysis_status": status,
        "validation_status": _cell(validation_status),
        "failure_category": _cell(diagnosis.get("failureCategory")),
        "cause": cause,
        "alternative_hypotheses": _list_cell(
            [f"{_cell(item.get('category', ''))} — {_cell(item.get('summary', ''))}" for item in alternatives]
        ),
        "recommendations": _numbered_list_cell(recommendation_items),
        "missing_information": _report_missing_information(missing_information),
        "tasks": _report_tasks(related_tasks),
    }


def _report_missing_information(items: list[Mapping[str, Any]]) -> str:
    rendered_items = []
    for item in items:
        details = [f"{_cell(item.get('item'))}: {_cell(item.get('reason'))}"]
        for field in ("required", "correlationId"):
            if field in item and item[field] is not None:
                details.append(f"{field}: {_cell(item[field])}")
        rendered_items.append(" — ".join(details))
    return _list_cell(rendered_items)


def _report_tasks(tasks: list[Mapping[str, Any]]) -> str:
    rendered_tasks = []
    for task in tasks:
        fields = [
            f"<strong>Task ID:</strong> {_cell(task.get('taskId'))}",
            f"<strong>Action:</strong> {_cell(task.get('actionType'))}",
        ]
        for field, label in (
            ("category", "Category"),
            ("reason", "Reason"),
            ("evidenceRefs", "Evidence"),
            ("taskType", "Task type"),
            ("channel", "Channel"),
            ("requestRef", "Request ref"),
            ("targetAgent", "Target agent"),
            ("createdAt", "Created at"),
            ("approvalStatus", "Approval status"),
            ("issueCreationStatus", "Issue creation status"),
            ("issueCreationError", "Issue creation error"),
            ("issueId", "Issue ID"),
            ("issueTitle", "Issue title"),
            ("issueUrl", "Issue URL"),
        ):
            if task.get(field) is not None:
                value = task[field]
                if isinstance(value, (Mapping, list)):
                    value = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                fields.append(f"<strong>{label}:</strong> {_cell(value)}")

        request = task.get("request")
        if isinstance(request, Mapping):
            request_fields = []
            for field in ("taskId", "taskType", "timestamp", "description", "context"):
                if field not in request or request[field] is None:
                    continue
                value = request[field]
                if isinstance(value, (Mapping, list)):
                    value = json.dumps(
                        value,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                request_fields.append(f"{field}: {_cell(value)}")
            if request_fields:
                fields.append("<strong>Request:</strong> " + "; ".join(request_fields))

        rendered_tasks.append("<br>".join(fields))
    return "<br><br>".join(rendered_tasks) if rendered_tasks else _MISSING_VALUE


def _cell(value: Any) -> str:
    """Format one untrusted value as a single Markdown table cell."""
    if value is None or value == "":
        return _MISSING_VALUE
    rendered = escape(str(value), quote=False)
    rendered = _ENVIRONMENT_PLACEHOLDER.sub(r"`\g<0>`", rendered)
    return rendered.replace("|", r"\|").replace("\r\n", "\n").replace("\n", "<br>")


def _list_cell(values: list[str]) -> str:
    """Format pre-escaped list values for one table cell."""
    rendered_values = [value for value in values if value]
    return "<br>".join(rendered_values) if rendered_values else _MISSING_VALUE


def _numbered_list_cell(values: list[str]) -> str:
    """Format numbered recommendations for one table cell."""
    rendered_values = [_cell(value) for value in values if value]
    if not rendered_values:
        return _MISSING_VALUE
    return "<br>".join(f"{index}. {value}" for index, value in enumerate(rendered_values, start=1))
