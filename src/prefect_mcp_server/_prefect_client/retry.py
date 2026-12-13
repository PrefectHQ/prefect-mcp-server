"""Review a terminal flow run and request one conditional retry."""

import time
from dataclasses import dataclass
from uuid import UUID

import httpx
from pydantic import HttpUrl

from prefect_mcp_server._prefect_client.deployment_runs import (
    Grant,
    Rejected,
    confirmation_label,
    parse_timestamp,
)
from prefect_mcp_server._prefect_client.transitions import (
    checked_run,
    current_state_id,
    state_id_for_run,
)
from prefect_mcp_server.writes import WriteResult


@dataclass(frozen=True, repr=False)
class Retry:
    run_id: UUID
    run_name: str
    run_updated: str
    state_id: UUID
    state_type: str
    state_name: str
    flow_id: UUID
    deployment_id: UUID
    deployment_name: str
    deployment_updated: str


async def read_retry(client: httpx.AsyncClient, grant: Grant, run_id: UUID) -> Retry:
    response = await client.get(f"flow_runs/{run_id}")
    if response.status_code == 403:
        raise Rejected("permission", "see_flows")
    run = checked_run(response, grant)
    labels = run.get("labels")
    if (
        run["state_type"] not in {"FAILED", "CRASHED"}
        or run["parent_task_run_id"] is not None
        or not isinstance(run["context"], dict)
        or "execution_plan" in run["context"]
        or (
            labels is not None
            and (
                not isinstance(labels, dict)
                or "prefect.execution_plan.snapshot_id" in labels
            )
        )
        or not run["deployment_id"]
    ):
        raise Rejected("rule", "a top-level failed or crashed deployment run")
    state_id = current_state_id(run, run_id, run["state_type"])
    deployment_id, flow_id = UUID(run["deployment_id"]), UUID(run["flow_id"])
    if not deployment_id.int or not flow_id.int:
        raise ValueError("Missing deployment or flow")
    parse_timestamp(run["updated"])

    # Read a fresh revision even if an individual deployment GET is cached.
    response = await client.post(
        "deployments/filter",
        json={"deployments": {"id": {"any_": [str(deployment_id)]}}, "limit": 1},
    )
    if response.status_code == 403:
        raise Rejected("permission", "see_deployments")
    if response.status_code != 200:
        raise ValueError("Expected a complete deployment response")
    rows = response.json()
    if not isinstance(rows, list) or len(rows) != 1:
        raise Rejected("rule", "one visible linked deployment")
    deployment = rows[0]
    if (
        deployment["id"] != str(deployment_id)
        or deployment["flow_id"] != str(flow_id)
        or run["work_queue_id"] != deployment["work_queue_id"]
        or deployment.get("account_id", str(grant.account)) != str(grant.account)
        or deployment.get("workspace_id", str(grant.workspace)) != str(grant.workspace)
        or deployment["paused"] is not False
        or deployment["disabled"] is not False
    ):
        raise Rejected("rule", "the current active deployment for this flow")
    parse_timestamp(deployment["updated"])
    return Retry(
        run_id=run_id,
        run_name=confirmation_label(run["name"]),
        run_updated=run["updated"],
        state_id=state_id,
        state_type=run["state_type"],
        state_name=confirmation_label(run["state"]["name"]),
        flow_id=flow_id,
        deployment_id=deployment_id,
        deployment_name=confirmation_label(deployment["name"]),
        deployment_updated=deployment["updated"],
    )


async def retry(client: httpx.AsyncClient, grant: Grant, target: Retry) -> WriteResult:
    if grant.expires <= time.time():
        raise Rejected("permission", "current individual Cloud session")
    path = f"flow_runs/{target.run_id}"
    response = await client.post(
        f"{path}/retry_if_unchanged",
        json={
            "expected_state_id": str(target.state_id),
            "expected_flow_run_updated": target.run_updated,
            "expected_deployment_id": str(target.deployment_id),
            "expected_deployment_updated": target.deployment_updated,
        },
    )
    if response.status_code == 403:
        raise Rejected("permission", "run_flows and access to the deployment")
    if response.status_code in {404, 405}:
        raise Rejected("rule", "support for retrying this exact run and deployment")
    if response.status_code in {400, 409, 422}:
        raise Rejected(
            "rule", "a matching flow run and deployment and new confirmation"
        )
    if response.status_code not in {200, 201}:
        raise ValueError("Unknown retry outcome")

    result = response.json()
    status, state = result["status"], result["state"]
    if result["details"]["type"] != f"{status.lower()}_details":
        raise ValueError("Inconsistent orchestration verdict")
    if response.status_code == 200 and state is None and status in {"ABORT", "WAIT"}:
        raise Rejected("rule", "check the current run and get new confirmation")
    if status != "ACCEPT" or state["name"] != "AwaitingRetry":
        raise ValueError("Unexpected transition")
    state_id = state_id_for_run(state, target.run_id, "SCHEDULED")
    if state_id == target.state_id:
        raise ValueError("Unchanged flow run state")

    # A worker may already have started. Don't attribute a later state to us.
    current = checked_run(await client.get(path), grant)
    if (
        current_state_id(current, target.run_id, "SCHEDULED") != state_id
        or current["state"]["name"] != "AwaitingRetry"
        or current["deployment_id"] != str(target.deployment_id)
        or current["flow_id"] != str(target.flow_id)
        or current["parent_task_run_id"] is not None
    ):
        raise ValueError("Unverified retry")
    return WriteResult(
        object_id=target.run_id,
        state={"type": "SCHEDULED", "name": "AwaitingRetry", "state_id": str(state_id)},
        ui_url=HttpUrl(
            f"https://app.prefect.cloud/account/{grant.account}/workspace/{grant.workspace}/runs/flow-run/{target.run_id}"
        ),
    )
