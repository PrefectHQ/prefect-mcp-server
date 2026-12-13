"""Exercise the unregistered write with fake signed claims and a local transport."""

import json
import re
import time
from dataclasses import replace
from types import MethodType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import httpx
import pytest
from fastmcp import Context
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import AccessToken
from fastmcp.server.elicitation import AcceptedElicitation
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.shared.exceptions import McpError
from mcp.types import ElicitResult, ErrorData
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
DEPLOYMENT_URL = f"{BASE}/deployments/{DEPLOYMENT}"
LAUNCH_URL = f"{DEPLOYMENT_URL}/create_flow_run_if_unchanged"


def confirm(message, response_type):
    assert response_type is str
    challenge = re.search(r"RUN-[0-9a-f]{12}", message)
    assert challenge
    return AcceptedElicitation(data=challenge[0])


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
        account_name=PRIVATE,
        workspace_id=WORKSPACE,
        workspace_handle="reporting-dev",
        workspace_name=PRIVATE,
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
            "name": "Daily summary v2.1",
            "flow_id": str(FLOW),
            "version_id": str(VERSION),
            "updated": "2026-01-01T00:00:00Z",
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
        lose_response=False,
    )

    async def handle(self, req):
        fake.requests.append(req)
        if str(req.url) == DEPLOYMENT_URL and req.method == "GET":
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
        assert req.method == "POST" and str(req.url) == LAUNCH_URL
        body = json.loads(req.content)
        fake.posts.append(body)
        if fake.response is not None:
            return fake.response
        key = body["idempotency_key"]
        created = key not in fake.runs
        data = fake.runs.setdefault(
            key,
            {
                "parameters": body["parameters"],
                "idempotency_key": key,
                "id": str(uuid4()),
                "state_type": "SCHEDULED",
                "state_message": PRIVATE,
                "flow_id": str(FLOW),
                "deployment_id": str(DEPLOYMENT),
                "deployment_version_id": fake.deployment["version_id"],
            },
        )
        if fake.lose_response:
            raise httpx.ReadTimeout(PRIVATE)
        return httpx.Response(201 if created else 200, json=data)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    return fake


def assert_single_guarded_launch(requests):
    assert [(req.method, str(req.url)) for req in requests] == [
        ("GET", DEPLOYMENT_URL),
        ("GET", DEPLOYMENT_URL),
        ("POST", LAUNCH_URL),
    ]


async def test_confirm_default_parameters_and_safe_result(cloud):
    result = await run_deployment(cloud.ctx, **ARGS)
    assert_single_guarded_launch(cloud.requests)
    assert cloud.verify.await_count == cloud.grants.await_count == 2
    assert all(
        req.headers["Authorization"] == f"Bearer {PRIVATE}" for req in cloud.requests
    )
    assert len(cloud.posts) == 1
    assert set(cloud.posts[0]) == {
        "parameters",
        "idempotency_key",
        "expected_deployment",
    }
    assert cloud.posts[0]["expected_deployment"] == {
        "updated": cloud.deployment["updated"],
        "version_id": str(VERSION),
    }
    assert cloud.posts[0]["parameters"] == {"region": "east", "count": 1}
    message = cloud.ctx.elicit.await_args.args[0]
    assert f"Account {ACCOUNT}\n" in message
    assert f'Workspace "reporting-dev" ({WORKSPACE})' in message
    assert f'Deployment "Daily summary v2.1" ({DEPLOYMENT})' in message
    assert all(
        str(item) in message for item in (WORKSPACE, ACCOUNT, DEPLOYMENT, VERSION)
    )
    assert '"count": 1' in message
    assert PRIVATE not in message and PRIVATE not in str(result)
    assert result.state == {"type": "SCHEDULED", "deployment_id": str(DEPLOYMENT)}
    assert (
        str(result.ui_url)
        == f"https://app.prefect.cloud/account/{ACCOUNT}/workspace/{WORKSPACE}/runs/flow-run/{result.object_id}"
    )


