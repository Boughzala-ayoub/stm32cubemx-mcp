"""Universal JSON Schema sanitization and strict flat-scalar validation for MCP tools.

Ensures every tool schema registered on an MCP server works cleanly across all major
AI models and MCP clients, including OpenAI strict mode / Codex, Anthropic Claude,
Google Gemini CLI / AI Studio, Cursor, VS Code Copilot, OpenCode, Windsurf,
Cline/Roo, and local Ollama / LM Studio backends.
"""

from __future__ import annotations

import copy
import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer

TOOL_NAME_PATTERN: re.Pattern[str] = re.compile(r"^[a-z][a-z0-9_]{0,31}$")

ALLOWED_SCALAR_TYPES: frozenset[str] = frozenset({"string", "integer", "number", "boolean"})

# Root tool object is depth 0; flat scalar parameters sit at depth 1.
MAX_SCHEMA_NESTING_DEPTH: int = 1

FORBIDDEN_SCHEMA_KEYS: frozenset[str] = frozenset(
    {
        "$schema",
        "$defs",
        "definitions",
        "$ref",
        "title",
        "default",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "minItems",
        "maxItems",
        "minLength",
        "maxLength",
        "pattern",
        "format",
        "const",
        "anyOf",
        "oneOf",
        "allOf",
        "not",
        "dependentRequired",
        "if",
        "then",
        "else",
        "patternProperties",
    }
)


def _infer_primitive_type(value: Any) -> str:
    """Infer a JSON Schema primitive type name from a Python literal value."""
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return "string"


def _matches_scalar_type(value: Any, scalar_type: str) -> bool:
    """Return True if a literal enum value matches its declared JSON Schema scalar type."""
    if scalar_type == "boolean":
        return isinstance(value, bool)
    if scalar_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if scalar_type == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if scalar_type == "string":
        return isinstance(value, str)
    return False


def _is_null_schema(node: Any) -> bool:
    """Return True if a schema node represents solely the JSON null type."""
    if not isinstance(node, dict):
        return False
    node_type = node.get("type")
    if node_type == "null":
        return True
    if isinstance(node_type, list) and len(node_type) == 1 and node_type[0] == "null":
        return True
    if "const" in node and node["const"] is None and len(node) <= 2:
        return True
    return False


def _resolve_json_pointer(
    ref: str,
    root_schema: dict[str, Any],
    defs_map: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """Resolve an internal JSON Pointer ``$ref`` against ``defs_map`` or ``root_schema``."""
    if not isinstance(ref, str) or not ref.startswith("#/"):
        return None

    raw_parts = ref[2:].split("/")
    parts = [p.replace("~1", "/").replace("~0", "~") for p in raw_parts]

    if len(parts) == 2 and parts[0] in ("$defs", "definitions"):
        target = defs_map.get(parts[1])
        if isinstance(target, dict):
            return copy.deepcopy(target)

    current: Any = root_schema
    for part in parts:
        if isinstance(current, dict) and part in current:
            current = current[part]
        else:
            return None

    return copy.deepcopy(current) if isinstance(current, dict) else None


def _collect_defs(schema: dict[str, Any], out: dict[str, dict[str, Any]]) -> None:
    """Recursively gather all ``$defs`` and ``definitions`` entries into ``out``."""
    for def_key in ("$defs", "definitions"):
        block = schema.get(def_key)
        if isinstance(block, dict):
            for name, def_schema in block.items():
                if isinstance(def_schema, dict):
                    out.setdefault(name, copy.deepcopy(def_schema))
                    _collect_defs(def_schema, out)

    for key, val in schema.items():
        if key in ("$defs", "definitions"):
            continue
        if isinstance(val, dict):
            _collect_defs(val, out)
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, dict):
                    _collect_defs(item, out)


