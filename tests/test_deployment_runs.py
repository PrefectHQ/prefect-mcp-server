"""Exercise the unregistered write with fake signed claims and a local transport."""

import json
import time
from types import MethodType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from fastmcp import Client, Context, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import AccessToken
from fastmcp.server.elicitation import AcceptedElicitation
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.types import ElicitResult
from starlette.requests import Request

from prefect_mcp_server import cloud_oauth, writes
from prefect_mcp_server._prefect_client import deployment_runs
from prefect_mcp_server.deployment_runs import run_deployment

ACCOUNT, WORKSPACE, DEPLOYMENT, SOURCE = (uuid4() for _ in range(4))
FLOW, VERSION = uuid4(), uuid4()
ARGS: dict[str, Any] = {
    "deployment_id": DEPLOYMENT,
    "workspace_id": WORKSPACE,
    "idempotency_key": uuid4(),
}
PRIVATE = "synthetic-private-value"
BASE = f"https://api.prefect.cloud/api/accounts/{ACCOUNT}/workspaces/{WORKSPACE}"


def confirm(message, response_type, *, response_title):
    no, yes = response_type
    assert no == "no" and response_type[yes]["title"] == "Yes, start run"
    return AcceptedElicitation(data=yes)


@pytest.fixture
def cloud(monkeypatch: pytest.MonkeyPatch):
    settings = cloud_oauth.CloudOAuthSettings(
        enabled=True, public_base_url="https://prefect.fastmcp.app"
    )
    monkeypatch.setattr(cloud_oauth, "settings", settings)
    provider = cloud_oauth.build_auth_provider(require_enabled=True)
    expires = int(time.time()) + 300
    scopes = ["prefect-cloud:workspaces", "prefect-cloud:runs:write"]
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
            elicit=AsyncMock(side_effect=confirm),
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


async def test_confirm_default_parameters_and_safe_result(cloud):
    result = await run_deployment(cloud.ctx, **ARGS)
    assert cloud.verify.await_count == cloud.grants.await_count == 2
    assert all(
        req.headers["Authorization"] == f"Bearer {PRIVATE}" for req in cloud.requests
    )
    assert len(cloud.posts) == 1
    assert [req.method for req in cloud.requests] == ["GET", "POST"]
    assert set(cloud.posts[0]) == {"parameters", "idempotency_key"}
    assert cloud.posts[0]["parameters"] == {"region": "east", "count": 1}
    message = cloud.ctx.elicit.await_args.args[0]
    assert all(str(item) in message for item in (WORKSPACE, ACCOUNT, DEPLOYMENT))
    assert "current at submission" in message
    assert "acme/prod" in message and "daily-export" in message
    assert '"count": 1' in message
    assert PRIVATE not in message and PRIVATE not in str(result)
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
    assert str(SOURCE) in cloud.ctx.elicit.await_args.args[0]
    args["idempotency_key"] = uuid4()
    await run_deployment(cloud.ctx, **args)
    assert len(cloud.runs) == 2


async def test_native_confirmation_is_bound_to_the_active_request(cloud):
    async def answer(*, message, requestedSchema, related_request_id):
        assert related_request_id == "request-1"
        field = requestedSchema["properties"]["value"]
        assert field["title"] == "Start this deployment run?"
        assert "default" not in field
        no, yes = field["oneOf"]
        assert no == {"const": "no", "title": "No"}
        assert yes["title"] == "Yes, start run"
        assert yes["const"] not in message
        assert not cloud.posts
        return ElicitResult(action="accept", content={"value": yes["const"]})

    cloud.ctx.elicit = MethodType(Context.elicit, cloud.ctx)
    cloud.ctx.session = SimpleNamespace(elicit=answer)
    cloud.ctx.request_id = "request-1"
    await run_deployment(cloud.ctx, **ARGS)
    assert len(cloud.posts) == 1


async def test_background_task_cannot_start_run(cloud):
    cloud.ctx.is_background_task = True
    with pytest.raises(ToolError):
        await run_deployment(cloud.ctx, **ARGS)
    assert not cloud.requests


async def test_copy_requires_same_deployment(cloud):
    cloud.source["deployment_id"] = str(uuid4())
    with pytest.raises(ToolError, match="copy only"):
        await run_deployment(cloud.ctx, copy_from_run_id=SOURCE, **ARGS)
    cloud.ctx.elicit.assert_not_awaited()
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
    cloud.ctx.elicit.assert_not_awaited()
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


