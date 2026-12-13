from uuid import uuid4

import pytest
from fastmcp.client import Client
from prefect.client.orchestration import PrefectClient
from prefect.client.schemas.actions import ArtifactCreate

from prefect_mcp_server.server import build_prefect_mcp_server
from prefect_mcp_server.settings import settings


async def test_artifacts_filter_and_page_without_returning_payloads(
    prefect_client: PrefectClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(settings.experimental, "additional_tools_enabled", True)
    server = build_prefect_mcp_server(include_docs_proxy=False)
    key = f"report-{uuid4()}"
    run_id = uuid4()
    first = await prefect_client.create_artifact(
        ArtifactCreate(key=key, type="table", flow_run_id=run_id, data=[{"sales": 42}])
    )
    second = await prefect_client.create_artifact(
        ArtifactCreate(
            key=key,
            type="markdown",
            flow_run_id=run_id,
            description="Current report",
            data="## Report",
        )
    )
    await prefect_client.create_artifact(
        ArtifactCreate(key=key, type="markdown", flow_run_id=uuid4(), data="other")
    )

    async with Client(server) as client:
        args = {"key": key, "flow_run_id": str(run_id), "limit": 1}
        page = (await client.call_tool("get_artifacts", args)).structured_content
        assert page and page["next_offset"] == 1
        assert len(page["artifacts"]) == 1
        summary = page["artifacts"][0]
        assert summary["id"] == str(second.id)
        assert summary["flow_run_id"] == str(run_id)
        assert summary["key"] == key
        assert "data" not in summary and "description" not in summary

        page_two = await client.call_tool("get_artifacts", {**args, "offset": 1})
        older = page_two.structured_content
        assert older and older["next_offset"] is None
        assert older["artifacts"][0]["id"] == str(first.id)

        tables = await client.call_tool(
            "get_artifacts", {**args, "artifact_type": "table"}
        )
        assert tables.structured_content == older
        empty = await client.call_tool("get_artifacts", {**args, "key": "absent"})
        assert empty.structured_content and empty.structured_content["artifacts"] == []

        for item in (first, second):
            result = await client.call_tool(
                "get_artifacts", {"artifact_id": str(item.id)}
            )
            assert result.structured_content
            detail = result.structured_content["artifacts"][0]
            assert detail["description"] == item.description
            assert detail["data"] == item.data
