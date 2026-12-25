from typing import Literal
from unittest.mock import Mock
from uuid import UUID

import pytest
from fastmcp import FastMCP
from fastmcp.client import Client
from pydantic import HttpUrl

from prefect_mcp_server import writes
from prefect_mcp_server.server import tool_annotations
from prefect_mcp_server.writes import WriteResult, reject_write


def test_incomplete_or_contradictory_annotations_fail_registration():
    with pytest.raises(ValueError, match="must declare"):
        tool_annotations(example, read_only=False, destructive=True)
    with pytest.raises(ValueError, match="read-only"):
        tool_annotations(example, read_only=True, destructive=True)


def example(rejection: Literal["permission", "rule"] | None = None) -> WriteResult:
    """Simulate a write without contacting Prefect."""
    if rejection == "permission":
        reject_write("permission", "write_example")
    if rejection == "rule":
        reject_write("rule", "ExampleStateRule")
    object_id = UUID("00000000-0000-0000-0000-000000000001")
    return WriteResult(
        object_id=object_id,
        state={"active": True},
        ui_url=HttpUrl(f"https://example.com/objects/{object_id}"),
    )


@pytest.fixture
def server() -> FastMCP:
    app = FastMCP()
    annotations = tool_annotations(
        example, read_only=False, destructive=False, idempotent=True, open_world=True
    )
    app.tool(annotations=annotations)(example)
    return app


async def test_write_contract_on_the_wire(server: FastMCP):
    async with Client(server) as client:
        (tool,) = await client.list_tools()
        result = await client.call_tool("example", {})

    assert tool.annotations
    assert tool.annotations.readOnlyHint is False
    assert tool.annotations.destructiveHint is False
    assert tool.annotations.openWorldHint is True
    assert tool.annotations.idempotentHint is True
    assert result.structured_content
    data = result.structured_content
    assert data["success"] is True
    assert data["state"] == {"active": True}
    assert data["ui_url"] == f"https://example.com/objects/{data['object_id']}"


@pytest.mark.parametrize(
    ("kind", "name"), [("permission", "write_example"), ("rule", "ExampleStateRule")]
)
async def test_write_rejection_is_an_mcp_and_monitoring_error(
    server: FastMCP, monkeypatch: pytest.MonkeyPatch, kind: str, name: str
):
    report = Mock()
    monkeypatch.setattr(writes.logfire, "error", report)
    async with Client(server) as client:
        result = await client.call_tool(
            "example", {"rejection": kind}, raise_on_error=False
        )

    assert result.is_error
    assert name in str(result.content)
    report.assert_called_once_with("Prefect rejected an MCP write", rejection_kind=kind)
