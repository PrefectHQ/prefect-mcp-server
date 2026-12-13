"""Validate the association between Cloud flow runs and their states."""

from typing import Any
from uuid import UUID

import httpx

from prefect_mcp_server._prefect_client.deployment_runs import Grant


def checked_run(response: httpx.Response, grant: Grant) -> dict[str, Any]:
    if response.status_code != 200:
        raise ValueError("Expected a complete flow run response")
    run = response.json()
    # The hosted request URL already scopes the read. Reject conflicting IDs
    # if the response also includes them.
    for field, expected in (
        ("account_id", grant.account),
        ("workspace_id", grant.workspace),
    ):
        if field in run and run[field] != str(expected):
            raise ValueError("Unexpected flow run workspace")
    return run


def state_id_for_run(state: dict[str, Any], run_id: UUID, state_type: str) -> UUID:
    state_id = UUID(state["id"])
    details = state["state_details"]
    if (
        not state_id.int
        or state["type"] != state_type
        or details["flow_run_id"] != str(run_id)
        or details.get("task_run_id") is not None
    ):
        raise ValueError("Unverified flow run state")
    return state_id


def current_state_id(run: dict[str, Any], run_id: UUID, state_type: str) -> UUID:
    state_id = state_id_for_run(run["state"], run_id, state_type)
    state_name = run["state"].get("name")
    if (
        run["id"] != str(run_id)
        or run["state_type"] != state_type
        or run["state_id"] != str(state_id)
        or run.get("state_name", state_name) != state_name
    ):
        raise ValueError("Inconsistent flow run")
    return state_id