def _collapse_union(
    variants: list[Any],
    parent_description: str | None,
    root_schema: dict[str, Any],
    defs_map: dict[str, dict[str, Any]],
    seen_refs: frozenset[str],
    *,
    strict_all_required: bool,
) -> dict[str, Any]:
    """Collapse ``anyOf`` / ``oneOf`` unions into a single universally accepted schema."""
    non_null_raw = [v for v in variants if isinstance(v, dict) and not _is_null_schema(v)]
    if not non_null_raw:
        result: dict[str, Any] = {"type": "string"}
        if parent_description:
            result["description"] = parent_description
        return result

    sanitized_variants = [
        _sanitize_node(
            v,
            root_schema,
            defs_map,
            seen_refs,
            is_root=False,
            strict_all_required=strict_all_required,
        )
        for v in non_null_raw
    ]

    if len(sanitized_variants) == 1:
        chosen = sanitized_variants[0]
    else:
        types = {v.get("type") for v in sanitized_variants if isinstance(v.get("type"), str)}
        if types == {"integer", "number"}:
            chosen = {"type": "number"}
        elif len(types) == 1 and all("enum" in v for v in sanitized_variants):
            merged_enum: list[Any] = []
            for v in sanitized_variants:
                for item in v.get("enum", []):
                    if item not in merged_enum:
                        merged_enum.append(item)
            chosen = {"type": next(iter(types)), "enum": merged_enum}
        else:
            chosen = sanitized_variants[0]

    if parent_description:
        chosen["description"] = parent_description
    return chosen


def _merge_all_of(
    branches: list[Any],
    parent_extras: dict[str, Any],
    root_schema: dict[str, Any],
    defs_map: dict[str, dict[str, Any]],
    seen_refs: frozenset[str],
    *,
    strict_all_required: bool,
) -> dict[str, Any]:
    """Flatten ``allOf`` branches into a single merged schema node."""
    merged: dict[str, Any] = {}
    merged_properties: dict[str, Any] = {}
    merged_required: list[str] = []

    for branch in branches:
        if not isinstance(branch, dict):
            continue
        sanitized = _sanitize_node(
            branch,
            root_schema,
            defs_map,
            seen_refs,
            is_root=False,
            strict_all_required=strict_all_required,
        )
        if "properties" in sanitized and isinstance(sanitized["properties"], dict):
            merged_properties.update(sanitized["properties"])
        if "required" in sanitized and isinstance(sanitized["required"], list):
            for req in sanitized["required"]:
                if isinstance(req, str) and req not in merged_required:
                    merged_required.append(req)
        for k, v in sanitized.items():
            if k not in ("properties", "required"):
                merged[k] = v

    if merged_properties:
        merged["type"] = "object"
        merged["properties"] = merged_properties
        merged["additionalProperties"] = False
        if strict_all_required:
            merged["required"] = list(merged_properties.keys())
        elif merged_required:
            merged["required"] = [r for r in merged_required if r in merged_properties]

    for k, v in parent_extras.items():
        if k == "description" and isinstance(v, str) and v.strip():
            merged["description"] = v
        elif k not in merged and k not in FORBIDDEN_SCHEMA_KEYS:
            merged[k] = v

    if "type" not in merged:
        merged["type"] = "object" if "properties" in merged else "string"

    return merged


