from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from jsonschema import Draft202012Validator
from src.agents.llm_client import (
    LLMClient,
    _file_metadata,
    _OutputSchemaBuilder,
    _safe_reference,
)


class FakeResponses:
    def __init__(self, output_text: str) -> None:
        self.output_text = output_text
        self.output_texts: list[str] = []
        self.request: dict[str, Any] | None = None
        self.requests: list[dict[str, Any]] = []
        self.errors: list[Exception] = []

    def create(self, **request: Any) -> SimpleNamespace:
        self.request = request
        self.requests.append(request)
        if self.errors:
            raise self.errors.pop(0)
        if self.output_texts:
            self.output_text = self.output_texts.pop(0)
        return SimpleNamespace(output_text=self.output_text)


class FakeClient:
    def __init__(self, output_text: str) -> None:
        self.responses = FakeResponses(output_text)


def test_send_logs_exact_prompt_full_answer_and_file_references_without_contents(
    caplog: Any,
) -> None:
    file_content = "sensitive file body that must not be logged"
    output_text = json.dumps(
        {
            "stepType": "VALIDATE_TEST_CASE",
            "output": {"matrix": []},
            "evidenceRefs": [],
            "missingInformation": [],
        }
    )
    client = FakeClient(output_text)
    llm = LLMClient(model="test-model", client=client)
    prompt = "Exact prompt text"
    context = {
        "inputs": {"testCase": file_content},
        "inputRefs": {"testCase": "inputs/tests/TC-1/TestCase.xml"},
    }

    with caplog.at_level(logging.DEBUG, logger="tera"):
        result = llm.send(prompt, context, step_type="VALIDATE_TEST_CASE")

    assert result == output_text.rstrip()
    assert client.responses.request is not None
    assert client.responses.request["text"]["format"]["type"] == "json_schema"
    assert prompt in client.responses.request["input"]
    assert file_content in client.responses.request["input"]
    assert prompt in caplog.text
    assert output_text in caplog.text
    assert "inputs/tests/TC-1/TestCase.xml" in caplog.text
    assert file_content not in caplog.text


def test_send_uses_stage_request_envelope_without_appending_prompt_again() -> None:
    output_text = json.dumps(
        {
            "stepType": "ANALYZE_EXECUTION",
            "output": {
                "analysis": {
                    "executionSummary": "The test execution is captured in the report.",
                    "firstSignificantDeviation": None,
                }
            },
            "evidenceRefs": [],
            "missingInformation": [],
        }
    )
    client = FakeClient(output_text)
    llm = LLMClient(model="test-model", client=client)
    prompt = "Stage prompt"
    request = {"prompt": prompt, "context": {"analysisId": "analysis-1"}}

    llm.send(prompt, request, step_type="ANALYZE_EXECUTION")

    assert client.responses.request is not None
    assert client.responses.request["input"] == json.dumps(request, ensure_ascii=False, separators=(",", ":"))


def test_send_text_logs_report_exchange(caplog: Any) -> None:
    output_text = "# Report\n\n| A | B |\n|---|---|\n"
    client = FakeClient(output_text)
    llm = LLMClient(model="test-model", client=client)

    with caplog.at_level(logging.DEBUG, logger="tera"):
        result = llm.send_text("Report prompt", {"analysisId": "analysis-1"})

    assert result == output_text.rstrip()
    assert "Report prompt" in caplog.text
    assert output_text in caplog.text


def test_file_metadata_reads_input_refs_as_filename_references() -> None:
    assert _file_metadata({"inputRefs": {"testCase": "inputs/tests/TC-1/TestCase.xml"}}) == [
        {
            "fileName": "TestCase.xml",
            "reference": "inputs/tests/TC-1/TestCase.xml",
        }
    ]


def test_safe_reference_redacts_signed_url_parameters() -> None:
    value = "https://storage.example/file.xml?X-Amz-Signature=secret&download=1"

    assert "secret" not in _safe_reference(value)
    assert "download=1" in _safe_reference(value)


def test_structured_output_schemas_match_each_stage() -> None:
    for stage in (
        "VALIDATE_TEST_CASE",
        "ANALYZE_EXECUTION",
        "CLASSIFY_FAILURE",
        "PUBLISH",
    ):
        response_format = LLMClient.structured_output_format(stage)

        assert response_format["type"] == "json_schema"
        assert response_format["strict"] is True
        Draft202012Validator.check_schema(response_format["schema"])
        assert "$ref" not in json.dumps(response_format["schema"])
        assert response_format["schema"]["additionalProperties"] is False


def test_structured_output_builder_rejects_unsupported_types() -> None:
    builder = _OutputSchemaBuilder({})

    try:
        builder.build({"type": "unsupported-json-type"})
    except ValueError as exc:
        assert "Unsupported JSON Schema type" in str(exc)
    else:
        raise AssertionError("Unsupported JSON Schema types must not be dropped.")


