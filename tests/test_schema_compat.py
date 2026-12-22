"""Tests for universal JSON Schema sanitization and strict 10-tool flat-scalar MCP gate."""

from __future__ import annotations

import copy
from typing import Any

from stm32cubemx_mcp.config import SessionConfig
from stm32cubemx_mcp.schema_compat import (
    ALLOWED_SCALAR_TYPES,
    FORBIDDEN_SCHEMA_KEYS,
    MAX_SCHEMA_NESTING_DEPTH,
    patch_mcp_server_schemas,
    sanitize_json_schema,
    validate_universal_schema,
)
from stm32cubemx_mcp.server import create_server

EXPECTED_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "session",
        "observe",
        "inspect",
        "navigate",
        "set_control",
        "press",
        "raw_input",
        "project",
        "wait",
        "decide",
        "configure",
    }
)


def _walk_keys(obj: Any) -> set[str]:
    keys: set[str] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            keys.add(k)
            keys.update(_walk_keys(v))
    elif isinstance(obj, list):
        for item in obj:
            keys.update(_walk_keys(item))
    return keys


class TestSanitizeJsonSchema:
    """Unit tests for sanitize_json_schema normalizations."""

    def test_inlines_refs_and_defs_and_preserves_description(self) -> None:
        raw: dict[str, Any] = {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "title": "RootArgs",
            "type": "object",
            "$defs": {
                "CoordMode": {
                    "title": "CoordMode",
                    "type": "string",
                    "enum": ["normalized", "screen"],
                    "default": "normalized",
                }
            },
            "properties": {
                "mode": {
                    "$ref": "#/$defs/CoordMode",
                    "description": "Coordinate mode override.",
                }
            },
            "required": ["mode"],
        }
        snapshot = copy.deepcopy(raw)
        sanitized = sanitize_json_schema(raw)

        # Does not mutate caller's dict
        assert raw == snapshot
        assert "$defs" not in sanitized
        assert "$ref" not in str(sanitized)
        assert sanitized["type"] == "object"
        assert sanitized["additionalProperties"] is False
        assert sanitized["properties"]["mode"] == {
            "type": "string",
            "enum": ["normalized", "screen"],
            "description": "Coordinate mode override.",
        }
        assert validate_universal_schema("sample_tool", sanitized) == []

    def test_collapses_anyof_oneof_and_allof(self) -> None:
        raw: dict[str, Any] = {
            "type": "object",
            "definitions": {
                "EnumChoice": {
                    "type": "string",
                    "enum": ["on", "off"],
                }
            },
            "properties": {
                "opt_str": {
                    "anyOf": [{"type": "string", "minLength": 1}, {"type": "null"}],
                    "default": None,
                    "description": "Optional string.",
                },
                "num_union": {
                    "oneOf": [{"type": "integer"}, {"type": "number"}, {"type": "null"}],
                    "description": "Numeric union.",
                },
                "merged_enum": {
                    "allOf": [{"$ref": "#/definitions/EnumChoice"}],
                    "description": "Merged enum scalar.",
                },
            },
        }
        sanitized = sanitize_json_schema(raw)

        assert sanitized["properties"]["opt_str"] == {
            "type": "string",
            "description": "Optional string.",
        }
        assert sanitized["properties"]["num_union"] == {
            "type": "number",
            "description": "Numeric union.",
        }
        assert sanitized["properties"]["merged_enum"] == {
            "type": "string",
            "enum": ["on", "off"],
            "description": "Merged enum scalar.",
        }
        assert validate_universal_schema("union_tool", sanitized) == []

    def test_collapses_list_type_and_const_and_strips_all_forbidden_keys(self) -> None:
        # Build a schema containing EVERY key in FORBIDDEN_SCHEMA_KEYS
        forbidden_payload: dict[str, Any] = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "$defs": {"Unused": {"type": "string"}},
            "definitions": {"Unused2": {"type": "string"}},
            "title": "HugeTitle",
            "type": "object",
            "patternProperties": {"^x-": {"type": "string"}},
            "dependentRequired": {"str_field": ["nullable_list_type"]},
            "if": {"properties": {"str_field": {"const": "x"}}},
            "then": {},
            "else": {},
            "not": {"type": "null"},
            "properties": {
                "nullable_list_type": {
                    "type": ["integer", "null"],
                    "title": "NullableInt",
                    "default": 5,
                    "minimum": 0,
                    "maximum": 100,
                    "exclusiveMinimum": -1,
                    "exclusiveMaximum": 101,
                    "description": "Nullable list-typed int.",
                },
                "str_field": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 64,
                    "pattern": "^[a-z]+$",
                    "format": "uri",
                    "description": "String with stripped constraints.",
                },
                "const_field": {
                    "const": "fixed_val",
                    "description": "Const converted to enum.",
                },
            },
            "required": ["str_field", "ghost_missing_prop"],
        }
        sanitized = sanitize_json_schema(forbidden_payload)
        remaining_keys = _walk_keys(sanitized)

        assert remaining_keys.isdisjoint(FORBIDDEN_SCHEMA_KEYS)
        assert sanitized["properties"]["nullable_list_type"]["type"] == "integer"
        assert sanitized["properties"]["const_field"] == {
            "type": "string",
            "enum": ["fixed_val"],
            "description": "Const converted to enum.",
        }
        # Stale required name removed
        assert sanitized["required"] == ["str_field"]
        assert sanitized["additionalProperties"] is False
        assert validate_universal_schema("clean_tool", sanitized) == []

        # Also verify array constraint stripping inside sanitize_json_schema
        arr_schema = sanitize_json_schema(
            {
                "type": "object",
                "properties": {
                    "arr_field": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 10,
                        "items": {"type": ["string", "null"]},
                        "description": "Array field.",
                    }
                },
            }
        )
        assert _walk_keys(arr_schema).isdisjoint(FORBIDDEN_SCHEMA_KEYS)
        assert arr_schema["properties"]["arr_field"]["items"] == {"type": "string"}

    def test_enforces_empty_object_properties_and_handles_cyclic_ref(self) -> None:
        empty_obj = sanitize_json_schema({"type": "object"})
        assert empty_obj == {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        }
        assert validate_universal_schema("no_args", empty_obj) == []

        cyclic: dict[str, Any] = {
            "type": "object",
            "$defs": {
                "Node": {
                    "type": "object",
                    "properties": {
                        "next": {
                            "$ref": "#/$defs/Node",
                            "description": "Self link",
                        }
                    },
                }
            },
            "properties": {
                "root": {
                    "$ref": "#/$defs/Node",
                    "description": "Cyclic root",
                }
            },
        }
        sanitized = sanitize_json_schema(cyclic)
        assert "$ref" not in _walk_keys(sanitized)
        assert sanitized["properties"]["root"]["type"] == "object"
        assert sanitized["properties"]["root"]["additionalProperties"] is False

    def test_strict_all_required_marks_every_property_required(self) -> None:
        raw: dict[str, Any] = {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["status", "launch"],
                    "description": "Required action.",
                },
                "timeout_sec": {
                    "type": "number",
                    "default": 35.0,
                    "description": "Optional timeout.",
                },
                "maximize": {
                    "type": "boolean",
                    "default": False,
                    "description": "Optional maximize flag.",
                },
            },
            "required": ["action"],
        }

        standard = sanitize_json_schema(raw, strict_all_required=False)
        assert standard["required"] == ["action"]
        assert validate_universal_schema("session", standard) == []

        strict = sanitize_json_schema(raw, strict_all_required=True)
        assert strict["required"] == ["action", "timeout_sec", "maximize"]
        assert strict["additionalProperties"] is False
        assert validate_universal_schema("session", strict) == []

        # Empty object under strict_all_required=True explicitly carries required: []
        strict_empty = sanitize_json_schema({"type": "object"}, strict_all_required=True)
        assert strict_empty == {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
            "required": [],
        }
        assert validate_universal_schema("empty_tool", strict_empty) == []


