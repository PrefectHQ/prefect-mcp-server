"""Exercise one retry with synthetic runs and an interactive client."""

import inspect
import json
import re
import time
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from fastmcp.server.elicitation import AcceptedElicitation
from prefect.states import AwaitingRetry, Crashed, Failed, Running

from prefect_mcp_server import retry, writes
from prefect_mcp_server._prefect_client import retry as api
from prefect_mcp_server._prefect_client.deployment_runs import Grant, Rejected
from prefect_mcp_server.server import build_prefect_mcp_server

ACCOUNT, WORKSPACE, RUN, FLOW, DEPLOYMENT, QUEUE = (uuid4() for _ in range(6))
BASE = f"https://api.prefect.cloud/api/accounts/{ACCOUNT}/workspaces/{WORKSPACE}/"
PATH = f"flow_runs/{RUN}"
PRIVATE = "sensitive-test-value"
UPDATED = "2026-01-12T11:00:00.005400Z"
REVISION = "2026-01-12T11:00:00.005401Z"


def flow_run(state):
    state.state_details.flow_run_id = RUN
    return {
        "id": str(RUN),
        "name": "reconcile-14",
        "updated": UPDATED,
        "flow_id": str(FLOW),
        "deployment_id": str(DEPLOYMENT),
        "work_queue_id": str(QUEUE),
        "parent_task_run_id": None,
        "context": {},
        "parameters": {"data": PRIVATE},
        "job_variables": {"env": {"VALUE": PRIVATE}},
        "state_type": state.type.value,
        "state_name": state.name,
        "state_id": str(state.id),
        "state": state.model_dump(mode="json"),
    }


def confirm(message):
    match = re.search(r"RETRY-[0-9a-f]{12}", message)
    assert match
    return match[0]


@pytest.fixture
def cloud(monkeypatch):
    grant = Grant(
        PRIVATE,
        uuid4(),
        uuid4(),
        uuid4(),
        ACCOUNT,
        WORKSPACE,
        "test-ws",
        int(time.time()) + 300,
        account_handle="data-team",
    )
    scheduled = flow_run(AwaitingRetry(message=PRIVATE))
    fake = SimpleNamespace(
        grant=grant,
        auth=AsyncMock(return_value=grant),
        run=flow_run(Failed(message=PRIVATE)),
        dep={
            "id": str(DEPLOYMENT),
            "name": "daily-reconciliation",
            "updated": REVISION,
            "flow_id": str(FLOW),
            "work_queue_id": str(QUEUE),
            "disabled": False,
            "paused": False,
        },
        status=201,
        result={
            "status": "ACCEPT",
            "details": {"type": "accept_details"},
            "state": deepcopy(scheduled["state"]),
        },
        saved=scheduled,
        prompts=[],
        answer=confirm,
        calls=[],
        posts=[],
        log=Mock(),
    )

    async def elicit(message, schema):
        assert schema is str
        fake.prompts.append(message)
        return AcceptedElicitation(data=fake.answer(message))

    fake.ctx = SimpleNamespace(is_background_task=False, elicit=elicit)
    monkeypatch.setattr(retry, "authorize", fake.auth)
    monkeypatch.setattr(writes.logfire, "error", fake.log)

    async def handle(self, request):
        assert request.headers["Authorization"] == f"Bearer {PRIVATE}"
        path = str(request.url).removeprefix(BASE)
        fake.calls.append((request.method, path))
        if path == "deployments/filter":
            assert request.method == "POST"
            assert json.loads(request.content) == {
                "deployments": {"id": {"any_": [str(DEPLOYMENT)]}},
                "limit": 1,
            }
            return httpx.Response(200, json=[fake.dep])
        if request.method == "GET":
            assert path == PATH
            return httpx.Response(200, json=fake.saved if fake.posts else fake.run)
        fake.posts.append(json.loads(request.content))
        assert request.method == "POST" and path == f"{PATH}/retry_if_unchanged"
        if fake.status is None:
            raise httpx.ReadTimeout(PRIVATE)
        return httpx.Response(fake.status, json=fake.result)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    return fake


async def refused(cloud):
    with pytest.raises(ToolError) as exc:
        await retry.retry_flow_run(cloud.ctx, WORKSPACE, RUN)
    assert PRIVATE not in str(exc.value) + str(cloud.prompts) + str(
        cloud.log.mock_calls
    )
    assert exc.value.__context__ is None
    return str(exc.value)


@pytest.mark.parametrize("initial", [Failed, Crashed])
async def test_review_and_retry_once(cloud, initial):
    assert set(inspect.signature(retry.retry_flow_run).parameters) == {
        "ctx",
        "workspace_id",
        "flow_run_id",
    }
    cloud.run = flow_run(initial(message=PRIVATE))
    result = await retry.retry_flow_run(cloud.ctx, WORKSPACE, RUN)
    assert cloud.auth.await_count == 2
    assert cloud.calls == [("GET", PATH), ("POST", "deployments/filter")] * 2 + [
        ("POST", f"{PATH}/retry_if_unchanged"),
        ("GET", PATH),
    ]
    assert cloud.posts == [
        {
            "expected_state_id": cloud.run["state_id"],
            "expected_flow_run_updated": UPDATED,
            "expected_deployment_id": str(DEPLOYMENT),
            "expected_deployment_updated": REVISION,
        }
    ]
    (prompt,) = cloud.prompts
    assert f'Account "data-team" ({ACCOUNT})' in prompt
    assert f'Workspace "test-ws" ({WORKSPACE})' in prompt
    for value in (
        ACCOUNT,
        WORKSPACE,
        RUN,
        FLOW,
        DEPLOYMENT,
        UPDATED,
        REVISION,
        cloud.run["state_id"],
        cloud.run["state_type"],
        cloud.run["name"],
        cloud.dep["name"],
        "side effects",
        "current deployment",
        "job overrides",
    ):
        assert str(value) in prompt
    assert result.object_id == RUN
    assert result.state == {
        "type": "SCHEDULED",
        "name": "AwaitingRetry",
        "state_id": cloud.saved["state_id"],
    }
    assert str(result.ui_url) == (
        f"https://app.prefect.cloud/account/{ACCOUNT}/workspace/{WORKSPACE}/runs/flow-run/{RUN}"
    )
    assert PRIVATE not in prompt + result.model_dump_json()
    cloud.log.assert_not_called()


