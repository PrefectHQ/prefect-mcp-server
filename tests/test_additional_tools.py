"""Discovery and dispatch of optional workspace tools."""

from pathlib import Path
from unittest.mock import patch

import pytest
from fastmcp.client import Client
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider

from prefect_mcp_server.server import (
    ADDITIONAL_CLOUD_READ_TOOLS,
    ADDITIONAL_READ_TOOLS,
    build_prefect_mcp_server,
)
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
        include_docs_proxy=False,
        include_cloud_tools=True,
        include_cloud_oauth_tools=oauth,
    )
    async with Client(server) as client:
        names = {tool.name for tool in await client.list_tools()}
        assert "execution_plans_get_schema" in names
        for tool in (*ADDITIONAL_READ_TOOLS, *ADDITIONAL_CLOUD_READ_TOOLS):
            assert tool.__name__ not in names
            result = await client.call_tool(tool.__name__, {}, raise_on_error=False)
            assert result.is_error


@pytest.mark.parametrize("cloud,oauth", [(False, False), (True, False), (True, True)])
async def test_optional_cloud_reads_require_cloud(
    monkeypatch: pytest.MonkeyPatch, cloud: bool, oauth: bool
):
    monkeypatch.setattr(settings.experimental, "additional_tools_enabled", True)
    server = build_prefect_mcp_server(
        include_docs_proxy=False,
        include_cloud_tools=cloud,
        include_cloud_oauth_tools=oauth,
    )
    async with Client(server) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
        for fn in ADDITIONAL_CLOUD_READ_TOOLS:
            if not cloud:
                assert fn.__name__ not in tools
                result = await client.call_tool(fn.__name__, {}, raise_on_error=False)
                assert result.is_error
                continue
            tool = tools[fn.__name__]
            assert tool.annotations and tool.annotations.read_only_hint
            assert tool.annotations.destructive_hint is False
            for other in tools:
                if other != tool.name:
                    assert other not in (tool.description or "")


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
        assert annotations and annotations.read_only_hint
        assert annotations.destructive_hint is False


async def test_telemetry_labels_both_groups_of_optional_reads(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(settings.experimental, "additional_tools_enabled", True)
    server = build_prefect_mcp_server(
        include_docs_proxy=False, include_cloud_tools=True
    )
    tracer = TracerProvider().get_tracer("logfire.mcp")
    async with Client(server) as client:
        for tool in (*ADDITIONAL_READ_TOOLS, *ADDITIONAL_CLOUD_READ_TOOLS):
            # Fail validation before any API call, while exercising real MCP dispatch.
            with (
                tracer.start_as_current_span("tools/call") as span,
                patch(
                    "prefect_mcp_server.telemetry.get_current_span", return_value=span
                ),
            ):
                result = await client.call_tool(
                    tool.__name__,
                    {"workspace_id": "invalid"},
                    raise_on_error=False,
                )
                assert result.is_error
                assert isinstance(span, ReadableSpan)
                assert (span.attributes or {}).get("gen_ai.tool.name") == tool.__name__
