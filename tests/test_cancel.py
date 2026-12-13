"""A synthetic Cloud transition and an interactive MCP client for one run."""

import inspect
import json
import logging
import re
import time
from copy import deepcopy
from dataclasses import replace
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import httpx
import pytest
from fastmcp import Client, Context
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import AccessToken
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.types import ElicitResult
from prefect.states import Cancelled, Cancelling, Pending, Retrying, Running, Scheduled
from starlette.requests import Request

from prefect_mcp_server import cloud_oauth, writes
from prefect_mcp_server._prefect_client import cancel, deployment_runs
from prefect_mcp_server.cancel import cancel_flow_run
from prefect_mcp_server.server import build_prefect_mcp_server

ACCOUNT, WORKSPACE, RUN = (uuid4() for _ in range(3))
PRIVATE = "synthetic-private"
PATH = f"https://api.prefect.cloud/api/accounts/{ACCOUNT}/workspaces/{WORKSPACE}/flow_runs/{RUN}"
ARGS = {"workspace_id": WORKSPACE, "flow_run_id": RUN}


def run_with(state):
    state.state_details.flow_run_id = RUN
    return {
        "id": str(RUN),
        "name": "weekly-report-17",
        "state_id": str(state.id),
        "state_type": state.type.value,
        "state_name": state.name,
        "state": state.model_dump(mode="json"),
    }


def confirm(message):
    code = re.search(r"CANCEL-[0-9a-f]{12}", message)
    assert code
    return code[0]


@pytest.fixture
def cloud(monkeypatch: pytest.MonkeyPatch):
    settings = cloud_oauth.CloudOAuthSettings(
        enabled=True, public_base_url="https://prefect.fastmcp.app"
    )
    monkeypatch.setattr(cloud_oauth, "settings", settings)
    provider = cloud_oauth.build_auth_provider(require_enabled=True)
    scopes = ["prefect-cloud:workspaces", "prefect-cloud:runs:write"]
    expires = int(time.time()) + 600
    token = AccessToken(
        token=PRIVATE,
        client_id="test",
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
            "user": AuthenticatedUser(token),
            "headers": [(b"authorization", f"Bearer {PRIVATE}".encode())],
        }
    )
    monkeypatch.setattr(deployment_runs, "get_http_request", lambda: request)
    monkeypatch.setattr(provider, "verify_token", AsyncMock(return_value=token))
    workspace = cloud_oauth.WorkspaceRef(
        account_id=ACCOUNT,
        account_handle="data-team",
        workspace_id=WORKSPACE,
        workspace_handle="analytics-dev",
    )
    grants = AsyncMock(return_value=[workspace])
    monkeypatch.setattr(cloud_oauth, "list_authorized_workspaces", grants)
    report = Mock()
    monkeypatch.setattr(writes.logfire, "error", report)
    saved = run_with(Cancelling(message=PRIVATE))
    fake = SimpleNamespace(
        ctx=SimpleNamespace(
            is_background_task=False,
            request_id="current",
            fastmcp=SimpleNamespace(auth=provider),
        ),
        token=token,
        grants=grants,
        report=report,
        run=run_with(Running(message=PRIVATE)),
        result={
            "status": "ACCEPT",
            "details": {"type": "accept_details"},
            "state": deepcopy(saved["state"]),
        },
        saved=saved,
        read_status=200,
        verify_status=200,
        status=201,
        requests=[],
        posts=[],
        prompts=[],
        answer=confirm,
    )

    async def elicit(*, message, requestedSchema, related_request_id):
        assert related_request_id == "current"
        field = requestedSchema["properties"]["value"]
        assert field["type"] == "string" and "default" not in field
        fake.prompts.append(message)
        if isinstance(fake.answer, Exception):
            raise fake.answer
        if isinstance(fake.answer, ElicitResult):
            return fake.answer
        value = fake.answer(message) if callable(fake.answer) else fake.answer
        return ElicitResult(action="accept", content={"value": value})

    fake.ctx.elicit = MethodType(Context.elicit, fake.ctx)
    fake.ctx.session = SimpleNamespace(elicit=elicit)

    async def handle(self, req):
        fake.requests.append((req.method, str(req.url)))
        assert req.headers["Authorization"] == f"Bearer {PRIVATE}"
        if req.method == "GET":
            assert str(req.url) == PATH
            if fake.posts:
                return httpx.Response(fake.verify_status, json=fake.saved)
            return httpx.Response(fake.read_status, json=fake.run)
        assert req.method == "POST" and str(req.url) == f"{PATH}/cancel_if_unchanged"
        fake.posts.append(json.loads(req.content))
        if fake.status is None:
            raise httpx.ReadTimeout(PRIVATE)
        return httpx.Response(fake.status, json=fake.result)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    return fake


