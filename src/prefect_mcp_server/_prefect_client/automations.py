"""Automation operations for Prefect MCP server."""

from typing import Any
from uuid import UUID

from pydantic import TypeAdapter, ValidationError
from typing_extensions import TypedDict

from prefect_mcp_server._prefect_client.client import get_prefect_client
from prefect_mcp_server._prefect_client.utils import is_detail_query
from prefect_mcp_server.types import AutomationsResult


class _AnyOf(TypedDict):
    any_: list[str]


class _State(TypedDict):
    eq_: bool


class _AutomationFilter(TypedDict, total=False):
    id: _AnyOf
    name: _AnyOf
    enabled: _State


_filters = TypeAdapter(_AutomationFilter)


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

    async with get_prefect_client(workspace_id=workspace_id) as client:
        try:
            # Fetch by the most specific selector, then apply the remaining
            # filters before the limit. Multiple rules can share a name.
            if ids is not None:
                automations = []
                for automation_id in ids:
                    automation = await client.read_automation(automation_id)
                    if automation and (names is None or automation.name in names):
                        automations.append(automation)
            elif names is not None:
                automations = []
                for name in dict.fromkeys(names):
                    found = await client.read_automations_by_name(name)
                    automations.extend(found)
            else:
                automations = await client.read_automations()

            if "enabled" in selected:
                enabled = selected["enabled"]["eq_"]
                automations = [a for a in automations if a.enabled == enabled]

            # Apply limit
            automations = automations[:limit]

            automation_list = []
            for automation in automations:
                # Build automation dict - compact by default
                auto: dict[str, Any] = {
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
                "count": len(automation_list),
                "automations": automation_list,
                "error": None,
            }

        except Exception as e:
            return {
                "success": False,
                "count": 0,
                "automations": [],
                "error": f"Failed to fetch automations: {str(e)}",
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
