"""Exercise the unregistered write with fake signed claims and a local transport."""

import json
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import httpx
import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import AccessToken
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from starlette.requests import Request

from prefect_mcp_server import cloud_oauth, writes
from prefect_mcp_server._prefect_client import deployment_runs
from prefect_mcp_server.deployment_runs import run_deployment
from prefect_mcp_server.server import build_cloud_mcp_server

ACCOUNT, WORKSPACE, DEPLOYMENT, SOURCE = (uuid4() for _ in range(4))
FLOW, VERSION = uuid4(), uuid4()
ARGS: dict[str, Any] = {
    "deployment_id": DEPLOYMENT,
    "workspace_id": WORKSPACE,
    "idempotency_key": uuid4(),
}
PRIVATE = "synthetic-private-value"
BASE = f"https://api.prefect.cloud/api/accounts/{ACCOUNT}/workspaces/{WORKSPACE}"


@pytest.fixture
def cloud(monkeypatch: pytest.MonkeyPatch):
    settings = cloud_oauth.CloudOAuthSettings(
        enabled=True, public_base_url="https://prefect.fastmcp.app"
    )
    monkeypatch.setattr(cloud_oauth, "settings", settings)
    provider = cloud_oauth.build_auth_provider(require_enabled=True)
    expires = int(time.time()) + 300
    scopes = ["prefect-cloud:workspaces", "prefect-cloud:workspaces:write"]
    access = AccessToken(
        token=PRIVATE,
        client_id="example",
        scopes=scopes,
        expires_at=expires,
        claims={
            "iss": "https://api.prefect.cloud",
            "aud": "https://prefect.fastmcp.app/mcp",
            "actor_id": str(uuid4()),
            "session_id": str(uuid4()),
            "mcp_grant_id": str(uuid4()),
            "mcp_workspace_ids": [str(WORKSPACE)],
            "scope": " ".join(scopes),
            "exp": expires,
        },
    )
    request = Request(
        {
            "type": "http",
            "user": AuthenticatedUser(access),
            "headers": [
                (b"authorization", f"Bearer {PRIVATE}".encode()),
                (b"x-prefect-api-url", b"https://untrusted.invalid"),
                (b"x-prefect-api-key", b"ignored"),
            ],
        }
    )
    monkeypatch.setattr(deployment_runs, "get_http_request", lambda: request)
    verify = AsyncMock(return_value=access)
    monkeypatch.setattr(provider, "verify_token", verify)
    workspace = cloud_oauth.WorkspaceRef(
        account_id=ACCOUNT,
        workspace_id=WORKSPACE,
        account_handle="acme",
        workspace_handle="prod",
    )
    grants = AsyncMock(return_value=[workspace])
    monkeypatch.setattr(cloud_oauth, "list_authorized_workspaces", grants)
    report = Mock()
    monkeypatch.setattr(writes.logfire, "error", report)
    fake = SimpleNamespace(
        ctx=SimpleNamespace(
            is_background_task=False,
            fastmcp=SimpleNamespace(auth=provider),
        ),
        token=access,
        request=request,
        verify=verify,
        grants=grants,
        report=report,
        deployment={
            "id": str(DEPLOYMENT),
            "name": "daily-export",
            "flow_id": str(FLOW),
            "version_id": str(VERSION),
            "parameters": {"region": "east", "count": 1},
            "parameter_openapi_schema": {
                "type": "object",
                "properties": {
                    "region": {"type": "string"},
                    "count": {"type": "integer"},
                    "year": {"type": "integer"},
                },
            },
        },
        source={
            "id": str(SOURCE),
            "deployment_id": str(DEPLOYMENT),
            "deployment_version_id": str(VERSION),
            "parameters": {"count": 3, "year": 2025},
        },
        previous=None,
        requests=[],
        posts=[],
        runs={},
        response=None,
    )

    async def handle(self, req):
        fake.requests.append(req)
        if str(req.url) == f"{BASE}/deployments/{DEPLOYMENT}" and req.method == "GET":
            return httpx.Response(200, json=fake.deployment)
        if str(req.url) == f"{BASE}/flow_runs/{SOURCE}" and req.method == "GET":
            return httpx.Response(200, json=fake.source)
        if (
            fake.previous
            and str(req.url)
            == f"{BASE}/deployments/{DEPLOYMENT}/versions/{fake.previous['id']}"
        ):
            assert req.method == "GET"
            return httpx.Response(200, json=fake.previous)
        assert (
            req.method == "POST"
            and str(req.url) == f"{BASE}/deployments/{DEPLOYMENT}/create_flow_run"
        )
        body = json.loads(req.content)
        fake.posts.append(body)
        if fake.response is not None:
            return fake.response
        data = fake.runs.setdefault(
            body["idempotency_key"],
            {
                **body,
                "id": str(uuid4()),
                "state_type": "SCHEDULED",
                "state_message": PRIVATE,
                "flow_id": str(FLOW),
                "deployment_id": str(DEPLOYMENT),
            },
        )
        return httpx.Response(201, json=data)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    return fake