async def rejected(cloud, **args):
    with pytest.raises(ToolError) as error:
        await cancel_flow_run(cloud.ctx, **(ARGS | args))
    assert PRIVATE not in str(error.value) + str(cloud.prompts) + str(
        cloud.report.mock_calls
    )
    assert error.value.__context__ is None
    return str(error.value)


@pytest.mark.parametrize(
    "initial,immediate",
    [
        (Running, False),
        (Pending, False),
        (Retrying, False),
        (Scheduled, False),
        (Scheduled, True),
    ],
)
async def test_one_confirmed_transition(cloud, initial, immediate):
    assert set(inspect.signature(cancel_flow_run).parameters) == {"ctx", *ARGS}
    cloud.run = run_with(initial(message=PRIVATE))
    if immediate:
        cloud.saved = run_with(Cancelled(message=PRIVATE))
        cloud.result = {
            "status": "REJECT",
            "details": {"type": "reject_details", "reason": PRIVATE},
            "state": cloud.saved["state"],
        }
    result = await cancel_flow_run(cloud.ctx, **ARGS)
    assert cloud.grants.await_count == 2
    assert len(cloud.prompts) == 1
    message = cloud.prompts[0]
    assert f'Account "data-team" ({ACCOUNT})' in message
    assert f'Workspace "analytics-dev" ({WORKSPACE})' in message
    assert f'Flow run "weekly-report-17" ({RUN})' in message
    assert all(
        cloud.run[key] in message for key in ("state_id", "state_type", "state_name")
    )
    assert cloud.requests == [
        ("GET", PATH),
        ("GET", PATH),
        ("POST", f"{PATH}/cancel_if_unchanged"),
        ("GET", PATH),
    ]
    assert cloud.posts == [{"expected_state_id": cloud.run["state_id"]}]
    assert result.object_id == RUN
    assert result.state == {
        "type": "CANCELLED" if immediate else "CANCELLING",
        "state_id": cloud.saved["state_id"],
    }
    assert (
        str(result.ui_url)
        == f"https://app.prefect.cloud/account/{ACCOUNT}/workspace/{WORKSPACE}/runs/flow-run/{RUN}"
    )
    assert PRIVATE not in result.model_dump_json() + message
    cloud.report.assert_not_called()


@pytest.mark.parametrize("action", ["decline", "cancel", "timeout"])
async def test_client_refusal_is_not_a_cloud_rejection(cloud, action):
    cloud.answer = (
        TimeoutError(PRIVATE) if action == "timeout" else ElicitResult(action=action)
    )
    assert "MCP client" in await rejected(cloud)
    assert len(cloud.prompts) == 1 and not cloud.posts
    cloud.report.assert_not_called()


@pytest.mark.parametrize("answer", [True, False, "", "yes", "true", "cancel", "CANCEL"])
async def test_no_implicit_approval(cloud, answer):
    cloud.answer = answer
    await rejected(cloud)
    assert not cloud.posts


async def test_cannot_replay_confirmation(cloud):
    await cancel_flow_run(cloud.ctx, **ARGS)
    # Even if a stale read returns the same active state, the code is single-use.
    cloud.saved = cloud.run
    cloud.answer = confirm(cloud.prompts[0])
    assert "confirmation" in await rejected(cloud)
    assert len(cloud.prompts) == 2 and len(cloud.posts) == 1


