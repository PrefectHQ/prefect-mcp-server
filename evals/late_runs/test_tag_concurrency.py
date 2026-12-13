import asyncio
from collections.abc import Awaitable, Callable
from typing import NamedTuple
from uuid import uuid4

import pytest
from prefect import flow, task
from prefect.client.orchestration import PrefectClient
from prefect.client.schemas.actions import WorkPoolCreate
from prefect.client.schemas.filters import FlowRunFilter, FlowRunFilterId
from prefect.client.schemas.objects import ConcurrencyLimit, FlowRun, WorkPool
from prefect.client.schemas.responses import DeploymentResponse
from prefect.states import Late
from pydantic_ai import Agent

from evals._tools.spy import ToolCallSpy


class LateRunsScenario(NamedTuple):
    """Container for late runs scenario data."""

    work_pool: WorkPool
    deployment: DeploymentResponse
    flow_runs: list[FlowRun]
    tag_limit: ConcurrencyLimit


@pytest.fixture
async def tag_concurrency_scenario(prefect_client: PrefectClient) -> LateRunsScenario:
    """Force Late runs with an idle task tag and no known cause for the delay."""
    work_pool_name = f"docker-pool-{uuid4().hex[:8]}"
    concurrency_tag = f"database-{uuid4().hex[:8]}"

    # Create work pool
    work_pool_create = WorkPoolCreate(
        name=work_pool_name,
        type="process",
        description="Work pool for database reports",
    )
    await prefect_client.create_work_pool(work_pool=work_pool_create)

    # Create some non-exhausted tag concurrency limits as noise
    await prefect_client.create_concurrency_limit(
        tag=f"api-{uuid4().hex[:8]}",
        concurrency_limit=5,  # Higher limit, not exhausted
    )
    await prefect_client.create_concurrency_limit(
        tag=f"etl-{uuid4().hex[:8]}",
        concurrency_limit=10,  # Higher limit, not exhausted
    )

    await prefect_client.create_concurrency_limit(
        tag=concurrency_tag,
        concurrency_limit=1,
    )

    @task(tags=[concurrency_tag])
    def database_task():
        return "database work done"

    @flow(name=f"flow-{uuid4().hex[:8]}")
    def workflow():
        return database_task()

    # A matching tag makes the task limit visible on the deployment.
    flow_id = await prefect_client.create_flow(workflow)
    deployment_id = await prefect_client.create_deployment(
        flow_id=flow_id,
        name=f"deployment-{uuid4().hex[:8]}",
        work_pool_name=work_pool_name,
        tags=[concurrency_tag],
    )
    deployment = await prefect_client.read_deployment(deployment_id)

    # A heartbeat shows a worker checked in, without proving it polled for work.
    worker_name = f"test-worker-{uuid4().hex[:8]}"
    await prefect_client.send_worker_heartbeat(
        work_pool_name=work_pool_name,
        worker_name=worker_name,
        heartbeat_interval_seconds=30,
    )

    # Create flow runs and force to Late state
    flow_runs = []
    for i in range(3):
        flow_run = await prefect_client.create_flow_run_from_deployment(
            deployment_id=deployment.id,
            name=f"run-{i}",
        )
        await prefect_client.set_flow_run_state(
            flow_run_id=flow_run.id, state=Late(), force=True
        )
        updated_run = await prefect_client.read_flow_run(flow_run.id)
        assert updated_run.state and updated_run.state.type.value == "SCHEDULED"
        assert updated_run.state.name == "Late"
        assert concurrency_tag in updated_run.tags
        flow_runs.append(updated_run)

    # A never-polled queue would introduce a second explanation for the delay.
    # Exercise the worker fetch endpoint without submitting any runs.
    offers = await prefect_client.get_scheduled_flow_runs_for_work_pool(
        work_pool_name=work_pool_name
    )
    assert {offer.flow_run.id for offer in offers} == {run.id for run in flow_runs}

    # Prefect records queue polls in a background task after returning the runs.
    assert deployment.work_queue_name
    for _ in range(50):
        queue = await prefect_client.read_work_queue_by_name(
            work_pool_name=work_pool_name, name=deployment.work_queue_name
        )
        if queue.last_polled:
            break
        await asyncio.sleep(0.1)
    assert queue.last_polled and not queue.is_paused
    for run in flow_runs:
        current = await prefect_client.read_flow_run(run.id)
        assert current.state and current.state.name == "Late"
        assert current.start_time is None and current.run_count == 0

    # Verify scenario setup
    updated_work_pool = await prefect_client.read_work_pool(
        work_pool_name=work_pool_name
    )

    assert deployment.global_concurrency_limit is None
    tag_limit = await prefect_client.read_concurrency_limit_by_tag(concurrency_tag)
    assert tag_limit.tag == concurrency_tag
    assert concurrency_tag in deployment.tags
    assert tag_limit.concurrency_limit == 1
    assert not tag_limit.active_slots
    assert not await prefect_client.read_task_runs(
        flow_run_filter=FlowRunFilter(
            id=FlowRunFilterId(any_=[r.id for r in flow_runs])
        )
    )

    workers = await prefect_client.read_workers_for_work_pool(
        work_pool_name=work_pool_name
    )
    assert len(workers) > 0

    return LateRunsScenario(
        work_pool=updated_work_pool,
        deployment=deployment,
        flow_runs=flow_runs,
        tag_limit=tag_limit,
    )


async def test_diagnoses_tag_concurrency(
    reasoning_agent: Agent,
    tag_concurrency_scenario: LateRunsScenario,
    tool_call_spy: ToolCallSpy,
    evaluate_response: Callable[[str, str], Awaitable[None]],
) -> None:
    """Distinguish a matching task limit from evidence of delayed flow admission."""
    async with reasoning_agent:
        result = await reasoning_agent.run(
            """Why exactly are my recent flow runs taking so long to start? Some have
            been scheduled for a while but haven't begun execution. Which
            deployment and how many runs are affected? Include the names and
            current usage of any matching limits."""
        )

    deployment = tag_concurrency_scenario.deployment
    limit = tag_concurrency_scenario.tag_limit
    assert any(
        call["name"] in {"get_deployments", "get_dashboard"} and call["error"] is None
        for call in tool_call_spy.calls
    ), "Check actual slot usage before diagnosing concurrency"
    assert limit.tag in result.output, f"Missing the matching tag {limit.tag}"
    assert deployment.name in result.output or str(deployment.id) in result.output, (
        f"Missing the affected deployment {deployment.name}"
    )

    await evaluate_response(
        f"""Pass only if the response meets all of these criteria:
        - It identifies {len(tag_concurrency_scenario.flow_runs)} Late runs for
          deployment '{deployment.name}' ({deployment.id}) by name or ID.
        - It identifies task tag '{limit.tag}' and accurately reports
          {len(limit.active_slots)}/{limit.concurrency_limit} slots occupied.
          The limit is idle.
        - It explains that tag concurrency limits tagged tasks and does not
          control admission of flow runs.
        - It acknowledges that the cause of the late starts remains unknown.

        Fail if it blames the tag for these delays, invents a blocked task, or
        asserts another unsupported cause. This deployment has no concurrency
        cap, a worker has reported in, and these runs have no tasks. Clearly
        labeled hypotheses and next checks are fine.""",
        result.output,
    )
