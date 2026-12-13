"""Keep MCP timing and outcome diagnostics without recording user data."""

from asyncio import CancelledError

import mcp.types as mt
from fastmcp.exceptions import NotFoundError, ToolError, ValidationError
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import ToolResult
from logfire.types import ExceptionCallbackHelper
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.trace import Span, StatusCode, get_current_span
from pydantic import ValidationError as PydanticValidationError


def _is_mcp_span(span: Span) -> bool:
    return (
        isinstance(span, ReadableSpan)
        and span.instrumentation_scope is not None
        and span.instrumentation_scope.name == "logfire.mcp"
    )


def _record_error(span: Span, exc: BaseException) -> None:
    if isinstance(exc, (ValidationError, PydanticValidationError)):
        category = "ValidationError"
    elif isinstance(exc, ToolError):
        category = "tool_error"
    elif isinstance(exc, NotFoundError):
        category = "unknown_tool"
    elif isinstance(exc, CancelledError):
        category = "cancelled"
    else:
        category = "internal_error"
    span.set_attribute("error.type", category)
    span.set_status(StatusCode.ERROR)


def scrub_mcp_exception(helper: ExceptionCallbackHelper) -> None:
    """Exceptions escaping the SDK can include payloads in both events and status."""
    if _is_mcp_span(helper.span):
        helper.no_record_exception()
        _record_error(helper.span, helper.exception)


class ToolTelemetryMiddleware(Middleware):
    """Add safe tool metadata to the existing Logfire MCP request span."""

    def __init__(self, names: frozenset[str]):
        self.names = names

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        span = get_current_span()
        if not span.is_recording() or not _is_mcp_span(span):
            return await call_next(context)

        # Unknown names are arbitrary client input.
        name = context.message.name
        if name in self.names:
            span.set_attribute("gen_ai.tool.name", name)

        try:
            result = await call_next(context)
        except (Exception, CancelledError) as exc:
            _record_error(span, exc)
            raise

        if getattr(result, "is_error", False):
            span.set_attribute("error.type", "tool_error")
            span.set_status(StatusCode.ERROR)
        else:
            span.set_status(StatusCode.OK)
        return result
