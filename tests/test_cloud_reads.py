"""Exercise Cloud reads against synthetic workspace responses."""

from contextlib import asynccontextmanager
from math import ceil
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


@pytest.mark.parametrize(
    "page,limit,total",
    [(1, 2, 5), (3, 7, 25), (2, 100, 203), (2, 3, 6), (2, 3, 4), (1, 3, 0)],
)
async def test_history_fetches_only_one_predecessor(sdk, mcp, page, limit, total):
    history = [version(1) for _ in range(total)]

    def paginate(method, path, *, json):
        size = json["limit"]
        start = (json["page"] - 1) * size
        return response(
            {"results": history[start : start + size], "pages": ceil(total / size)}
        )

    sdk.request.side_effect = paginate
    params = {"page": page, "limit": limit}
    result = await mcp.call_tool("get_deployment_versions", ARGS | params)
    data = result.structured_content
    end = page * limit
    indices = range(end - limit, min(end, total))
    assert [v["version_id"] for v in data["versions"]] == [
        history[i]["id"] for i in indices
    ]
    assert [v["compared_to_id"] for v in data["versions"]] == [
        history[i + 1]["id"] if i + 1 < total else None for i in indices
    ]
    assert data["next_page"] == (page + 1 if end < total else None)
    requests = [call("POST", f"{PATH}/paginate", json=params)]
    if end < total:
        requests.append(
            call("POST", f"{PATH}/paginate", json={"page": end + 1, "limit": 1})
        )
    assert sdk.request.await_args_list == requests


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


ASSET_ARGS = {"workspace_id": str(WORKSPACE)}
KEY = "s3://samples/output"


async def test_asset_catalog_uses_workspace_relative_cursor_only(sdk, mcp):
    latest = str(uuid4())
    remote = str(uuid4())
    sdk.request.side_effect = [
        response(
            {
                "assets": [
                    {
                        "key": KEY,
                        "latest_materialization": {"flow_run_id": latest},
                        "latest_reference": {
                            "flow_run_id": remote,
                            "originating_workspace_id": str(uuid4()),
                        },
                        "properties": {"description": "private"},
                    },
                    {"key": "db://user:private@host/table"},
                ],
                "next_page": "https://untrusted.invalid/other?page-token=a+b%2Fc==",
            }
        ),
        response({"assets": [], "next_page": None}),
    ]
    first = await mcp.call_tool("get_assets", ASSET_ARGS | {"limit": 2})
    data = first.structured_content
    assert data["assets"][0] == {
        "key": KEY,
        "latest_materialization_flow_run_id": latest,
        "latest_reference_flow_run_id": None,
    }
    assert "private" not in str(first) and remote not in str(first)
    assert data["next_page_token"] == "a+b/c=="
    last = await mcp.call_tool(
        "get_assets", ASSET_ARGS | {"page_token": data["next_page_token"]}
    )
    assert last.structured_content["next_page_token"] is None
    assert sdk.request.await_args_list == [
        call("POST", "/assets/filter", json={"limit": 2}),
        call("GET", "/assets/filter/next", params={"page-token": "a+b/c=="}),
    ]


@pytest.mark.parametrize("more", ["producer", "downstream"])
async def test_asset_history_pages_both_relations_in_cloud(sdk, mcp, more):
    producer, downstream, direct, older = (str(uuid4()) for _ in range(4))
    asset = response({"key": KEY, "latest_reference": {"flow_run_id": direct}})
    sdk.request.side_effect = [
        asset,
        response(
            {
                "flow_run_ids": [producer],
                "next_offset": 1 if more == "producer" else None,
            }
        ),
        response(
            {
                "flow_run_ids": [downstream],
                "next_offset": 1 if more == "downstream" else None,
            }
        ),
        asset,
        response(
            {"flow_run_ids": [older] if more == "producer" else [], "next_offset": None}
        ),
        response(
            {
                "flow_run_ids": [older] if more == "downstream" else [],
                "next_offset": None,
            }
        ),
    ]
    args = ASSET_ARGS | {"asset_key": KEY, "limit": 1, "until": "2026-01-08T00:00:00Z"}
    first = await mcp.call_tool("get_assets", args)
    assert (
        first.structured_content["assets"][0]["latest_reference_flow_run_id"] == direct
    )
    runs = first.structured_content["runs"]
    assert runs["producer_flow_run_ids"] == [producer]
    assert runs["downstream_flow_run_ids"] == [downstream]
    assert runs["next_offset"] == 1
    assert runs["since"] == "2026-01-01T00:00:00+00:00"
    window = {"since": runs["since"], "until": runs["until"]}
    second = await mcp.call_tool(
        "get_assets", args | window | {"offset": runs["next_offset"]}
    )
    last = second.structured_content["runs"]
    assert last[f"{more}_flow_run_ids"] == [older]
    assert last["next_offset"] is None
    expected = []
    for offset in (0, 1):
        expected.append(call("GET", "/assets/key", params={"key": KEY}))
        for relation in ("producer", "downstream"):
            expected.append(
                call(
                    "GET",
                    "/assets/flow-runs",
                    params={
                        **window,
                        "key": KEY,
                        "relation": relation,
                        "limit": 1,
                        "offset": offset,
                    },
                )
            )
    assert sdk.request.await_args_list == expected


async def test_older_cloud_does_not_fall_back_to_unbounded_history(sdk, mcp):
    sdk.request.side_effect = [
        response({"key": KEY}),
        response({"detail": "Not Found"}, 404),
    ]
    result = await mcp.call_tool(
        "get_assets", ASSET_ARGS | {"asset_key": KEY}, raise_on_error=False
    )
    assert result.is_error and "Paged asset history is unavailable" in str(
        result.content
    )
    assert sdk.request.await_count == 2


@pytest.mark.parametrize(
    "args,status,detail,message",
    [
        ({}, 404, "Not Found", "not available on this plan"),
        ({"asset_key": KEY}, 404, "Not Found", "not available on this plan"),
        ({"asset_key": KEY}, 404, "Asset not found.", "Asset not found"),
        ({}, 403, "private", "denied"),
    ],
)
async def test_asset_plan_error_is_distinct_from_missing_asset(
    sdk, mcp, args, status, detail, message
):
    sdk.request.return_value = response({"detail": detail}, status)
    result = await mcp.call_tool("get_assets", ASSET_ARGS | args, raise_on_error=False)
    assert result.is_error and message in str(result.content)
    assert "private" not in str(result)


@pytest.mark.parametrize(
    "arguments",
    [
        {"asset_key": KEY, "page_token": "cursor"},
        {"asset_key": "db://user:private@host/table"},
        {"offset": 5},
        {
            "asset_key": KEY,
            "since": "2026-01-03T00:00:00Z",
            "until": "2026-01-02T00:00:00Z",
        },
    ],
)
async def test_inconsistent_asset_filters_do_not_call_cloud(sdk, mcp, arguments):
    result = await mcp.call_tool(
        "get_assets", ASSET_ARGS | arguments, raise_on_error=False
    )
    assert result.is_error
    sdk.request.assert_not_awaited()