@pytest.mark.parametrize(
    "field",
    [
        "child",
        "plan",
        "plan_child",
        "unlinked",
        "running",
        "task",
        "id",
        "workspace",
        "flow",
        "paused",
        "disabled",
        "queue",
        "label",
        "run_time",
        "deployment_time",
    ],
)
async def test_unverified_target_never_prompts(cloud, field):
    other = str(uuid4())
    if field == "child":
        cloud.run["parent_task_run_id"] = other
    elif field == "plan":
        cloud.run["context"] = {"execution_plan": {}}
    elif field == "plan_child":
        cloud.run["labels"] = {"prefect.execution_plan.snapshot_id": other}
    elif field == "unlinked":
        cloud.run["deployment_id"] = None
    elif field == "running":
        cloud.run = flow_run(Running())
    elif field == "task":
        cloud.run["state"]["state_details"]["task_run_id"] = other
    elif field in {"id", "workspace", "flow"}:
        cloud.dep["id" if field == "id" else field + "_id"] = other
    elif field in {"paused", "disabled"}:
        cloud.dep[field] = True
    elif field == "queue":
        cloud.run["work_queue_id"] = other
    elif field == "label":
        cloud.dep["name"] = "first\nsecond"
    elif field == "run_time":
        cloud.run["updated"] = UPDATED[:-1]
    else:
        cloud.dep["updated"] = REVISION[:-1] + "1Z"
    await refused(cloud)
    assert not cloud.prompts and not cloud.posts


@pytest.mark.parametrize(
    "change", ["decline", "session", "access", "run", "state", "deployment", "timeout"]
)
async def test_recheck_after_prompt(cloud, change):
    def answer(message):
        if change == "decline":
            return "yes"
        if change == "session":
            cloud.auth.return_value = replace(cloud.grant, session=uuid4())
        if change == "access":
            cloud.auth.side_effect = Rejected("permission", "workspace access")
        if change == "run":
            cloud.run["updated"] = REVISION
        if change == "state":
            cloud.run = flow_run(Failed())
        if change == "deployment":
            cloud.dep["updated"] = UPDATED
        if change == "timeout":
            raise TimeoutError(PRIVATE)
        return confirm(message)

    cloud.answer = answer
    await refused(cloud)
    assert len(cloud.prompts) == 1 and not cloud.posts


async def test_background_task_is_refused(cloud):
    cloud.ctx.is_background_task = True
    await refused(cloud)
    assert not cloud.calls and not cloud.prompts


async def test_expired_at_dispatch(cloud, monkeypatch):
    monkeypatch.setattr(api, "time", SimpleNamespace(time=lambda: cloud.grant.expires))
    await refused(cloud)
    assert len(cloud.prompts) == 1 and not cloud.posts


@pytest.mark.parametrize("code", [403, 404, 405, 409, 422, 500, 307, None])
async def test_never_falls_back_or_repeats(cloud, code):
    cloud.status = code
    error = await refused(cloud)
    assert len(cloud.posts) == 1
    assert cloud.calls[-1] == ("POST", f"{PATH}/retry_if_unchanged")
    if code in (500, 307, None):
        assert "Do not retry" in error


@pytest.mark.parametrize("status", ["ABORT", "WAIT"])
async def test_orchestration_refusal(cloud, status):
    cloud.status = 200
    cloud.result = {
        "status": status,
        "state": None,
        "details": {"type": status.lower() + "_details", "reason": PRIVATE},
    }
    assert "new confirmation" in await refused(cloud)
    assert len(cloud.posts) == 1


@pytest.mark.parametrize(
    "field", ["later", "same", "wrong_run", "name", "deployment", "status"]
)
async def test_ambiguous_result(cloud, field):
    if field == "later":
        cloud.saved = flow_run(Running())
    if field == "same":
        cloud.result["state"]["id"] = cloud.run["state_id"]
    if field == "wrong_run":
        cloud.result["state"]["state_details"]["flow_run_id"] = str(uuid4())
    if field == "name":
        cloud.saved["state_name"] = cloud.saved["state"]["name"] = "Scheduled"
    if field == "deployment":
        cloud.saved["deployment_id"] = str(uuid4())
    if field == "status":
        cloud.result["status"] = "REJECT"
    assert "Do not retry" in await refused(cloud)
    assert len(cloud.posts) == 1
    cloud.log.assert_called_once()


@pytest.mark.parametrize(
    "include_cloud,oauth", [(False, False), (True, False), (True, True)]
)
async def test_retry_not_registered(include_cloud, oauth):
    server = build_prefect_mcp_server(
        include_cloud_tools=include_cloud,
        include_cloud_oauth_tools=oauth,
        include_docs_proxy=False,
    )
    async with Client(server) as client:
        assert "retry_flow_run" not in {tool.name for tool in await client.list_tools()}