async def test_default_parameters_and_safe_result(cloud):
    result = await run_deployment(cloud.ctx, **ARGS)
    assert cloud.verify.await_count == cloud.grants.await_count == 2
    assert all(
        req.headers["Authorization"] == f"Bearer {PRIVATE}" for req in cloud.requests
    )
    assert len(cloud.posts) == 1
    assert [req.method for req in cloud.requests] == ["GET", "POST"]
    assert set(cloud.posts[0]) == {"parameters", "idempotency_key"}
    assert cloud.posts[0]["parameters"] == {"region": "east", "count": 1}
    assert PRIVATE not in str(result)
    assert result.state == {"type": "SCHEDULED", "deployment_id": str(DEPLOYMENT)}
    assert (
        str(result.ui_url)
        == f"https://app.prefect.cloud/account/{ACCOUNT}/workspace/{WORKSPACE}/runs/flow-run/{result.object_id}"
    )


async def test_copy_overrides_and_retry(cloud):
    args: dict[str, Any] = ARGS | {
        "copy_from_run_id": SOURCE,
        "parameters": {"year": 2026},
    }
    first = await run_deployment(cloud.ctx, **args)
    second = await run_deployment(cloud.ctx, **args)
    assert first.object_id == second.object_id
    assert len(cloud.runs) == 1 and cloud.posts[0] == cloud.posts[1]
    assert cloud.posts[0]["parameters"] == {"region": "east", "count": 3, "year": 2026}
    args["idempotency_key"] = uuid4()
    await run_deployment(cloud.ctx, **args)
    assert len(cloud.runs) == 2


async def test_harness_can_invoke_write_without_elicitation(cloud):
    # Register only in this in-process server. No elicitation handler is installed.
    app = FastMCP(auth=cloud.ctx.fastmcp.auth)
    app.add_tool(run_deployment)
    async with Client(app) as client:
        [tool] = await client.list_tools()
        assert tool.annotations and tool.annotations.readOnlyHint is False
        assert tool.annotations.openWorldHint and tool.annotations.destructiveHint
        assert tool.annotations.idempotentHint is False
        assert not cloud.requests
        result = await client.call_tool(
            "run_deployment", {key: str(value) for key, value in ARGS.items()}
        )
    assert not result.is_error
    assert len(cloud.posts) == 1


async def test_run_deployment_is_not_enabled_by_default(cloud):
    server = build_cloud_mcp_server(include_docs_proxy=False)
    assert "run_deployment" not in {tool.name for tool in await server.list_tools()}


async def test_background_call_still_requires_live_grant(cloud):
    cloud.ctx.is_background_task = True
    current = cloud.grants.return_value
    cloud.grants.return_value = []
    with pytest.raises(ToolError, match="current OAuth grant"):
        await run_deployment(cloud.ctx, **ARGS)
    assert not cloud.requests
    cloud.grants.return_value = current
    await run_deployment(cloud.ctx, **ARGS)
    assert len(cloud.posts) == 1


