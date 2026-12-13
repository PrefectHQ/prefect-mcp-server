"""Check exported attributes without contacting a telemetry service."""

import logfire
from logfire.testing import TestExporter as SpanExporter
from opentelemetry.sdk.trace.export import SimpleSpanProcessor

from prefect_mcp_server.server import MCP_SCRUBBING


def test_mcp_payloads_are_redacted_before_export():
    exporter = SpanExporter()
    tracer = logfire.configure(
        local=True,
        send_to_logfire=False,
        console=False,
        additional_span_processors=[SimpleSpanProcessor(exporter)],
        scrubbing=MCP_SCRUBBING,
    )
    with tracer.span(
        "MCP server handle request",
        request={"params": {"arguments": {"value": "private-input"}}},
        tool_name="sample_tool",
        api_key="private-key",
    ) as span:
        span.set_attribute("response", {"content": [{"text": "private-output"}]})

    spans = [
        s for s in exporter.exported_spans if s.name == "MCP server handle request"
    ]
    assert any("response" in (s.attributes or {}) for s in spans)
    for exported in spans:
        attributes = exported.attributes or {}
        assert attributes["tool_name"] == "sample_tool"
        assert "private-input" not in str(attributes)
        assert "private-output" not in str(attributes)
        assert "private-key" not in str(attributes)