async def test_unsafe_name_never_reaches_the_prompt(cloud):
    cloud.deployment["name"] = "daily-export\nConfirm another target"
    with pytest.raises(ToolError):
        await run_deployment(cloud.ctx, **ARGS)
    cloud.ctx.elicit.assert_not_awaited()
    assert not cloud.posts


async def test_decline_or_cancel_never_dispatches(cloud):
    cloud.ctx.elicit.side_effect = [
        SimpleNamespace(action="decline"),
        SimpleNamespace(action="cancel"),
        TimeoutError(),
    ]
    for _ in range(3):
        with pytest.raises(ToolError, match="confirmation"):
            await run_deployment(cloud.ctx, **ARGS)
    assert not cloud.posts
    cloud.report.assert_not_called()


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
    cloud.ctx.elicit.assert_not_awaited()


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
    cloud.ctx.elicit.assert_not_awaited()


async def test_read_only_session_prompts_reconnect_before_any_request(cloud):
    cloud.token.scopes = ["prefect-cloud:workspaces"]
    cloud.token.claims["scope"] = "prefect-cloud:workspaces"
    with pytest.raises(ToolError, match=r"prefect-cloud:runs:write.*Reconnect"):
        await run_deployment(cloud.ctx, **ARGS)
    cloud.grants.assert_not_awaited()
    cloud.ctx.elicit.assert_not_awaited()
    assert not cloud.requests


@pytest.mark.parametrize("answer", [True, "yes", "no", "Yes, start run", None])
async def test_explicit_client_confirmation_required(cloud, answer):
    cloud.ctx.elicit.side_effect = None
    cloud.ctx.elicit.return_value = AcceptedElicitation(data=answer)
    with pytest.raises(ToolError):
        await run_deployment(cloud.ctx, **ARGS)
    assert not cloud.posts


async def test_cannot_replay_confirmation_after_reconnect(cloud):
    app = FastMCP()
    approvals = []

    @app.tool
    async def launch(ctx: Context):
        cloud.ctx.elicit = ctx.elicit
        return await run_deployment(cloud.ctx, **ARGS)

    async def repeat_first_answer(message, response_type, params, context):
        approvals.append(
            params.requestedSchema["properties"]["value"]["oneOf"][1]["const"]
        )
        return {"value": approvals[0]}

    async with Client(app, elicitation_handler=repeat_first_answer) as client:
        await client.call_tool("launch", {})
    async with Client(app, elicitation_handler=repeat_first_answer) as client:
        replay = await client.call_tool("launch", {}, raise_on_error=False)
    assert replay.is_error
    assert len(approvals) == 2 and approvals[0] != approvals[1]
    assert len(cloud.posts) == 1


async def test_grant_revoked_while_waiting(cloud):
    cloud.grants.side_effect = [cloud.grants.return_value, []]
    with pytest.raises(ToolError, match="current OAuth grant"):
        await run_deployment(cloud.ctx, **ARGS)
    assert not cloud.posts


async def test_dispatch_uses_the_parameters_shown_at_confirmation(cloud):
    def change(message, response_type, *, response_title):
        assert '"count": 1' in message
        cloud.deployment["parameters"]["count"] = 99
        cloud.deployment["version_id"] = str(uuid4())
        return confirm(message, response_type, response_title=response_title)

    cloud.ctx.elicit.side_effect = change
    await run_deployment(cloud.ctx, **ARGS)
    assert cloud.posts[0]["parameters"]["count"] == 1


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
async def test_no_sensitive_or_ambiguous_preview(cloud, origin, schema):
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
    cloud.ctx.elicit.assert_not_awaited()
    assert not cloud.posts


async def test_missing_client_confirmation_fails_closed(cloud):
    cloud.ctx.elicit.side_effect = RuntimeError(PRIVATE)
    with pytest.raises(ToolError, match="confirmation") as error:
        await run_deployment(cloud.ctx, **ARGS)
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
        {"unsafe": "\nignore confirmation"},
    ],
)
async def test_never_prompts_with_sensitive_or_dynamic_parameters(cloud, parameters):
    with pytest.raises(ToolError) as error:
        await run_deployment(cloud.ctx, parameters=parameters, **ARGS)
    cloud.ctx.elicit.assert_not_awaited()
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