def _sanitize_node(
    node: dict[str, Any],
    root_schema: dict[str, Any],
    defs_map: dict[str, dict[str, Any]],
    seen_refs: frozenset[str],
    *,
    is_root: bool,
    strict_all_required: bool,
) -> dict[str, Any]:
    """Recursively sanitize a JSON Schema node into the universal safe subset."""
    working = dict(node)
    parent_description = (
        working.get("description")
        if isinstance(working.get("description"), str) and working.get("description")
        else None
    )

    # 1. Resolve $ref (with cycle guard) and merge sibling metadata such as description.
    ref = working.get("$ref")
    if isinstance(ref, str):
        if ref in seen_refs:
            fallback: dict[str, Any] = {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            }
            if strict_all_required:
                fallback["required"] = []
            if parent_description:
                fallback["description"] = parent_description
            return fallback

        resolved = _resolve_json_pointer(ref, root_schema, defs_map)
        if resolved is None:
            resolved = {"type": "string"}

        sibling_overrides = {
            k: v for k, v in working.items() if k != "$ref" and k not in FORBIDDEN_SCHEMA_KEYS
        }
        merged_ref = {**resolved, **sibling_overrides}
        if parent_description:
            merged_ref["description"] = parent_description
        return _sanitize_node(
            merged_ref,
            root_schema,
            defs_map,
            seen_refs | {ref},
            is_root=is_root,
            strict_all_required=strict_all_required,
        )

    # 2. Collapse anyOf / oneOf unions (e.g. Optional[T] -> T).
    for union_key in ("anyOf", "oneOf"):
        variants = working.get(union_key)
        if isinstance(variants, list):
            collapsed = _collapse_union(
                variants,
                parent_description,
                root_schema,
                defs_map,
                seen_refs,
                strict_all_required=strict_all_required,
            )
            if is_root:
                return _ensure_object_root(collapsed, strict_all_required=strict_all_required)
            return collapsed

    # 3. Flatten allOf (commonly emitted by Pydantic for annotated Enum/model fields).
    if isinstance(working.get("allOf"), list):
        parent_extras = {
            k: v for k, v in working.items() if k != "allOf" and k not in FORBIDDEN_SCHEMA_KEYS
        }
        collapsed_all = _merge_all_of(
            working["allOf"],
            parent_extras,
            root_schema,
            defs_map,
            seen_refs,
            strict_all_required=strict_all_required,
        )
        if is_root:
            return _ensure_object_root(collapsed_all, strict_all_required=strict_all_required)
        return collapsed_all

    # 4. Preserve const semantics as a single-element enum before stripping forbidden keys.
    if "const" in working and "enum" not in working:
        const_val = working["const"]
        if const_val is not None:
            working["enum"] = [const_val]
            working.setdefault("type", _infer_primitive_type(const_val))

    # 5. Strip all forbidden keywords.
    cleaned: dict[str, Any] = {
        k: v for k, v in working.items() if k not in FORBIDDEN_SCHEMA_KEYS
    }

    # 6. Collapse list-typed "type" (e.g. ["string", "null"] -> "string").
    raw_type = cleaned.get("type")
    if isinstance(raw_type, list):
        non_null_types = [t for t in raw_type if isinstance(t, str) and t != "null"]
        cleaned["type"] = non_null_types[0] if non_null_types else "string"

    # 7. Clean enum values and infer missing type if possible.
    if "enum" in cleaned:
        raw_enum = cleaned["enum"]
        if isinstance(raw_enum, list):
            non_null_enum = [v for v in raw_enum if v is not None]
            if non_null_enum:
                cleaned["enum"] = non_null_enum
                if "type" not in cleaned:
                    cleaned["type"] = _infer_primitive_type(non_null_enum[0])
            else:
                cleaned.pop("enum", None)
        else:
            cleaned.pop("enum", None)

    # 8. Infer type from structural keywords if still omitted.
    if "type" not in cleaned:
        if is_root or "properties" in cleaned:
            cleaned["type"] = "object"
        elif "items" in cleaned:
            cleaned["type"] = "array"
        else:
            cleaned["type"] = "string"

    node_type = cleaned.get("type")

    # 9. Normalize object schemas.
    if node_type == "object" or is_root:
        cleaned["type"] = "object"
        raw_props = cleaned.get("properties")
        sanitized_props: dict[str, Any] = {}
        if isinstance(raw_props, dict):
            for prop_name, prop_schema in raw_props.items():
                if isinstance(prop_schema, dict):
                    sanitized_props[prop_name] = _sanitize_node(
                        prop_schema,
                        root_schema,
                        defs_map,
                        seen_refs,
                        is_root=False,
                        strict_all_required=strict_all_required,
                    )
                else:
                    sanitized_props[prop_name] = {"type": "string"}
        cleaned["properties"] = sanitized_props
        cleaned["additionalProperties"] = False

        if strict_all_required:
            cleaned["required"] = list(sanitized_props.keys())
        else:
            raw_required = cleaned.get("required")
            if isinstance(raw_required, list):
                filtered_required: list[str] = []
                for req in raw_required:
                    if (
                        isinstance(req, str)
                        and req in sanitized_props
                        and req not in filtered_required
                    ):
                        filtered_required.append(req)
                if filtered_required:
                    cleaned["required"] = filtered_required
                else:
                    cleaned.pop("required", None)
            else:
                cleaned.pop("required", None)

    # 10. Normalize array schemas.
    elif node_type == "array":
        raw_items = cleaned.get("items")
        if isinstance(raw_items, dict) and raw_items:
            sanitized_items = _sanitize_node(
                raw_items,
                root_schema,
                defs_map,
                seen_refs,
                is_root=False,
                strict_all_required=strict_all_required,
            )
        else:
            sanitized_items = {"type": "string"}
        cleaned["items"] = sanitized_items
        cleaned.pop("additionalProperties", None)

    # 11. Scalar schemas should not carry stray object/array keywords.
    else:
        cleaned.pop("properties", None)
        cleaned.pop("required", None)
        cleaned.pop("additionalProperties", None)
        cleaned.pop("items", None)

    return cleaned


