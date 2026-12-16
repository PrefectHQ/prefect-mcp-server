"""Automation operations for Prefect MCP server."""

from typing import Any
from uuid import UUID

from prefect.client.orchestration import PrefectClient
from prefect.events.schemas.automations import Automation
from pydantic import TypeAdapter, ValidationError
from typing_extensions import TypedDict

from prefect_mcp_server._prefect_client.client import get_prefect_client
from prefect_mcp_server._prefect_client.utils import is_detail_query
from prefect_mcp_server.types import (
    AutomationDetail,
    AutomationsResult,
)


class _AnyOf(TypedDict):
    any_: list[str]


class _State(TypedDict):
    eq_: bool


class _AutomationFilter(TypedDict, total=False):
    id: _AnyOf
    name: _AnyOf
    enabled: _State


_filters = TypeAdapter(_AutomationFilter)


# Bound the work even when a server returns small pages or no state matches.
_MAX_PAGES = 20


class _IncompleteLookup(Exception):
    pass


async def _read_matches(
    client: PrefectClient, names: list[str] | None, enabled: bool | None, limit: int
) -> list[Automation]:
    """Read one match beyond the limit so truncation is observable."""
    if names == []:
        return []

    # The SDK's list methods only read the first page. The server chooses
    # its own page size, so a short nonempty page may still have a successor.
    params: dict[str, Any] = {}
    if names is not None:
        params["automations"] = {"name": {"any_": list(dict.fromkeys(names))}}
        params["sort"] = "UPDATED_DESC"
    matches: list[Automation] = []
    seen: set[UUID] = set()
    for _ in range(_MAX_PAGES):
        response = await client.request(
            "POST", "/automations/filter", json={**params, "offset": len(seen)}
        )
        response.raise_for_status()
        page = Automation.model_validate_list(response.json())
        if not page:
            return matches
        for item in page:
            if item.id in seen:
                raise _IncompleteLookup
            seen.add(item.id)
            if names is not None and item.name not in names:
                continue
            if enabled is None or item.enabled == enabled:
                matches.append(item)
                if len(matches) > limit:
                    return matches
    raise _IncompleteLookup


async def get_automations(
    filter: dict[str, Any] | None = None,
    limit: int = 100,
    workspace_id: UUID | None = None,
) -> AutomationsResult:
    """Get automations with optional filters."""
    try:
        selected = _filters.validate_python(filter or {}, strict=True, extra="forbid")
    except ValidationError:
        return {
            "success": False,
            "count": 0,
            "automations": [],
            "error": (
                "Use id.any_ or name.any_ with a list of strings, "
                "and enabled.eq_ with a boolean."
            ),
        }

    ids = None
    if "id" in selected:
        try:
            ids = list(dict.fromkeys(UUID(value) for value in selected["id"]["any_"]))
        except ValueError:
            return {
                "success": False,
                "count": 0,
                "automations": [],
                "error": "Invalid automation ID. Use UUIDs for id.any_ or use name.any_ for names.",
            }
    detail = is_detail_query(filter)
    names = selected["name"]["any_"] if "name" in selected else None

    enabled = selected["enabled"]["eq_"] if "enabled" in selected else None

    async with get_prefect_client(workspace_id=workspace_id) as client:
        try:
            if ids is not None:
                automations = []
                for automation_id in ids:
                    item = await client.read_automation(automation_id)
                    if item is None or item.id != automation_id:
                        raise _IncompleteLookup
                    if names is not None and item.name not in names:
                        continue
                    if enabled is None or item.enabled == enabled:
                        automations.append(item)
            else:
                automations = await _read_matches(client, names, enabled, limit)

            automation_list: list[AutomationDetail] = []
            for automation in automations[:limit]:
                # Build automation dict - compact by default
                auto: AutomationDetail = {
                    "id": str(automation.id),
                    "name": automation.name,
                    "description": automation.description,
                    "enabled": automation.enabled,
                    "tags": list(automation.tags) if automation.tags else [],
                    "owner_resource": automation.owner_resource,
                }

                if detail:
                    # Full trigger and action details
                    auto["trigger"] = automation.trigger.model_dump(mode="json")
                    auto["actions"] = [
                        action.model_dump(mode="json") for action in automation.actions
                    ]
                    auto["actions_on_trigger"] = [
                        action.model_dump(mode="json")
                        for action in automation.actions_on_trigger
                    ]
                    auto["actions_on_resolve"] = [
                        action.model_dump(mode="json")
                        for action in automation.actions_on_resolve
                    ]
                else:
                    # Compact summary fields
                    trigger_dict = automation.trigger.model_dump(mode="json")
                    auto["trigger_type"] = trigger_dict.get("type", "unknown")
                    auto["action_count"] = (
                        len(automation.actions)
                        + len(automation.actions_on_trigger)
                        + len(automation.actions_on_resolve)
                    )

                automation_list.append(auto)

            return {
                "success": True,
                "detail": detail,
                "truncated": len(automations) > limit,
                "count": len(automation_list),
                "automations": automation_list,
                "error": None,
            }

        except Exception as exc:
            return {
                "success": False,
                "count": 0,
                "automations": [],
                "error": (
                    "Automation lookup incomplete. Check the IDs or narrow the filters."
                    if isinstance(exc, _IncompleteLookup)
                    else "Could not fetch automations. Check workspace access and the requested IDs."
                ),
            }