async def test_confirm_account_for_matching_workspace_handles(cloud):
    target = replace(
        cloud.grants.return_value[0],
        account_handle="east-team",
        workspace_handle="prod",
    )
    other = replace(
        target, account_id=uuid4(), workspace_id=uuid4(), account_handle="west-team"
    )
    cloud.token.claims["mcp_workspace_ids"].append(str(other.workspace_id))
    cloud.grants.return_value = [other, target]
    await run_deployment(cloud.ctx, **ARGS)
    message = cloud.ctx.elicit.await_args.args[0]
    assert f'Account "east-team" ({ACCOUNT})\nWorkspace "prod" ({WORKSPACE})' in message
    assert "west-team" not in message and str(other.account_id) not in message
    assert PRIVATE not in message
    assert_single_guarded_launch(cloud.requests)


async def test_copy_overrides_and_retry(cloud):
    args: dict[str, Any] = ARGS | {
        "copy_from_run_id": SOURCE,
        "parameters": {"year": 2026},
    }
    first = await run_deployment(cloud.ctx, **args)
    second = await run_deployment(cloud.ctx, **args)
    assert first.object_id == second.object_id
    assert len(cloud.runs) == 1 and cloud.posts[0] == cloud.posts[1]
    assert set(cloud.posts[0]) == {
        "expected_deployment",
        "parameters",
        "idempotency_key",
    }
    assert cloud.posts[0]["parameters"] == {"region": "east", "count": 3, "year": 2026}
    assert str(SOURCE) in cloud.ctx.elicit.await_args.args[0]
    args["idempotency_key"] = uuid4()
    await run_deployment(cloud.ctx, **args)
    assert len(cloud.runs) == 2


async def test_native_confirmation_is_bound_to_the_active_request(cloud):
    async def answer(*, message, requestedSchema, related_request_id):
        assert related_request_id == "request-1"
        assert requestedSchema["properties"]["value"]["type"] == "string"
        assert not cloud.posts
        return ElicitResult(
            action="accept", content={"value": confirm(message, str).data}
        )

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


async def test_unversioned_guard_still_requires_timestamp_and_null_version(cloud):
    cloud.deployment["version_id"] = None
    cloud.deployment["parameters"] = {}
    await run_deployment(cloud.ctx, **ARGS)
    assert cloud.posts[0]["parameters"] == {}
    assert cloud.posts[0]["expected_deployment"] == {
        "version_id": None,
        "updated": cloud.deployment["updated"],
    }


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


async def test_nested_public_parameters_and_optional_scalar(cloud):
    schema = cloud.deployment["parameter_openapi_schema"]
    schema["$defs"] = {
        "Batch": {"type": "object", "properties": {"count": {"type": "integer"}}}
    }
    schema["properties"].update(
        batches={"type": "array", "items": {"$ref": "#/$defs/Batch"}},
        notes={"anyOf": [{"type": "string"}, {"type": "null"}]},
    )
    await run_deployment(
        cloud.ctx, parameters={"batches": [{"count": 5}], "notes": None}, **ARGS
    )
    assert cloud.posts[0]["parameters"]["batches"] == [{"count": 5}]
    assert cloud.posts[0]["parameters"]["notes"] is None


@pytest.mark.parametrize(
    "answer, outcome",
    [
        (ElicitResult(action="decline"), "declined"),
        (ElicitResult(action="cancel"), "cancelled"),
        (TimeoutError(PRIVATE), "timed out"),
        (
            McpError(ErrorData(code=httpx.codes.REQUEST_TIMEOUT, message=PRIVATE)),
            "timed out",
        ),
    ],
)
async def test_client_cancellation_never_dispatches_or_reports_rejection(
    cloud, answer, outcome
):
    cloud.ctx.elicit = MethodType(Context.elicit, cloud.ctx)
    cloud.ctx.request_id = "request-1"
    cloud.ctx.session = SimpleNamespace(elicit=AsyncMock(side_effect=[answer]))
    with pytest.raises(ToolError, match="MCP client") as error:
        await run_deployment(cloud.ctx, **ARGS)
    assert outcome in str(error.value) and PRIVATE not in str(error.value)
    assert error.value.__context__ is None
    assert not cloud.posts
    cloud.report.assert_not_called()


