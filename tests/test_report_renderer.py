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
                    "alternativeHypotheses": [
                        {"category": "SOLUTION_ISSUE", "summary": "A backend | issue."}
                    ],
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

    assert "# Отчёт TERA — analysis-123 — 2026-12-13" in report
    assert "**Количество тестов:** 1" in report
    assert (
        "| TC-1 | COMPLETED | VALIDATED | AUTO_TEST_ISSUE | "
        "Expected \\| actual &lt;script&gt;mismatch&lt;/script&gt;. |" in report
    )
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
            }
        ],
    }

    report = render_analysis_report(result)

    assert "IN_PROGRESS (анализ теста не завершён)" in report
    assert "AUTO_TEST_ISSUE — Missing assertion<br>SOLUTION_ISSUE — Service unavailable" in report
    assert "| — | — |" in report
