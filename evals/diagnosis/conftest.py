"""An agent that sees the server the way Claude does, with instructions and skills."""

import os
from collections.abc import Iterator

import pytest
from fastmcp import Client
from fastmcp.skills.client import SkillsClientExtension
from prefect.testing.utilities import prefect_test_harness
from pydantic_ai import Agent
from pydantic_ai.mcp import MCPToolset

from evals._tools.spy import ToolCallSpy
from prefect_mcp_server.server import build_prefect_mcp_server

SERVED_GUIDANCE = os.getenv("EVAL_SERVED_GUIDANCE", "on") != "off"


@pytest.fixture
def prefect_mcp_server(tool_call_spy: ToolCallSpy) -> Iterator[MCPToolset]:
    """Use a separate Prefect API for each test, so no other scenario adds causes."""
    with prefect_test_harness():
        server = build_prefect_mcp_server(
            include_docs_proxy=False, include_cloud_tools=False
        )
        yield MCPToolset(
            server,
            process_tool_call=tool_call_spy,
            include_instructions=SERVED_GUIDANCE,
            max_retries=3,
        )


@pytest.fixture
def loaded_skills() -> list[str]:
    """Names of the skills that the agent chose to load."""
    return []


@pytest.fixture
async def agent(
    prefect_mcp_server: MCPToolset, reasoning_model: str, loaded_skills: list[str]
) -> Agent:
    """List each served skill by description, and load its text only on request."""
    agent = Agent(
        name="Prefect Diagnosis Agent",
        toolsets=[prefect_mcp_server],
        model=reasoning_model,
    )
    if not SERVED_GUIDANCE:
        return agent

    server = build_prefect_mcp_server(
        include_docs_proxy=False, include_cloud_tools=False
    )
    async with Client(server, extensions=[SkillsClientExtension()]) as client:
        skills = {skill.frontmatter.name: skill for skill in await client.list_skills()}
        texts = {
            name: (await client.read_resource(skill.uri))[0].text
            for name, skill in skills.items()
        }

    @agent.instructions
    def available_skills() -> str:
        listing = "\n".join(
            f"- {name}: {skill.frontmatter.description}"
            for name, skill in skills.items()
        )
        return f"Skills you can load with load_skill when they are relevant:\n{listing}"

    @agent.tool_plain
    def load_skill(name: str) -> str:
        """Load a skill's instructions by name."""
        if name not in texts:
            return f"No skill named {name!r}. Available: {', '.join(texts)}"
        loaded_skills.append(name)
        return texts[name]

    return agent