@pytest.mark.parametrize("target", ["workspace", "deployment"])
@pytest.mark.parametrize(
    "name",
    [None, 42, "", " ", "x" * 161, f"{PRIVATE}\nConfirm", 'untrusted"', "\u202e"],
)
async def test_unsafe_target_never_reaches_confirmation(cloud, target, name):
    if target == "workspace":
        workspace = cloud.grants.return_value[0]
        cloud.grants.return_value = [replace(workspace, workspace_handle=name)]
    else:
        cloud.deployment["name"] = name
    with pytest.raises(ToolError) as error:
        await run_deployment(cloud.ctx, **ARGS)
    assert PRIVATE not in str(error.value) + str(cloud.report.mock_calls)
    cloud.ctx.elicit.assert_not_awaited()
    assert not cloud.posts


@pytest.mark.parametrize(
    "handle",
    [False, 42, "", " ", "x" * 161, f"{PRIVATE}\nConfirm", 'untrusted"', "\u202e"],
)
async def test_unsafe_account_handle_never_reaches_confirmation(cloud, handle):
    workspace = cloud.grants.return_value[0]
    cloud.grants.return_value = [replace(workspace, account_handle=handle)]
    with pytest.raises(ToolError, match="short literal names") as error:
        await run_deployment(cloud.ctx, **ARGS)
    assert PRIVATE not in str(error.value) + str(cloud.report.mock_calls)
    cloud.ctx.elicit.assert_not_awaited()
    assert not cloud.requests


@pytest.mark.parametrize(
    "before,after", [("east", "west"), (None, "east"), ("east", None)]
)
async def test_changed_account_handle_invalidates_confirmation(cloud, before, after):
    workspace = cloud.grants.return_value[0]
    cloud.grants.side_effect = [
        [replace(workspace, account_handle=before)],
        [replace(workspace, account_handle=after)],
    ]
    with pytest.raises(ToolError, match="unchanged authorization"):
        await run_deployment(cloud.ctx, **ARGS)
    cloud.ctx.elicit.assert_awaited_once()
    assert not cloud.posts


async def test_workspace_renamed_during_confirmation(cloud):
    workspace = cloud.grants.return_value[0]
    cloud.grants.side_effect = [
        [workspace],
        [replace(workspace, workspace_handle="reporting-prod")],
    ]
    with pytest.raises(ToolError, match="unchanged authorization"):
        await run_deployment(cloud.ctx, **ARGS)
    assert not cloud.posts


async def test_preview_preserves_the_full_literal_name_at_the_limit(cloud):
    name = "reports/v2: east+west_1.0".ljust(160, "-")
    cloud.deployment["name"] = name
    await run_deployment(cloud.ctx, **ARGS)
    assert f'Deployment "{name}" ({DEPLOYMENT})' in cloud.ctx.elicit.await_args.args[0]
    assert len(cloud.posts) == 1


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


@pytest.mark.parametrize("answer", [True, "yes", "RUN-000000000000", None])
async def test_explicit_client_confirmation_required(cloud, answer):
    cloud.ctx.elicit.side_effect = None
    cloud.ctx.elicit.return_value = AcceptedElicitation(data=answer)
    with pytest.raises(ToolError):
        await run_deployment(cloud.ctx, **ARGS)
    assert not cloud.posts


async def test_cannot_replay_confirmation(cloud):
    await run_deployment(cloud.ctx, **ARGS)
    cloud.ctx.elicit.side_effect = None
    cloud.ctx.elicit.return_value = confirm(*cloud.ctx.elicit.await_args.args)
    with pytest.raises(ToolError, match="confirmation"):
        await run_deployment(cloud.ctx, **ARGS)
    assert len(cloud.posts) == 1


async def test_grant_revoked_while_waiting(cloud):
    cloud.grants.side_effect = [cloud.grants.return_value, []]
    with pytest.raises(ToolError, match="current OAuth grant"):
        await run_deployment(cloud.ctx, **ARGS)
    assert not cloud.posts


