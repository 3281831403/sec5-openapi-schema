"""OpenAPI schema reference resolution and strict payload validation.

The gateway loads an OpenAPI document, resolves ``$ref`` chains inside the
document, and validates incoming payloads against the referenced schemas.
Extra properties are forbidden unless the schema explicitly allows them, and
``allOf`` branches are merged before a payload is checked.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any, Dict, List, Optional, Tuple

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_IPV4_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")

_MISSING = object()


def _unescape(token: str) -> str:
    return token.replace("~1", "/").replace("~0", "~")


def _walk_pointer(document: Any, ref: str) -> Any:
    if not isinstance(ref, str) or not ref.startswith("#"):
        raise ValueError("remote-ref:" + str(ref))
    if ref == "#":
        return document
    if not ref.startswith("#/"):
        raise ValueError("unresolved-ref:" + ref)
    node = document
    for raw in ref[2:].split("/"):
        token = _unescape(raw)
        if isinstance(node, Mapping):
            if token not in node:
                raise ValueError("unresolved-ref:" + ref)
            node = node[token]
        elif isinstance(node, list):
            if not token.isdigit():
                raise ValueError("unresolved-ref:" + ref)
            index = int(token)
            if index >= len(node):
                raise ValueError("unresolved-ref:" + ref)
            node = node[index]
        else:
            raise ValueError("unresolved-ref:" + ref)
    return node


def resolve_ref(document: Mapping[str, Any], ref: str) -> Any:
    """Resolve one reference, following reference chains inside the document."""
    current = ref
    node: Any = None
    for _attempt in range(8):
        node = _walk_pointer(document, current)
        if isinstance(node, Mapping) and "$ref" in node:
            current = node["$ref"]
            continue
        return node
    return node


def _resolve_schema(
    document: Mapping[str, Any],
    schema: Any,
    stack: Tuple[str, ...] = (),
) -> Any:
    while isinstance(schema, Mapping) and "$ref" in schema:
        ref = schema["$ref"]
        if ref in stack:
            raise ValueError("ref-cycle:" + str(ref))
        stack = stack + (ref,)
        schema = resolve_ref(document, ref)
    return schema


def _merge_additional(parts: Sequence[Mapping[str, Any]]) -> Any:
    values = [part["additionalProperties"] for part in parts if "additionalProperties" in part]
    if not values:
        return False
    if any(value is False for value in values):
        return False
    if all(value is True for value in values):
        return True
    for value in values:
        if isinstance(value, Mapping):
            return value
    return False


def _merge(
    document: Mapping[str, Any],
    schema: Any,
    stack: Tuple[str, ...] = (),
) -> Any:
    schema = _resolve_schema(document, schema, stack)
    if not isinstance(schema, Mapping):
        return schema
    branches = []
    raw_branches = schema.get("allOf", []) or []
    if raw_branches:
        merged = _merge(document, raw_branches[0], stack)
        if isinstance(merged, Mapping):
            branches.append(merged)
    if not branches:
        return schema
    properties: Dict[str, Any] = dict(schema.get("properties", {}) or {})
    required: List[str] = list(schema.get("required", []) or [])
    for branch in branches:
        properties.update(branch.get("properties", {}) or {})
        for name in branch.get("required", []) or []:
            if name not in required:
                required.append(name)
    merged_schema = {
        key: value for key, value in schema.items() if key != "allOf"
    }
    merged_schema["properties"] = properties
    if required:
        merged_schema["required"] = required
    merged_schema["additionalProperties"] = _merge_additional(
        [schema] + branches
    )
    return merged_schema


def flatten(document: Mapping[str, Any]) -> Dict[str, Any]:
    """Return every named schema with all ``$ref`` chains inlined."""
    container = (document.get("components", {}) or {}).get("schemas")
    if not isinstance(container, Mapping):
        container = document.get("definitions", {}) or {}
    result: Dict[str, Any] = {}
    for name, schema in container.items():
        result[name] = _expand(document, schema, ())
    return result


def _expand(
    document: Mapping[str, Any], node: Any, stack: Tuple[str, ...]
) -> Any:
    if isinstance(node, Mapping):
        if "$ref" in node:
            ref = node["$ref"]
            if ref in stack:
                raise ValueError("ref-cycle:" + str(ref))
            target = resolve_ref(document, ref)
            return _expand(document, target, stack + (ref,))
        return {
            key: _expand(document, value, stack) for key, value in node.items()
        }
    if isinstance(node, list):
        return [_expand(document, item, stack) for item in node]
    return node


def check_required(schema: Mapping[str, Any]) -> List[str]:
    """Return the dotted paths of every required property in a schema."""
    return sorted({str(name) for name in schema.get("required", []) or []})


def _type_matches(type_name: str, value: Any) -> bool:
    if type_name == "object":
        return isinstance(value, Mapping)
    if type_name == "array":
        return isinstance(value, list)
    if type_name == "string":
        return isinstance(value, str)
    if type_name == "integer":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if type_name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if type_name == "boolean":
        return isinstance(value, bool)
    if type_name == "null":
        return value is None
    return True


def _format_matches(format_name: str, value: str) -> bool:
    if format_name == "email":
        return bool(_EMAIL_RE.match(value))
    if format_name == "uuid":
        return bool(_UUID_RE.match(value))
    if format_name == "date":
        return bool(_DATE_RE.match(value))
    if format_name == "ipv4":
        if not _IPV4_RE.match(value):
            return False
        return all(0 <= int(part) <= 255 for part in value.split("."))
    return True


def _enum_matches(value: Any, options: Sequence[Any]) -> bool:
    if isinstance(value, str):
        lowered = value.lower()
        return any(
            isinstance(option, str) and option.lower() == lowered
            for option in options
        )
    for option in options:
        if type(option) is type(value) and option == value:
            return True
    return False


def _validate(
    value: Any,
    schema: Any,
    document: Mapping[str, Any],
    path: str,
    errors: List[Dict[str, str]],
    required: bool = True,
) -> None:
    schema = _merge(document, schema)
    if not isinstance(schema, Mapping):
        errors.append({"path": path, "code": "type"})
        return

    type_name = schema.get("type")
    if type_name and not _type_matches(str(type_name), value):
        errors.append({"path": path, "code": "type"})
        return

    if "enum" in schema and not _enum_matches(value, schema["enum"] or []):
        errors.append({"path": path, "code": "enum"})

    if schema.get("format") and isinstance(value, str):
        if not _format_matches(str(schema["format"]), value):
            errors.append({"path": path, "code": "format"})

    if isinstance(value, Mapping):
        properties = schema.get("properties", {}) or {}
        if required:
            for name in schema.get("required", []) or []:
                if name not in value:
                    errors.append(
                        {"path": path + "." + str(name), "code": "required"}
                    )
        for name, child in properties.items():
            if name in value:
                _validate(
                    value[name],
                    child,
                    document,
                    str(name),
                    errors,
                    False,
                )
        additional = schema.get("additionalProperties", True)
        for name, child_value in value.items():
            if name in properties:
                continue
            child_path = path + "." + str(name)
            if additional is False:
                errors.append({"path": child_path, "code": "additional-property"})
            elif isinstance(additional, Mapping):
                _validate(child_value, additional, document, name, errors, False)

    if isinstance(value, list):
        items = schema.get("items")
        if isinstance(items, Mapping):
            for index, item in enumerate(value):
                _validate(
                    item,
                    items,
                    document,
                    str(index),
                    errors,
                    False,
                )


def _apply_defaults(
    document: Mapping[str, Any], schema: Any, value: Any
) -> None:
    schema = _merge(document, schema)
    if not isinstance(schema, Mapping) or not isinstance(value, Mapping):
        return
    properties = schema.get("properties", {}) or {}
    for name, child in properties.items():
        if name not in value:
            merged = _merge(document, child)
            if isinstance(merged, Mapping) and "default" in merged:
                value[name] = merged["default"]
                continue
        if name in value:
            _apply_defaults(document, child, value[name])


def validate(
    payload: Any,
    schema: Mapping[str, Any],
    document: Mapping[str, Any],
) -> List[Dict[str, str]]:
    """Validate a payload and return every error with its full JSON path."""
    errors: List[Dict[str, str]] = []
    _apply_defaults(document, schema, payload)
    _validate(payload, schema, document, "$", errors)
    return sorted(errors, key=lambda item: (item["path"], item["code"]))


def batch_validate(items: Sequence[Mapping[str, Any]]) -> List[List[Dict[str, str]]]:
    """Validate several payloads, each against its own document."""
    results: List[List[Dict[str, str]]] = []
    cache: Dict[str, Any] = {}
    for item in items:
        document = item.get("doc", {}) or {}
        schema = item.get("schema", {})
        if isinstance(schema, Mapping) and "$ref" in schema:
            ref = schema["$ref"]
            if ref not in cache:
                cache[ref] = resolve_ref(document, ref)
            schema = cache[ref]
        results.append(validate(item.get("payload"), schema, document))
    return results