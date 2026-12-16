from uuid import UUID

from fastmcp import Client, FastMCP
from prefect.client.orchestration import PrefectClient


async def test_numeric_flow_name_label_is_returned_as_text(
    prefect_mcp_server: FastMCP, prefect_client: PrefectClient, test_flow: UUID
) -> None:
    response = await prefect_client._client.post(
        "/flow_runs/",
        json={
            "flow_id": str(test_flow),
            "state": {"type": "SCHEDULED"},
            "labels": {"prefect.flow.name": 42},
        },
    )
    response.raise_for_status()

    async with Client(prefect_mcp_server) as client:
        result = await client.call_tool(
            "get_flow_runs", {"filter": {"id": {"any_": [response.json()["id"]]}}}
        )

    assert result.structured_content is not None
    assert result.structured_content["flow_runs"][0]["flow_name"] == "42"
