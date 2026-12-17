"""Exercise the actual MCP instrumentation without exporting to a service."""

import asyncio
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import logfire
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from fastmcp.tools import ToolResult
from logfire.testing import TestExporter
from mcp.shared.exceptions import McpError
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.trace import StatusCode


def test_mcp_telemetry(tmp_path: Path):
    # Both the MCP SDK hooks and OpenTelemetry provider are process-wide.
    # Start clean, with no developer credentials and no changes to other tests.
    subprocess.run(
        [sys.executable, __file__],
        cwd=tmp_path,
        env={
            "HOME": str(tmp_path),
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
            "LOGFIRE_SAMPLING_HEAD_RATE": "1",
            "LOGFIRE_SAMPLING_BACKGROUND_RATE": "1",
        },
        check=True,
        timeout=60,
    )


async def _exercise_server():
    exporter = TestExporter()
    configure = logfire.configure

    def capture(**options):
        options.update(
            send_to_logfire=False,
            console=False,
            additional_span_processors=[SimpleSpanProcessor(exporter)],
        )
        return configure(**options)

    with patch.object(logfire, "configure", capture):
        from prefect_mcp_server import server

    mcp = server.build_prefect_mcp_server(
        include_docs_proxy=False, include_cloud_tools=False
    )
    output = {
        "success": True,
        "truncated": False,
        "count": 1,
        "flows": [
            {
                "id": "1",
                "name": "mcp-fixture-output",
                "created": None,
                "updated": None,
                "tags": [],
            }
        ],
        "error": None,
    }
    with patch.object(
        server._prefect_client,
        "get_flows",
        side_effect=[
            output,
            ToolError("mcp-fixture-error"),
            ToolResult(content="mcp-fixture-result", is_error=True),
            asyncio.CancelledError("mcp-fixture-cancellation"),
        ],
    ):
        async with Client(mcp) as client:
            result = await client.call_tool(
                "get_flows", {"filter": {"name": {"like_": "mcp-fixture-input"}}}
            )
            assert result.structured_content == output
            invalid = await client.call_tool(
                "get_flows", {"limit": "mcp-fixture-invalid"}, raise_on_error=False
            )
            assert invalid.is_error
            rejected = await client.call_tool("get_flows", {}, raise_on_error=False)
            assert rejected.is_error and "mcp-fixture-error" in str(rejected.content)
            failed = await client.call_tool("get_flows", {}, raise_on_error=False)
            assert failed.is_error and "mcp-fixture-result" in str(failed.content)
            unknown = await client.call_tool("unknown_tool", {}, raise_on_error=False)
            assert unknown.is_error
            with pytest.raises(McpError):
                await client.call_tool("get_flows", {}, timeout=5)

    # Direct server calls must not label or change the status of a caller's span.
    with (
        pytest.raises(RuntimeError),
        logfire.span("application", api_key="mcp-fixture-key"),
    ):
        await mcp.call_tool("orientation", {})
        raise RuntimeError("application detail")

    # Include pending records, exception events, stack traces and status descriptions.
    for span in exporter.exported_spans:
        assert "mcp-fixture-" not in span.to_json(), span.name

    finished = [
        span
        for span in exporter.exported_spans
        if (span.attributes or {}).get("logfire.span_type") == "span"
    ]
    calls = []
    for span in finished:
        if span.name == "MCP server handle request: tools/call":
            attrs = span.attributes or {}
            assert not span.status.description
            calls.append(
                (
                    attrs.get("gen_ai.tool.name"),
                    attrs.get("error.type"),
                    span.status.status_code,
                )
            )
    assert calls == [
        ("get_flows", None, StatusCode.OK),
        ("get_flows", "ValidationError", StatusCode.ERROR),
        ("get_flows", "tool_error", StatusCode.ERROR),
        ("get_flows", "tool_error", StatusCode.ERROR),
        (None, "unknown_tool", StatusCode.ERROR),
        ("get_flows", "cancelled", StatusCode.ERROR),
    ]

    app = next(s for s in finished if s.name == "application")
    assert "gen_ai.tool.name" not in (app.attributes or {})
    assert app.status.status_code == StatusCode.ERROR
    assert "application detail" in app.to_json()


if __name__ == "__main__":
    asyncio.run(_exercise_server())
