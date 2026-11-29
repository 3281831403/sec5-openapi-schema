"""OpenAPI schema reference resolution and strict payload validation.

The gateway loads an OpenAPI document, resolves ``$ref`` chains inside the
document, and validates incoming payloads against the referenced schemas.
Extra properties are forbidden unless the schema explicitly allows them, and
``allOf`` branches are merged before a payload is checked.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any, Dict, List, Tuple

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_IPV4_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")

# JSON Pointer array indexes: no sign, no leading zeros, no unicode digits.
_INDEX_RE = re.compile(r"^(?:0|[1-9][0-9]*)$")

_SPECIAL_MERGE_KEYS = ("properties", "required", "additionalProperties", "items", "allOf")

# Internal key holding scalar constraints that differ between ``allOf``
# branches.  They cannot be collapsed into a single keyword without changing
# semantics, so :func:`_validate` checks every one of them.
_RESIDUAL = "__oaschema_residual_allof__"


def _unescape(token: str) -> str:
    """Decode one JSON Pointer token (``~1`` -> ``/``, ``~0`` -> ``~``)."""
    return token.replace("~1", "/").replace("~0", "~")


def _walk_pointer(document: Any, ref: str) -> Any:
    """Resolve a single ``#``-rooted reference to a node in ``document``."""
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
            if not _INDEX_RE.match(token):
                raise ValueError("unresolved-ref:" + ref)
            index = int(token)
            if index >= len(node):
                raise ValueError("unresolved-ref:" + ref)
            node = node[index]
        else:
            # Cannot index into a scalar (or ``None``).
            raise ValueError("unresolved-ref:" + ref)
    return node


def resolve_ref(document: Mapping[str, Any], ref: str) -> Any:
    """Resolve one reference, following reference chains inside the document.

    A reference that repeats anywhere on the chain is a cycle and rejected.
    Chains are never truncated: the final non-reference node is returned or an
    error is raised.
    """
    if not isinstance(ref, str):
        raise ValueError("remote-ref:" + str(ref))
    seen = {ref}
    current = ref
    while True:
        node = _walk_pointer(document, current)
        if not (isinstance(node, Mapping) and "$ref" in node):
            return node
        target = node["$ref"]
        if not isinstance(target, str):
            raise ValueError("unresolved-ref:" + str(target))
        if target in seen:
            raise ValueError("ref-cycle:" + target)
        seen.add(target)
        current = target


def _resolve_schema(
    document: Mapping[str, Any],
    schema: Any,
    stack: Tuple[str, ...] = (),
) -> Tuple[Any, Tuple[str, ...]]:
    """Follow a ``$ref`` chain one step at a time, tracking visited refs."""
    while isinstance(schema, Mapping):
        extra = {
            key: value
            for key, value in schema.items()
            if key not in ("$ref", "allOf")
        }
        if "$ref" in schema:
            ref = schema["$ref"]
            if not isinstance(ref, str):
                raise ValueError("unresolved-ref:" + str(ref))
            if ref in stack:
                raise ValueError("ref-cycle:" + ref)
            stack = stack + (ref,)
            node = _walk_pointer(document, ref)
            if extra:
                # Sibling constraints next to ``$ref`` still apply; absorb
                # them into an ``allOf`` so an ``allOf`` already on the target
                # is preserved rather than overwritten.
                schema = {"allOf": [extra, node]}
            else:
                schema = node
            continue
        if schema.get("allOf") and extra:
            schema = {
                "allOf": [extra, *schema["allOf"]],
            }
        break
    return schema, stack


def _merge_additional(parts: Sequence[Any]) -> Any:
    """Combine ``additionalProperties`` across parts using the strictest rule.

    A part that does not declare ``additionalProperties`` forbids extra
    properties (that is the contract default), so it forces the merged value to
    ``False``.  Only when every part explicitly allows extras does the merged
    schema allow them, and schema-valued constraints are all retained.
    """
    values = []
    for part in parts:
        if not isinstance(part, Mapping):
            continue
        values.append(part.get("additionalProperties", False))
    if not values:
        return False
    if any(
        value is not True and not isinstance(value, Mapping) for value in values
    ):
        return False
    schemas = [value for value in values if isinstance(value, Mapping)]
    if schemas:
        if len(schemas) == 1:
            return schemas[0]
        return {"allOf": schemas}
    return True


def _combine_property(left: Any, right: Any) -> Any:
    """Combine two definitions of the same property without dropping either."""
    if left == right:
        return left
    return {"allOf": [left, right]}


def _combine_all(items: Sequence[Any]) -> Any:
    """Represent several element schemas as one that requires all of them."""
    if len(items) == 1:
        return items[0]
    return {"allOf": list(items)}


