"""Exercise the tag evaluation against local Prefect data without model calls."""

from unittest.mock import AsyncMock, Mock

import pytest
from fastmcp import Client
from prefect.testing.utilities import prefect_test_harness

from evals._tools.spy import ToolCallSpy
from evals.late_runs import test_tag_concurrency as case
from evals.late_runs.conftest import background_noise as background_noise
from prefect_mcp_server._prefect_client.deployments import _deployment_diagnostic_hints
from prefect_mcp_server.server import build_prefect_mcp_server

scenario = case.tag_concurrency_scenario


@pytest.fixture
def prefect_db():
    # Keep the scenario and its unrelated deployments out of the session DB.
    with prefect_test_harness():
        yield


async def test_idle_tag_requires_evidence_from_the_affected_deployment(
    scenario: case.LateRunsScenario,
) -> None:
    deployment = scenario.deployment
    (tag,) = deployment.tags
    async with Client(build_prefect_mcp_server(include_docs_proxy=False)) as client:
        result = await client.call_tool(
            "get_deployments", {"filter": {"id": {"any_": [str(deployment.id)]}}}
        )
        pools = await client.call_tool(
            "get_work_pools",
            {"filter": {"id": {"any_": [str(scenario.work_pool.id)]}}},
        )
        overview = await client.call_tool("get_dashboard", {})
        summary = await client.call_tool("get_deployments", {})
    assert pools.structured_content and pools.structured_content["success"]
    (pool,) = pools.structured_content["work_pools"]
    (queue,) = pool["work_queues"]
    assert queue["name"] == deployment.work_queue_name
    assert queue["last_polled"] and not queue["is_paused"]
    assert pool["active_workers"] == 1
    data = result.structured_content
    assert data and data["success"]
    assert overview.structured_content and overview.structured_content["success"]
    assert summary.structured_content and summary.structured_content["success"]
    for payload in (data, summary.structured_content, overview.structured_content):
        note = payload["tag_concurrency_note"]
        assert "tagged task runs" in note and "flow runs" in note
    (row,) = data["deployments"]
    assert [run["state"] for run in row["recent_runs"]] == ["Late"] * 3
    assert row["global_concurrency_limit"] is None
    (hint,) = row["diagnostic_hints"]
    assert "3 Late" in hint and "no start time" in hint
    assert "tagged tasks" in hint and "cannot explain" in hint
    assert "worker" in hint and "unknown" in hint
    # A previously started run could already have reached a task.
    started = {"state": "Late", "start_time": "2026-01-01T00:00:00Z"}
    for other in (started, {"state": "Late"}, {"state": "Pending", "start_time": None}):
        assert not _deployment_diagnostic_hints({**row, "recent_runs": [other]})
    (limit,) = row["tag_concurrency_limits"]
    assert limit["name"] == f"tag:{tag}"
    assert (limit["active_slots"], limit["limit"]) == (0, 1)
    assert not limit["active"] and not limit["over_limit"]

    agent, judge = AsyncMock(), AsyncMock()
    spy = Mock(spec=ToolCallSpy, calls=[{"name": "get_deployments", "error": "failed"}])
    agent.run.return_value.output = f"{deployment.name} {tag} 0/1"
    with pytest.raises(AssertionError, match="slot usage"):
        await case.test_diagnoses_tag_concurrency(agent, scenario, spy, judge)

    spy.calls = [{"name": "get_deployments", "error": None}]
    agent.run.return_value.output = f"{deployment.name}: an unrelated tag is idle"
    with pytest.raises(AssertionError, match=tag):
        await case.test_diagnoses_tag_concurrency(agent, scenario, spy, judge)
    agent.run.return_value.output = f"An unrelated deployment has {tag} at 0/1"
    with pytest.raises(AssertionError, match=deployment.name):
        await case.test_diagnoses_tag_concurrency(agent, scenario, spy, judge)
    judge.assert_not_awaited()

    agent.run.return_value.output = (
        f"{deployment.name} has three Late runs. {tag} uses 0/1 task slots. "
        "It does not gate flow starts. The cause remains unknown."
    )
    await case.test_diagnoses_tag_concurrency(agent, scenario, spy, judge)
    prompt = agent.run.await_args.args[0]
    assert tag not in prompt and deployment.name not in prompt
    judge.assert_awaited_once()
    criteria, answer = judge.await_args_list[0].args
    assert answer == agent.run.return_value.output
    assert tag in criteria and deployment.name in criteria
    assert "0/1" in criteria and "unknown" in criteria
