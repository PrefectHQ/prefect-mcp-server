"""Keep MCP timing and outcome diagnostics without recording user data."""

import logging
from asyncio import CancelledError
from contextlib import suppress
from contextvars import ContextVar

import mcp.types as mt
from fastmcp.exceptions import NotFoundError, ToolError, ValidationError
from fastmcp.server.low_level import MiddlewareServerSession
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import ToolResult
from logfire.types import ExceptionCallbackHelper
from mcp.server.lowlevel.server import request_ctx
from opentelemetry.context import Context
from opentelemetry.metrics import get_meter
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.trace import (
    INVALID_SPAN,
    Span,
    StatusCode,
    get_current_span,
    set_span_in_context,
)
from pydantic import ValidationError as PydanticValidationError

# The FastMCP logger is process-wide, but calls belong to individual tasks.
# None means the record came from outside this server's tool middleware.
_current_tool: ContextVar[str | None] = ContextVar("prefect_mcp_tool", default=None)
_tool_calls = get_meter(__name__).create_counter(
    "prefect.mcp.tool.calls", unit="{call}"
)
# Keep the aggregate independent of trace exemplars and any caller's span.
_metric_context = set_span_in_context(INVALID_SPAN, Context())


def _scrub_tool_arguments(record: logging.LogRecord) -> bool:
    if record.levelno != logging.DEBUG or not isinstance(record.msg, str):
        return True
    # FastMCP logs the raw arguments before entering middleware. The SDK
    # request already identifies the server, even if two share a name.
    request = request_ctx.get(None)
    if request is None or not isinstance(request.session, MiddlewareServerSession):
        return True
    server = request.session.fastmcp
    if record.msg != f"[{server.name}] Handler called: call_tool %s with %s":
        return True
    for middleware in server.middleware:
        if isinstance(middleware, ToolTelemetryMiddleware):
            args = record.args
            name = args[0] if isinstance(args, tuple) and args else None
            if not isinstance(name, str) or name not in middleware.names:
                name = "<unknown>"
            record.msg = "[%s] Handler called: call_tool %s"
            record.args = (server.name, name)
            break
    return True


def _scrub_tool_errors(record: logging.LogRecord) -> bool:
    name = _current_tool.get()
    if name is None or not isinstance(record.msg, str):
        return True
    # The validation warning includes Pydantic's raw input. Unexpected
    # exceptions attach their arguments as part of the full traceback.
    if record.msg.startswith("Invalid arguments for tool "):
        record.msg = "Invalid arguments for tool %r"
    elif record.msg.startswith("Error calling tool "):
        record.msg = "Error calling tool %r"
    else:
        return True
    record.args = (name,)
    record.exc_info = record.exc_text = record.stack_info = None
    return True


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


def _failed(result: ToolResult) -> bool:
    # Prefect can report a failure inside an otherwise successful MCP response.
    data = getattr(result, "structured_content", None)
    return getattr(result, "is_error", False) is True or (
        isinstance(data, dict) and data.get("success") is False
    )


class ToolTelemetryMiddleware(Middleware):
    """Count known tool outcomes independently of MCP request span sampling."""

    def __init__(self, names: frozenset[str]):
        self.names = names
        logging.getLogger("fastmcp.server.server").addFilter(_scrub_tool_errors)
        logging.getLogger("fastmcp.server.mixins.mcp_operations").addFilter(
            _scrub_tool_arguments
        )

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        # Unknown names are arbitrary client input. Log protection must
        # also cover requests without a sampled trace.
        name = context.message.name
        known = name in self.names
        span = get_current_span()
        tracing = span.is_recording() and _is_mcp_span(span)
        token = _current_tool.set(name if known else "<unknown>")
        outcome = "error"
        try:
            if tracing and known:
                span.set_attribute("gen_ai.tool.name", name)
            result = await call_next(context)
        except (Exception, CancelledError) as exc:
            if isinstance(exc, CancelledError):
                outcome = "cancelled"
            if tracing:
                _record_error(span, exc)
            raise
        else:
            if not _failed(result):
                outcome = "success"
            if tracing and outcome == "error":
                span.set_attribute("error.type", "tool_error")
                span.set_status(StatusCode.ERROR)
            elif tracing:
                span.set_status(StatusCode.OK)
            return result
        finally:
            _current_tool.reset(token)
            if known:
                # Metric collection must never replace a result or cancellation.
                with suppress(Exception):
                    _tool_calls.add(
                        1,
                        {"gen_ai.tool.name": name, "outcome": outcome},
                        context=_metric_context,
                    )
