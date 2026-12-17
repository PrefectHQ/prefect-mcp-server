"""Flow filters are separate from flow-run filters in the Prefect API."""

from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from fastmcp import Client, FastMCP
from prefect.client.schemas.filters import FlowFilter, FlowRunFilter
from prefect.client.schemas.objects import FlowRun

from prefect_mcp_server import server
from prefect_mcp_server._prefect_client.flow_runs import get_flow_runs


@pytest.mark.parametrize(
    "flow_filter",
    [
        {"name": {"like_": "etl"}},
        {"id": {"any_": ["11111111-1111-1111-1111-111111111111"]}},
    ],
)
async def test_flow_filter_combines_with_run_filter_and_truncation(flow_filter):
    run_filter = {"state": {"type": {"any_": ["FAILED"]}}}
    run = FlowRun(flow_id=uuid4())
    api = AsyncMock()
    api.read_flows.return_value = []
    api.read_flow_runs.side_effect = [[run], [run]]
    with patch(
        "prefect_mcp_server._prefect_client.flow_runs.get_prefect_client"
    ) as factory:
        factory.return_value.__aenter__.return_value = api
        result = await get_flow_runs(
            filter=run_filter, flow_filter=flow_filter, limit=1
        )

    assert result["success"], result["error"]
    assert result["truncated"] is True
    assert api.read_flow_runs.await_count == 2
    for call in api.read_flow_runs.call_args_list:
        assert call.kwargs["flow_filter"] == FlowFilter.model_validate(flow_filter)
        assert call.kwargs["flow_run_filter"] == FlowRunFilter.model_validate(
            run_filter
        )
    assert api.read_flow_runs.call_args_list[1].kwargs["offset"] == 1


@pytest.mark.parametrize(
    "flow_filter,path",
    [({"flow_id": {"any_": []}}, "flow_id"), ({"name": {"lik_": "etl"}}, "name.lik_")],
)
async def test_invalid_flow_filter_does_not_query_runs(flow_filter, path):
    api = AsyncMock()
    with patch(
        "prefect_mcp_server._prefect_client.flow_runs.get_prefect_client"
    ) as factory:
        factory.return_value.__aenter__.return_value = api
        result = await get_flow_runs(flow_filter=flow_filter)

    assert result["success"] is False
    assert result["error"] is not None
    assert path in result["error"]
    api.read_flow_runs.assert_not_awaited()


async def test_tool_forwards_flow_filter():
    flow_filter = {"name": {"any_": ["etl"]}}
    response = {
        "success": True,
        "flow_runs": [],
        "count": 0,
        "truncated": False,
        "error": None,
    }
    with patch.object(
        server._prefect_client, "get_flow_runs", new_callable=AsyncMock
    ) as get_runs:
        get_runs.return_value = response
        mcp = FastMCP("flow-filter-test")
        mcp.tool(server.get_flow_runs)
        async with Client(mcp) as client:
            result = await client.call_tool(
                "get_flow_runs", {"flow_filter": flow_filter}
            )
        content = result.structured_content
        assert content is not None
        assert (content.get("result") or content) == response
    get_runs.assert_awaited_once_with(
        filter=None, flow_filter=flow_filter, limit=50, workspace_id=None
    )