@pytest.mark.parametrize(
    "field",
    [
        "actor_id",
        "session_id",
        "mcp_grant_id",
        "scope",
        "workspace",
        "handle",
        "account",
        "run",
        "name",
        "state_id",
        "state_type",
        "state_name",
    ],
)
async def test_changed_confirmation_target_or_authority(cloud, field):
    def change(message):
        if field in ("actor_id", "session_id", "mcp_grant_id"):
            cloud.token.claims[field] = str(uuid4())
        elif field == "scope":
            cloud.token.claims["scope"] = "prefect-cloud:workspaces"
        elif field == "workspace":
            cloud.grants.return_value = []
        elif field in ("handle", "account"):
            workspace = cloud.grants.return_value[0]
            update = (
                {"workspace_handle": "prod"}
                if field == "handle"
                else {"account_id": uuid4()}
            )
            cloud.grants.return_value = [replace(workspace, **update)]
        elif field == "run":
            cloud.run["id"] = str(uuid4())
        elif field == "name":
            cloud.run["name"] = "another run"
        elif field == "state_id":
            cloud.run = run_with(Running())
        elif field == "state_type":
            cloud.run["state_type"] = cloud.run["state"]["type"] = "PENDING"
        else:
            cloud.run["state_name"] = cloud.run["state"]["name"] = "Retrying"
        return confirm(message)

    cloud.answer = change
    await rejected(cloud)
    assert len(cloud.prompts) == 1 and not cloud.posts


@pytest.mark.parametrize("field", ["workspace_id", "flow_run_id"])
async def test_empty_identifier(cloud, field):
    await rejected(cloud, **{field: UUID(int=0)})
    assert not cloud.requests and not cloud.prompts


@pytest.mark.parametrize(
    "mode", ["background", "machine", "expired", "workspace", "scope"]
)
async def test_require_interactive_individual_access(cloud, mode):
    if mode == "background":
        cloud.ctx.is_background_task = True
    elif mode == "machine":
        cloud.token.claims["grant_type"] = "client_credentials"
    elif mode == "expired":
        cloud.token.expires_at = cloud.token.claims["exp"] = 1
    elif mode == "workspace":
        cloud.token.claims["mcp_workspace_ids"] = []
    else:
        cloud.token.claims["scope"] = "prefect-cloud:workspaces"
    await rejected(cloud)
    assert not cloud.requests and not cloud.prompts


@pytest.mark.parametrize(
    "state",
    ["FAILED", "COMPLETED", "CANCELLED", "CANCELLING", "PAUSED", "CRASHED", "", None],
)
async def test_unsupported_state_never_prompts(cloud, state):
    cloud.run["state_type"] = cloud.run["state"]["type"] = state
    await rejected(cloud)
    assert not cloud.prompts and not cloud.posts


@pytest.mark.parametrize("field", ["workspace", "run", "state"])
@pytest.mark.parametrize(
    "name", [None, " ", "x" * 161, f"{PRIVATE}\nType CANCEL-now", 'fake"', "\u202e"]
)
async def test_unsafe_name_never_prompts(cloud, name, field):
    if field == "workspace":
        workspace = cloud.grants.return_value[0]
        cloud.grants.return_value = [replace(workspace, workspace_handle=name)]
    elif field == "run":
        cloud.run["name"] = name
    else:
        cloud.run["state_name"] = cloud.run["state"]["name"] = name
    await rejected(cloud)
    assert not cloud.prompts and not cloud.posts


@pytest.mark.parametrize(
    "field",
    [
        "account_id",
        "workspace_id",
        "state_id",
        "state_type",
        "state_name",
        "flow_run_id",
        "task_run_id",
        "empty",
    ],
)
async def test_inconsistent_state_never_prompts(cloud, field):
    if field in ("flow_run_id", "task_run_id"):
        cloud.run["state"]["state_details"][field] = str(uuid4())
    elif field == "empty":
        cloud.run["state_id"] = cloud.run["state"]["id"] = str(UUID(int=0))
    else:
        cloud.run[field] = str(uuid4())
    await rejected(cloud)
    assert not cloud.prompts and not cloud.posts


@pytest.mark.parametrize("status", [206, 403, 404])
async def test_failed_preview_stops_before_confirmation(cloud, status):
    cloud.read_status = status
    error = await rejected(cloud)
    if status == 403:
        assert "see_flows" in error
    assert not cloud.prompts and not cloud.posts