@pytest.mark.parametrize("field", ["name", "parameters"])
async def test_changed_deployment_cancels_confirmation(cloud, field):
    def change(message, response_type):
        if field == "name":
            cloud.deployment["name"] = "Different deployment"
        else:
            cloud.deployment["parameters"]["count"] = 99
        return confirm(message, response_type)

    cloud.ctx.elicit.side_effect = change
    with pytest.raises(ToolError, match="changed"):
        await run_deployment(cloud.ctx, **ARGS)
    assert not cloud.posts


@pytest.mark.parametrize(
    "updated", ["2026-01-01\n00:00:00Z", "2026-01-01T00:00:00", None]
)
async def test_invalid_revision_cannot_reach_confirmation(cloud, updated):
    cloud.deployment["updated"] = updated
    with pytest.raises(ToolError):
        await run_deployment(cloud.ctx, **ARGS)
    cloud.ctx.elicit.assert_not_awaited()
    assert not cloud.posts


async def test_custom_parameters_and_retry_after_a_version_change(cloud):
    await run_deployment(cloud.ctx, parameters={"count": 7}, **ARGS)
    assert cloud.posts[0]["parameters"] == {"count": 7, "region": "east"}
    cloud.deployment["version_id"] = str(uuid4())
    with pytest.raises(ToolError, match="could not be verified"):
        await run_deployment(cloud.ctx, parameters={"count": 7}, **ARGS)
    assert len(cloud.runs) == 1
    assert cloud.posts[0]["idempotency_key"] == cloud.posts[1]["idempotency_key"]
    assert (
        cloud.posts[1]["expected_deployment"]["version_id"]
        == cloud.deployment["version_id"]
    )


async def test_reconfirm_after_account_rename_keeps_the_same_operation(cloud):
    workspace = cloud.grants.return_value[0]
    cloud.grants.return_value = [replace(workspace, account_handle="east")]
    first = await run_deployment(cloud.ctx, **ARGS)
    cloud.grants.return_value = [replace(workspace, account_handle="east-team")]
    second = await run_deployment(cloud.ctx, **ARGS)
    original, updated = cloud.ctx.elicit.await_args_list
    assert f'Account "east" ({ACCOUNT})' in original.args[0]
    assert f'Account "east-team" ({ACCOUNT})' in updated.args[0]
    assert cloud.posts[0]["idempotency_key"] == cloud.posts[1]["idempotency_key"]
    assert first.object_id == second.object_id


async def test_reconnect_reconfirms_the_operation_without_starting_a_second_run(cloud):
    first = await run_deployment(cloud.ctx, **ARGS)
    cloud.token.claims["session_id"] = str(uuid4())
    cloud.token.claims["mcp_grant_id"] = str(uuid4())

    retried = await run_deployment(cloud.ctx, **ARGS)
    assert cloud.verify.await_count == cloud.grants.await_count == 4
    assert cloud.ctx.elicit.await_count == 2
    assert cloud.posts[0]["idempotency_key"] == cloud.posts[1]["idempotency_key"]
    assert retried.object_id == first.object_id
    assert len(cloud.runs) == 1


async def test_lost_response_requires_new_confirmation_and_reuses_saved_run(cloud):
    cloud.lose_response = True
    with pytest.raises(ToolError, match="could not be verified") as error:
        await run_deployment(cloud.ctx, **ARGS)
    assert_single_guarded_launch(cloud.requests)
    assert error.value.__context__ is None
    assert PRIVATE not in str(error.value) + str(cloud.report.mock_calls)
    cloud.report.assert_called_once()
    saved = next(iter(cloud.runs.values()))

    cloud.lose_response = False
    cloud.token.claims["session_id"] = str(uuid4())
    cloud.token.claims["mcp_grant_id"] = str(uuid4())
    replay = await run_deployment(cloud.ctx, **ARGS)
    assert cloud.ctx.elicit.await_count == len(cloud.posts) == 2
    assert len(cloud.runs) == 1 and cloud.posts[0] == cloud.posts[1]
    assert str(replay.object_id) == saved["id"]


async def test_reconnect_during_confirmation_still_requires_a_new_confirmation(cloud):
    def reconnect(message, response_type):
        cloud.token.claims["mcp_grant_id"] = str(uuid4())
        return confirm(message, response_type)

    cloud.ctx.elicit.side_effect = reconnect
    with pytest.raises(ToolError, match="unchanged authorization"):
        await run_deployment(cloud.ctx, **ARGS)
    assert not cloud.posts


