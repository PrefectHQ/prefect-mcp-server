"""Invalid filters must not become successful, unfiltered API queries."""

from importlib import import_module
from unittest.mock import AsyncMock, patch

import pytest


@pytest.mark.parametrize(
    "resource", ["flows", "flow_runs", "deployments", "task_runs", "work_pools"]
)
@pytest.mark.parametrize(
    "filter,path",
    [
        ({"nonexistent_field": {"like_": "x"}}, "nonexistent_field"),
        ({"name": {"lik_": "x"}}, "name.lik_"),
    ],
)
async def test_unknown_filter_keys(resource, filter, path):
    module = import_module(f"prefect_mcp_server._prefect_client.{resource}")
    client = AsyncMock()
    with patch.object(module, "get_prefect_client") as factory:
        factory.return_value.__aenter__.return_value = client
        result = await getattr(module, f"get_{resource}")(filter=filter)
    assert result["success"] is False
    assert path in result["error"]
    getattr(client, f"read_{resource}").assert_not_awaited()


async def test_deep_filter_typo():
    from prefect_mcp_server._prefect_client.flow_runs import get_flow_runs

    with patch(
        "prefect_mcp_server._prefect_client.flow_runs.get_prefect_client"
    ) as factory:
        client = AsyncMock()
        factory.return_value.__aenter__.return_value = client
        result = await get_flow_runs(filter={"state": {"type": {"any": ["FAILED"]}}})
    assert result["success"] is False
    assert result["error"] is not None
    assert "state.type.any" in result["error"]
    client.read_flow_runs.assert_not_awaited()


async def test_valid_nested_filter_reaches_api():
    from prefect_mcp_server._prefect_client.flow_runs import get_flow_runs

    with patch(
        "prefect_mcp_server._prefect_client.flow_runs.get_prefect_client"
    ) as factory:
        client = AsyncMock()
        client.read_flow_runs.return_value = []
        factory.return_value.__aenter__.return_value = client
        result = await get_flow_runs(filter={"state": {"type": {"any_": ["FAILED"]}}})
    assert result["success"] is True
    sent = client.read_flow_runs.call_args.kwargs["flow_run_filter"]
    assert sent.model_dump(mode="json", exclude_none=True)["state"]["type"]["any_"] == [
        "FAILED"
    ]


@pytest.mark.parametrize(
    "state",
    [
        {"type": {"any_": ["FAILED"]}},
        {"type": {"any_": ["FAILED", "CRASHED"]}},
        {"name": {"any_": ["Late"]}},
        {"type": {"any_": ["SCHEDULED"]}, "name": {"any_": ["Late"]}},
    ],
)
async def test_task_state_filter_reaches_api_without_changing_input(state):
    from copy import deepcopy

    from prefect_mcp_server._prefect_client.task_runs import get_task_runs

    original = {"state": deepcopy(state), "name": {"like_": "%process%"}}
    supplied = deepcopy(original)
    with patch(
        "prefect_mcp_server._prefect_client.task_runs.get_prefect_client"
    ) as factory:
        client = AsyncMock()
        client.read_task_runs.return_value = []
        factory.return_value.__aenter__.return_value = client
        result = await get_task_runs(filter=supplied)
    assert result["success"] is True
    assert supplied == original
    client.read_task_runs.assert_awaited_once()
    sent = client.read_task_runs.call_args.kwargs["task_run_filter"]
    assert (
        sent.model_dump(mode="json", exclude_unset=True, exclude_none=True) == original
    )


@pytest.mark.parametrize(
    "state",
    [
        {},
        {"name": None},
        {"name": {"any_": None}},
        {"type": {"any_": []}},
        {"type": {"any": ["FAILED"]}},
        {"type": {"any_": ["FAILED"]}, "typo": "Late"},
        {"type": {"any_": ["UNKNOWN_TYPE"]}},
    ],
)
async def test_invalid_task_state_never_runs_an_unfiltered_query(state):
    from prefect_mcp_server._prefect_client.task_runs import get_task_runs

    with patch(
        "prefect_mcp_server._prefect_client.task_runs.get_prefect_client"
    ) as factory:
        client = AsyncMock()
        factory.return_value.__aenter__.return_value = client
        result = await get_task_runs(filter={"state": state})
    assert result["success"] is False
    client.read_task_runs.assert_not_awaited()