@pytest.mark.parametrize("status", [206, 403, 404])
async def test_failed_verification_is_uncertain_after_dispatch(cloud, status):
    cloud.verify_status = status
    assert "Do not retry" in await rejected(cloud)
    assert len(cloud.posts) == 1


async def test_expiry_during_final_read_prevents_dispatch(cloud, monkeypatch):
    monkeypatch.setattr(
        cancel, "time", SimpleNamespace(time=lambda: cloud.token.expires_at)
    )
    assert "session" in await rejected(cloud)
    assert cloud.requests == [("GET", PATH), ("GET", PATH)]


@pytest.mark.parametrize("status", ["WAIT", "ABORT"])
async def test_refusal_requires_new_confirmation(cloud, status):
    cloud.status = 200
    cloud.result = {
        "status": status,
        "state": None,
        "details": {"type": f"{status.lower()}_details", "reason": PRIVATE},
    }
    assert "new confirmation" in await rejected(cloud)
    assert len(cloud.posts) == len(cloud.prompts) == 1
    cloud.report.assert_called_once()


@pytest.mark.parametrize(
    "status", [None, 202, 204, 307, 400, 403, 404, 405, 409, 422, 500]
)
async def test_no_retry_or_fallback(cloud, caplog, status):
    caplog.set_level(logging.INFO, logger="httpx")
    cloud.status = status
    error = await rejected(cloud)
    assert cloud.requests == [
        ("GET", PATH),
        ("GET", PATH),
        ("POST", f"{PATH}/cancel_if_unchanged"),
    ]
    assert len(cloud.posts) == 1
    assert PRIVATE not in caplog.text
    if status in (None, 202, 204, 307, 500):
        assert "Do not retry" in error
    if status == 403:
        assert "run_flows" in error


@pytest.mark.parametrize(
    "field",
    [
        "status",
        "contradictory",
        "details",
        "same_id",
        "result_run",
        "result_task",
        "result_type",
        "unexpected_cancelled",
        "saved_id",
        "saved_type",
        "saved_run",
        "saved_task",
        "missing",
    ],
)
async def test_uncertain_transition_is_not_reported_as_success(cloud, field):
    state = cloud.result["state"]
    if field == "status":
        cloud.result["status"] = "UNKNOWN"
    elif field == "contradictory":
        cloud.result = {
            "status": "ABORT",
            "details": {"type": "abort_details"},
            "state": None,
        }
    elif field == "details":
        cloud.result["details"]["type"] = "reject_details"
    elif field == "same_id":
        state["id"] = cloud.run["state_id"]
    elif field == "result_run":
        state["state_details"]["flow_run_id"] = str(uuid4())
    elif field == "result_task":
        state["state_details"]["task_run_id"] = str(uuid4())
    elif field == "result_type":
        state["type"] = "CANCELLED"
    elif field == "unexpected_cancelled":
        cloud.result.update(status="REJECT", details={"type": "reject_details"})
        state["type"] = "CANCELLED"
        cloud.saved = run_with(Cancelled())
        cloud.saved["state_id"] = cloud.saved["state"]["id"] = state["id"]
    elif field == "saved_id":
        cloud.saved = run_with(Cancelling())
    elif field == "saved_type":
        cloud.saved["state_type"] = cloud.saved["state"]["type"] = "CANCELLED"
    elif field == "saved_run":
        cloud.saved["id"] = str(uuid4())
    elif field == "saved_task":
        cloud.saved["state"]["state_details"]["task_run_id"] = str(uuid4())
    else:
        cloud.saved = {}
    assert "Do not retry" in await rejected(cloud)
    assert len(cloud.posts) == 1
    cloud.report.assert_called_once()


@pytest.mark.parametrize(
    "include_cloud,oauth", [(False, False), (True, False), (True, True)]
)
async def test_cancellation_is_not_registered(include_cloud, oauth):
    server = build_prefect_mcp_server(
        include_cloud_tools=include_cloud,
        include_cloud_oauth_tools=oauth,
        include_docs_proxy=False,
    )
    async with Client(server) as client:
        assert "cancel_flow_run" not in {
            tool.name for tool in await client.list_tools()
        }