def _merge(
    document: Mapping[str, Any],
    schema: Any,
    stack: Tuple[str, ...] = (),
) -> Any:
    """Resolve ``$ref`` and fold every ``allOf`` branch into one schema."""
    schema, stack = _resolve_schema(document, schema, stack)
    if not isinstance(schema, Mapping):
        return schema

    raw_branches = schema.get("allOf")
    if not isinstance(raw_branches, list) or not raw_branches:
        return schema

    outer = {key: value for key, value in schema.items() if key != "allOf"}
    parts: List[Any] = [outer] if outer else []
    for branch in raw_branches:
        parts.append(_merge(document, branch, stack))

    properties: Dict[str, Any] = {}
    required: List[str] = []
    item_parts: List[Any] = []
    for part in parts:
        if not isinstance(part, Mapping):
            continue
        for name, child in (part.get("properties", {}) or {}).items():
            if name in properties:
                properties[name] = _combine_property(properties[name], child)
            else:
                properties[name] = child
        for name in part.get("required", []) or []:
            if name not in required:
                required.append(name)
        if "items" in part:
            item_parts.append(part["items"])

    # Scalar constraints that every branch shares collapse to one value.  When
    # branches disagree the keyword cannot be collapsed without letting one
    # branch override another, so each value is preserved as a residual
    # constraint and all of them are enforced.
    merged_schema: Dict[str, Any] = {}
    scalar_values: Dict[str, List[Any]] = {}
    for part in parts:
        if not isinstance(part, Mapping):
            continue
        for key, value in part.items():
            if key in _SPECIAL_MERGE_KEYS:
                continue
            if key == _RESIDUAL and isinstance(value, Mapping):
                for sub_key, sub_values in value.items():
                    bucket = scalar_values.setdefault(sub_key, [])
                    for sub_value in sub_values:
                        if sub_value not in bucket:
                            bucket.append(sub_value)
                continue
            bucket = scalar_values.setdefault(key, [])
            if value not in bucket:
                bucket.append(value)
    for key, values in scalar_values.items():
        if key == "nullable" and any(value is True for value in values):
            merged_schema[key] = True
        else:
            merged_schema[key] = values[0]
    residual = [
        {key: value for key, value in scalar_values.items() if len(value) > 1}
    ]
    if residual and residual[0]:
        merged_schema[_RESIDUAL] = residual[0]

    if properties:
        merged_schema["properties"] = properties
    if required:
        merged_schema["required"] = required
    if parts:
        merged_schema["additionalProperties"] = _merge_additional(parts)
    if item_parts:
        merged_schema["items"] = _combine_all(item_parts)
    return merged_schema


def _expand(
    document: Mapping[str, Any], node: Any, stack: Tuple[str, ...]
) -> Any:
    if isinstance(node, Mapping):
        if "$ref" in node:
            ref = node["$ref"]
            if not isinstance(ref, str):
                raise ValueError("unresolved-ref:" + str(ref))
            if ref in stack:
                raise ValueError("ref-cycle:" + ref)
            target = _walk_pointer(document, ref)
            return _expand(document, target, stack + (ref,))
        return {
            key: _expand(document, value, stack) for key, value in node.items()
        }
    if isinstance(node, list):
        return [_expand(document, item, stack) for item in node]
    return node


def flatten(document: Mapping[str, Any]) -> Dict[str, Any]:
    """Return every named schema with all ``$ref`` chains inlined."""
    container = (document.get("components", {}) or {}).get("schemas")
    if not isinstance(container, Mapping):
        container = document.get("definitions", {}) or {}
    result: Dict[str, Any] = {}
    for name, schema in container.items():
        result[name] = _expand(document, schema, ())
    return result


def _join(prefix: str, segment: str) -> str:
    return prefix + segment if not prefix else prefix + "." + segment


def _collect_required(
    node: Any, prefix: str, found: set, stack: Tuple[Any, ...] = ()
) -> None:
    if not isinstance(node, Mapping):
        return
    if id(node) in stack:
        return
    stack = stack + (id(node),)
    if "$ref" in node:
        # ``check_required`` has no document to resolve against; stop here.
        return
    for name in node.get("required", []) or []:
        found.add(_join(prefix, str(name)))
    properties = node.get("properties", {}) or {}
    if isinstance(properties, Mapping):
        for name, child in properties.items():
            _collect_required(child, _join(prefix, str(name)), found, stack)
    items = node.get("items")
    if isinstance(items, Mapping):
        _collect_required(items, prefix + "[]", found, stack)
    for branch in node.get("allOf", []) or []:
        _collect_required(branch, prefix, found, stack)