class TestValidateUniversalSchema:
    """Unit tests verifying validate_universal_schema enforces flat-scalar rules."""

    def test_rejects_array_and_nested_object_parameters(self) -> None:
        schema_with_array_and_obj: dict[str, Any] = {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "ok_str": {
                    "type": "string",
                    "description": "Valid scalar string.",
                },
                "keys": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Disallowed array parameter.",
                },
                "options": {
                    "type": "object",
                    "additionalProperties": False,
                    "description": "Disallowed nested object parameter.",
                    "properties": {
                        "flag": {
                            "type": "boolean",
                            "description": "Nested boolean exceeding flat depth.",
                        }
                    },
                },
            },
        }
        violations = validate_universal_schema("bad_complex", schema_with_array_and_obj)
        joined = "\n".join(violations)
        assert "nested 'array' parameter is not allowed" in joined
        assert "nested 'object' parameter is not allowed" in joined
        assert f"exceeds maximum allowed depth {MAX_SCHEMA_NESTING_DEPTH}" in joined

    def test_catches_invalid_names_forbidden_keys_and_type_errors(self) -> None:
        bad_schema: dict[str, Any] = {
            "type": "object",
            "title": "ForbiddenTitle",
            "properties": {
                "a": {"type": ["string", "null"]},  # list type + missing description
                "bad_enum": {
                    "type": "integer",
                    "enum": [1, "two"],
                    "description": "Mismatched enum value type.",
                },
                "null_param": {
                    "type": "null",
                    "description": "Unsupported null type.",
                },
            },
            "required": ["missing_prop", "missing_prop"],
        }
        violations = validate_universal_schema("Bad-Name-Tool", bad_schema)
        joined = "\n".join(violations)
        assert "does not match required pattern" in joined
        assert "forbidden schema keyword 'title'" in joined
        assert "not a list" in joined
        assert "missing a non-empty 'description'" in joined
        assert "must set 'additionalProperties' to False" in joined
        assert "does not match type 'integer'" in joined
        assert "unsupported parameter type 'null'" in joined
        assert "not found in 'properties'" in joined
        assert "duplicate required parameter 'missing_prop'" in joined


