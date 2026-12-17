"""Prefect API and MCP transport shared by the evaluation fixtures."""

from collections.abc import Generator

from prefect.settings import get_current_settings
from prefect.testing import utilities
from pydantic_ai.mcp import MCPServer, MCPServerStdio

from evals._tools.spy import ToolCallSpy


def serve_prefect(tool_call_spy: ToolCallSpy) -> Generator[MCPServer, None, None]:
    with utilities.prefect_test_harness():
        api_url = get_current_settings().api.url
        env = {}
        if api_url:
            env["PREFECT_API_URL"] = api_url
        yield MCPServerStdio(
            command="uv",
            args=["run", "-m", "prefect_mcp_server"],
            env=env,
            process_tool_call=tool_call_spy,
            max_retries=3,
        )
