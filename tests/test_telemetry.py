"""Exercise the actual MCP instrumentation without exporting to a service."""

import asyncio
import logging
import os
import subprocess
import sys
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import logfire
import mcp.types as mt
import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import MiddlewareContext
from fastmcp.tools import ToolResult
from logfire.testing import TestExporter
from mcp.shared.exceptions import McpError
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, Sum
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.trace import INVALID_SPAN, StatusCode


@pytest.mark.parametrize("oauth", [False, True])
async def test_locally_registered_tools_have_bounded_metric_names(oauth: bool):
    from prefect_mcp_server.server import build_prefect_mcp_server
    from prefect_mcp_server.telemetry import ToolTelemetryMiddleware

    server = build_prefect_mcp_server(
        include_docs_proxy=False,
        include_cloud_tools=True,
        include_cloud_oauth_tools=oauth,
    )
    (telemetry,) = (
        m for m in server.middleware if isinstance(m, ToolTelemetryMiddleware)
    )

    @server.tool
    def optional_read() -> str:
        return "ok"

    async with Client(server) as client:
        registered = {tool.name for tool in await server.local_provider.list_tools()}
        assert "optional_read" in registered
        assert telemetry.names == registered
        with patch("prefect_mcp_server.telemetry._tool_calls") as counter:
            await client.call_tool("optional_read", {})
            await client.call_tool("untrusted_name", {}, raise_on_error=False)
        counter.add.assert_called_once()
        assert counter.add.call_args.args[1] == {
            "gen_ai.tool.name": "optional_read",
            "outcome": "success",
        }


async def test_proxy_cannot_expand_metric_names():
    from prefect_mcp_server.server import build_prefect_mcp_server
    from prefect_mcp_server.telemetry import ToolTelemetryMiddleware

    proxy = FastMCP("Test docs")

    @proxy.tool
    def unexpected() -> str:
        return "ok"

    with patch("prefect_mcp_server.server.create_proxy", return_value=proxy):
        server = build_prefect_mcp_server(include_docs_proxy=True)
    (telemetry,) = (
        m for m in server.middleware if isinstance(m, ToolTelemetryMiddleware)
    )
    async with Client(server) as client:
        assert "docs_unexpected" in {tool.name for tool in await client.list_tools()}
        assert {name for name in telemetry.names if name.startswith("docs_")} == {
            "docs_search_prefect",
            "docs_get_release_notes",
        }


@pytest.mark.parametrize("rate", ["0", "1"])
def test_mcp_telemetry(tmp_path: Path, capfd: pytest.CaptureFixture[str], rate: str):
    # Both the MCP SDK hooks and OpenTelemetry provider are process-wide.
    # Start clean, with no developer credentials and no changes to other tests.
    subprocess.run(
        [sys.executable, __file__],
        cwd=tmp_path,
        env={
            "HOME": str(tmp_path),
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
            "LOGFIRE_SAMPLING_HEAD_RATE": rate,
            "LOGFIRE_SAMPLING_BACKGROUND_RATE": rate,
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


@pytest.mark.parametrize(
    "data",
    [
        None,
        {},
        {"success": 0},
        {"success": "false"},
        {"success": None},
        {"error": "text", "value": {"success": False}},
    ],
)
def test_content_is_not_a_failure_signal(data: dict[str, object] | None):
    from prefect_mcp_server.telemetry import _failed

    assert not _failed(ToolResult(content='{"success":false}', structured_content=data))


def _check_counts(reader: InMemoryMetricReader):
    data = reader.get_metrics_data()
    assert data is not None
    (calls,) = [
        metric.data
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
        if metric.name == "prefect.mcp.tool.calls"
    ]
    assert isinstance(calls, Sum) and calls.is_monotonic
    counts = {}
    for point in calls.data_points:
        labels = point.attributes or {}
        assert set(labels) == {"gen_ai.tool.name", "outcome"}
        assert not point.exemplars
        key = (labels["gen_ai.tool.name"], labels["outcome"])
        assert key not in counts
        counts[key] = point.value
    assert counts == {
        ("get_flows", "success"): 2,
        ("get_flows", "error"): 5,
        ("get_flows", "cancelled"): 1,
        ("orientation", "success"): 1,
    }, counts


async def _exercise_server():
    exporter = TestExporter()
    reader = InMemoryMetricReader()
    configure = logfire.configure

    def capture(**options):
        options.update(
            send_to_logfire=False,
            console=False,
            metrics=logfire.MetricsOptions(additional_readers=[reader]),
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
    empty = {**output, "count": 0, "flows": []}
    unsuccessful = {**empty, "success": False, "error": "mcp-fixture-detail"}
    with patch.object(
        server._prefect_client,
        "get_flows",
        side_effect=[
            output,
            empty,
            unsuccessful,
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
            assert (await client.call_tool("get_flows", {})).structured_content == empty
            reported = await client.call_tool("get_flows", {})
            assert not reported.is_error and reported.structured_content == unsuccessful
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

    _check_counts(reader)
    if os.getenv("LOGFIRE_SAMPLING_HEAD_RATE") == "0":
        assert not exporter.exported_spans
        return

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
        ("get_flows", None, StatusCode.OK),
        ("get_flows", "tool_error", StatusCode.ERROR),
        ("get_flows", "ValidationError", StatusCode.ERROR),
        ("get_flows", "tool_error", StatusCode.ERROR),
        ("get_flows", "tool_error", StatusCode.ERROR),
        ("get_flows", "tool_error", StatusCode.ERROR),
        (None, "unknown_tool", StatusCode.ERROR),
        ("get_flows", "cancelled", StatusCode.ERROR),
    ], calls

    app = next(s for s in finished if s.name == "application")
    assert "gen_ai.tool.name" not in (app.attributes or {})
    assert "prefect.mcp.tool.calls" not in app.to_json()
    assert app.status.status_code == StatusCode.ERROR
    assert "application detail" in app.to_json()

    # Only this server's call_tool handler is filtered, even when another
    # server shares its display name and emits the same message template.
    logs = stream.getvalue()
    assert "mcp-fixture-" not in logs
    assert "unknown_tool" not in logs
    assert "[Shared name] Handler called: list_tools" in logs
    assert logs.count("Handler called: call_tool get_flows") == 8
    assert logs.count("Handler called: call_tool <unknown>") == 1
    async with Client(FastMCP(mcp.name)) as other:
        await other.session.call_tool("unrelated", {"marker": "kept"})
    assert (
        "Handler called: call_tool unrelated with {'marker': 'kept'}"
        in stream.getvalue()
    )


if __name__ == "__main__":
    asyncio.run(_exercise_server())
