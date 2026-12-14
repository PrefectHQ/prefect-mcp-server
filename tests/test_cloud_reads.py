"""Exercise Cloud reads against synthetic workspace responses."""

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, call
from uuid import uuid4

import httpx
import pytest
from fastmcp import Client

from prefect_mcp_server._prefect_client import cloud_reads
from prefect_mcp_server.server import build_prefect_mcp_server
from prefect_mcp_server.settings import settings

WORKSPACE = uuid4()
DEPLOYMENT = uuid4()
PATH = f"/deployments/{DEPLOYMENT}/versions"
ARGS = {"workspace_id": str(WORKSPACE), "deployment_id": str(DEPLOYMENT)}


def response(body, status=200):
    return httpx.Response(
        status, json=body, request=httpx.Request("GET", "https://example.com")
    )


@pytest.fixture
def sdk(monkeypatch: pytest.MonkeyPatch):
    client = AsyncMock()
    client.api_url = (
        f"https://example.com/api/accounts/{uuid4()}/workspaces/{WORKSPACE}/"
    )

    @asynccontextmanager
    async def scoped(*, workspace_id):
        assert workspace_id == WORKSPACE
        yield client

    monkeypatch.setattr(cloud_reads, "get_prefect_client", scoped)
    return client


@pytest.fixture
async def mcp(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings.experimental, "additional_tools_enabled", True)
    server = build_prefect_mcp_server(
        include_docs_proxy=False,
        include_cloud_tools=True,
        include_cloud_oauth_tools=True,
    )
    async with Client(server) as client:
        yield client


def version(day: int, **fields):
    return {
        "id": str(uuid4()),
        "deployment_id": str(DEPLOYMENT),
        "created": f"2026-01-{day:02d}T00:00:00Z",
        **fields,
    }


async def test_version_history_compares_across_pages(sdk, mcp):
    older = version(1, parameters={"token": "private"})
    newer = version(2, parameters={"token": "new-private"}, labels={"unknown": True})
    first = response({"results": [newer], "pages": 2})
    last = response({"results": [older], "pages": 2})
    sdk.request.side_effect = [first, last, last]
    result = await mcp.call_tool("get_deployment_versions", ARGS | {"limit": 1})
    assert result.structured_content == {
        "versions": [
            {
                "version_id": newer["id"],
                "created": newer["created"],
                "compared_to_id": older["id"],
                "compared_to_created": older["created"],
                "changed_fields": ["labels", "parameters"],
            }
        ],
        "next_page": 2,
    }
    assert "private" not in str(result)
    last_result = await mcp.call_tool(
        "get_deployment_versions", ARGS | {"limit": 1, "page": 2}
    )
    assert last_result.structured_content["next_page"] is None
    assert last_result.structured_content["versions"][0]["changed_fields"] is None
    assert sdk.request.await_args_list == [
        call("POST", f"{PATH}/paginate", json={"page": page, "limit": 1})
        for page in (1, 2, 2)
    ]


async def test_compare_omits_values_and_unknown_fields(sdk, mcp):
    older = version(1, job_variables={"env": {"token": "private"}})
    newer = version(3, pull_steps=[{"private": True}], unknown_field="private")
    sdk.request.side_effect = [response(older), response(newer)]
    result = await mcp.call_tool(
        "get_deployment_versions",
        ARGS | {"from_version_id": older["id"], "to_version_id": newer["id"]},
    )
    assert sdk.request.await_args_list == [
        call("GET", f"{PATH}/{item['id']}") for item in (older, newer)
    ]
    assert result.structured_content["versions"][0]["changed_fields"] == [
        "pull_steps",
        "job_variables",
    ]
    assert "private" not in str(result)


@pytest.mark.parametrize("history", [True, False])
async def test_version_comparison_distinguishes_booleans_from_numbers(
    sdk, mcp, history
):
    older = version(
        1,
        enforce_parameter_schema=False,
        parameters={"private": [{"enabled": False}]},
        labels={"pinned": 1},
        job_variables={"count": 1, "flags": [True, False]},
    )
    newer = version(
        2,
        enforce_parameter_schema=0,
        parameters={"private": [{"enabled": 0}]},
        labels={"pinned": True},
        job_variables={"flags": [True, False], "count": 1.0},
    )
    if history:
        sdk.request.return_value = response({"results": [newer, older], "pages": 1})
        args = ARGS
    else:
        sdk.request.side_effect = [response(older), response(newer)]
        args = ARGS | {"from_version_id": older["id"], "to_version_id": newer["id"]}

    result = await mcp.call_tool("get_deployment_versions", args)

    assert result.structured_content["versions"][0]["changed_fields"] == [
        "labels",
        "parameters",
        "enforce_parameter_schema",
    ]
    assert "private" not in str(result)


async def test_compare_needs_both_versions(sdk, mcp):
    result = await mcp.call_tool(
        "get_deployment_versions",
        ARGS | {"from_version_id": str(uuid4())},
        raise_on_error=False,
    )
    assert result.is_error and "both" in str(result.content)
    sdk.request.assert_not_awaited()


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost/api",
        f"https://example.com/api/accounts/{uuid4()}/workspaces/{uuid4()}",
    ],
)
async def test_rejects_non_cloud_or_mismatched_workspace(sdk, mcp, url):
    sdk.api_url = url
    result = await mcp.call_tool("get_deployment_versions", ARGS, raise_on_error=False)
    assert result.is_error and "workspace" in str(result.content)
    sdk.request.assert_not_awaited()


@pytest.mark.parametrize("status,message", [(403, "Permission"), (404, "not found")])
async def test_version_errors_do_not_echo_response(sdk, mcp, status, message):
    sdk.request.return_value = response({"detail": "private"}, status)
    result = await mcp.call_tool("get_deployment_versions", ARGS, raise_on_error=False)
    assert result.is_error and message in str(result.content)
    assert "private" not in str(result)
