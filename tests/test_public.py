"""Public smoke tests for OpenAPI schema reference validation."""

from __future__ import annotations

from oaschema import batch_validate, check_required, flatten, validate


def test_additional_properties_are_forbidden_by_default() -> None:
    document = {
        "components": {
            "schemas": {
                "User": {
                    "type": "object",
                    "properties": {"name": {"type": "string"}},
                }
            }
        }
    }
    flat = flatten(document)
    assert flat["User"]["properties"]["name"]["type"] == "string"
    assert validate(
        {"name": "alice", "role": "root"},
        {"$ref": "#/components/schemas/User"},
        document,
    ) == [{"path": "$.role", "code": "additional-property"}]


def test_integer_does_not_accept_a_fraction() -> None:
    schema = {
        "type": "object",
        "properties": {"n": {"type": "integer"}},
        "additionalProperties": False,
    }
    assert validate({"n": 1.5}, schema, {}) == [{"path": "$.n", "code": "type"}]
    assert validate({"n": 2}, schema, {}) == []


def test_batch_items_resolve_against_their_own_document() -> None:
    items = [
        {
            "payload": {"a": 1},
            "schema": {"$ref": "#/components/schemas/X"},
            "doc": {
                "components": {
                    "schemas": {
                        "X": {
                            "type": "object",
                            "required": ["a"],
                            "properties": {"a": {"type": "integer"}},
                        }
                    }
                }
            },
        },
        {
            "payload": {"b": 2},
            "schema": {"$ref": "#/components/schemas/X"},
            "doc": {
                "components": {
                    "schemas": {
                        "X": {
                            "type": "object",
                            "required": ["b"],
                            "properties": {"b": {"type": "integer"}},
                        }
                    }
                }
            },
        },
    ]
    assert batch_validate(items) == [[], []]


def test_defaults_neither_fill_nor_satisfy_required() -> None:
    schema = {
        "type": "object",
        "required": ["name"],
        "properties": {"name": {"type": "string", "default": "guest"}},
        "additionalProperties": False,
    }
    assert check_required(schema) == ["name"]
    payload: dict = {}
    assert validate(payload, schema, {}) == [
        {"path": "$.name", "code": "required"}
    ]
    assert payload == {}


def test_nullable_property_accepts_null() -> None:
    schema = {
        "type": "object",
        "properties": {"x": {"type": "string", "nullable": True}},
        "additionalProperties": False,
    }
    assert validate({"x": None}, schema, {}) == []
    assert validate({"x": "value"}, schema, {}) == []