async def test_different_actor_does_not_reuse_the_same_key(cloud):
    await run_deployment(cloud.ctx, **ARGS)
    cloud.token.claims["actor_id"] = str(uuid4())
    await run_deployment(cloud.ctx, **ARGS)
    assert cloud.posts[0]["idempotency_key"] != cloud.posts[1]["idempotency_key"]


async def test_confirm_with_normalized_json_numbers(cloud):
    inputs = {"count": 1e18}
    await run_deployment(cloud.ctx, parameters=inputs, **ARGS)
    run = next(iter(cloud.runs.values()))
    run["parameters"]["count"] = 10**18
    await run_deployment(cloud.ctx, parameters=inputs, **ARGS)
    run["parameters"]["count"] += 1
    with pytest.raises(ToolError, match="could not be verified"):
        await run_deployment(cloud.ctx, parameters=inputs, **ARGS)


@pytest.mark.parametrize("count", [1e20, -(10**20), 2**64])
async def test_unrepresentable_numbers_never_prompt_or_launch(cloud, count):
    with pytest.raises(ToolError):
        await run_deployment(cloud.ctx, parameters={"count": count}, **ARGS)
    cloud.ctx.elicit.assert_not_awaited()
    assert not cloud.posts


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
        {"oneOf": [{"$ref": "#/$defs/Restricted"}]},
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
        (404, "support for"),
        (405, "support for"),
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
    assert_single_guarded_launch(cloud.requests)
    assert len(cloud.posts) == 1 and "expected_deployment" in cloud.posts[0]
    assert error.value.__context__ is None
    cloud.report.assert_called_once()


@pytest.mark.parametrize("status", [202, 203, 206, 307, 308])
async def test_unexpected_status_cannot_verify_even_a_matching_run(cloud, status):
    await run_deployment(cloud.ctx, **ARGS)
    run = next(iter(cloud.runs.values()))
    cloud.response = httpx.Response(
        status, json=run, headers={"Location": f"{DEPLOYMENT_URL}/create_flow_run"}
    )
    cloud.requests.clear()
    with pytest.raises(ToolError, match="could not be verified"):
        await run_deployment(cloud.ctx, **ARGS)
    assert_single_guarded_launch(cloud.requests)


@pytest.mark.parametrize("status", [200, 201])
@pytest.mark.parametrize(
    "field",
    [
        "id",
        "deployment_id",
        "deployment_version_id",
        "flow_id",
        "idempotency_key",
        "parameters",
        "state_type",
    ],
)
async def test_incomplete_result_is_never_successful(cloud, field, status):
    # Null version and empty inputs must still be explicitly present.
    cloud.deployment["version_id"] = None
    cloud.deployment["parameters"] = {}
    await run_deployment(cloud.ctx, **ARGS)
    run = next(iter(cloud.runs.values())).copy()
    del run[field]
    cloud.response = httpx.Response(status, json=run)
    cloud.requests.clear()
    with pytest.raises(ToolError, match="could not be verified") as error:
        await run_deployment(cloud.ctx, **ARGS)
    assert_single_guarded_launch(cloud.requests)
    assert error.value.__context__ is None
    assert PRIVATE not in str(error.value) + str(cloud.report.mock_calls)


@pytest.mark.parametrize(
    "field,value",
    [
        ("id", str(UUID(int=0))),
        ("deployment_id", str(uuid4())),
        ("flow_id", str(uuid4())),
        ("idempotency_key", PRIVATE),
        ("state_type", PRIVATE),
        ("parameters", {"count": 1}),
    ],
)
async def test_invalid_or_mismatched_saved_run_is_unverified(cloud, field, value):
    await run_deployment(cloud.ctx, **ARGS)
    next(iter(cloud.runs.values()))[field] = value
    with pytest.raises(ToolError, match="could not be verified") as error:
        await run_deployment(cloud.ctx, **ARGS)
    assert PRIVATE not in str(error.value) + str(cloud.report.mock_calls)
    assert error.value.__context__ is None
