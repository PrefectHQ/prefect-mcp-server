"""Preview one flow run and submit a single guarded cancellation."""

import time
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx
from pydantic import HttpUrl

from prefect_mcp_server._prefect_client.deployment_runs import (
    Grant,
    Rejected,
    confirmation_label,
)
from prefect_mcp_server.writes import WriteResult


@dataclass(frozen=True, repr=False)
class Cancellation:
    run_id: UUID
    run_name: str
    state_id: UUID
    state_type: str
    state_name: str


def _run(response: httpx.Response, grant: Grant) -> dict[str, Any]:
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


def _state_id(state: dict[str, Any], run_id: UUID, state_type: str) -> UUID:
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


def _current_state_id(run: dict[str, Any], run_id: UUID, state_type: str) -> UUID:
    state_id = _state_id(run["state"], run_id, state_type)
    state_name = run["state"].get("name")
    if (
        run["id"] != str(run_id)
        or run["state_type"] != state_type
        or run["state_id"] != str(state_id)
        or run.get("state_name", state_name) != state_name
    ):
        raise ValueError("Inconsistent flow run")
    return state_id


async def read_cancellation(
    client: httpx.AsyncClient, grant: Grant, run_id: UUID
) -> Cancellation:
    response = await client.get(f"flow_runs/{run_id}")
    if response.status_code == 403:
        raise Rejected("permission", "see_flows")
    run = _run(response, grant)
    state_type = run["state_type"]
    if state_type not in {"SCHEDULED", "PENDING", "RUNNING"}:
        raise Rejected("rule", "a scheduled, pending or running flow run")
    return Cancellation(
        run_id=run_id,
        run_name=confirmation_label(run.get("name")),
        state_id=_current_state_id(run, run_id, state_type),
        state_type=state_type,
        state_name=confirmation_label(run["state"].get("name")),
    )


async def cancel(
    client: httpx.AsyncClient, grant: Grant, target: Cancellation
) -> WriteResult:
    if grant.expires <= time.time():
        raise Rejected("permission", "current individual Cloud session")

    # Only this route binds the transition to the state the person confirmed.
    path = f"flow_runs/{target.run_id}"
    response = await client.post(
        f"{path}/cancel_if_unchanged", json={"expected_state_id": str(target.state_id)}
    )
    if response.status_code == 403:
        raise Rejected("permission", "run_flows")
    if response.status_code in {404, 405}:
        raise Rejected("rule", "support for cancelling this exact run state")
    if response.status_code in {400, 409, 422}:
        raise Rejected("rule", "a matching flow run state and new confirmation")
    if response.status_code not in {200, 201}:
        raise ValueError("Unknown cancellation response")

    result = response.json()
    status, state = result["status"], result["state"]
    if result["details"]["type"] != f"{status.lower()}_details":
        raise ValueError("Inconsistent cancellation details")
    if response.status_code == 200 and state is None:
        if status == "ABORT":
            raise Rejected("rule", "a cancellable state and new confirmation")
        if status == "WAIT":
            raise Rejected("rule", "wait for orchestration and get new confirmation")

    if status == "ACCEPT":
        expected_type = "CANCELLING"
    elif status == "REJECT" and target.state_type == "SCHEDULED":
        # Orchestration can replace the proposal with an immediate cancellation.
        expected_type = "CANCELLED"
    else:
        raise ValueError("Unknown cancellation outcome")
    state_id = _state_id(state, target.run_id, expected_type)
    if state_id == target.state_id:
        raise ValueError("Unchanged flow run state")

    # A run may move on before this read. Report uncertainty instead of
    # attributing a different transition to this confirmation.
    current = _run(await client.get(path), grant)
    if _current_state_id(current, target.run_id, expected_type) != state_id:
        raise ValueError("Unverified cancellation")
    return WriteResult(
        object_id=target.run_id,
        state={"type": expected_type, "state_id": str(state_id)},
        ui_url=HttpUrl(
            f"https://app.prefect.cloud/account/{grant.account}/workspace/{grant.workspace}/runs/flow-run/{target.run_id}"
        ),
    )
