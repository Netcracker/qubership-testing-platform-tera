from __future__ import annotations

from src.agents.report_renderer import render_analysis_report


def test_report_uses_analysis_identifiers_and_formats_test_fields() -> None:
    result = {
        "analysisId": "analysis-123",
        "analysisDate": "2026-12-13",
        "analysisStatus": "COMPLETED",
        "testResults": [
            {
                "testCaseId": "TC-1",
                "analysisStatus": "COMPLETED",
                "validation": {"status": "VALIDATED"},
                "diagnosis": {
                    "failureCategory": "AUTO_TEST_ISSUE",
                    "rootCause": {"summary": "Expected | actual <script>mismatch</script>."},
                    "confirmedCauses": [],
                    "alternativeHypotheses": [{"category": "SOLUTION_ISSUE", "summary": "A backend | issue."}],
                },
                "recommendations": [
                    {
                        "priority": "HIGH",
                        "action": "Add an assertion",
                        "reason": "The response code is not checked.",
                    }
                ],
            }
        ],
    }

    report = render_analysis_report(result)

    assert "# TERA Analysis Report — analysis-123 — 2026-12-13" in report
    assert "**Total tests:** 1" in report
    assert "| Test case | Analysis status | Validation status | Failure category |" in report
    assert "Expected \\| actual &lt;script&gt;mismatch&lt;/script&gt;." in report
    assert "SOLUTION_ISSUE — A backend \\| issue." in report
    assert "1. HIGH — Add an assertion — The response code is not checked." in report
    assert "<script>" not in report


def test_report_lists_confirmed_causes_and_marks_incomplete_case() -> None:
    result = {
        "analysisId": "analysis-456",
        "analysisDate": "2026-12-14",
        "analysisStatus": "WAITING_FOR_DATA",
        "testResults": [
            {
                "testCaseId": "TC-2",
                "analysisStatus": "COMPLETED",
                "validation": {"status": "VALIDATED"},
                "diagnosis": {
                    "failureCategory": "MULTIPLE_ISSUES",
                    "rootCause": None,
                    "confirmedCauses": [
                        {"category": "AUTO_TEST_ISSUE", "summary": "Missing assertion"},
                        {"category": "SOLUTION_ISSUE", "summary": "Service unavailable"},
                    ],
                    "alternativeHypotheses": [],
                },
                "recommendations": [],
            },
            {
                "testCaseId": "TC-3",
                "analysisStatus": "IN_PROGRESS",
                "validation": {"status": "NOT_PERFORMED"},
                "diagnosis": None,
                "recommendations": [],
            },
        ],
    }

    report = render_analysis_report(result)

    assert "IN_PROGRESS (TEST ANALYSIS NOT COMPLETED)" in report
    assert "AUTO_TEST_ISSUE — Missing assertion<br>SOLUTION_ISSUE — Service unavailable" in report
    assert "| Failure category | `—` |" in report


def test_report_includes_test_missing_information_and_only_matching_tasks() -> None:
    result = {
        "analysisId": "analysis-789",
        "analysisDate": "2026-12-15",
        "analysisStatus": "COMPLETED",
        "missingInformation": [{"item": "analysis-wide", "reason": "not test-specific"}],
        "tasks": [
            {
                "taskId": "task-1",
                "testCaseId": "TC-1",
                "actionType": "REPAIR_TEST",
                "category": "AUTO_TEST_ISSUE",
                "reason": "Missing required assertion",
                "evidenceRefs": [
                    {
                        "evidenceId": "EV-1",
                        "sourceRef": "inputs/tests/TC-1/run.json",
                        "location": "json-pointer:/steps/0",
                    }
                ],
                "channel": "ISSUE",
                "requestRef": None,
                "taskType": "AUTOTEST_FIX",
                "approvalStatus": "PENDING",
                "issueCreationStatus": "NOT_REQUESTED",
                "issueId": None,
                "request": {
                    "taskId": "task-1",
                    "taskType": "AUTOTEST_FIX",
                    "description": "Fix <assertion> | safely",
                    "timestamp": "2026-12-15T10:00:00Z",
                    "context": {
                        "testCaseId": "TC-1",
                        "failureSummary": "Expected value mismatch",
                    },
                },
            },
            {
                "taskId": "task-2",
                "testCaseId": "TC-2",
                "actionType": "HUMAN_TRIAGE",
                "createdAt": "2026-12-15T10:01:00Z",
            },
        ],
        "testResults": [
            {
                "testCaseId": "TC-1",
                "analysisStatus": "COMPLETED",
                "validation": {"status": "VALIDATED"},
                "diagnosis": None,
                "recommendations": [],
                "missingInformation": [
                    {
                        "item": "test-description",
                        "reason": "Not found <yet>",
                        "required": True,
                        "correlationId": "corr-1",
                    }
                ],
            },
            {
                "testCaseId": "TC-2",
                "analysisStatus": "COMPLETED",
                "validation": {"status": "VALIDATED"},
                "diagnosis": None,
                "recommendations": [],
                "missingInformation": [],
            },
        ],
    }

    report = render_analysis_report(result)

    assert "test-description: Not found &lt;yet&gt; — required: True — correlationId: corr-1" in report
    first_test, second_test = report.split("### 2. TC-2", maxsplit=1)
    assert "task-1" in first_test
    assert "Fix &lt;assertion&gt; \\| safely" in first_test
    assert 'context: {"failureSummary":"Expected value mismatch","testCaseId":"TC-1"}' in first_test
    assert "Approval status:</strong> PENDING" in first_test
    assert "Category:</strong> AUTO_TEST_ISSUE" in first_test
    assert "Reason:</strong> Missing required assertion" in first_test
    assert "EV-1" in first_test
    assert "task-2" not in first_test
    assert "task-2" in second_test
    assert "task-1" not in second_test
    assert "analysis-wide" not in report
    assert "<yet>" not in report


def test_report_formats_environment_placeholders_as_inline_code_in_missing_information() -> None:
    placeholder = "${TOMS_HTTP_URL}"
    result = {
        "analysisId": "analysis-placeholder",
        "analysisDate": "2026-12-15",
        "analysisStatus": "COMPLETED",
        "testResults": [
            {
                "testCaseId": "TC-1",
                "analysisStatus": "COMPLETED",
                "validation": {"status": "VALIDATED"},
                "diagnosis": None,
                "recommendations": [],
                "missingInformation": [
                    {
                        "item": "Effective TOMS base URL",
                        "reason": f"The run contains the unresolved {placeholder} placeholder.",
                        "required": True,
                    }
                ],
            }
        ],
    }

    report = render_analysis_report(result)

    assert f"unresolved `{placeholder}` placeholder" in report
    assert "unresolved ${TOMS_HTTP_URL} placeholder" not in report
    assert result["testResults"][0]["missingInformation"][0]["reason"].endswith(placeholder + " placeholder.")
