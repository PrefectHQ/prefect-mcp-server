from uuid import uuid4

import pytest
from fastmcp.client import Client
from prefect.client.orchestration import PrefectClient
from prefect.client.schemas.actions import GlobalConcurrencyLimitCreate

from prefect_mcp_server.server import build_prefect_mcp_server
from prefect_mcp_server.settings import settings


async def test_get_global_concurrency_limits(
    prefect_client: PrefectClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(settings.experimental, "additional_tools_enabled", True)
    server = build_prefect_mcp_server(include_docs_proxy=False)
    prefix = f"mcp-{uuid4()}"
    expected = {}
    for i in range(2):
        name = f"{prefix}-{i}"
        identifier = await prefect_client.create_global_concurrency_limit(
            GlobalConcurrencyLimitCreate(
                name=name, limit=4, active=bool(i), active_slots=4
            )
        )
        expected[name] = str(identifier)

    async with Client(server) as client:
        tool = "get_global_concurrency_limits"
        offset = 0
        found = {}
        while True:
            response = await client.call_tool(tool, {"limit": 1, "offset": offset})
            page = response.structured_content
            assert page and page["success"]
            assert len(page["limits"]) == 1
            item = page["limits"][0]
            assert item["name"] not in found
            found[item["name"]] = item
            if page["next_offset"] is None:
                break
            assert page["next_offset"] == offset + 1
            offset = page["next_offset"]

        for i, (name, identifier) in enumerate(expected.items()):
            assert found[name] == {
                "id": identifier,
                "name": name,
                "limit": 4,
                "active": bool(i),
                "active_slots": 4,
                "slot_decay_per_second": 0,
                "over_limit": bool(i),
            }
            result = await client.call_tool(tool, {"name": name})
            assert result.structured_content == {
                "success": True,
                "limits": [found[name]],
                "next_offset": None,
                "error": None,
            }

        missing = await client.call_tool(tool, {"name": prefix})
        assert missing.structured_content and not missing.structured_content["limits"]