async def test_copy_requires_same_deployment(cloud):
    cloud.source["deployment_id"] = str(uuid4())
    with pytest.raises(ToolError, match="copy only"):
        await run_deployment(cloud.ctx, copy_from_run_id=SOURCE, **ARGS)
    assert not cloud.posts


async def test_past_schema_also_controls_what_can_be_copied(cloud):
    old = str(uuid4())
    cloud.source.update(deployment_version_id=old, parameters={"region": PRIVATE})
    cloud.previous = {
        "id": old,
        "deployment_id": str(DEPLOYMENT),
        "parameter_openapi_schema": {
            "properties": {"region": {"type": "string", "format": "password"}}
        },
    }
    with pytest.raises(ToolError):
        await run_deployment(cloud.ctx, copy_from_run_id=SOURCE, **ARGS)
    assert not cloud.posts


async def test_nullable_list_and_nested_object_inputs(cloud):
    schema = cloud.deployment["parameter_openapi_schema"]
    schema["$defs"] = {
        "Batch": {"type": "object", "properties": {"count": {"type": "integer"}}}
    }
    schema["properties"].update(
        batches={
            "anyOf": [
                {
                    "type": "array",
                    "items": {"oneOf": [{"$ref": "#/$defs/Batch"}, {"type": "null"}]},
                },
                {"type": "null"},
            ]
        },
        notes={"anyOf": [{"type": "string"}, {"type": "null"}]},
    )
    await run_deployment(
        cloud.ctx, parameters={"batches": [{"count": 5}], "notes": None}, **ARGS
    )
    assert cloud.posts[0]["parameters"]["batches"] == [{"count": 5}]
    assert cloud.posts[0]["parameters"]["notes"] is None


async def test_display_names_and_form_size_do_not_restrict_runs(cloud):
    cloud.deployment["name"] = "Daily export (São Paulo)"
    schema = cloud.deployment["parameter_openapi_schema"]
    schema["properties"]["items"] = {"type": "array", "items": {"type": "integer"}}
    values = list(range(600))
    result = await run_deployment(cloud.ctx, parameters={"items": values}, **ARGS)
    assert cloud.posts[0]["parameters"]["items"] == values
    assert cloud.deployment["name"] not in str(result)


@pytest.mark.parametrize(
    "claim",
    [
        "actor_id",
        "mcp_grant_id",
        "session_id",
        "scope",
        "aud",
        "iss",
        "exp",
        "mcp_workspace_ids",
    ],
)
async def test_missing_claim_including_service_session_fails_closed(cloud, claim):
    del cloud.token.claims[claim]
    with pytest.raises(ToolError):
        await run_deployment(cloud.ctx, **ARGS)
    assert not cloud.requests


@pytest.mark.parametrize(
    "mode",
    [
        "local",
        "key",
        "unverified",
        "scope",
        "workspace",
        "expired",
        "service",
        "machine",
        "issuer",
        "jwks",
        "host",
    ],
)
async def test_rejects_untrusted_or_incomplete_authorization(cloud, mode):
    if mode == "local":
        cloud_oauth.settings.enabled = False
    elif mode == "key":
        cloud.request.scope.pop("user")
    elif mode == "unverified":
        cloud.verify.return_value = None
    elif mode == "scope":
        cloud.token.scopes = ["prefect-cloud:workspaces"]
    elif mode == "workspace":
        cloud.token.claims["mcp_workspace_ids"] = [str(uuid4())]
    elif mode == "expired":
        cloud.token.expires_at = cloud.token.claims["exp"] = int(time.time()) - 30
    elif mode == "service":
        cloud.token.claims["service_account_id"] = str(uuid4())
    elif mode == "machine":
        cloud.token.claims["grant_type"] = "client_credentials"
    elif mode == "issuer":
        cloud.ctx.fastmcp.auth.token_verifier.issuer = "https://untrusted.invalid"
    elif mode == "jwks":
        cloud.ctx.fastmcp.auth.token_verifier.jwks_uri = "https://untrusted.invalid"
    else:
        cloud_oauth.settings.api_base_url = "https://untrusted.invalid"
    with pytest.raises(ToolError):
        await run_deployment(cloud.ctx, **ARGS)
    assert not cloud.requests


