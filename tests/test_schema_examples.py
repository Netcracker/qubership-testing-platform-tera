"""Contract checks for the illustrative documents in docs/schemas/examples.

Every example must validate against the schema its file name points to
(the base name before the first dot), and every example file must follow
that naming convention. The mapping mirrors the "Примеры" table in
docs/schemas/README.md; schemas without committed examples stay out of it.
"""

import json
from functools import lru_cache
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCHEMAS_DIR = PROJECT_ROOT / "docs" / "schemas"
EXAMPLES_DIR = SCHEMAS_DIR / "examples"

EXAMPLE_SCHEMA_BASES = {
    "analysis-context": "analysis-context.schema.json",
    "analysis-result": "analysis-result.schema.json",
    "input-manifest": "input-manifest.schema.json",
    "request": "request.schema.json",
    "response": "response.schema.json",
    "step-request": "step-request.schema.json",
    "step-response": "step-response.schema.json",
    "step-result": "step-result.schema.json",
}


def _example_paths() -> list[Path]:
    return sorted(EXAMPLES_DIR.glob("*.json"))


@lru_cache(maxsize=1)
def _schema_registry() -> Registry:
    """Register every schema file under its file-relative URI.

    Schemas cross-reference each other through relative $ref values such as
    "evidence-ref.schema.json" and "input-manifest.schema.json#/$defs/...",
    so validating a single schema needs the whole directory resolvable.
    """
    registry: Registry = Registry()
    for schema_path in sorted(SCHEMAS_DIR.glob("*.schema.json")):
        resource = Resource.from_contents(
            json.loads(schema_path.read_text(encoding="utf-8")),
            default_specification=DRAFT202012,
        )
        registry = registry.with_resource(schema_path.name, resource)
    return registry


def test_every_example_file_maps_to_a_known_schema() -> None:
    unknown = [
        path.name
        for path in _example_paths()
        if path.name.split(".")[0] not in EXAMPLE_SCHEMA_BASES
    ]
    assert not unknown, f"examples without a known schema prefix: {unknown}"


@pytest.mark.parametrize("example_path", _example_paths(), ids=lambda path: path.name)
def test_example_validates_against_its_schema(example_path: Path) -> None:
    schema_path = SCHEMAS_DIR / EXAMPLE_SCHEMA_BASES[example_path.name.split(".")[0]]
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    instance = json.loads(example_path.read_text(encoding="utf-8"))

    validator = Draft202012Validator(schema, registry=_schema_registry())
    errors = sorted(validator.iter_errors(instance), key=lambda error: list(error.path))
    assert not errors, "\n".join(
        f"{list(error.path)}: {error.message}" for error in errors
    )