def _ensure_object_root(
    schema: dict[str, Any],
    *,
    strict_all_required: bool = False,
) -> dict[str, Any]:
    """Guarantee a root tool schema is a valid object schema."""
    if schema.get("type") != "object":
        base: dict[str, Any] = {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        }
        if strict_all_required:
            base["required"] = []
        return base
    props = schema.setdefault("properties", {})
    schema["additionalProperties"] = False
    if strict_all_required and isinstance(props, dict):
        schema["required"] = list(props.keys())
    return schema


def sanitize_json_schema(
    schema: dict[str, Any],
    *,
    strict_all_required: bool = False,
) -> dict[str, Any]:
    """Return a deep-copied, universally compatible JSON Schema for MCP tools.

    Performs the following normalizations:
    - Resolves and inlines internal ``$ref`` references to ``$defs`` / ``definitions``.
    - Collapses nullable ``anyOf`` / ``oneOf`` unions (e.g. ``[T, {"type": "null"}]``)
      to ``T`` while preserving parent ``description`` metadata.
    - Collapses list-typed ``"type"`` (e.g. ``["string", "null"]`` -> ``"string"``).
    - Strips all keys in :data:`FORBIDDEN_SCHEMA_KEYS`.
    - Guarantees every ``"type": "object"`` schema includes ``"properties"`` (at least
      ``{}``) and ``"additionalProperties": False``.
    - Keeps ``"required"`` listing only truly required parameters by default, or lists
      every property when ``strict_all_required=True`` (for callers explicitly targeting
      OpenAI-strict all-required schemas).
    """
    if not isinstance(schema, dict):
        empty: dict[str, Any] = {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        }
        if strict_all_required:
            empty["required"] = []
        return empty

    root_copy = copy.deepcopy(schema)
    defs_map: dict[str, dict[str, Any]] = {}
    _collect_defs(root_copy, defs_map)

    return _sanitize_node(
        root_copy,
        root_copy,
        defs_map,
        frozenset(),
        is_root=True,
        strict_all_required=strict_all_required,
    )