def test_publish_response_format_retains_full_output_contract() -> None:
    response_format = LLMClient.structured_output_format("PUBLISH")
    schema = response_format["schema"]
    result_schema = schema["properties"]["output"]["properties"]["analysisResult"]

    assert result_schema["type"] == "object"
    assert "testResults" in result_schema["properties"]
    assert "tasks" in result_schema["properties"]
    assert "analysisStatus" in result_schema["properties"]
    assert "analysisDate" in result_schema["required"]
    assert result_schema["additionalProperties"] is False
    assert result_schema["properties"]["tasks"]["items"]["additionalProperties"] is False

    original_schema = json.loads(Path("docs/schemas/analysis-result.schema.json").read_text(encoding="utf-8"))
    assert "allOf" in original_schema
    assert "allOf" not in result_schema

    forbidden_keywords = {"allOf", "not", "if", "then", "else", "$ref"}

    def assert_strict_shape(node: Any) -> None:
        if isinstance(node, dict):
            assert forbidden_keywords.isdisjoint(node)
            if node.get("type") == "object":
                properties = node.get("properties", {})
                assert node.get("additionalProperties") is False
                assert set(node.get("required", [])) == set(properties)
            for child in node.values():
                assert_strict_shape(child)
        elif isinstance(node, list):
            for child in node:
                assert_strict_shape(child)

    assert_strict_shape(schema)


def test_publish_response_is_still_checked_against_full_project_contract() -> None:
    invalid_response = {
        "stepType": "PUBLISH",
        "output": {
            "analysisResult": {
                "schemaVersion": "1.0",
                "analysisId": "analysis-1",
                "analysisDate": "2026-12-13",
                "testRunExecutionId": "run-1",
                "analysisStatus": "COMPLETED",
                "tasks": [],
                "nextAction": {
                    "actionType": "REPAIR_TEST",
                    "targetAgent": None,
                    "requestRef": None,
                },
                "missingInformation": [],
                "testResults": [],
            }
        },
        "evidenceRefs": [],
        "missingInformation": [],
    }

    try:
        LLMClient._validate_response(invalid_response, "PUBLISH")
    except ValueError as exc:
        assert "does not match its schema" in str(exc)
    else:
        raise AssertionError("PUBLISH must retain full local validation of conditional contract rules.")


def test_send_retries_json_mode_only_when_schema_format_is_rejected() -> None:
    output_text = json.dumps(
        {
            "stepType": "VALIDATE_TEST_CASE",
            "output": {"matrix": []},
            "evidenceRefs": [],
            "missingInformation": [],
        }
    )
    client = FakeClient(output_text)
    client.responses.errors = [ValueError("json_schema is not supported")]
    llm = LLMClient(model="test-model", client=client)

    result = llm.send("prompt", {}, step_type="VALIDATE_TEST_CASE")

    assert json.loads(result)["stepType"] == "VALIDATE_TEST_CASE"
    assert len(client.responses.requests) == 2
    assert client.responses.requests[0]["text"]["format"]["type"] == "json_schema"
    assert client.responses.requests[1]["text"]["format"] == {"type": "json_object"}


def test_send_does_not_retry_unrelated_request_errors() -> None:
    client = FakeClient("{}")
    client.responses.errors = [RuntimeError("temporary connection failure")]
    llm = LLMClient(model="test-model", client=client)

    try:
        llm.send("prompt", {}, step_type="VALIDATE_TEST_CASE")
    except RuntimeError as exc:
        assert str(exc) == "temporary connection failure"
    else:
        raise AssertionError("Expected the connection error to propagate.")

    assert len(client.responses.requests) == 1


def test_send_retries_invalid_json_schema_parameter_rejection() -> None:
    output_text = json.dumps(
        {
            "stepType": "VALIDATE_TEST_CASE",
            "output": {"matrix": []},
            "evidenceRefs": [],
            "missingInformation": [],
        }
    )
    client = FakeClient(output_text)
    client.responses.errors = [ValueError("Invalid parameter: 'text.format' json_schema is not supported")]
    llm = LLMClient(model="test-model", client=client)

    llm.send("prompt", {}, step_type="VALIDATE_TEST_CASE")

    assert len(client.responses.requests) == 2
    assert client.responses.requests[1]["text"]["format"] == {"type": "json_object"}


