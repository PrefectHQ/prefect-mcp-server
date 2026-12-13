"""In-process client and synthetic Cloud responses for variable updates."""

import json
import re
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from fastmcp import Client, FastMCP
from fastmcp.client.elicitation import ElicitResult

from prefect_mcp_server import variable_value as tool
from prefect_mcp_server._prefect_client.deployment_runs import Grant, Rejected
from prefect_mcp_server.server import build_prefect_mcp_server

WORKSPACE, VARIABLE = uuid4(), uuid4()
ARGS = {"workspace_id": str(WORKSPACE), "variable_id": str(VARIABLE)}
UPDATED = "2026-06-15T12:45:36.024501Z"
NEW = "2026-06-15T12:45:36.024502+00:00"
PRIVATE = "synthetic-nonpublic-string"


@pytest.fixture
def cloud(monkeypatch):
    grant = Grant(
        token="synthetic",
        actor=uuid4(),
        session=uuid4(),
        grant_id=uuid4(),
        account=uuid4(),
        workspace=WORKSPACE,
        workspace_handle="reports",
        expires=int(time.time()) + 600,
    )
    fake = SimpleNamespace(
        grant=grant,
        auth=AsyncMock(return_value=grant),
        row=dict(
            id=str(VARIABLE),
            name="window_size",
            updated=UPDATED,
            value=0,
            tags=["daily"],
        ),
        input="false",
        decision=None,
        prompts=[],
        posts=[],
        status=204,
        readback={},
        events=Mock(),
        server=FastMCP(),
    )
    fake.server.tool(tool.set_variable_value)
    monkeypatch.setattr(tool, "authorize_configuration", fake.auth)
    monkeypatch.setattr(tool.logfire, "error", fake.events)

    async def handle(_self, request):
        assert request.headers["authorization"] == "Bearer synthetic"
        url = f"https://api.prefect.cloud/api/accounts/{grant.account}/workspaces/{WORKSPACE}/variables/{VARIABLE}"
        if request.method == "GET":
            assert str(request.url) == url
            if fake.posts:
                if fake.readback is None:
                    return httpx.Response(403, text=PRIVATE)
                return httpx.Response(200, json={**fake.row, **fake.readback})
            return httpx.Response(200, json=fake.row)
        assert request.method == "POST"
        assert str(request.url) == f"{url}/set_value_if_unchanged"
        body = json.loads(request.content)
        fake.posts.append(body)
        if fake.status == 204:
            fake.row.update(updated=NEW, value=body["value"])
            return httpx.Response(204)
        if fake.status == "timeout":
            raise httpx.ReadTimeout(PRIVATE)
        return httpx.Response(fake.status, text=PRIVATE)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    return fake


async def submit(cloud, **extra):
    async def answer(message, _response_type, _params, _context):
        assert not cloud.posts
        cloud.prompts.append(message)
        if len(cloud.prompts) == 1:
            return cloud.input
        if cloud.decision is not None:
            return cloud.decision
        code = re.search(r"Type (SET-[0-9a-f]{12}) ", message)
        assert code
        return code[1]

    async with Client(cloud.server, elicitation_handler=answer) as client:
        return await client.session.call_tool("set_variable_value", {**ARGS, **extra})


@pytest.mark.parametrize("value", [False, None, 42, {"window": [1.5, None, PRIVATE]}])
async def test_client_input_and_separate_confirmation(cloud, value):
    cloud.input = json.dumps(value)
    result = await submit(cloud)
    assert not result.isError and result.structuredContent
    assert len(cloud.prompts) == 2
    for message in cloud.prompts:
        assert "window_size" in message and str(VARIABLE) in message
        assert str(WORKSPACE) in message and str(cloud.grant.account) in message
        assert PRIVATE not in message
    assert cloud.auth.await_count == 2
    (body,) = cloud.posts
    assert set(body) == {"value", "expected_updated"}
    assert body["expected_updated"] == UPDATED
    assert json.dumps(body["value"]) == json.dumps(value)
    output = result.structuredContent
    assert output["state"] == {"updated": NEW, "changed": True}
    assert output["object_id"] == str(VARIABLE)
    assert output["ui_url"].endswith(f"/workspace/{WORKSPACE}/variables")
    assert PRIVATE not in str(result) + str(cloud.events.call_args_list)


async def test_unchanged_value_does_not_write(cloud):
    cloud.input = "0"
    result = await submit(cloud)
    assert not result.isError and result.structuredContent
    assert result.structuredContent["state"] == {"changed": False, "updated": UPDATED}
    assert len(cloud.prompts) == 1 and not cloud.posts


