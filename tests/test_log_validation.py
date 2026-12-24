"""Log lookup errors identify the input that needs correcting."""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from fastmcp import Client
from prefect.client.schemas.objects import Log

from prefect_mcp_server._prefect_client.flow_runs import get_flow_run_logs
from prefect_mcp_server.server import mcp


@pytest.mark.parametrize("value", ["not-a-uuid", ""])
async def test_invalid_log_run_id(value):
    with patch(
        "prefect_mcp_server._prefect_client.flow_runs.get_prefect_client"
    ) as factory:
        api = AsyncMock()
        factory.return_value.__aenter__.return_value = api
        async with Client(mcp) as client:
            response = await client.call_tool(
                "get_flow_run_logs", {"flow_run_id": value}
            )
        result = json.loads(response.content[0].text)
    assert result["success"] is False
    assert "flow_run_id must be a UUID" in result["error"]
    assert repr(value) in result["error"]
    assert result["logs"] == []
    api.read_logs.assert_not_awaited()


@pytest.mark.parametrize(
    ("stored", "limit", "returned", "truncated"),
    [(450, 1000, 450, False), (450, 300, 300, True), (1200, 1000, 1000, True)],
)
async def test_reads_more_logs_than_one_api_page(stored, limit, returned, truncated):
    start = datetime(2026, 1, 1, tzinfo=UTC)
    logs = [
        Log(
            name="prefect.flow_runs",
            level=20,
            message=str(i),
            timestamp=start + timedelta(seconds=i),
        )
        for i in range(stored)
    ]

    async def read_logs(*, limit: int, offset: int, **_):
        assert limit <= 200, "the Prefect API rejects larger pages"
        return logs[offset : offset + limit]

    with patch(
        "prefect_mcp_server._prefect_client.flow_runs.get_prefect_client"
    ) as factory:
        factory.return_value.__aenter__.return_value.read_logs = read_logs
        result = await get_flow_run_logs(str(uuid4()), limit=limit)

    assert result["error"] is None
    assert [log["message"] for log in result["logs"]] == [
        str(i) for i in range(returned)
    ]
    assert result["truncated"] is truncated