def get_automation_schema(action_type: str | None = None) -> dict[str, Any]:
    """Build the complete automation schema or focus its action definitions."""
    from prefect.events.schemas.automations import AutomationCore

    schema = AutomationCore.model_json_schema()
    schema["x-prefect-mcp-guidance"] = {
        "proactive_stuck_pending_flow_runs": {
            "description": (
                "To detect flow runs stuck in Pending, use a proactive event "
                "trigger that starts after a Pending event and expects the "
                "specific state transition event that would prove the run is "
                "no longer stuck."
            ),
            "trigger": {
                "type": "event",
                "posture": "Proactive",
                "after": ["prefect.flow-run.Pending"],
                "expect": [
                    "prefect.flow-run.Running",
                    "prefect.flow-run.Crashed",
                ],
                "for_each": ["prefect.resource.id"],
                "threshold": 1,
                "within": 300,
            },
            "note": (
                "Do not use prefect.flow-run.* as the expected event for a "
                "stuck Pending detector; it is too broad. Prefer explicit "
                "state events such as prefect.flow-run.Running and "
                "prefect.flow-run.Crashed."
            ),
        }
    }
    if action_type is not None:
        definitions = schema["$defs"]
        choices = schema["properties"]["actions"]["items"]["anyOf"]
        actions = {
            definitions[choice["$ref"].split("/")[-1]]["properties"]["type"][
                "const"
            ]: choice
            for choice in choices
        }
        if action_type not in actions:
            raise ValueError(
                f"Unknown automation action type {action_type!r}. "
                f"Expected one of: {', '.join(sorted(actions))}"
            )
        for field in ("actions", "actions_on_trigger", "actions_on_resolve"):
            schema["properties"][field]["items"]["anyOf"] = [actions[action_type]]

        # Follow references from the root, including recursive trigger definitions.
        schema.pop("$defs")
        needed: set[str] = set()

        def visit(value: Any) -> None:
            if isinstance(value, dict):
                for child in value.values():
                    visit(child)
            elif isinstance(value, list):
                for child in value:
                    visit(child)
            elif isinstance(value, str) and value.startswith("#/$defs/"):
                name = value.split("/")[-1]
                if name not in needed:
                    needed.add(name)
                    visit(definitions[name])

        visit(schema)
        schema["$defs"] = {
            name: definition
            for name, definition in definitions.items()
            if name in needed
        }
    return schema