# ---------------------------------------------------------------------------
# CRITICAL UNIVERSAL AI GATE: Real MCPServer 10-tool flat-scalar schema audit
# ---------------------------------------------------------------------------


async def test_real_server_universal_ai_schema_gate() -> None:
    """Instantiate real create_server() and verify all 10 V2 tools pass strict flat-scalar checks."""
    server = create_server(
        config=SessionConfig(vision_mode="on", installation={}),
        controller=object(),
    )
    tools = await server.list_tools()
    tool_names = [t.name for t in tools]

    # Exact V3 11-tool count and inventory
    assert len(tools) == 11, f"Expected 11 tools, got {len(tools)}: {tool_names}"
    assert set(tool_names) == EXPECTED_TOOL_NAMES

    # Hard gate: ZERO headless CubeMX CLI tools exposed
    assert "run_cubemx_cli" not in tool_names
    assert not any(
        name.endswith("_cli") or "_cli_" in name or "headless" in name for name in tool_names
    )

    # Every single tool MUST pass strict flat-scalar universal validation with zero violations
    failures: dict[str, list[str]] = {}
    for tool in tools:
        schema = tool.input_schema
        violations = validate_universal_schema(tool.name, schema)
        if violations:
            failures[tool.name] = violations

        # Root structural invariants
        assert schema.get("type") == "object", f"{tool.name} root is not object"
        assert schema.get("additionalProperties") is False, f"{tool.name} allows additionalProperties"
        props = schema.get("properties")
        assert isinstance(props, dict), f"{tool.name} missing properties"

        # Zero forbidden keywords anywhere (including anyOf, oneOf, allOf, $ref, $defs, title, default)
        all_keys = _walk_keys(schema)
        assert all_keys.isdisjoint(FORBIDDEN_SCHEMA_KEYS), (
            f"{tool.name} contains forbidden schema keys: {all_keys & FORBIDDEN_SCHEMA_KEYS}"
        )
        assert "items" not in all_keys, f"{tool.name} contains disallowed 'items' array keyword"

        # Strict flat-scalar check: ZERO arrays and ZERO nested objects
        for prop_name, prop_schema in props.items():
            assert isinstance(prop_schema, dict)
            prop_type = prop_schema.get("type")
            assert prop_type != "array", f"{tool.name}.{prop_name} must not be an array"
            assert prop_type != "object", f"{tool.name}.{prop_name} must not be a nested object"
            assert prop_type in ALLOWED_SCALAR_TYPES, (
                f"{tool.name}.{prop_name} has non-scalar type {prop_type!r}"
            )
            assert isinstance(prop_schema.get("description"), str) and prop_schema["description"].strip(), (
                f"{tool.name}.{prop_name} missing non-empty description"
            )

    assert failures == {}, f"Universal AI flat-scalar schema gate failed: {failures}"


async def test_patch_mcp_server_schemas_strict_all_required_mode() -> None:
    """Verify patch_mcp_server_schemas(..., strict_all_required=True) marks all params required."""
    server = create_server(
        config=SessionConfig(vision_mode="off", installation={}),
        controller=object(),
    )
    patched = patch_mcp_server_schemas(server, strict_all_required=True)
    assert patched == 11

    tools = await server.list_tools()
    assert len(tools) == 11
    for tool in tools:
        schema = tool.input_schema
        assert validate_universal_schema(tool.name, schema) == []
        assert schema.get("required") == list(schema.get("properties", {}).keys())