def validate_universal_schema(tool_name: str, schema: dict[str, Any]) -> list[str]:
    """Validate a tool name and input JSON Schema for strict flat-scalar universal compatibility.

    Checks:
    - ``tool_name`` matches ``^[a-z][a-z0-9_]{0,31}$``.
    - No keyword from :data:`FORBIDDEN_SCHEMA_KEYS` appears anywhere in the schema.
    - No ``"type"`` field is list-typed (e.g. ``["string", "null"]``).
    - Root schema is ``"type": "object"`` with ``"properties"`` dict and
      ``"additionalProperties": False``.
    - Every parameter in ``"properties"`` is a **flat scalar** (``string``, ``integer``,
      ``number``, or ``boolean``, optionally with ``enum``) — nested ``"object"`` and
      ``"array"`` parameters are explicitly rejected.
    - Every parameter in ``"properties"`` includes a non-empty ``"description"``.
    - Any ``"required"`` list contains only unique parameter names present in ``"properties"``.

    Returns:
        A list of human-readable violation strings; an empty list means 100% pass.
    """
    violations: list[str] = []

    if not isinstance(tool_name, str) or not TOOL_NAME_PATTERN.match(tool_name):
        violations.append(
            f"Tool name '{tool_name}' does not match required pattern ^[a-z][a-z0-9_]{{0,31}}$"
        )

    if not isinstance(schema, dict):
        violations.append("Root schema must be a JSON object dict")
        return violations

    root_label = tool_name or "<root>"

    def _check_forbidden_recursive(node: Any, path: str, depth: int) -> None:
        if isinstance(node, dict):
            if depth > MAX_SCHEMA_NESTING_DEPTH:
                violations.append(
                    f"{path}: nesting depth {depth} exceeds maximum allowed depth {MAX_SCHEMA_NESTING_DEPTH}"
                )
            for key in sorted(node.keys()):
                if key in FORBIDDEN_SCHEMA_KEYS:
                    violations.append(f"{path}: forbidden schema keyword '{key}'")
            sub_props = node.get("properties")
            if isinstance(sub_props, dict):
                for sub_name, sub_val in sub_props.items():
                    _check_forbidden_recursive(sub_val, f"{path}.{sub_name}", depth + 1)
            sub_items = node.get("items")
            if isinstance(sub_items, dict):
                _check_forbidden_recursive(sub_items, f"{path}[]", depth + 1)
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                if isinstance(item, (dict, list)):
                    _check_forbidden_recursive(item, f"{path}[{idx}]", depth + 1)

    for key in sorted(schema.keys()):
        if key in FORBIDDEN_SCHEMA_KEYS:
            violations.append(f"{root_label}: forbidden schema keyword '{key}'")

    root_type = schema.get("type")
    if isinstance(root_type, list):
        violations.append(
            f"{root_label}: 'type' must be a single string, not a list ({root_type!r})"
        )
    elif root_type != "object":
        violations.append(
            f"Root schema 'type' must be 'object', got {root_type!r}"
        )

    if schema.get("additionalProperties") is not False:
        violations.append(
            f"{root_label}: object schema must set 'additionalProperties' to False"
        )

    props = schema.get("properties")
    if not isinstance(props, dict):
        violations.append(f"{root_label}: object schema is missing 'properties' dict")
    else:
        for prop_name, prop_schema in props.items():
            prop_path = f"{root_label}.{prop_name}"
            if not isinstance(prop_schema, dict):
                violations.append(f"{prop_path}: property schema must be a dict")
                continue

            for key in sorted(prop_schema.keys()):
                if key in FORBIDDEN_SCHEMA_KEYS:
                    violations.append(f"{prop_path}: forbidden schema keyword '{key}'")

            desc = prop_schema.get("description")
            if not isinstance(desc, str) or not desc.strip():
                violations.append(
                    f"{prop_path}: parameter is missing a non-empty 'description'"
                )

            prop_type = prop_schema.get("type")
            if isinstance(prop_type, list):
                violations.append(
                    f"{prop_path}: 'type' must be a single string, not a list ({prop_type!r})"
                )
            elif not isinstance(prop_type, str) or not prop_type:
                violations.append(f"{prop_path}: missing or invalid 'type' ({prop_type!r})")
            elif prop_type in ("object", "array"):
                violations.append(
                    f"{prop_path}: nested '{prop_type}' parameter is not allowed; "
                    "all tool parameters must be flat scalars (string, integer, number, boolean)"
                )
                if prop_type == "object":
                    nested_props = prop_schema.get("properties")
                    if isinstance(nested_props, dict):
                        for np_name, np_val in nested_props.items():
                            _check_forbidden_recursive(np_val, f"{prop_path}.{np_name}", 2)
                else:
                    nested_items = prop_schema.get("items")
                    if isinstance(nested_items, dict):
                        _check_forbidden_recursive(nested_items, f"{prop_path}[]", 2)
            elif prop_type not in ALLOWED_SCALAR_TYPES:
                violations.append(
                    f"{prop_path}: unsupported parameter type {prop_type!r}; "
                    f"expected one of {sorted(ALLOWED_SCALAR_TYPES)}"
                )
            else:
                if "properties" in prop_schema:
                    violations.append(
                        f"{prop_path}: scalar parameter must not contain 'properties'"
                    )
                if "items" in prop_schema:
                    violations.append(
                        f"{prop_path}: scalar parameter must not contain 'items'"
                    )
                if "enum" in prop_schema:
                    enum_vals = prop_schema["enum"]
                    if not isinstance(enum_vals, list) or not enum_vals:
                        violations.append(
                            f"{prop_path}: 'enum' must be a non-empty list"
                        )
                    else:
                        for item in enum_vals:
                            if item is None or not _matches_scalar_type(item, prop_type):
                                violations.append(
                                    f"{prop_path}: enum value {item!r} does not match type '{prop_type}'"
                                )

    raw_req = schema.get("required")
    if raw_req is not None:
        if not isinstance(raw_req, list):
            violations.append(f"{root_label}: 'required' must be a list of strings")
        else:
            seen_req: set[str] = set()
            for req_name in raw_req:
                if not isinstance(req_name, str):
                    violations.append(
                        f"{root_label}: 'required' entries must be strings, got {req_name!r}"
                    )
                    continue
                if req_name in seen_req:
                    violations.append(
                        f"{root_label}: duplicate required parameter '{req_name}'"
                    )
                    continue
                seen_req.add(req_name)
                if isinstance(props, dict) and req_name not in props:
                    violations.append(
                        f"{root_label}: required parameter '{req_name}' not found in 'properties'"
                    )

    return violations


