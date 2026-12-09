"""LLM adapter used by Python Core for one prompt/response exchange."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from jsonschema import Draft202012Validator
from referencing import Registry, Resource
from openai import OpenAI

from src.config.config import Config

_LOGGER = logging.getLogger("tera")
_STAGE_OUTPUT_SCHEMAS = {
    "VALIDATE_TEST_CASE": ("conformance-matrix.schema.json", "matrix"),
    "ANALYZE_EXECUTION": ("execution-analysis.schema.json", "analysis"),
    "CLASSIFY_FAILURE": ("failure-diagnosis.schema.json", "diagnosis"),
    "PUBLISH": ("analysis-result.schema.json", "analysisResult"),
}


def _stage_response_schema(
    step_type: str,
    documents: Mapping[str, dict[str, Any]],
) -> dict[str, Any]:
    """Compose the typed envelope schema for one stage from project contracts."""
    if step_type not in _STAGE_OUTPUT_SCHEMAS:
        raise ValueError("A supported step_type is required for the LLM call.")
    stage_schema_name, output_name = _STAGE_OUTPUT_SCHEMAS[step_type]
    return {
        "type": "object",
        "properties": {
            "stepType": {"type": "string", "enum": [step_type]},
            "output": {
                "type": "object",
                "properties": {
                    output_name: {"$ref": stage_schema_name},
                },
                "required": [output_name],
                "additionalProperties": False,
            },
            "evidenceRefs": {
                "type": "array",
                "items": {"$ref": "evidence-ref.schema.json"},
            },
            "missingInformation": documents[
                "llm-stage-response.schema.json"
            ]["properties"]["missingInformation"],
        },
        "required": ["stepType", "output", "evidenceRefs", "missingInformation"],
        "additionalProperties": False,
    }


class _OutputSchemaBuilder:
    """Inline project schemas and adapt them to the Structured Outputs subset."""

    def __init__(
        self,
        documents: Mapping[str, dict[str, Any]],
        *,
        strict: bool = True,
    ) -> None:
        self.documents = documents
        self.strict = strict

    def build(self, schema: dict[str, Any], document_name: str = "") -> dict[str, Any]:
        """Return an inlined schema with required properties and closed objects."""
        if not self.strict:
            return self._inline_schema(schema, document_name)

        reference = schema.get("$ref")
        if isinstance(reference, str):
            target, target_document = self._resolve(reference, document_name)
            return self.build(target, target_document)

        schema = _merge_unconditional_all_of(schema)

        result: dict[str, Any] = {}
        for keyword in (
            "description",
            "pattern",
            "minimum",
            "maximum",
            "exclusiveMinimum",
            "exclusiveMaximum",
            "multipleOf",
            "minItems",
            "maxItems",
        ):
            if keyword in schema:
                result[keyword] = schema[keyword]
        output_format = schema.get("format")
        if output_format in {
            "date-time",
            "time",
            "date",
            "duration",
            "email",
            "hostname",
            "ipv4",
            "ipv6",
            "uuid",
        }:
            result["format"] = output_format
        allowed_values = [schema["const"]] if "const" in schema else schema.get("enum")
        schema_type = schema.get("type")
        if isinstance(schema_type, list):
            base_schema = {
                key: value
                for key, value in schema.items()
                if key not in {"type", "const", "enum"}
            }
            result["anyOf"] = [
                self.build(
                    {
                        **base_schema,
                        "type": item,
                        **(
                            {
                                "enum": [
                                    value
                                    for value in allowed_values
                                    if _schema_matches_type(item, value)
                                ]
                            }
                            if allowed_values is not None
                            else {}
                        ),
                    },
                    document_name,
                )
                for item in schema_type
            ]
            return result
        if allowed_values is not None:
            result["enum"] = allowed_values
        if schema_type is not None:
            if schema_type not in {
                "array",
                "boolean",
                "integer",
                "null",
                "number",
                "object",
                "string",
            }:
                raise ValueError(f"Unsupported JSON Schema type: {schema_type}")
            result["type"] = schema_type
        elif "properties" in schema:
            result["type"] = "object"

        union_branches = schema.get("anyOf", schema.get("oneOf"))
        if union_branches is not None:
            result["anyOf"] = [
                self.build(branch, document_name) for branch in union_branches
            ]
        properties = schema.get("properties")
        if isinstance(properties, Mapping):
            original_required = set(schema.get("required", []))
            result["properties"] = {}
            for name, child in properties.items():
                child_schema = self.build(child, document_name)
                if self.strict and (
                    name not in original_required
                    and not _schema_accepts_null(child_schema)
                ):
                    child_schema = {"anyOf": [child_schema, {"type": "null"}]}
                result["properties"][name] = child_schema
            result["required"] = list(properties)
            result["additionalProperties"] = False

        if result.get("type") == "object" and "properties" not in result:
            result["properties"] = {}
            result["required"] = []
            result["additionalProperties"] = False

        if "items" in schema:
            result["items"] = self.build(schema["items"], document_name)
        return result

    def _inline_schema(self, schema: dict[str, Any], document_name: str) -> dict[str, Any]:
        """Expand references while otherwise preserving the complete JSON Schema."""
        reference = schema.get("$ref")
        if isinstance(reference, str):
            target, target_document = self._resolve(reference, document_name)
            expanded = self._inline_schema(target, target_document)
            siblings = {
                key: self._inline_value(value, document_name)
                for key, value in schema.items()
                if key != "$ref"
            }
            return {**expanded, **siblings}
        return {
            key: self._inline_value(value, document_name)
            for key, value in schema.items()
            if key not in {"$schema", "$id"}
        }

    def _inline_value(self, value: Any, document_name: str) -> Any:
        if isinstance(value, dict):
            if "$ref" in value or "type" in value or "properties" in value:
                return self._inline_schema(value, document_name)
            return {
                key: self._inline_value(child, document_name)
                for key, child in value.items()
            }
        if isinstance(value, list):
            return [self._inline_value(child, document_name) for child in value]
        return value

    def remove_optional_nulls(
        self,
        value: Any,
        schema: dict[str, Any],
        document_name: str,
    ) -> Any:
        """Remove nulls introduced only to represent optional strict fields."""
        reference = schema.get("$ref")
        if isinstance(reference, str):
            target, target_document = self._resolve(reference, document_name)
            return self.remove_optional_nulls(value, target, target_document)

        schema = _merge_unconditional_all_of(schema)

        union_branches = schema.get("anyOf", schema.get("oneOf"))
        if union_branches:
            selected = self._select_union_branch(union_branches, value, document_name)
            if selected is not None:
                selected_schema, selected_document = selected
                return self.remove_optional_nulls(
                    value, selected_schema, selected_document
                )

        if isinstance(value, dict):
            properties = schema.get("properties", {})
            required = set(schema.get("required", []))
            cleaned: dict[str, Any] = {}
            for name, item in value.items():
                child_schema = properties.get(name)
                if child_schema is None:
                    cleaned[name] = item
                elif (
                    item is None
                    and name not in required
                    and not self.accepts_null(child_schema, document_name)
                ):
                    continue
                else:
                    cleaned[name] = self.remove_optional_nulls(
                        item, child_schema, document_name
                    )
            return cleaned

        if isinstance(value, list):
            item_schema = schema.get("items")
            if isinstance(item_schema, dict):
                return [
                    self.remove_optional_nulls(item, item_schema, document_name)
                    for item in value
                ]
            return value

        for branch in schema.get("anyOf", []):
            if _schema_matches_value_type(branch, value):
                return self.remove_optional_nulls(value, branch, document_name)
        return value

    def accepts_null(self, schema: dict[str, Any], document_name: str) -> bool:
        """Check whether an optional field already permits explicit null."""
        reference = schema.get("$ref")
        if isinstance(reference, str):
            target, target_document = self._resolve(reference, document_name)
            return self.accepts_null(target, target_document)
        if _schema_accepts_null(schema):
            return True
        return any(
            self.accepts_null(branch, document_name)
            for branch in schema.get("oneOf", [])
            if isinstance(branch, dict)
        )

    def _select_union_branch(
        self,
        branches: list[dict[str, Any]],
        value: Any,
        document_name: str,
    ) -> tuple[dict[str, Any], str] | None:
        matches: list[tuple[int, dict[str, Any], str]] = []
        for branch in branches:
            branch_document = document_name
            candidate = branch
            reference = branch.get("$ref")
            if isinstance(reference, str):
                candidate, branch_document = self._resolve(reference, document_name)
            candidate_type = candidate.get("type")
            if candidate_type is not None and not _schema_matches_value_type(
                candidate, value
            ):
                continue
            properties = candidate.get("properties", {})
            if isinstance(value, dict) and isinstance(properties, Mapping):
                required = set(candidate.get("required", []))
                if not required.issubset(value):
                    continue
                if candidate.get("additionalProperties") is False and set(value) - set(
                    properties
                ):
                    continue
                score = len(required) + len(set(value).intersection(properties))
            else:
                score = 0
            matches.append((score, candidate, branch_document))
        if not matches:
            return None
        _, selected, selected_document = max(matches, key=lambda item: item[0])
        return selected, selected_document

    def _resolve(
        self, reference: str, document_name: str
    ) -> tuple[dict[str, Any], str]:
        target_name, separator, fragment = reference.partition("#")
        resolved_name = target_name or document_name
        if resolved_name not in self.documents:
            raise ValueError(f"Unknown JSON Schema reference: {reference}")
        target: Any = self.documents[resolved_name]
        if separator and fragment:
            if not fragment.startswith("/"):
                raise ValueError(f"Unsupported JSON Schema reference: {reference}")
            for raw_part in fragment[1:].split("/"):
                part = raw_part.replace("~1", "/").replace("~0", "~")
                target = target[part]
        if not isinstance(target, dict):
            raise ValueError(f"JSON Schema reference is not an object: {reference}")
        return target, resolved_name


def _schema_accepts_null(schema: dict[str, Any]) -> bool:
    """Return whether a strict-output child already permits JSON null."""
    schema_type = schema.get("type")
    if schema_type == "null" or (
        isinstance(schema_type, list) and "null" in schema_type
    ):
        return True
    return any(
        _schema_accepts_null(branch)
        for branch in schema.get("anyOf", schema.get("oneOf", []))
        if isinstance(branch, dict)
    )


def _merge_unconditional_all_of(schema: dict[str, Any]) -> dict[str, Any]:
    """Expose unconditional allOf properties while leaving conditional rules local."""
    branches = schema.get("allOf", [])
    if not branches:
        return schema
    merged = dict(schema)
    properties: dict[str, Any] = dict(schema.get("properties", {}))
    required = list(schema.get("required", []))
    for branch in branches:
        if (
            not isinstance(branch, dict)
            or "$ref" in branch
            or "if" in branch
            or "then" in branch
            or "else" in branch
        ):
            continue
        properties.update(branch.get("properties", {}))
        for name in branch.get("required", []):
            if name not in required:
                required.append(name)
    if properties:
        merged["properties"] = properties
    if required:
        merged["required"] = required
    return merged


def _schema_matches_value_type(schema: dict[str, Any], value: Any) -> bool:
    """Match a basic JSON type when selecting a schema union branch."""
    schema_type = schema.get("type")
    if isinstance(schema_type, list):
        return any(_schema_matches_type(candidate, value) for candidate in schema_type)
    return _schema_matches_type(schema_type, value)


def _schema_matches_type(schema_type: Any, value: Any) -> bool:
    if schema_type == "null":
        return value is None
    if schema_type == "object":
        return isinstance(value, dict)
    if schema_type == "array":
        return isinstance(value, list)
    if schema_type == "string":
        return isinstance(value, str)
    if schema_type == "boolean":
        return isinstance(value, bool)
    if schema_type in {"number", "integer"}:
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return False


def _validate_strict_schema_limits(schema: dict[str, Any]) -> None:
    """Validate core Structured Outputs schema limits before each LLM request."""
    property_count = 0
    enum_value_count = 0
    string_value_length = 0

    def visit(value: Any, object_depth: int = 0) -> None:
        nonlocal property_count, enum_value_count, string_value_length
        if isinstance(value, dict):
            current_depth = object_depth
            if value.get("type") == "object":
                current_depth += 1
                properties = value.get("properties", {})
                property_count += len(properties)
                string_value_length += sum(len(name) for name in properties)
                if value.get("additionalProperties") is not False:
                    raise ValueError(
                        "Structured output objects must set additionalProperties=false."
                    )
                if set(value.get("required", [])) != set(properties):
                    raise ValueError(
                        "Structured output objects must require every declared property."
                    )
            if current_depth > 10:
                raise ValueError(
                    "Structured output schema exceeds the maximum object nesting depth of ten."
                )
            enum_values = value.get("enum", [])
            enum_value_count += len(enum_values)
            string_value_length += sum(
                len(item) for item in enum_values if isinstance(item, str)
            )
            if isinstance(value.get("const"), str):
                string_value_length += len(value["const"])
            for child in value.values():
                visit(child, current_depth)
        elif isinstance(value, list):
            for child in value:
                visit(child, object_depth)

    visit(schema)
    if property_count > 5000:
        raise ValueError(
            "Structured output schema exceeds the maximum of 5000 object properties."
        )
    if enum_value_count > 1000:
        raise ValueError(
            "Structured output schema exceeds the maximum of 1000 enum values."
        )
    if string_value_length > 120000:
        raise ValueError(
            "Structured output schema exceeds the maximum total string length of 120000."
        )


def _is_structured_output_unsupported(error: Exception) -> bool:
    """Recognize explicit endpoint rejections of JSON Schema response formats."""
    message = str(error).casefold()
    mentions_schema = "json_schema" in message or "json schema" in message
    rejects_support = any(
        phrase in message
        for phrase in (
            "not supported",
            "unsupported",
            "does not support",
            "isn't supported",
            "unknown parameter",
            "unrecognized parameter",
            "not enabled",
            "disabled",
            "only json_object",
        )
    )
    return mentions_schema and rejects_support


def _safe_debug_text(value: str) -> str:
    """Remove common inline credentials from exception diagnostics."""
    return re.sub(
        r"(?i)\b(api[_-]?key|access[_-]?key|token|secret|password|authorization|signature)\s*[:=]\s*([^&\s,;]+)",
        r"\1=<redacted>",
        value,
    )


class LLMClient:
    """Call a configured OpenAI-compatible endpoint with text-only context.

    Inputs are assembled by Python Core after it reads any required snapshots
    through the selected storage adapter. This client does not access storage.
    """

    def __init__(
        self,
        api_key: str | None = None,
        host: str | None = None,
        model: str | None = None,
        *,
        config: Config | None = None,
        client: Any | None = None,
    ) -> None:
        settings = (config or Config()).section("llm")
        self.model = model or settings.get("model")
        resolved_api_key = api_key or settings.get("api_key")
        resolved_host = host or settings.get("host")

        if not self.model:
            raise ValueError("LLM model must be configured.")
        if client is None:
            if not resolved_api_key:
                raise ValueError("LLM API key must be configured.")
            client = OpenAI(api_key=resolved_api_key, base_url=resolved_host)
        self.client = client

    @staticmethod
    def _validate_response(response: dict[str, Any], step_type: str) -> None:
        """Validate a typed stage response and its stage-specific payload."""
        schema_root = Path(__file__).resolve().parents[2] / "docs" / "schemas"
        schema_path = schema_root / "llm-stage-response.schema.json"
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        registry = Registry()
        for path in schema_root.glob("*.schema.json"):
            document = json.loads(path.read_text(encoding="utf-8"))
            registry = registry.with_resource(
                path.name,
                Resource.from_contents(document),
            )
        validator = Draft202012Validator(
            schema,
            registry=registry,
        )
        errors = list(validator.iter_errors(response))
        if response.get("stepType") != step_type:
            raise ValueError("LLM response stepType does not match the requested stage.")
        if errors:
            detail = "; ".join(
                f"/{'/'.join(map(str, error.absolute_path))}: {error.message}"
                for error in errors[:5]
            )
            raise ValueError(f"LLM response does not match its schema: {detail}")

    @staticmethod
    def structured_output_format(step_type: str) -> dict[str, Any]:
        """Build a strict-compatible format; full contracts remain locally validated."""
        if step_type not in _STAGE_OUTPUT_SCHEMAS:
            raise ValueError("A supported step_type is required for the LLM call.")

        schema_root = Path(__file__).resolve().parents[2] / "docs" / "schemas"
        documents = {
            path.name: json.loads(path.read_text(encoding="utf-8"))
            for path in schema_root.glob("*.schema.json")
        }
        builder = _OutputSchemaBuilder(documents, strict=True)
        schema = _stage_response_schema(step_type, documents)
        output_schema = builder.build(schema, "llm-stage-response.schema.json")
        if "$ref" in json.dumps(output_schema):
            raise ValueError("Structured output schema contains an unresolved reference.")
        _validate_strict_schema_limits(output_schema)
        return {
            "type": "json_schema",
            "name": f"tera_{step_type.casefold()}",
            "strict": True,
            "schema": output_schema,
        }

    @staticmethod
    def _normalize_optional_nulls(
        response: dict[str, Any], step_type: str
    ) -> dict[str, Any]:
        """Remove null placeholders used only to satisfy strict-schema optionality."""
        schema_root = Path(__file__).resolve().parents[2] / "docs" / "schemas"
        documents = {
            path.name: json.loads(path.read_text(encoding="utf-8"))
            for path in schema_root.glob("*.schema.json")
        }
        builder = _OutputSchemaBuilder(documents, strict=True)
        schema = _stage_response_schema(step_type, documents)
        return builder.remove_optional_nulls(
            response,
            schema,
            "llm-stage-response.schema.json",
        )

    def send(
        self,
        prompt: str,
        context: Mapping[str, Any] | str,
        *,
        step_type: str | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> str:
        """Send prompt/context and return validated JSON as a string.

        The caller must pass the stage type so a malformed or mismatched output
        cannot be committed by Python Core.
        """
        if not prompt.strip():
            raise ValueError("LLM prompt must not be empty.")
        if step_type not in {
            "VALIDATE_TEST_CASE",
            "ANALYZE_EXECUTION",
            "CLASSIFY_FAILURE",
            "PUBLISH",
        }:
            raise ValueError("A supported step_type is required for the LLM call.")

        context_text = context if isinstance(context, str) else json.dumps(
            context,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        request: dict[str, Any] = {
            "model": self.model,
            "input": f"{prompt}\n\n## Входные данные\n{context_text}",
        }
        selected_format = response_format or self.structured_output_format(step_type)
        request["text"] = {"format": selected_format}

        _log_llm_request(
            prompt,
            context,
            step_type or "UNKNOWN",
            model=str(self.model),
        )
        original_input = request["input"]
        for attempt in range(2):
            try:
                response = self.client.responses.create(**request)
            except Exception as exc:
                if (
                    selected_format.get("type") == "json_schema"
                    and _is_structured_output_unsupported(exc)
                ):
                    if step_type == "PUBLISH":
                        raise ValueError(
                            "The configured LLM endpoint must support strict JSON Schema "
                            "for the PUBLISH stage."
                        ) from exc
                    _LOGGER.debug(
                        "LLM endpoint отклонил json_schema для фазы %s; повтор запроса в JSON mode.",
                        step_type,
                    )
                    request["text"] = {"format": {"type": "json_object"}}
                    try:
                        response = self.client.responses.create(**request)
                    except Exception as fallback_exc:
                        _LOGGER.debug(
                            "Повторный LLM запрос фазы %s завершился исключением типа %s: %s",
                            step_type,
                            _safe_debug_text(str(fallback_exc)),
                        )
                        raise
                else:
                    _LOGGER.debug(
                        "LLM запрос фазы %s завершился исключением типа %s: %s",
                        step_type,
                        type(exc).__name__,
                        _safe_debug_text(str(exc)),
                    )
                    raise

            output_text = getattr(response, "output_text", None)
            _LOGGER.debug(
                "Полный исходный ответ LLM для фазы %s:\n%s",
                step_type,
                output_text if isinstance(output_text, str) else repr(output_text),
            )
            if not isinstance(output_text, str) or not output_text.strip():
                raise ValueError("LLM response did not contain text output.")
            try:
                parsed = json.loads(output_text)
            except json.JSONDecodeError as exc:
                raise ValueError("LLM response is not valid JSON.") from exc
            if not isinstance(parsed, dict):
                raise ValueError("LLM response must be a JSON object.")
            normalized = self._normalize_optional_nulls(parsed, step_type)
            try:
                self._validate_response(normalized, step_type)
                parsed = normalized
            except ValueError as normalized_error:
                try:
                    self._validate_response(parsed, step_type)
                except ValueError:
                    if step_type != "PUBLISH" or attempt == 1:
                        raise normalized_error
                    _LOGGER.warning(
                        "Ответ PUBLISH не прошёл локальную проверку; выполняется одна попытка исправления по ошибкам схемы."
                    )
                    request["input"] = (
                        f"{original_input}\n\n"
                        "## Исправление ответа PUBLISH\n"
                        "Предыдущий ответ не прошёл локальную проверку схемы. "
                        "Исправь его и верни полный JSON-объект, сохранив корректные "
                        "данные и факты из предыдущего ответа. Не меняй контракт и "
                        "не добавляй факты. Обязательно включи все поля верхнего "
                        "уровня envelope, в том числе evidenceRefs и "
                        "missingInformation (даже если это пустые массивы). "
                        "Ошибки проверки:\n"
                        f"{normalized_error}\n"
                        "Предыдущий JSON-ответ:\n"
                        f"{output_text}"
                    )
                    continue
            if parsed == json.loads(output_text):
                return output_text
            return json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))

        raise ValueError("PUBLISH response remained invalid after one correction attempt.")

    def send_text(self, prompt: str, context: Mapping[str, Any] | str) -> str:
        """Send a prompt whose response is plain text rather than stage JSON."""
        if not prompt.strip():
            raise ValueError("LLM prompt must not be empty.")
        if not isinstance(context, (Mapping, str)):
            raise TypeError("LLM context must be a mapping or string.")

        context_text = context if isinstance(context, str) else json.dumps(
            context,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        _log_llm_request(prompt, context, "REPORT", model=str(self.model))
        try:
            response = self.client.responses.create(
                model=self.model,
                input=f"{prompt}\n\n## Входные данные\n{context_text}",
            )
        except Exception as exc:
            _LOGGER.debug(
                "LLM запрос фазы REPORT завершился исключением типа %s: %s",
                type(exc).__name__,
                _safe_debug_text(str(exc)),
            )
            raise
        output_text = getattr(response, "output_text", None)
        _LOGGER.debug(
            "Полный исходный ответ LLM для фазы REPORT:\n%s",
            output_text if isinstance(output_text, str) else repr(output_text),
        )
        if not isinstance(output_text, str) or not output_text.strip():
            raise ValueError("LLM response did not contain text output.")
        return output_text.strip()


def _log_llm_request(
    prompt: str,
    context: Mapping[str, Any] | str,
    phase: str,
    *,
    model: str,
) -> None:
    """Log the exact prompt and file metadata without logging file contents."""
    if not _LOGGER.isEnabledFor(logging.DEBUG):
        return
    files = _file_metadata(context)
    if phase == "REPORT":
        files.append(
            {"fileName": "analysis_result.json", "reference": "analysis_result.json"}
        )
    _LOGGER.debug(
        "LLM запрос фазы %s, модель=%s: точный prompt:\n%s\nВходные файлы (только имена и ссылки): %s",
        phase,
        model,
        prompt,
        json.dumps(files, ensure_ascii=False),
    )


def _file_metadata(context: Mapping[str, Any] | str) -> list[dict[str, str]]:
    """Extract filenames and source references from structured stage inputs."""
    found: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def visit(value: Any, key: str | None = None) -> None:
        normalized_key = key.casefold() if key else ""
        if isinstance(value, Mapping):
            for reference_key in ("sourceRef", "sourceLocator"):
                reference = value.get(reference_key)
                if isinstance(reference, str):
                    add_reference(reference)
            for child_key, child in value.items():
                child_name = str(child_key)
                if normalized_key in {"inputrefs", "refs"}:
                    if isinstance(child, str):
                        add_reference(child)
                    else:
                        visit(child, "inputrefs")
                else:
                    visit(child, child_name)
            return
        if isinstance(value, (list, tuple)):
            for child in value:
                visit(child, key)
            return
        if isinstance(value, str) and _is_file_reference(value, normalized_key):
            add_reference(value)

    def add_reference(reference: str) -> None:
        sanitized = _safe_reference(reference)
        filename = Path(urlsplit(sanitized).path).name or Path(sanitized).name
        item = (filename, sanitized)
        if item not in seen:
            seen.add(item)
            found.append({"fileName": filename, "reference": sanitized})

    if isinstance(context, Mapping):
        visit(context)
    return found


def _is_file_reference(value: str, key: str) -> bool:
    if key in {
        "sourceref",
        "sourcelocator",
        "inputrefs",
        "ref",
        "url",
        "uri",
    } or key.endswith(("path", "ref")):
        return True
    return False


def _safe_reference(value: str) -> str:
    """Redact URL user info and credential-like query parameters."""
    parts = urlsplit(value)
    if not parts.scheme or not parts.netloc:
        return value
    protected = (
        "key",
        "secret",
        "token",
        "password",
        "credential",
        "auth",
        "signature",
        "sig",
        "x-amz-",
    )
    query = urlencode(
        [
            (
                name,
                "<redacted>"
                if any(
                    marker in name.casefold()
                    if marker.endswith("-")
                    else re.search(
                        rf"(?:^|[^a-z0-9]){re.escape(marker)}(?:$|[^a-z0-9])",
                        name.casefold(),
                    )
                    for marker in protected
                )
                else item,
            )
            for name, item in parse_qsl(parts.query, keep_blank_values=True)
        ]
    )
    hostname = parts.hostname or ""
    try:
        port = parts.port
    except ValueError:
        port = None
    if port is not None:
        hostname = f"{hostname}:{port}"
    return urlunsplit((parts.scheme, hostname, parts.path, query, parts.fragment))
