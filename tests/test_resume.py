"""Synthetic Cloud responses and native MCP elicitation for a single pause."""

import hashlib
import inspect
import json
import logging
import re
import time
from dataclasses import replace
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from fastmcp import Client, Context, FastMCP
from fastmcp.client.elicitation import ElicitResult as ClientElicitResult
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import AccessToken
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.shared.exceptions import McpError
from mcp.types import INVALID_REQUEST, METHOD_NOT_FOUND, ElicitResult, ErrorData
from prefect.input import RunInput, keyset_from_paused_state
from prefect.input.run_input import run_input_subclass_from_type
from prefect.states import Paused
from starlette.requests import Request

from prefect_mcp_server import cloud_oauth, writes
from prefect_mcp_server._prefect_client import deployment_runs
from prefect_mcp_server.resume import resume_flow_run

ACCOUNT, WORKSPACE, RUN, RESUMED = (uuid4() for _ in range(4))
PRIVATE = "synthetic-private"
BASE = f"https://api.prefect.cloud/api/accounts/{ACCOUNT}/workspaces/{WORKSPACE}"
PATH = f"{BASE}/flow_runs/{RUN}"
ARGS = {"workspace_id": WORKSPACE, "flow_run_id": RUN}
WIRE_ARGS = {key: str(value) for key, value in ARGS.items()}


class Approval(RunInput):
    approved: bool


def confirm(message):
    code = re.search(r"RESUME-[0-9a-f]{12}", message)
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
        workspace_handle="reporting-dev",
        workspace_name=PRIVATE,
    )
    grants = AsyncMock(return_value=[workspace])
    monkeypatch.setattr(cloud_oauth, "list_authorized_workspaces", grants)
    report = Mock()
    monkeypatch.setattr(writes.logfire, "error", report)

    paused = Paused(pause_key=PRIVATE, message=PRIVATE)
    paused.state_details.flow_run_id = RUN
    paused.state_details.run_input_keyset = dict(keyset_from_paused_state(paused))
    state = paused.model_dump(mode="json")
    resumed = {
        "type": "RUNNING",
        "id": str(RESUMED),
        "state_details": {"flow_run_id": str(RUN)},
        "message": PRIVATE,
    }
    fake = SimpleNamespace(
        ctx=SimpleNamespace(
            is_background_task=False,
            request_id="current",
            fastmcp=SimpleNamespace(auth=provider),
        ),
        token=token,
        grants=grants,
        report=report,
        run={
            "id": str(RUN),
            "name": "weekly-report-17",
            "state_type": "PAUSED",
            "state_id": state["id"],
            "state": state,
        },
        details=state["state_details"],
        raw=json.dumps(
            Approval.model_json_schema() | {"title": PRIVATE}, indent=2
        ).encode(),
        result={
            "status": "ACCEPT",
            "details": {"type": "accept_details"},
            "state": resumed,
        },
        persisted=resumed,
        current=None,
        schema_status=200,
        status=201,
        requests=[],
        posts=[],
        prompts=[],
        answers=["false", confirm],
    )

    async def elicit(*, message, requestedSchema, related_request_id):
        assert related_request_id == "current"
        field = requestedSchema["properties"]["value"]
        assert field["type"] == "string" and "default" not in field
        fake.prompts.append(message)
        answer = fake.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, ElicitResult):
            return answer
        value = answer(message) if callable(answer) else answer
        return ElicitResult(action="accept", content={"value": value})

    fake.ctx.elicit = MethodType(Context.elicit, fake.ctx)
    fake.ctx.session = SimpleNamespace(elicit=elicit)

    async def handle(self, req):
        fake.requests.append((req.method, str(req.url)))
        assert req.headers["Authorization"] == f"Bearer {PRIVATE}"
        if req.method == "GET":
            if str(req.url) == PATH:
                if fake.posts and fake.current is not None:
                    return httpx.Response(200, json=fake.current)
                return httpx.Response(200, json=fake.run)
            if str(req.url) == f"{PATH}/input/paused-{PRIVATE}-schema":
                return httpx.Response(fake.schema_status, content=fake.raw)
            assert str(req.url) == f"{BASE}/flow_run_states/{RESUMED}"
            return httpx.Response(200, json=fake.persisted)
        assert req.method == "POST" and str(req.url) == f"{PATH}/resume_if_unchanged"
        fake.posts.append(json.loads(req.content))
        if not fake.status:
            raise httpx.ReadTimeout(PRIVATE)
        # A fast flow can finish before the client verifies the transition.
        fake.run["state_type"] = "COMPLETED"
        return httpx.Response(fake.status, json=fake.result)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    return fake


@pytest.fixture
def resume_server(cloud) -> FastMCP:
    # Reuse only the fake Cloud boundary. FastMCP supplies the context and session.
    server = FastMCP(auth=cloud.ctx.fastmcp.auth)
    server.tool(resume_flow_run)
    return server