@pytest.mark.parametrize(
    "decision",
    ["true", "SET-old", ElicitResult(action="decline"), ElicitResult(action="cancel")],
)
async def test_no_confirmation_no_write(cloud, decision):
    cloud.decision = decision
    result = await submit(cloud)
    assert result.isError and len(cloud.prompts) == 2
    assert not cloud.posts


@pytest.mark.parametrize(
    "raw",
    [
        "1e600",
        str(2**64),
        json.dumps("ø" * 2500, ensure_ascii=False),
        "NaN",
        "1.00000000000000001",
        '{"a":1,"a":2}',
        '[{"api_key":"example"}]',
        r'["\u0000"]',
        r'"\ud800"',
        "[] trailing",
        json.dumps("x" * 5000),
    ],
)
async def test_invalid_json_never_reaches_confirmation(cloud, raw):
    cloud.input = raw
    assert (await submit(cloud)).isError
    assert len(cloud.prompts) == 1 and not cloud.posts


@pytest.mark.parametrize(
    "failure", ["revoked", "switched", "revision", "name", "wrong_id", "sensitive"]
)
async def test_changed_grant_or_target_blocks_post(cloud, failure):
    if failure == "revoked":
        cloud.auth.side_effect = [cloud.grant, Rejected("permission", "configuration")]
    elif failure == "switched":
        cloud.auth.side_effect = [cloud.grant, replace(cloud.grant, session=uuid4())]
    elif failure in {"revision", "name"}:

        async def check(_ctx, _workspace):
            if cloud.prompts:
                cloud.row.update(
                    {"updated": NEW} if failure == "revision" else {"name": "other"}
                )
            return cloud.grant

        cloud.auth.side_effect = check
    else:
        cloud.row.update(
            {"id": str(uuid4())} if failure == "wrong_id" else {"name": "api_token"}
        )
    assert (await submit(cloud)).isError
    assert not cloud.posts
    assert len(cloud.prompts) == (0 if failure in {"sensitive", "wrong_id"} else 2)


@pytest.mark.parametrize(
    "status", [403, 404, 405, 409, 415, 422, 500, 302, 200, "timeout"]
)
async def test_no_fallback_or_retry(cloud, status):
    cloud.status = status
    result = await submit(cloud)
    assert result.isError and len(cloud.posts) == 1
    assert PRIVATE not in str(result) + str(cloud.events.call_args_list)
    if status in {500, 302, 200, "timeout"}:
        assert "Do not retry" in str(result)


@pytest.mark.parametrize(
    "readback",
    [None, {"updated": UPDATED}, {"value": 0}, {"name": "different"}, {"tags": []}],
)
async def test_unverified_readback_is_uncertain(cloud, readback):
    cloud.readback = readback
    result = await submit(cloud)
    assert result.isError and "Do not retry" in str(result)
    assert PRIVATE not in str(result)
    assert len(cloud.posts) == 1


async def test_tool_cannot_supply_value_or_confirm(cloud):
    result = await submit(cloud, value=False, confirmed=True)
    assert result.isError and not cloud.posts and not cloud.prompts


async def test_not_registered():
    server = build_prefect_mcp_server(
        include_docs_proxy=False,
        include_cloud_tools=True,
        include_cloud_oauth_tools=True,
    )
    async with Client(server) as client:
        assert "set_variable_value" not in {t.name for t in await client.list_tools()}


async def test_missing_client_support_submits_nothing(cloud):
    async with Client(cloud.server) as client:
        result = await client.session.call_tool("set_variable_value", ARGS)
    assert result.isError and not cloud.posts
    assert "No write was submitted" in str(result)


async def test_request_without_configuration_authority_never_reads(cloud):
    cloud.auth.side_effect = Rejected("permission", "configuration")
    result = await submit(cloud)
    assert result.isError and not cloud.prompts and not cloud.posts
    assert "Missing Prefect permission" in str(result)


@pytest.mark.parametrize("unchanged", [False, True])
async def test_normalized_numbers_preserve_boolean_and_integer_identity(
    cloud, unchanged
):
    cloud.input = '{"counts":[1e18, 0.0, true]}'
    normalized = {"counts": [10**18, 0, True]}
    if unchanged:
        cloud.row["value"] = normalized
    else:
        cloud.row["value"] = {"counts": [10**18, False, True]}
        cloud.readback = {"value": normalized}
    result = await submit(cloud)
    assert not result.isError and result.structuredContent
    assert result.structuredContent["state"]["changed"] is not unchanged
    assert len(cloud.posts) == (0 if unchanged else 1)
    assert len(cloud.prompts) == (1 if unchanged else 2)


async def test_readback_preserves_large_integer_precision(cloud):
    cloud.input = "1e18"
    cloud.readback = {"value": 10**18 + 1}
    result = await submit(cloud)
    assert result.isError and "Do not retry" in str(result)
    assert len(cloud.posts) == 1
