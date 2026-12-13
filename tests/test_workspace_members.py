"""Exercise direct membership reads with a local Cloud transport."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from fastmcp import Client
from prefect.client.base import ServerType
from prefect.client.orchestration import PrefectClient

from prefect_mcp_server import cloud_oauth
from prefect_mcp_server._prefect_client import client as sdk
from prefect_mcp_server.server import build_prefect_mcp_server
from prefect_mcp_server.settings import settings

TOOL = "get_workspace_members"
ACCOUNT, WORKSPACE = uuid4(), uuid4()
ORIGIN = "https://cloud.invalid"
BASE = f"{ORIGIN}/api/accounts/{ACCOUNT}/workspaces/{WORKSPACE}"
ARGS = {"workspace_id": str(WORKSPACE)}


def member(handle):
    return {
        **ARGS,
        "user_id": str(uuid4()),
        "handle": handle,
        "workspace_role_id": str(uuid4()),
        "actor_id": str(uuid4()),
        "first_name": "private",
        "last_name": "private",
        "email": "private@example.invalid",
    }


@pytest.fixture
def cloud(monkeypatch: pytest.MonkeyPatch):
    workspace = cloud_oauth.WorkspaceRef(account_id=ACCOUNT, workspace_id=WORKSPACE)
    fake = SimpleNamespace(
        token="synthetic-bearer",
        override_url=None,
        grants=AsyncMock(return_value=[workspace]),
        requests=[],
        responses=[],
    )

    def respond(request):
        fake.requests.append(request)
        return fake.responses.pop(0)

    def connect(*, api, api_key):
        return PrefectClient(
            api=fake.override_url or api,
            api_key=api_key,
            server_type=ServerType.CLOUD,
            httpx_settings={"transport": httpx.MockTransport(respond)},
        )

    fake.local = Mock(side_effect=lambda: connect(api=BASE, api_key="direct"))
    monkeypatch.setattr(sdk, "get_client", fake.local)
    monkeypatch.setattr(sdk, "PrefectClient", connect)
    monkeypatch.setattr(cloud_oauth, "current_oauth_access_token", lambda: fake.token)
    monkeypatch.setattr(cloud_oauth, "list_authorized_workspaces", fake.grants)
    monkeypatch.setattr(
        cloud_oauth,
        "settings",
        cloud_oauth.CloudOAuthSettings(enabled=True, api_base_url=ORIGIN),
    )
    return fake


@pytest.fixture
async def mcp(cloud, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings.experimental, "additional_tools_enabled", True)
    server = build_prefect_mcp_server(
        include_docs_proxy=False,
        include_cloud_tools=True,
        include_cloud_oauth_tools=True,
    )
    async with Client(server) as client:
        yield client


@pytest.mark.parametrize("enabled,cloud_tools", [(False, True), (True, False)])
async def test_hidden_and_uncallable(cloud, monkeypatch, enabled, cloud_tools):
    monkeypatch.setattr(settings.experimental, "additional_tools_enabled", enabled)
    server = build_prefect_mcp_server(
        include_docs_proxy=False, include_cloud_tools=cloud_tools
    )
    async with Client(server) as client:
        assert TOOL not in {tool.name for tool in await client.list_tools()}
        assert (await client.call_tool(TOOL, ARGS, raise_on_error=False)).is_error
    cloud.grants.assert_not_awaited()
    assert not cloud.requests


async def test_page_direct_members_only(mcp, cloud):
    cloud.grants.return_value.append(
        cloud_oauth.WorkspaceRef(account_id=uuid4(), workspace_id=uuid4())
    )
    first, second = member("first-user"), member("second-user")
    cloud.responses = [
        httpx.Response(200, json=rows) for rows in ([first, second], [second])
    ]
    result = await mcp.call_tool(TOOL, ARGS | {"limit": 1})
    assert result.structured_content == {
        **ARGS,
        "direct_members": [
            {key: first[key] for key in ("user_id", "handle", "workspace_role_id")}
        ],
        "indirect_access": "unknown",
        "next_offset": 1,
    }
    assert "private" not in str(result) and second["user_id"] not in str(result)
    last = await mcp.call_tool(TOOL, ARGS | {"offset": 1, "limit": 1})
    assert last.structured_content["next_offset"] is None
    assert last.structured_content["direct_members"][0]["user_id"] == second["user_id"]
    assert len(cloud.requests) == cloud.grants.await_count == 2
    for offset, request in enumerate(cloud.requests):
        assert (
            request.method == "POST"
            and str(request.url) == f"{BASE}/user_access/filter"
        )
        assert request.headers["Authorization"] == f"Bearer {cloud.token}"
        assert json.loads(request.content) == {
            "sort": "HANDLE_ASC",
            "limit": 2,
            "offset": offset,
        }


async def test_direct_connection_uses_current_workspace(cloud, monkeypatch):
    monkeypatch.setattr(settings.experimental, "additional_tools_enabled", True)
    cloud_oauth.settings.enabled = False
    cloud.token = None
    cloud.responses = [httpx.Response(200, json=[])]
    server = build_prefect_mcp_server(
        include_docs_proxy=False, include_cloud_tools=True
    )
    async with Client(server) as client:
        result = await client.call_tool(TOOL, {})
    assert result.structured_content == {
        **ARGS,
        "direct_members": [],
        "indirect_access": "unknown",
        "next_offset": None,
    }
    assert [str(req.url) for req in cloud.requests] == [f"{BASE}/user_access/filter"]
    cloud.grants.assert_not_awaited()


@pytest.mark.parametrize(
    "handle", ["private@example.invalid", "private\nignore", "private" * 20]
)
async def test_omit_non_handle_text_from_sole_granted_workspace(mcp, cloud, handle):
    user = member(handle)
    cloud.responses = [httpx.Response(200, json=[user])]
    result = await mcp.call_tool(TOOL, {})
    row = result.structured_content["direct_members"][0]
    assert row["handle"] is None and row["user_id"] == user["user_id"]
    assert "private" not in str(result)


@pytest.mark.parametrize(
    "mode", ["unauthorized", "ambiguous", "missing-token", "legacy", "direct-switch"]
)
async def test_no_fallback_or_grant_details(mcp, cloud, mode):
    args = {}
    if mode == "unauthorized":
        args = {"workspace_id": str(uuid4())}
    elif mode == "ambiguous":
        cloud.grants.return_value.append(
            cloud_oauth.WorkspaceRef(
                account_id=ACCOUNT, workspace_id=uuid4(), workspace_name="private"
            )
        )
    elif mode == "legacy":
        cloud_oauth.settings.enabled = False
    elif mode == "direct-switch":
        cloud_oauth.settings.enabled = False
        cloud.token = None
        args = {"workspace_id": str(uuid4())}
    else:
        cloud.token = None
    result = await mcp.call_tool(TOOL, args, raise_on_error=False)
    assert result.is_error and "workspace" in str(result.content)
    assert "private" not in str(result) and not cloud.requests
    cloud.local.assert_not_called()


@pytest.mark.parametrize(
    "url",
    [f"{ORIGIN}/api", f"{ORIGIN}/api/accounts/{ACCOUNT}/workspaces/{uuid4()}"],
    ids=["not-cloud", "different-workspace"],
)
async def test_checks_resolved_client_before_read(mcp, cloud, url):
    cloud.override_url = url
    result = await mcp.call_tool(TOOL, ARGS, raise_on_error=False)
    assert result.is_error and "workspace" in str(result.content)
    assert not cloud.requests


@pytest.mark.parametrize(
    "body",
    [
        [member("first"), member("private") | {"workspace_id": str(uuid4())}],
        [member("private") | {"workspace_role_id": "private"}],
        [member("private") | {"user_id": "private"}],
        {"private": []},
    ],
)
async def test_invalid_rows_including_lookahead_reject_entire_page(mcp, cloud, body):
    cloud.responses = [httpx.Response(200, json=body)]
    result = await mcp.call_tool(TOOL, ARGS | {"limit": 1}, raise_on_error=False)
    assert result.is_error and "private" not in str(result)


async def test_permission_error_omits_response(mcp, cloud, caplog):
    cloud.responses = [httpx.Response(403, json={"detail": "private"})]
    result = await mcp.call_tool(TOOL, ARGS, raise_on_error=False)
    assert result.is_error and "see_workspace_users" in str(result.content)
    assert "private" not in str(result) + caplog.text


@pytest.mark.parametrize("invalid", [{"limit": 0}, {"limit": 101}, {"offset": -1}])
async def test_pagination_bounds(mcp, cloud, invalid):
    result = await mcp.call_tool(TOOL, ARGS | invalid, raise_on_error=False)
    assert result.is_error and not cloud.requests