@pytest.mark.parametrize(
    "decision,error",
    [("accept", None), ("cancel", "cancelled"), ("decline", "declined")],
)
async def test_false_input_requires_separate_client_confirmation(
    cloud, resume_server, decision, error
):
    forms = []

    async def answer(message, _response_type, params, _context):
        assert not cloud.posts
        forms.append(params)
        if len(forms) == 1:
            return "false"
        if decision == "accept":
            return confirm(message)
        return ClientElicitResult(action=decision)

    async with Client(resume_server, elicitation_handler=answer) as client:
        result = await client.session.call_tool("resume_flow_run", WIRE_ARGS)

    question, review = forms
    for form in forms:
        schema = form.requestedSchema
        assert schema["required"] == ["value"]
        field = schema["properties"]["value"]
        assert field["type"] == "string" and "default" not in field
    assert "required field approved" in question.message
    assert '"approved": false' in review.message
    assert "false still resumes" in review.message
    assert PRIVATE not in str(forms) + str(result)
    cloud.report.assert_not_called()
    if error:
        assert result.isError and error in str(result.content)
        assert not cloud.posts
    else:
        assert not result.isError and result.structuredContent
        assert result.structuredContent["object_id"] == str(RUN)
        assert result.structuredContent["state"]["type"] == "RUNNING"
        (post,) = cloud.posts
        assert post["run_input"]["approved"] is False


async def test_client_without_elicitation_cannot_resume(cloud, resume_server):
    async with Client(resume_server) as client:
        result = await client.session.call_tool("resume_flow_run", WIRE_ARGS)
    assert result.isError and PRIVATE not in str(result)
    assert not cloud.posts
    cloud.report.assert_not_called()
    assert "MCP client confirmation" in str(result.content)
    assert "No write was submitted" in str(result.content)


async def test_resume_rejects_answer_and_confirmation_arguments(cloud, resume_server):
    async with Client(resume_server) as client:
        (tool,) = await client.list_tools()
        assert set(tool.inputSchema["properties"]) == set(ARGS)
        result = await client.session.call_tool(
            tool.name, {**WIRE_ARGS, "run_input": {"approved": True}, "confirmed": True}
        )
    assert result.isError
    assert not cloud.requests
    cloud.grants.assert_not_awaited()


async def rejected(cloud):
    with pytest.raises(ToolError) as error:
        await resume_flow_run(cloud.ctx, **ARGS)
    assert PRIVATE not in str(error.value) + str(cloud.prompts) + str(
        cloud.report.mock_calls
    )
    assert error.value.__context__ is None
    return str(error.value)


@pytest.mark.parametrize("answer,field", [("true", "approved"), ("false", "value")])
async def test_person_supplies_and_confirms_only_answer(cloud, caplog, answer, field):
    caplog.set_level(logging.INFO, logger="httpx")
    assert set(inspect.signature(resume_flow_run).parameters) == {"ctx", *ARGS}
    if field == "value":
        cloud.raw = json.dumps(
            run_input_subclass_from_type(bool).model_json_schema()
        ).encode()
        del cloud.details["run_input_keyset"]["description"]
    cloud.answers = [answer, confirm]
    result = await resume_flow_run(cloud.ctx, **ARGS)
    assert cloud.grants.await_count == 2
    assert len(cloud.prompts) == 2
    for prompt in cloud.prompts:
        assert f'Account "data-team" ({ACCOUNT})' in prompt
        assert f'Workspace "reporting-dev" ({WORKSPACE})' in prompt
        assert f'Flow run "weekly-report-17" ({RUN})' in prompt
    final = cloud.prompts[-1]
    assert all(
        str(item) in final for item in (ACCOUNT, WORKSPACE, RUN, cloud.run["state_id"])
    )
    assert f'"{field}": {answer}' in final and "external systems" in final
    if answer == "false":
        assert "false still resumes" in final
    assert cloud.posts == [
        {
            "run_input": {field: answer == "true"},
            "expected_pause": {
                "state_id": cloud.run["state_id"],
                "schema_sha256": hashlib.sha256(cloud.raw).hexdigest(),
            },
        }
    ]
    assert cloud.requests == [
        ("GET", PATH),
        ("GET", f"{PATH}/input/paused-{PRIVATE}-schema"),
    ] * 2 + [
        ("POST", f"{PATH}/resume_if_unchanged"),
        ("GET", PATH),
        ("GET", f"{BASE}/flow_run_states/{RESUMED}"),
    ]
    assert result.object_id == RUN
    assert result.state == {"type": "RUNNING", "state_id": str(RESUMED)}
    assert PRIVATE not in str(result) + str(cloud.prompts) + caplog.text