async def test_read_only_session_requires_reconnect_before_any_request(cloud):
    cloud.token.scopes = ["prefect-cloud:workspaces"]
    cloud.token.claims["scope"] = "prefect-cloud:workspaces"
    with pytest.raises(ToolError, match=r"prefect-cloud:workspaces:write.*Reconnect"):
        await run_deployment(cloud.ctx, **ARGS)
    cloud.grants.assert_not_awaited()
    assert not cloud.requests


async def test_grant_revoked_during_input_validation(cloud):
    cloud.grants.side_effect = [cloud.grants.return_value, []]
    with pytest.raises(ToolError, match="current OAuth grant"):
        await run_deployment(cloud.ctx, **ARGS)
    assert not cloud.posts


async def test_retry_after_reconnect_returns_the_original_run(cloud):
    del cloud.deployment["version_id"]
    first = await run_deployment(cloud.ctx, parameters={"count": 7}, **ARGS)
    cloud.token.claims["mcp_grant_id"] = str(uuid4())
    cloud.token.claims["session_id"] = str(uuid4())
    cloud.deployment["version_id"] = str(uuid4())
    retry = await run_deployment(cloud.ctx, parameters={"count": 7}, **ARGS)
    assert retry.object_id == first.object_id
    assert len(cloud.runs) == 1


async def test_different_actor_does_not_reuse_the_same_key(cloud):
    await run_deployment(cloud.ctx, **ARGS)
    cloud.token.claims["actor_id"] = str(uuid4())
    await run_deployment(cloud.ctx, **ARGS)
    assert cloud.posts[0]["idempotency_key"] != cloud.posts[1]["idempotency_key"]


async def test_true_is_not_a_verified_echo_of_integer_one(cloud):
    await run_deployment(cloud.ctx, **ARGS)
    next(iter(cloud.runs.values()))["parameters"]["count"] = True
    with pytest.raises(ToolError, match="could not be verified"):
        await run_deployment(cloud.ctx, **ARGS)


@pytest.mark.parametrize("origin", ["deployment", "source"])
@pytest.mark.parametrize(
    "schema",
    [
        {
            "type": "object",
            "properties": {"entry": {"type": "string", "writeOnly": True}},
        },
        {
            "anyOf": [
                {"type": "string"},
                {"type": "object", "properties": {"entry": {"format": "password"}}},
            ]
        },
        {"oneOf": [{"$ref": "#/$defs/Restricted"}, {"type": "null"}]},
        {"$ref": "#/$defs/Restricted"},
        {"$ref": "https://untrusted.invalid/schema"},
        {"$ref": "#/$defs/Missing"},
        {"if": {"properties": {}}, "then": {"writeOnly": True}},
    ],
)
async def test_no_sensitive_or_ambiguous_inputs(cloud, origin, schema):
    target = getattr(cloud, origin)
    target["parameters"]["batch"] = {"entry": PRIVATE}
    root = cloud.deployment["parameter_openapi_schema"]
    root["properties"]["batch"] = schema
    root["$defs"] = {
        "Restricted": {
            "type": "object",
            "properties": {"entry": {"type": "string", "writeOnly": True}},
        }
    }
    with pytest.raises(ToolError) as error:
        await run_deployment(cloud.ctx, copy_from_run_id=SOURCE, **ARGS)
    assert PRIVATE not in str(error.value)
    assert not cloud.posts


async def test_reports_parameter_type_without_quoting_private_value(cloud, caplog):
    cloud.response = httpx.Response(
        409,
        json={
            "detail": (
                "Error creating flow run: Validation failed for field 'count'. "
                f"Failure reason: '{PRIVATE}' is not of type 'integer'"
            )
        },
    )
    with pytest.raises(ToolError, match="count to have type integer") as error:
        await run_deployment(cloud.ctx, parameters={"count": "wrong"}, **ARGS)
    assert PRIVATE not in str(error.value) + caplog.text + str(cloud.report.mock_calls)


