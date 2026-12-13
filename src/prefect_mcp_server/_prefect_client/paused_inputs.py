"""Read only the schema for a run's current pause."""

import json
import re
from typing import Any
from uuid import UUID

import httpx
from fastmcp.exceptions import ToolError
from prefect.exceptions import ObjectNotFound
from prefect.input import keyset_from_paused_state

from prefect_mcp_server._prefect_client.client import get_prefect_client
from prefect_mcp_server.types import PausedInputField, PausedInputSchema

_TYPES = {"array", "boolean", "integer", "null", "number", "object", "string"}
_FIELD = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,63}")
_UNAVAILABLE = "The paused run's input schema is unavailable or unsupported."


class _InspectionError(ToolError):
    """A safe message authored here, never a client error or schema value."""


def _types(node: dict[str, Any]) -> list[str]:
    variants = node.get("anyOf", node.get("oneOf", [node]))
    types = set()
    for variant in variants:
        kind = variant.get("type")
        for name in kind if isinstance(kind, list) else [kind]:
            if name in _TYPES:
                types.add(name)
    return sorted(types)


def _project(raw: str, pause_key: str) -> PausedInputSchema:
    """Bound the output and admit only field identifiers and known type names."""
    if len(raw) > 128 * 1024:
        raise _InspectionError(_UNAVAILABLE)
    schema = json.loads(raw)
    if not isinstance(schema, dict) or not isinstance(schema.get("properties"), dict):
        raise _InspectionError(_UNAVAILABLE)

    def resolve(node: dict[str, Any]) -> dict[str, Any]:
        # Never dereference an external schema or follow a chain of references.
        ref = node.get("$ref")
        if ref and (match := re.fullmatch(r"#/(definitions|\$defs)/([^/]+)", ref)):
            return schema.get(match[1], {}).get(match[2], {})
        return node

    fields: list[PausedInputField] = []
    # Pause counters commonly look like "1". Hide those as standalone tokens
    # without dropping unrelated field names such as "value1".
    key_pattern = re.escape(pause_key)
    if len(pause_key) < 4:
        key_pattern = rf"(?:^|[-_]){key_pattern}(?:$|[-_])"
    private_name = re.compile(key_pattern)
    omitted = bool(
        schema.keys() & {"anyOf", "oneOf", "allOf", "if", "patternProperties"}
    )

    def walk(parent: dict[str, Any], prefix: str, depth: int) -> None:
        nonlocal omitted
        properties = parent["properties"]
        required = parent.get("required", [])
        if not isinstance(required, list) or not isinstance(properties, dict):
            raise _InspectionError(_UNAVAILABLE)
        if set(required) - properties.keys():
            omitted = True
        for name, node in properties.items():
            if depth >= 4 or len(fields) >= 50:
                omitted = True
                return
            field = resolve(node)
            if (
                not _FIELD.fullmatch(name)
                or private_name.search(name)
                or node.get("writeOnly")
                or node.get("format") == "password"
                or field.get("writeOnly")
                or field.get("format") == "password"
            ):
                omitted = True
                continue
            path = prefix + name
            items = resolve(field.get("items", {}))
            types = _types(field)
            fields.append(
                {
                    "path": path,
                    "required": name in required,
                    "types": types,
                    "item_types": _types(items),
                    "details_omitted": not types
                    or bool(field.keys() - {"type", "title", "properties", "required"}),
                }
            )
            if "properties" in field:
                walk(field, path + ".", depth + 1)
            if "properties" in items:
                walk(items, path + "[].", depth + 1)

    walk(schema, "", 0)
    return {"input_requested": True, "fields": fields, "fields_omitted": omitted}


async def get_paused_flow_run_input_schema(
    *, flow_run_id: UUID, workspace_id: UUID | None
) -> PausedInputSchema:
    workspace_selected = False
    try:
        async with get_prefect_client(workspace_id=workspace_id) as client:
            workspace_selected = True
            # Establish access to this run in the selected workspace first.
            run = await client.read_flow_run(flow_run_id)
            state = run.state
            if run.id != flow_run_id or not state or not state.is_paused():
                raise _InspectionError("A currently paused flow run is required.")
            details = state.state_details
            keys = details.run_input_keyset
            if not keys:
                return {"input_requested": False, "fields": [], "fields_omitted": False}

            # State data can be authored by a flow. Never request an arbitrary
            # key, a response, a description, or a prefix of the input store.
            key = keyset_from_paused_state(state)["schema"]
            if (
                not details.pause_key
                or keys.get("schema") != key
                or key in (keys.get("response"), keys.get("description"))
                or not re.fullmatch(r"[A-Za-z0-9_-]+", key)
            ):
                raise _InspectionError(_UNAVAILABLE)
            raw = await client.read_flow_run_input(flow_run_id, key=key)
            current = await client.read_flow_run(flow_run_id)
            if (
                current.id != flow_run_id
                or not current.state
                or not current.state.is_paused()
                or current.state.id != state.id
                or current.state.state_details.pause_key != details.pause_key
                or current.state.state_details.run_input_keyset != keys
            ):
                raise _InspectionError("The pause changed. Inspect the run again.")
            return _project(raw, details.pause_key)
    except _InspectionError:
        raise
    except ObjectNotFound:
        raise ToolError("Flow run not found in the selected workspace.") from None
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 403:
            raise ToolError("Permission to read flow runs is required.") from None
        raise ToolError(_UNAVAILABLE) from None
    except Exception:
        # Request URLs include the pause key. Malformed schema and client
        # exceptions can also carry private content.
        if not workspace_selected:
            raise ToolError(
                "Could not select an authorized workspace. Check your access "
                "and specify workspace_id if more than one workspace is authorized."
            ) from None
        raise ToolError(_UNAVAILABLE) from None
