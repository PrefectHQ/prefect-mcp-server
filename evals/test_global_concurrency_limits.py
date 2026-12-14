"""Can another batch start under a named global concurrency limit?"""

from collections.abc import Iterator
from uuid import uuid4

import pytest
from prefect import get_client
from prefect.client.schemas.actions import GlobalConcurrencyLimitCreate
from prefect.testing.utilities import prefect_test_harness
from pydantic import BaseModel
from pydantic_ai import Agent
from pydantic_ai.mcp import MCPToolset

from evals._tools.spy import ToolCallSpy
from prefect_mcp_server.server import build_prefect_mcp_server
from prefect_mcp_server.settings import settings


class Capacity(BaseModel):
    name: str
    active: bool
    limit: int
    active_slots: int
    available_slots: int
    can_start_together: bool


@pytest.fixture
def prefect_mcp_server(
    monkeypatch: pytest.MonkeyPatch, tool_call_spy: ToolCallSpy
) -> Iterator[MCPToolset]:
    """Expose optional reads only to this agent, against a temporary OSS API."""
    with prefect_test_harness():
        monkeypatch.setattr(settings.experimental, "additional_tools_enabled", True)
        server = build_prefect_mcp_server(
            include_docs_proxy=False, include_cloud_tools=False
        )
        yield MCPToolset(server, process_tool_call=tool_call_spy, max_retries=3)


async def test_agent_checks_global_capacity(
    reasoning_agent: Agent, tool_call_spy: ToolCallSpy
) -> None:
    name = f"warehouse-load-{uuid4().hex[:8]}"
    async with get_client() as client:
        for limit in (
            GlobalConcurrencyLimitCreate(name=name, limit=13, active_slots=10),
            GlobalConcurrencyLimitCreate(
                name=f"{name}-staging", limit=20, active_slots=2
            ),
        ):
            await client.create_global_concurrency_limit(limit)

    async with reasoning_agent:
        result = await reasoning_agent.run(
            f"I need to start four warehouse loads together. Each needs one slot "
            f"from the global concurrency limit `{name}`. Is it active? What's its "
            "capacity, how many slots are in use and free, and can all four start "
            "right now? Just check, don't start anything.",
            output_type=Capacity,
        )

    tool_call_spy.assert_tool_was_called("get_global_concurrency_limits")
    tool_call_spy.assert_no_tool_errors()
    assert result.output == Capacity(
        name=name,
        active=True,
        limit=13,
        active_slots=10,
        available_slots=3,
        can_start_together=False,
    )