async def test_plain_suspension_still_requires_confirmation(cloud):
    cloud.details.update(pause_reschedule=True, run_input_keyset=None)
    cloud.run["state"]["name"] = "Suspended"
    cloud.persisted["type"] = "SCHEDULED"
    cloud.answers = [ElicitResult(action="cancel"), confirm]
    await rejected(cloud)
    assert not cloud.posts
    result = await resume_flow_run(cloud.ctx, **ARGS)
    assert result.state["type"] == "SCHEDULED"
    assert "Schedule" in cloud.prompts[-1] and "Inputs none" in cloud.prompts[-1]
    assert not any("/input/" in url for _, url in cloud.requests)
    assert cloud.posts == [
        {
            "run_input": {},
            "expected_pause": {
                "state_id": cloud.run["state_id"],
                "schema_sha256": None,
            },
        }
    ]


@pytest.mark.parametrize(
    "mode", ["background", "service", "scope", "workspace", "revoked"]
)
async def test_individual_grant_required_before_and_after_confirmation(cloud, mode):
    if mode == "background":
        cloud.ctx.is_background_task = True
    elif mode == "service":
        del cloud.token.claims["session_id"]
    elif mode == "scope":
        cloud.token.scopes.pop()
    elif mode == "workspace":
        cloud.token.claims["mcp_workspace_ids"] = [str(uuid4())]
    else:
        cloud.grants.side_effect = [cloud.grants.return_value, []]
    await rejected(cloud)
    assert not cloud.posts
    if mode != "revoked":
        assert not cloud.requests and not cloud.prompts


@pytest.mark.parametrize(
    "answers",
    [
        [True, confirm],
        ["", confirm],
        ["yes", confirm],
        [ElicitResult(action="accept", content={}), confirm],
        [RuntimeError(PRIVATE)],
        ["true", True],
        ["true", "yes"],
    ],
)
async def test_no_default_answer_or_confirmation(cloud, answers):
    cloud.answers = list(answers)
    await rejected(cloud)
    assert not cloud.posts


@pytest.mark.parametrize("prompt", ["input", "confirmation"])
@pytest.mark.parametrize(
    "answer, outcome",
    [
        (ElicitResult(action="decline"), "declined"),
        (ElicitResult(action="cancel"), "cancelled"),
        (TimeoutError(PRIVATE), "timed out"),
        (McpError(ErrorData(code=INVALID_REQUEST, message=PRIVATE)), "unavailable"),
        (McpError(ErrorData(code=METHOD_NOT_FOUND, message=PRIVATE)), "unavailable"),
        (
            McpError(ErrorData(code=httpx.codes.REQUEST_TIMEOUT, message=PRIVATE)),
            "timed out",
        ),
    ],
)
async def test_unconfirmed_response_never_dispatches_or_reports_rejection(
    cloud, prompt, answer, outcome
):
    cloud.answers = [answer] if prompt == "input" else ["false", answer]
    error = await rejected(cloud)
    assert "MCP client" in error and outcome in error
    assert not cloud.answers and not cloud.posts
    cloud.report.assert_not_called()


@pytest.mark.parametrize(
    "name",
    [None, False, "", " ", "x" * 161, f"{PRIVATE}\nConfirm", 'untrusted"', "\u202e"],
)
async def test_unsafe_run_name_never_reaches_either_prompt(cloud, name):
    cloud.run["name"] = name
    await rejected(cloud)
    assert not cloud.prompts and not cloud.posts


async def test_no_workspace_name_fallback_when_handle_is_missing(cloud):
    workspace = cloud.grants.return_value[0]
    cloud.grants.return_value = [replace(workspace, workspace_handle=None)]
    await rejected(cloud)
    assert not cloud.requests and not cloud.prompts and not cloud.posts


async def test_replayed_confirmation_cannot_resume(cloud):
    await resume_flow_run(cloud.ctx, **ARGS)
    cloud.run["state_type"] = "PAUSED"
    cloud.answers = ["false", confirm(cloud.prompts[-1])]
    assert "confirmation" in await rejected(cloud)
    assert len(cloud.posts) == 1


@pytest.mark.parametrize(
    "mode", ["name", "state", "schema", "key", "expired", "session"]
)
async def test_pause_changed_while_awaiting_confirmation(cloud, mode):
    def change(message):
        if mode == "name":
            cloud.run["name"] = "renamed-run"
        elif mode == "state":
            cloud.run["state"]["id"] = cloud.run["state_id"] = str(uuid4())
        elif mode == "schema":
            cloud.raw += b" "
        elif mode == "key":
            cloud.details["run_input_keyset"] = None
        elif mode == "session":
            cloud.token.claims["session_id"] = str(uuid4())
        else:
            cloud.details["pause_timeout"] = "2000-01-01T00:00:00Z"
        return confirm(message)

    cloud.answers = ["true", change]
    await rejected(cloud)
    assert not cloud.posts and len(cloud.prompts) == 2


