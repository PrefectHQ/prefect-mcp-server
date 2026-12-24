"""The served skills and instructions must match what the server can do."""

import json
import re
from uuid import uuid4

import pytest
from fastmcp import Client
from fastmcp.skills.client import SkillsClientExtension
from mcp_types import TextResourceContents
from prefect.client.schemas.filters import FlowRunFilter, TaskRunFilter

from prefect_mcp_server.server import (
    ADDITIONAL_CLOUD_READ_TOOLS,
    ADDITIONAL_READ_TOOLS,
    CLOUD_OAUTH_TOOLS,
    CLOUD_TOOLS,
    CORE_TOOLS,
    build_prefect_mcp_server,
    orientation,
)

SKILL_URI = "skill://diagnose-flow-runs/SKILL.md"


@pytest.fixture
async def client():
    server = build_prefect_mcp_server(
        include_docs_proxy=False, include_cloud_tools=False
    )
    async with Client(server, extensions=[SkillsClientExtension()]) as client:
        yield client


@pytest.fixture
async def skill_text(client: Client) -> str:
    (content,) = await client.read_resource(SKILL_URI)
    assert isinstance(content, TextResourceContents)
    return content.text


async def test_serves_the_diagnosis_skill(client: Client):
    (skill,) = await client.list_skills()

    assert skill.uri == SKILL_URI
    assert skill.resources != "dynamic"
    assert [resource.uri for resource in skill.resources] == [SKILL_URI]


async def test_instructions_match_the_orientation_tool(client: Client):
    result = await client.call_tool("orientation", {})

    assert client.instructions == orientation() == result.data
    # OpenAI's clients may only show the model the first 512 characters.
    assert "diagnose-flow-runs" in orientation()[:512]


async def test_skill_names_real_tools(skill_text: str):
    known = {
        tool.__name__
        for tool in CORE_TOOLS
        + CLOUD_TOOLS
        + CLOUD_OAUTH_TOOLS
        + ADDITIONAL_READ_TOOLS
        + ADDITIONAL_CLOUD_READ_TOOLS
    }
    named = set(re.findall(r"`((?:get|read|list|review)_\w+)`", skill_text))

    assert named
    assert named <= known


async def test_skill_filters_are_valid(skill_text: str):
    """An agent copies these filters, so the tool each is for must accept it."""
    text = skill_text.replace("<id>", str(uuid4()))
    text = text.replace("<a day ago>", "2026-01-01T00:00:00Z")
    filters = [json.loads(f) for f in re.findall(r"`(\{.*?\})`", text, re.S)]
    (start_time,) = re.findall(r'`("start_time": .*?)`', text)
    filters.append(json.loads(f"{{{start_time}}}"))

    models = [
        FlowRunFilter,  # one run by ID
        FlowRunFilter,  # Late runs
        TaskRunFilter,  # failed tasks
        FlowRunFilter,  # runs using a deployment's limit
        FlowRunFilter,  # runs using a pool's or queue's limit
        FlowRunFilter,  # older runs
    ]
    for model, filter in zip(models, filters, strict=True):
        model.model_validate(filter, extra="forbid")