@pytest.mark.parametrize(
    "parameters",
    [
        {"nested": [{"password": PRIVATE}]},
        {"value": {"__prefect_kind": "jinja", "template": PRIVATE}},
        {"unsafe": "{{ secrets.value }}"},
        {"API Key": PRIVATE},
    ],
)
async def test_rejects_sensitive_or_dynamic_parameters(cloud, parameters):
    with pytest.raises(ToolError) as error:
        await run_deployment(cloud.ctx, parameters=parameters, **ARGS)
    assert not cloud.posts
    assert PRIVATE not in str(error.value) + str(cloud.report.mock_calls)


@pytest.mark.parametrize(
    "status,expected",
    [
        (403, "run_deployments"),
        (409, "validation"),
        (422, "validation"),
        (500, "could not be verified"),
    ],
)
async def test_server_errors_do_not_relay_private_data(cloud, status, expected, caplog):
    cloud.response = httpx.Response(status, json={"detail": PRIVATE})
    with pytest.raises(ToolError, match=expected) as error:
        await run_deployment(cloud.ctx, **ARGS)
    assert PRIVATE not in str(error.value) + caplog.text + str(cloud.report.mock_calls)
    assert len(cloud.posts) == 1
    assert error.value.__context__ is None
    cloud.report.assert_called_once()


async def test_new_key_for_each_call_without_explicit_key(cloud):
    first = await run_deployment(cloud.ctx, WORKSPACE, DEPLOYMENT)
    second = await run_deployment(cloud.ctx, WORKSPACE, DEPLOYMENT)
    assert first.object_id != second.object_id


async def test_generated_retry_key_recovers_ambiguous_result(cloud):
    cloud.response = httpx.Response(500, json={"detail": PRIVATE})
    with pytest.raises(ToolError) as error:
        await run_deployment(cloud.ctx, WORKSPACE, DEPLOYMENT)
    assert PRIVATE not in str(error.value)
    retry = UUID(str(error.value).split("idempotency_key=")[1].split()[0])
    cloud.response = None
    await run_deployment(cloud.ctx, WORKSPACE, DEPLOYMENT, idempotency_key=retry)
    assert cloud.posts[0] == cloud.posts[1]


async def test_service_account_requires_signed_client_credentials(cloud):
    del cloud.token.claims["session_id"]
    cloud.token.claims["grant_type"] = "client_credentials"
    await run_deployment(cloud.ctx, **ARGS)
    assert len(cloud.posts) == 1


async def test_read_only_service_account_requires_new_token(cloud):
    del cloud.token.claims["session_id"]
    cloud.token.claims.update(
        grant_type="client_credentials", scope="prefect-cloud:workspaces"
    )
    cloud.token.scopes = ["prefect-cloud:workspaces"]
    with pytest.raises(ToolError, match="new service account token"):
        await run_deployment(cloud.ctx, **ARGS)
    assert not cloud.requests


async def test_cloud_validates_literal_inputs_without_ascii_or_length_limits(cloud):
    supplied = {
        "地域": "café ナビ 🛶\n" * 100,
        "region": "https://example.org/?a=b&c=d",
    }
    cloud.deployment["parameter_openapi_schema"]["properties"]["region"] = {
        "format": "uri",
        "maxLength": 10,
        "x-custom": True,
    }
    await run_deployment(cloud.ctx, parameters=supplied, **ARGS)
    for key, value in supplied.items():
        assert cloud.posts[0]["parameters"][key] == value


async def test_copy_requires_privacy_information_for_source_fields(cloud):
    cloud.source["parameters"]["unknown"] = PRIVATE
    with pytest.raises(ToolError, match="verified schema") as error:
        await run_deployment(cloud.ctx, copy_from_run_id=SOURCE, **ARGS)
    assert PRIVATE not in str(error.value)
    assert not cloud.posts