def patch_mcp_server_schemas(
    server: MCPServer,
    *,
    strict_all_required: bool = False,
) -> int:
    """Sanitize all registered tool parameter schemas on an ``MCPServer`` in place.

    Inspects ``server._tool_manager._tools`` (standard storage in ``mcp>=2.0.0``) and
    updates each tool's ``parameters`` dict in place using :func:`sanitize_json_schema`.

    Args:
        server: An ``MCPServer`` instance with registered tools.
        strict_all_required: If ``True``, mark every parameter in ``properties`` as
            required for OpenAI-strict mode. Defaults to ``False`` so standard MCP
            clients only pass truly required arguments.

    Returns:
        The number of registered tools whose schemas were sanitized.
    """
    tool_manager = getattr(server, "_tool_manager", None)
    if tool_manager is None:
        return 0

    tools_dict = getattr(tool_manager, "_tools", None)
    if isinstance(tools_dict, dict):
        tools_iter = list(tools_dict.values())
    elif hasattr(tool_manager, "list_tools"):
        tools_iter = list(tool_manager.list_tools())
    else:
        return 0

    patched_count = 0
    for tool in tools_iter:
        params = getattr(tool, "parameters", None)
        if not isinstance(params, dict):
            continue
        sanitized = sanitize_json_schema(params, strict_all_required=strict_all_required)
        params.clear()
        params.update(sanitized)
        patched_count += 1

    return patched_count


__all__ = [
    "ALLOWED_SCALAR_TYPES",
    "FORBIDDEN_SCHEMA_KEYS",
    "MAX_SCHEMA_NESTING_DEPTH",
    "TOOL_NAME_PATTERN",
    "patch_mcp_server_schemas",
    "sanitize_json_schema",
    "validate_universal_schema",
]