def check_required(schema: Mapping[str, Any]) -> List[str]:
    """Return the dotted paths of every required property in a schema.

    Required declarations are collected recursively, including properties of
    nested objects and the element schema of arrays.  An absent or empty
    ``required`` list imposes no requirement.
    """
    found: set = set()
    _collect_required(schema, "", found)
    return sorted(found)


def _type_matches(type_name: str, value: Any) -> bool:
    if type_name == "object":
        return isinstance(value, Mapping)
    if type_name == "array":
        return isinstance(value, list)
    if type_name == "string":
        return isinstance(value, str)
    if type_name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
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
    for option in options:
        if isinstance(value, bool) or isinstance(option, bool):
            # ``True == 1`` in Python; booleans only match booleans.
            if type(option) is type(value) and option == value:
                return True
            continue
        if isinstance(value, str) or isinstance(option, str):
            # Exact, case-sensitive comparison: never normalise case.
            if type(option) is type(value) and option == value:
                return True
            continue
        if isinstance(value, (int, float)) and isinstance(option, (int, float)):
            if option == value:
                return True
            continue
        if type(option) is type(value) and option == value:
            return True
    return False


def _constraint_values(schema: Mapping[str, Any], key: str) -> List[Any]:
    """All values a keyword must satisfy, including conflicting ``allOf`` ones."""
    residual = schema.get(_RESIDUAL)
    if isinstance(residual, Mapping) and key in residual:
        return list(residual[key])
    if key in schema:
        return [schema[key]]
    return []


def _validate(
    value: Any,
    schema: Any,
    document: Mapping[str, Any],
    path: str,
    errors: List[Dict[str, str]],
) -> None:
    schema = _merge(document, schema)
    if not isinstance(schema, Mapping):
        errors.append({"path": path, "code": "type"})
        return

    if value is None and schema.get("nullable") is True:
        # ``null`` is accepted and all remaining constraints are skipped.
        return

    for type_name in _constraint_values(schema, "type"):
        if isinstance(type_name, (list, tuple)):
            matched = any(_type_matches(str(name), value) for name in type_name)
        else:
            matched = _type_matches(str(type_name), value)
        if not matched:
            errors.append({"path": path, "code": "type"})
            return

    for options in _constraint_values(schema, "enum"):
        if not _enum_matches(value, options or []):
            errors.append({"path": path, "code": "enum"})
            break

    if isinstance(value, str):
        for format_name in _constraint_values(schema, "format"):
            if not _format_matches(str(format_name), value):
                errors.append({"path": path, "code": "format"})
                break

    if isinstance(value, Mapping):
        properties = schema.get("properties", {}) or {}
        # Required is checked on every object, however deeply nested.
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
                    path + "." + str(name),
                    errors,
                )
        additional = schema.get("additionalProperties", False)
        if additional is not True:
            for name, child_value in value.items():
                if name in properties:
                    continue
                child_path = path + "." + str(name)
                if additional is False:
                    errors.append(
                        {"path": child_path, "code": "additional-property"}
                    )
                elif isinstance(additional, Mapping):
                    _validate(
                        child_value,
                        additional,
                        document,
                        child_path,
                        errors,
                    )

    if isinstance(value, list):
        item_constraints = _constraint_values(schema, "items")
        for index, item in enumerate(value):
            child_schema: Any
            if not item_constraints:
                child_schema = {}
            elif len(item_constraints) == 1:
                child_schema = item_constraints[0]
            else:
                child_schema = {"allOf": list(item_constraints)}
            _validate(
                item,
                child_schema,
                document,
                "{}[{}]".format(path, index),
                errors,
            )


def validate(
    payload: Any,
    schema: Mapping[str, Any],
    document: Mapping[str, Any],
) -> List[Dict[str, str]]:
    """Validate a payload and return every error with its full JSON path.

    ``default`` values are documentation only: they are never written into the
    payload and never satisfy ``required``.  The payload and schema are never
    mutated.
    """
    errors: List[Dict[str, str]] = []
    _validate(payload, schema, document, "$", errors)
    return sorted(errors, key=lambda item: (item["path"], item["code"]))


def batch_validate(items: Sequence[Mapping[str, Any]]) -> List[List[Dict[str, str]]]:
    """Validate several payloads, each against its own document.

    Every item resolves references exclusively against the document it carries;
    resolution results are never reused from one item to another.
    """
    results: List[List[Dict[str, str]]] = []
    for item in items:
        document = item.get("doc", {}) or {}
        schema = item.get("schema", {})
        results.append(validate(item.get("payload"), schema, document))
    return results
