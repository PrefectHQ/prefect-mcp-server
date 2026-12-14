"""Discovery and dispatch of optional workspace tools."""

from pathlib import Path

import pytest
from fastmcp.client import Client

from prefect_mcp_server.server import ADDITIONAL_READ_TOOLS, build_prefect_mcp_server
from prefect_mcp_server.settings import ExperimentalSettings, settings


def test_additional_tools_require_opt_in(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.chdir(tmp_path)
    key = "PREFECT_MCP_EXPERIMENTAL_ADDITIONAL_TOOLS_ENABLED"
    monkeypatch.delenv(key, raising=False)
    assert not ExperimentalSettings().additional_tools_enabled
    monkeypatch.setenv(key, "true")
    assert ExperimentalSettings().additional_tools_enabled


@pytest.mark.parametrize("oauth", [True, False])
async def test_disabled_tools_cannot_be_called_by_name(
    monkeypatch: pytest.MonkeyPatch, oauth: bool
):
    monkeypatch.setattr(settings.experimental, "additional_tools_enabled", False)
    monkeypatch.setattr(settings.experimental, "execution_plans_enabled", True)
    server = build_prefect_mcp_server(
        include_docs_proxy=False, include_cloud_oauth_tools=oauth
    )
    async with Client(server) as client:
        names = {tool.name for tool in await client.list_tools()}
        assert "execution_plans_get_schema" in names
        for tool in ADDITIONAL_READ_TOOLS:
            assert tool.__name__ not in names
            result = await client.call_tool(tool.__name__, {}, raise_on_error=False)
            assert result.is_error


async def test_optional_reads_do_not_enable_execution_plans(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(settings.experimental, "additional_tools_enabled", True)
    monkeypatch.setattr(settings.experimental, "execution_plans_enabled", False)
    server = build_prefect_mcp_server(include_docs_proxy=False)
    async with Client(server) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
    assert "execution_plans_publish" not in tools
    for item in ADDITIONAL_READ_TOOLS:
        annotations = tools[item.__name__].annotations
        assert annotations and annotations.readOnlyHint
        assert annotations.destructiveHint is False
