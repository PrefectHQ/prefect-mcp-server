"""Exercise the actual MCP instrumentation without exporting to a service."""

import asyncio
import logging
import subprocess
import sys
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import logfire
import mcp_types as mt
import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import MiddlewareContext
from fastmcp.tools import ToolResult
from logfire.testing import TestExporter
from mcp.shared.exceptions import MCPError
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.trace import INVALID_SPAN, StatusCode

SKILL_URI = "skill://diagnose-flow-runs/SKILL.md"


def test_mcp_telemetry(tmp_path: Path, capfd: pytest.CaptureFixture[str]):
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
    stderr = capfd.readouterr().err
    assert "mcp-fixture-" not in stderr
    assert "Invalid arguments" in stderr
    assert "Error calling tool" in stderr


async def test_unsampled_logs_are_scoped_to_the_call():
    from prefect_mcp_server.telemetry import ToolTelemetryMiddleware

    middleware = ToolTelemetryMiddleware(frozenset({"get_flows"}))
    logger = logging.getLogger("fastmcp.server.server")
    stream = StringIO()
    handler = logging.StreamHandler(stream)
    logger.addHandler(handler)

    async def fail(context: MiddlewareContext[mt.CallToolRequestParams]) -> ToolResult:
        logger.warning("Unrelated warning %s", "kept")
        logger.warning("Invalid arguments for tool %r: %s", context.message.name, "raw")
        raise asyncio.CancelledError

    try:
        with patch(
            "prefect_mcp_server.telemetry.get_current_span", return_value=INVALID_SPAN
        ):
            for name in ("get_flows", "untrusted"):
                with pytest.raises(asyncio.CancelledError):
                    await middleware.on_call_tool(
                        MiddlewareContext(message=mt.CallToolRequestParams(name=name)),
                        fail,
                    )
        logger.warning("Invalid arguments for tool %r: %s", "other", "untouched")
    finally:
        logger.removeHandler(handler)
    assert stream.getvalue().splitlines() == [
        "Unrelated warning kept",
        "Invalid arguments for tool 'get_flows'",
        "Unrelated warning kept",
        "Invalid arguments for tool '<unknown>'",
        "Invalid arguments for tool 'other': untouched",
    ]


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

    operations = logging.getLogger("fastmcp.server.mixins.mcp_operations")
    filters = list(operations.filters)
    mcp = server.build_prefect_mcp_server(
        name="Shared name", include_docs_proxy=False, include_cloud_tools=False
    )
    assert operations.filters == filters
    stream = StringIO()
    operations.addHandler(logging.StreamHandler(stream))
    operations.setLevel(logging.DEBUG)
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
            RuntimeError("mcp-fixture-unexpected"),
            asyncio.CancelledError("mcp-fixture-cancellation"),
        ],
    ) as get_flows:
        async with Client(mcp) as client:
            await client.list_tools()
            result = await client.call_tool(
                "get_flows", {"filter": {"name": {"like_": "mcp-fixture-input"}}}
            )
            assert (
                get_flows.call_args.kwargs["filter"]["name"]["like_"]
                == "mcp-fixture-input"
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
            unexpected = await client.call_tool("get_flows", {}, raise_on_error=False)
            assert unexpected.is_error
            unknown = await client.call_tool("unknown_tool", {}, raise_on_error=False)
            assert unknown.is_error
            await client.read_resource(SKILL_URI)
            with pytest.raises(MCPError):
                await client.read_resource("skill://mcp-fixture-skill/SKILL.md")
            with pytest.raises(MCPError):
                await client.session.send_request(
                    mt.Request(method="mcp-fixture-method", params=None),
                    mt.EmptyResult,
                )
            with pytest.raises(MCPError):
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
        ("get_flows", "tool_error", StatusCode.ERROR),
        (None, "unknown_tool", StatusCode.ERROR),
        ("get_flows", "cancelled", StatusCode.ERROR),
    ]

    # Skill use is countable. Clients asking for what isn't here is not a fault.
    others = [
        (
            span.name.removeprefix("MCP server handle request: "),
            (span.attributes or {}).get("mcp.resource.uri"),
            (span.attributes or {}).get("error.type"),
            span.status.status_code,
        )
        for span in finished
        if span.name.startswith("MCP server") and not span.name.endswith("tools/call")
    ]
    assert others[-3:] == [
        ("resources/read", SKILL_URI, None, StatusCode.UNSET),
        ("resources/read", None, "invalid_request", StatusCode.UNSET),
        ("<unknown>", None, "invalid_request", StatusCode.UNSET),
    ]

    app = next(s for s in finished if s.name == "application")
    assert "gen_ai.tool.name" not in (app.attributes or {})
    assert app.status.status_code == StatusCode.ERROR
    assert "application detail" in app.to_json()

    # Only this server's call_tool handler is filtered, even when another
    # server shares its display name and emits the same message template.
    logs = stream.getvalue()
    assert "mcp-fixture-" not in logs
    assert "unknown_tool" not in logs
    assert "[Shared name] Handler called: list_tools" in logs
    assert logs.count("Handler called: call_tool get_flows") == 6
    assert logs.count("Handler called: call_tool <unknown>") == 1
    async with Client(FastMCP(mcp.name)) as other:
        await other.session.call_tool("unrelated", {"marker": "kept"})
    assert (
        "Handler called: call_tool unrelated with {'marker': 'kept'}"
        in stream.getvalue()
    )


if __name__ == "__main__":
    asyncio.run(_exercise_server())
