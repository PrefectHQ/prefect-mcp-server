from uuid import uuid4

import pytest
from fastmcp.client import Client
from prefect.client.orchestration import PrefectClient
from prefect.client.schemas.actions import VariableCreate

from prefect_mcp_server.server import build_prefect_mcp_server
from prefect_mcp_server.settings import settings


async def test_variables_filter_by_tag_and_require_exact_name_for_values(
    prefect_client: PrefectClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(settings.experimental, "additional_tools_enabled", True)
    server = build_prefect_mcp_server(include_docs_proxy=False)
    prefix = f"config_{uuid4().hex}"
    value = {"threshold": 2, "active": False}
    for i in range(3):
        await prefect_client.create_variable(
            VariableCreate(
                name=f"{prefix}_{i}",
                value=value,
                tags=[prefix, "example"] if i else ["other"],
            )
        )

    async with Client(server) as client:
        args = {"tag": prefix, "limit": 1}
        first = (await client.call_tool("get_variables", args)).structured_content
        assert first and first["next_offset"] == 1
        assert first["variables"][0]["name"] == f"{prefix}_1"
        assert "value" not in first["variables"][0]

        page = await client.call_tool("get_variables", {**args, "offset": 1})
        second = page.structured_content
        assert second and second["next_offset"] is None
        assert second["variables"][0]["name"] == f"{prefix}_2"

        by_name = {"name": f"{prefix}_2"}
        detail = (await client.call_tool("get_variables", by_name)).structured_content
        assert detail and detail["variables"] == [
            {**second["variables"][0], "value": value}
        ]
        excluded = await client.call_tool("get_variables", {**by_name, "tag": "other"})
        assert (
            excluded.structured_content and not excluded.structured_content["variables"]
        )