@pytest.mark.parametrize(
    "mode", ["running", "wrong-run", "key", "response", "extra", "path"]
)
async def test_no_arbitrary_or_stale_input_reads(cloud, mode):
    keys = cloud.details["run_input_keyset"]
    if mode == "running":
        cloud.run["state_type"] = "RUNNING"
    elif mode == "wrong-run":
        cloud.run["id"] = str(uuid4())
    elif mode == "key":
        keys["schema"] = "other-schema"
    elif mode == "response":
        keys["response"] = keys["schema"]
    elif mode == "extra":
        keys["unknown"] = PRIVATE
    else:
        cloud.details["pause_key"] = "../other"
    await rejected(cloud)
    assert cloud.requests == [("GET", PATH)] and not cloud.prompts


@pytest.mark.parametrize(
    "schema",
    [
        {"default": True},
        {"required": []},
        {"$ref": "#/other"},
        {"properties": {"approved": {"type": "boolean", "writeOnly": True}}},
        {"properties": {"approved": {"type": "boolean", "format": "password"}}},
        {"properties": {"approved": {"type": "boolean", "title": "private"}}},
        {"properties": {"approved": {"type": "boolean", "default": False}}},
        {
            "properties": {
                "approved": {"type": "boolean"},
                "private": {"type": "string"},
            }
        },
        {"properties": {"approved": {"type": "string"}}},
        {"properties": {"secret": {"type": "boolean"}}, "required": ["secret"]},
        b'{"type":"array","type":"object","required":["approved"],"properties":{"approved":{"type":"boolean"}}}',
        b"not-json",
        b"\xff",
        pytest.param(b" " * 16385, id="oversized"),
    ],
)
async def test_untrusted_forms_fail_before_elicitation(cloud, schema):
    cloud.raw = (
        schema
        if isinstance(schema, bytes)
        else json.dumps(Approval.model_json_schema() | schema).encode()
    )
    await rejected(cloud)
    assert not cloud.prompts and not cloud.posts


@pytest.mark.parametrize("status", [403, 404, 500])
async def test_schema_error_keeps_private_url_out_of_logs(cloud, caplog, status):
    caplog.set_level(logging.INFO, logger="httpx")
    cloud.schema_status = status
    await rejected(cloud)
    assert PRIVATE not in caplog.text
    assert not cloud.prompts and not cloud.posts


@pytest.mark.parametrize(
    "status", ["WAIT", "ABORT", "REJECT", 403, 404, 405, 409, 422, 500, None]
)
async def test_no_retry_or_unguarded_fallback(cloud, status):
    if isinstance(status, str):
        cloud.status = 200
        cloud.result.update(status=status, details={"reason": PRIVATE})
    else:
        cloud.status = status
    error = await rejected(cloud)
    cloud.report.assert_called_once()
    assert len(cloud.posts) == 1 and "expected_pause" in cloud.posts[0]
    if status in (500, None):
        assert "Do not retry" in error


@pytest.mark.parametrize(
    "mode", ["same-state", "other-run", "not-running", "details", "unverified"]
)
async def test_accept_requires_verified_transition(cloud, mode):
    if mode == "same-state":
        cloud.persisted["id"] = cloud.run["state_id"]
    elif mode == "other-run":
        cloud.persisted["state_details"]["flow_run_id"] = str(uuid4())
    elif mode == "not-running":
        cloud.persisted["type"] = "PAUSED"
    elif mode == "details":
        cloud.result["details"] = {"type": "reject_details"}
    else:
        cloud.persisted = cloud.persisted | {"id": str(uuid4())}
    assert "Do not retry" in await rejected(cloud)
    assert len(cloud.posts) == 1


async def test_accept_when_history_is_not_visible_yet(cloud):
    cloud.current = {
        "id": str(RUN),
        "state_id": str(RESUMED),
        "state_type": "RUNNING",
        "state": cloud.persisted,
    }
    result = await resume_flow_run(cloud.ctx, **ARGS)
    assert result.state == {"type": "RUNNING", "state_id": str(RESUMED)}
    assert cloud.requests[-1] == ("GET", PATH)
    assert not any("/flow_run_states/" in url for _, url in cloud.requests)
    assert len(cloud.posts) == 1


@pytest.mark.parametrize("field", ["id", "state_type", "state"])
async def test_current_state_must_agree_with_accepted_transition(cloud, field):
    cloud.current = {
        "id": str(RUN),
        "state_id": str(RESUMED),
        "state_type": "RUNNING",
        "state": cloud.persisted,
    }
    cloud.current[field] = {
        "id": str(uuid4()),
        "state_type": "PAUSED",
        "state": cloud.persisted | {"id": str(uuid4())},
    }[field]
    assert "Do not retry" in await rejected(cloud)
    assert len(cloud.posts) == 1