def test_publish_retries_once_with_schema_errors_and_keeps_strict_format() -> None:
    invalid_response = {
        "stepType": "PUBLISH",
        "output": {
            "analysisResult": {
                "schemaVersion": "1.0",
                "analysisId": "analysis-1",
                "analysisDate": "2026-12-13",
                "testRunExecutionId": "run-1",
                "analysisStatus": "COMPLETED",
                "nextAction": None,
                "missingInformation": [],
                "testResults": [],
            }
        },
    }
    corrected_response = {
        **invalid_response,
        "output": {
            "analysisResult": {
                **invalid_response["output"]["analysisResult"],
                "tasks": [],
            }
        },
        "evidenceRefs": [],
        "missingInformation": [],
    }
    client = FakeClient(json.dumps(corrected_response))
    client.responses.output_texts = [
        json.dumps(invalid_response),
        json.dumps(corrected_response),
    ]
    llm = LLMClient(model="test-model", client=client)

    result = llm.send(
        "publish prompt",
        {"analysisId": "analysis-1", "analysisDate": "2026-12-13"},
        step_type="PUBLISH",
    )

    assert json.loads(result) == corrected_response
    assert len(client.responses.requests) == 2
    for request in client.responses.requests:
        assert request["text"]["format"]["type"] == "json_schema"
        assert request["text"]["format"]["strict"] is True
    assert "evidenceRefs" in client.responses.requests[1]["input"]
    assert "missingInformation" in client.responses.requests[1]["input"]
    assert "Предыдущий JSON-ответ" in client.responses.requests[1]["input"]


def test_publish_does_not_fallback_to_json_mode_when_schema_is_unsupported() -> None:
    client = FakeClient("{}")
    client.responses.errors = [ValueError("json_schema is not supported")]
    llm = LLMClient(model="test-model", client=client)

    try:
        llm.send("publish prompt", {}, step_type="PUBLISH")
    except ValueError as exc:
        assert "must support strict JSON Schema" in str(exc)
    else:
        raise AssertionError("PUBLISH must not run in unconstrained JSON mode.")

    assert len(client.responses.requests) == 1
    assert client.responses.requests[0]["text"]["format"]["type"] == "json_schema"


def test_publish_stops_after_one_invalid_correction_attempt() -> None:
    invalid_response = json.dumps(
        {
            "stepType": "PUBLISH",
            "output": {"analysisResult": {}},
        }
    )
    client = FakeClient(invalid_response)
    client.responses.output_texts = [invalid_response, invalid_response]
    llm = LLMClient(model="test-model", client=client)

    try:
        llm.send("publish prompt", {}, step_type="PUBLISH")
    except ValueError as exc:
        assert "does not match its schema" in str(exc)
    else:
        raise AssertionError("An invalid corrected PUBLISH response must be rejected.")

    assert len(client.responses.requests) == 2


def test_send_preserves_explicit_null_for_nullable_fields() -> None:
    output_text = json.dumps(
        {
            "stepType": "VALIDATE_TEST_CASE",
            "output": {"matrix": []},
            "evidenceRefs": [],
            "missingInformation": [
                {
                    "item": "TestDescription",
                    "reason": None,
                    "required": None,
                    "correlationId": None,
                }
            ],
        }
    )
    llm = LLMClient(model="test-model", client=FakeClient(output_text))

    parsed = json.loads(llm.send("prompt", {}, step_type="VALIDATE_TEST_CASE"))

    assert parsed["missingInformation"] == [
        {
            "item": "TestDescription",
            "reason": None,
            "required": None,
            "correlationId": None,
        }
    ]


def test_validate_test_case_prompt_contains_schema_valid_nonempty_matrix_example() -> None:
    prompt = Path("src/agents/prompts/validate_test_case.md").read_text(encoding="utf-8")
    match = re.search(r"```json\s*(\{.*?\})\s*```", prompt, re.DOTALL)
    assert match is not None
    example = json.loads(match.group(1))
    row = example["output"]["matrix"][0]
    assert "requirementId" in row
    assert "testCaseRefs" in row
    assert set(row["requirement"]) == {"source", "description", "sourceRefs"}
    response_schema = LLMClient.structured_output_format("VALIDATE_TEST_CASE")["schema"]
    strict_example = json.loads(json.dumps(example))
    strict_example["output"]["matrix"][0]["evidenceRefs"][0]["sourceHash"] = None
    Draft202012Validator(response_schema).validate(strict_example)
    normalized_example = LLMClient._normalize_optional_nulls(strict_example, "VALIDATE_TEST_CASE")
    normalized_evidence = normalized_example["output"]["matrix"][0]["evidenceRefs"][0]
    assert "sourceHash" not in normalized_evidence
    LLMClient._validate_response(normalized_example, "VALIDATE_TEST_CASE")


def test_send_still_rejects_responses_that_fail_project_schema() -> None:
    invalid_response = json.dumps(
        {
            "stepType": "VALIDATE_TEST_CASE",
            "output": {"matrix": [{"requirement": {"text": "wrong nesting"}}]},
            "evidenceRefs": [],
            "missingInformation": [],
        }
    )
    llm = LLMClient(model="test-model", client=FakeClient(invalid_response))

    try:
        llm.send("prompt", {}, step_type="VALIDATE_TEST_CASE")
    except ValueError as exc:
        assert "does not match its schema" in str(exc)
    else:
        raise AssertionError("The invalid response must be rejected locally.")
