"""Integration tests for inspection tools that actually call the Prefect API."""

import asyncio
from collections.abc import AsyncGenerator
from uuid import UUID, uuid4

import pytest
from prefect import flow, task
from prefect.client.orchestration import PrefectClient
from prefect.client.schemas.filters import FlowRunFilter, FlowRunFilterId
from prefect.events.actions import DoNothing
from prefect.events.schemas.automations import AutomationCore, EventTrigger
from prefect.runtime import flow_run

from prefect_mcp_server._prefect_client import (
    get_automations,
    get_deployments,
    get_task_run,
)


@task
def sample_task(x: int) -> int:
    """A simple task for testing."""
    return x * 2


@flow
def sample_flow(n: int = 3) -> UUID:
    """A simple flow for testing."""
    for i in range(n):
        sample_task(i)
    return UUID(flow_run.id)


async def test_deployment_operations(prefect_client: PrefectClient, test_flow: UUID):
    """Read the deployment created for this test, even on an empty server."""
    name = f"inspection-{uuid4()}"
    deployment_id = await prefect_client.create_deployment(flow_id=test_flow, name=name)
    try:
        result = await get_deployments(filter={"id": {"any_": [str(deployment_id)]}})

        assert result["success"] is True
        assert len(result["deployments"]) == 1
        deployment = result["deployments"][0]
        assert deployment["id"] == str(deployment_id)
        assert deployment["name"] == name
        assert "parameters" in deployment
        assert "job_variables" in deployment
        assert result["error"] is None
    finally:
        await prefect_client.delete_deployment(deployment_id)


async def test_get_deployment_not_found():
    """Test get_deployments with non-existent ID."""
    fake_id = str(uuid4())
    result = await get_deployments(filter={"id": {"any_": [fake_id]}})

    assert result["success"] is True  # Should succeed with empty list
    assert result["deployments"] == []
    assert result["count"] == 0
    assert result["error"] is None


async def test_flow_and_task_runs(prefect_client: PrefectClient):
    """Inspect a task from this flow run, independent of run ordering."""
    run_id = sample_flow(n=3)
    # The server saves task runs from events, shortly after the flow returns.
    async with asyncio.timeout(30):
        while not (
            task_runs := await prefect_client.read_task_runs(
                flow_run_filter=FlowRunFilter(id=FlowRunFilterId(any_=[run_id])),
                limit=1,
            )
        ):
            await asyncio.sleep(0.1)
    task_run_id = str(task_runs[0].id)
    task_result = await get_task_run(task_run_id)

    assert task_result["success"] is True
    assert task_result["task_run"] is not None
    assert task_result["task_run"]["id"] == task_run_id
    assert task_result["error"] is None


async def test_get_task_run_not_found():
    """Test get_task_run with non-existent ID."""
    fake_id = str(uuid4())
    result = await get_task_run(fake_id)

    assert result["success"] is False
    assert result["task_run"] is None
    assert result["error"] is not None
    assert "not found" in result["error"].lower() or "Error fetching" in result["error"]


@pytest.fixture
async def automation(
    prefect_client: PrefectClient,
) -> AsyncGenerator[tuple[str, str], None]:
    """Seed a disabled automation for inspection in the ephemeral test harness."""
    name = f"inspection-{uuid4()}"
    automation_id = await prefect_client.create_automation(
        AutomationCore(
            name=name,
            enabled=False,
            trigger=EventTrigger(expect={"inspection.example"}),
            actions=[DoNothing()],
        )
    )
    try:
        yield str(automation_id), name
    finally:
        await prefect_client.delete_automation(automation_id)


async def test_get_automations(automation: tuple[str, str]):
    """Listing automations returns compact summaries."""
    target_id, name = automation
    result = await get_automations()

    assert result["success"] is True
    assert result["error"] is None
    assert result["count"] >= 1
    summary = next(a for a in result["automations"] if a["id"] == target_id)
    assert summary["name"] == name
    assert summary["enabled"] is False
    assert summary["trigger_type"] == "event"
    assert summary["action_count"] == 1


async def test_get_automations_with_filter(automation: tuple[str, str]):
    """ID lookups include the full definition. Name filters return summaries."""
    target_id, name = automation
    result = await get_automations(filter={"id": {"any_": [target_id]}})

    assert result["success"] is True
    assert result["count"] == 1
    detail = result["automations"][0]
    assert detail["id"] == target_id
    assert detail["trigger"]["type"] == "event"
    assert detail["actions"][0]["type"] == "do-nothing"

    result = await get_automations(filter={"name": {"any_": [name]}})

    assert result["success"] is True
    assert result["count"] == 1
    assert result["automations"][0]["id"] == target_id
    assert result["automations"][0]["name"] == name
