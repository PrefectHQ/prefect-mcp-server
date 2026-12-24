"""Keep MCP timing and outcome diagnostics without recording user data."""

import logging
from asyncio import CancelledError
from contextvars import ContextVar
from typing import Any

import logfire
import mcp_types as mt
from fastmcp import FastMCP
from fastmcp.exceptions import NotFoundError, ToolError, ValidationError
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import ToolResult
from logfire.types import ExceptionCallbackHelper
from mcp.server.context import CallNext as RequestCallNext
from mcp.server.context import HandlerResult, ServerRequestContext
from mcp.shared.exceptions import MCPError
from mcp_types.methods import SPEC_CLIENT_METHODS
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.trace import Span, StatusCode, get_current_span
from pydantic import ValidationError as PydanticValidationError

_logfire = logfire.with_settings(custom_scope_suffix="mcp")

KNOWN_METHODS = SPEC_CLIENT_METHODS | {"skills/list", "skills/get"}
CLIENT_ERROR_CODES = {
    mt.INVALID_REQUEST,
    mt.METHOD_NOT_FOUND,
    mt.INVALID_PARAMS,
}

# The FastMCP logger is process-wide, but calls belong to individual tasks.
# None means the record came from outside this server's tool middleware.
_current_tool: ContextVar[str | None] = ContextVar("prefect_mcp_tool", default=None)
# Tool names of the server handling the current request, for the same reason.
_serving: ContextVar[frozenset[str] | None] = ContextVar(
    "prefect_mcp_serving", default=None
)


def _scrub_request_arguments(record: logging.LogRecord) -> bool:
    if record.levelno != logging.DEBUG or not isinstance(record.msg, str):
        return True
    names = _serving.get()
    before, called, handler = record.msg.partition("Handler called: ")
    if names is None or not called or not record.args:
        return True
    # Everything after the handler's own name comes from the client.
    handler = handler.split()[0]
    name = record.args[0] if isinstance(record.args, tuple) else None
    if handler != "call_tool":
        record.msg, record.args = f"{before}{called}{handler}", ()
    else:
        known = isinstance(name, str) and name in names
        record.msg = f"{before}{called}{handler} %s"
        record.args = (name if known else "<unknown>",)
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


def _is_client_mistake(method: str | None, exc: Exception) -> bool:
    """Clients probe for optional features, which isn't a fault in this server."""
    if isinstance(exc, MCPError):
        return exc.error.code in CLIENT_ERROR_CODES
    return method != "tools/call"


def scrub_mcp_exception(helper: ExceptionCallbackHelper) -> None:
    """Exceptions escaping the SDK can include payloads in both events and status."""
    if _is_mcp_span(helper.span):
        helper.no_record_exception()
        _record_error(helper.span, helper.exception)


def _requested_uri(message: Any) -> str:
    """Read the URI from a typed request or from raw parameters."""
    uri = message.get("uri") if isinstance(message, dict) else None
    return str(uri or getattr(message, "uri", ""))


class ToolTelemetryMiddleware(Middleware):
    """Trace each MCP request with safe metadata only.

    FastMCP's own request spans carry raw errors, client-supplied names and user
    IDs, so the server suppresses them and this middleware records its own.
    """

    def __init__(self, names: frozenset[str], skill_uris: frozenset[str] = frozenset()):
        self.names = names
        self.skill_uris = skill_uris
        logging.getLogger("fastmcp.server.server").addFilter(_scrub_tool_errors)
        logging.getLogger("fastmcp.server.mixins.mcp_operations").addFilter(
            _scrub_request_arguments
        )

    def install(self, server: FastMCP) -> None:
        """Add this middleware, and mark requests before FastMCP logs them."""
        server.add_middleware(self)
        # FastMCP logs raw arguments before its own middleware runs.
        server._mcp_server.middleware.insert(0, self._mark_request)

    async def _mark_request(
        self, ctx: ServerRequestContext, call_next: RequestCallNext
    ) -> HandlerResult:
        token = _serving.set(self.names)
        try:
            return await call_next(ctx)
        finally:
            _serving.reset(token)

    async def on_request(
        self,
        context: MiddlewareContext[mt.Request],
        call_next: CallNext[mt.Request, Any],
    ) -> Any:
        if _serving.get() is None:
            # A direct server call, not a client request.
            return await call_next(context)
        # Unroutable methods are arbitrary client input.
        method = context.method
        if method not in KNOWN_METHODS:
            method = "<unknown>"
        # Logfire would name the span after the template of an inline f-string.
        name = f"MCP server handle request: {method}"
        uri = _requested_uri(context.message)
        with _logfire.span(name, **{"mcp.method.name": method}) as span:
            if uri in self.skill_uris:
                span.set_attribute("mcp.resource.uri", uri)
            try:
                return await call_next(context)
            except (MCPError, NotFoundError, PydanticValidationError) as exc:
                if not _is_client_mistake(context.method, exc):
                    raise
                # Raise it outside the span, or tail sampling keeps every one.
                span.set_attribute("error.type", "invalid_request")
                rejected = exc
        raise rejected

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
        try:
            if tracing and known:
                span.set_attribute("gen_ai.tool.name", name)
            result = await call_next(context)
        except (Exception, CancelledError) as exc:
            if tracing:
                _record_error(span, exc)
            raise
        finally:
            _current_tool.reset(token)

        if not tracing:
            return result
        if getattr(result, "is_error", False):
            span.set_attribute("error.type", "tool_error")
            span.set_status(StatusCode.ERROR)
        else:
            span.set_status(StatusCode.OK)
        return result
