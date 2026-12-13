"""Synthetic hosted authorization, client confirmation and schedule transport."""

import inspect
import json
import re
import time
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import MethodType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import httpx
import pytest
from fastmcp import Client, Context
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import AccessToken
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.types import ElicitResult
from starlette.requests import Request

from prefect_mcp_server import cloud_oauth, writes
from prefect_mcp_server._prefect_client import deployment_runs, schedules
from prefect_mcp_server.schedules import set_deployment_schedule_active
from prefect_mcp_server.server import build_prefect_mcp_server

ACCOUNT, WORKSPACE, DEPLOYMENT, TARGET, SIBLING = (uuid4() for _ in range(5))
PRIVATE = "private-test-value"
BASE = f"https://api.prefect.cloud/api/accounts/{ACCOUNT}/workspaces/{WORKSPACE}"
FILTER = f"{BASE}/deployments/filter"
RUNS = f"{BASE}/flow_runs/filter"
DETAIL = f"{BASE}/deployments/{DEPLOYMENT}"
WRITE = f"{DETAIL}/schedules/{TARGET}/set_active_if_unchanged"
ARGS: dict[str, Any] = dict(
    workspace_id=WORKSPACE, deployment_id=DEPLOYMENT, schedule_id=TARGET, active=False
)
UPDATED = "2026-03-11T01:00:00.000123Z"
NEW = "2026-03-12T01:00:00+00:00"
ZONE = "America/New_York"
CRON = {"cron": "15 8 * * 1-5", "timezone": ZONE, "day_or": True}


def schedule(key, slug):
    return {
        "id": str(key),
        "deployment_id": str(DEPLOYMENT),
        "updated": UPDATED,
        "active": True,
        "slug": slug,
        "schedule": dict(CRON),
        "parameters": {"key": PRIVATE},
    }


def run(source=None, **changes):
    return {
        "id": str(uuid4()),
        "deployment_id": str(DEPLOYMENT),
        "updated": UPDATED,
        "state_type": "SCHEDULED",
        "state_name": "Scheduled",
        "auto_scheduled": True,
        "next_scheduled_start_time": (
            datetime.now(timezone.utc) + timedelta(hours=3)
        ).isoformat(),
        "run_count": 0,
        "parameters": {"key": PRIVATE},
        "created_by": {"id": str(source), "type": "SCHEDULE", "display_value": PRIVATE}
        if source
        else None,
        **changes,
    }


def confirm(message):
    code = re.search(r"Type ((?:DE)?ACTIVATE-[a-f0-9]{12}) ", message)
    assert code
    return code[1]


@pytest.fixture
def cloud(monkeypatch):
    settings = cloud_oauth.CloudOAuthSettings(
        enabled=True, public_base_url="https://prefect.fastmcp.app"
    )
    monkeypatch.setattr(cloud_oauth, "settings", settings)
    provider = cloud_oauth.build_auth_provider(require_enabled=True)
    scopes = ["prefect-cloud:workspaces", "prefect-cloud:configuration:write"]
    expires = int(time.time()) + 600
    token = AccessToken(
        token=PRIVATE,
        client_id="example",
        scopes=scopes,
        expires_at=expires,
        claims={
            "iss": "https://api.prefect.cloud",
            "aud": "https://prefect.fastmcp.app/mcp",
            "exp": expires,
            "scope": " ".join(scopes),
            "mcp_workspace_ids": [str(WORKSPACE)],
            "actor_id": str(uuid4()),
            "session_id": str(uuid4()),
            "mcp_grant_id": str(uuid4()),
        },
    )
    request = Request(
        {
            "type": "http",
            "user": AuthenticatedUser(token),
            "headers": [
                (b"authorization", f"Bearer {PRIVATE}".encode()),
                (b"x-prefect-api-url", b"https://ignored.invalid"),
            ],
        }
    )
    monkeypatch.setattr(deployment_runs, "get_http_request", lambda: request)
    monkeypatch.setattr(provider, "verify_token", AsyncMock(return_value=token))
    grants = AsyncMock(
        return_value=[
            cloud_oauth.WorkspaceRef(
                workspace_id=WORKSPACE,
                workspace_handle="reports",
                account_id=ACCOUNT,
                account_handle="data-team",
                workspace_name=PRIVATE,
            )
        ]
    )
    monkeypatch.setattr(cloud_oauth, "list_authorized_workspaces", grants)
    report = Mock()
    monkeypatch.setattr(writes.logfire, "error", report)
    dep = {
        "id": str(DEPLOYMENT),
        "name": "Daily summary",
        "updated": UPDATED,
        "paused": False,
        "disabled": False,
        "parameters": {"key": PRIVATE},
        "schedules": [schedule(TARGET, "weekdays"), schedule(SIBLING, "other")],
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
        dep=dep,
        rows=[dep],
        runs=[
            run(TARGET),
            run(SIBLING),
            run(SIBLING),
            run(),
            run(uuid4()),
            run(auto_scheduled=False),
            run(run_count=1),
            run(state_name="AwaitingConcurrencySlot"),
            run(
                next_scheduled_start_time=(
                    datetime.now(timezone.utc) - timedelta(hours=2)
                ).isoformat()
            ),
        ],
        requests=[],
        prompts=[],
        posts=[],
        answer=confirm,
        status=204,
        read_status=200,
        run_status=200,
        verify_status=200,
        saved=None,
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
        method, url = req.method, str(req.url)
        fake.requests.append((method, url))
        assert req.headers["Authorization"] == f"Bearer {PRIVATE}"
        if method == "GET":
            assert url == DETAIL and len(fake.posts) == 1
            if fake.saved is None:
                fake.saved = deepcopy(fake.dep)
                fake.saved["schedules"][0].update(
                    active=fake.posts[0]["active"], updated=NEW
                )
            return httpx.Response(fake.verify_status, json=fake.saved)
        assert method == "POST"
        body = json.loads(req.content)
        if url == FILTER:
            assert body == {
                "deployments": {"id": {"any_": [str(DEPLOYMENT)]}},
                "limit": 1,
            }
            return httpx.Response(fake.read_status, json=fake.rows)
        if url == RUNS:
            after = body["flow_runs"]["next_scheduled_start_time"]["after_"]
            assert datetime.fromisoformat(after).tzinfo is not None
            assert body == {
                "flow_runs": {
                    "deployment_id": {"any_": [str(DEPLOYMENT)]},
                    "state": {"type": {"any_": ["SCHEDULED"]}},
                    "next_scheduled_start_time": {"after_": after},
                },
                "offset": 0,
                "limit": 100,
            }
            return httpx.Response(fake.run_status, json=fake.runs)
        assert url == WRITE
        fake.posts.append(body)
        if fake.status is None:
            raise httpx.ReadTimeout(PRIVATE)
        if fake.status == 204:
            return httpx.Response(204)
        return httpx.Response(fake.status, json={"detail": PRIVATE})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    return fake


async def rejected(cloud, **changes):
    with pytest.raises(ToolError) as exc:
        await set_deployment_schedule_active(cloud.ctx, **(ARGS | changes))
    assert PRIVATE not in str(exc.value) + str(cloud.prompts) + str(
        cloud.report.mock_calls
    )
    assert exc.value.__context__ is None
    return str(exc.value)


@pytest.mark.parametrize("active", [False, True])
async def test_confirm_exact_impact_and_verify(cloud, active):
    assert set(inspect.signature(set_deployment_schedule_active).parameters) == {
        "ctx",
        *ARGS,
    }
    cloud.dep["schedules"][0]["active"] = not active
    result = await set_deployment_schedule_active(
        cloud.ctx, **(ARGS | {"active": active})
    )
    assert cloud.requests == [
        ("POST", FILTER),
        ("POST", RUNS),
        ("POST", FILTER),
        ("POST", WRITE),
        ("GET", DETAIL),
    ]
    assert cloud.grants.await_count == 2
    assert cloud.posts == [
        {
            "active": active,
            "expected_deployment_updated": UPDATED,
            "expected_schedule_updates": {str(TARGET): UPDATED, str(SIBLING): UPDATED},
            "expected_run_updates": {row["id"]: UPDATED for row in cloud.runs[:5]},
        }
    ]
    [message] = cloud.prompts
    assert confirm(message).startswith("ACTIVATE-" if active else "DEACTIVATE-")
    for expected in (
        f'Account "data-team" ({ACCOUNT})',
        f'Workspace "reports" ({WORKSPACE})',
        f'Deployment "Daily summary" ({DEPLOYMENT})',
        f'Schedule "weekdays" ({TARGET})',
        "15 8 * * 1-5",
        ZONE,
        "paused=False, disabled=False",
        f"from {not active} to {active}",
        "This schedule 1, sibling schedules 2, unattributed 2",
        "asynchronously",
        "new IDs",
        "Manual runs",
    ):
        assert expected in message
    assert result.object_id == TARGET
    assert result.state == {
        "active": active,
        "changed": True,
        "deployment_id": str(DEPLOYMENT),
        "paused": False,
        "disabled": False,
    }
    assert (
        str(result.ui_url)
        == f"https://app.prefect.cloud/account/{ACCOUNT}/workspace/{WORKSPACE}/deployments/deployment/{DEPLOYMENT}"
    )
    assert PRIVATE not in message + result.model_dump_json() + str(cloud.posts)
    cloud.report.assert_not_called()


@pytest.mark.parametrize(
    "schedule_data,description",
    [
        ({"cron": "0 5 * * *", "timezone": None}, "Cron 0 5 * * * (day match OR), UTC"),
        ({"cron": "0 5 * * *"}, "Cron 0 5 * * * (day match OR), UTC"),
        (
            {"interval": 3600, "anchor_date": UPDATED, "timezone": "UTC"},
            f"3600 seconds from {UPDATED}",
        ),
        ({"interval": "PT2H", "anchor_date": UPDATED, "timezone": ZONE}, "PT2H"),
        ({"rrule": "FREQ=WEEKLY;BYDAY=MO", "timezone": "UTC"}, "FREQ=WEEKLY;BYDAY=MO"),
    ],
)
async def test_cadence_without_slug(cloud, schedule_data, description):
    cloud.dep["schedules"][0].update(schedule=schedule_data, slug=None)
    cloud.dep["schedules"][1]["active"] = False
    cloud.runs = []
    await set_deployment_schedule_active(cloud.ctx, **ARGS)
    [message] = cloud.prompts
    assert (
        "without a slug" in message
        and description in message
        and "No refill" in message
    )
    assert cloud.posts[0]["expected_run_updates"] == {}


@pytest.mark.parametrize("field", ["paused", "disabled"])
async def test_activation_leaves_parent_suspended(cloud, field):
    cloud.dep[field] = True
    cloud.dep["schedules"][0]["active"] = False
    result = await set_deployment_schedule_active(
        cloud.ctx, WORKSPACE, DEPLOYMENT, TARGET, True
    )
    assert result.state[field] and f"{field}=True" in cloud.prompts[0]
    assert "No refill" in cloud.prompts[0]


@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize("zone", [ZONE, None])
async def test_already_correct_skips_confirmation_and_cleanup(cloud, active, zone):
    cloud.dep["schedules"][0].update(active=active, schedule=dict(CRON, timezone=zone))
    result = await set_deployment_schedule_active(
        cloud.ctx, **(ARGS | {"active": active})
    )
    assert result.state["changed"] is False and result.state["active"] is active
    assert cloud.requests == [("POST", FILTER)] and not cloud.prompts


@pytest.mark.parametrize(
    "answer",
    [
        True,
        "yes",
        "",
        "DEACTIVATE",
        ElicitResult(action="decline"),
        ElicitResult(action="cancel"),
        TimeoutError(PRIVATE),
    ],
)
async def test_require_explicit_confirmation(cloud, answer):
    cloud.answer = answer
    await rejected(cloud)
    assert len(cloud.prompts) == 1 and not cloud.posts


async def test_challenge_cannot_be_reused(cloud):
    await set_deployment_schedule_active(cloud.ctx, **ARGS)
    cloud.answer = confirm(cloud.prompts[0])
    await rejected(cloud)
    assert len(cloud.prompts) == 2 and len(cloud.posts) == 1


@pytest.mark.parametrize(
    "scope",
    [
        "prefect-cloud:runs:write",
        "prefect-cloud:workspaces",
        "prefect-cloud:configuration:write",
    ],
)
@pytest.mark.parametrize("source", ["claim", "verified", "both"])
async def test_distinct_configuration_grant_required(cloud, scope, source):
    scopes = [scope]
    if scope == "prefect-cloud:runs:write":
        scopes.append("prefect-cloud:workspaces")
    if source != "claim":
        cloud.token.scopes = scopes
    if source != "verified":
        cloud.token.claims["scope"] = " ".join(scopes)
    assert "configuration:write" in await rejected(cloud)
    assert not cloud.requests and not cloud.prompts


async def test_configuration_grant_cannot_control_runs(cloud):
    with pytest.raises(deployment_runs.Rejected, match="runs:write"):
        await deployment_runs.authorize(cloud.ctx, WORKSPACE)
    assert not cloud.requests


@pytest.mark.parametrize(
    "mode",
    [
        "background",
        "machine",
        "service",
        "expired",
        "wrong-grant",
        "wrong-workspace",
        "unhosted",
        "unsafe-workspace",
    ],
)
async def test_reject_missing_interactive_authority(cloud, mode, monkeypatch):
    if mode == "background":
        cloud.ctx.is_background_task = True
    elif mode == "machine":
        cloud.token.claims["grant_type"] = "client_credentials"
    elif mode == "service":
        cloud.token.claims["service_account_id"] = str(uuid4())
    elif mode == "expired":
        cloud.token.claims["exp"] = cloud.token.expires_at = 1
    elif mode == "wrong-workspace":
        cloud.token.claims["mcp_workspace_ids"] = []
    elif mode == "wrong-grant":
        cloud.grants.return_value = []
    elif mode == "unhosted":
        monkeypatch.setattr(
            cloud_oauth, "settings", cloud_oauth.CloudOAuthSettings(enabled=False)
        )
    else:
        cloud.grants.return_value = [
            replace(cloud.grants.return_value[0], workspace_handle="unsafe\nname")
        ]
    await rejected(cloud)
    assert not cloud.requests and not cloud.prompts


@pytest.mark.parametrize(
    "bad",
    [
        {"workspace_id": UUID(int=0)},
        {"deployment_id": UUID(int=0)},
        {"schedule_id": UUID(int=0)},
        {"active": 1},
        {"active": "false"},
    ],
)
async def test_strict_arguments(cloud, bad):
    await rejected(cloud, **bad)
    assert not cloud.requests and not cloud.prompts


@pytest.mark.parametrize(
    "field",
    [
        "actor_id",
        "mcp_grant_id",
        "session_id",
        "scope",
        "workspace",
        "account_handle",
        "deployment",
        "sibling",
        "target",
        "cadence",
        "name",
        "paused",
    ],
)
async def test_recheck_before_dispatch(cloud, field):
    def change(message):
        if field in {"actor_id", "mcp_grant_id", "session_id"}:
            cloud.token.claims[field] = str(uuid4())
        elif field == "scope":
            cloud.token.claims[field] = "prefect-cloud:workspaces"
        elif field == "workspace":
            cloud.grants.return_value = []
        elif field == "account_handle":
            cloud.grants.return_value = [
                replace(cloud.grants.return_value[0], account_handle="another-team")
            ]
        elif field == "deployment":
            cloud.dep["updated"] = NEW
        elif field == "name":
            cloud.dep["name"] = "Other"
        elif field == "paused":
            cloud.dep["paused"] = True
        elif field == "cadence":
            cloud.dep["schedules"][0]["schedule"]["cron"] = "0 * * * *"
        else:
            cloud.dep["schedules"][int(field == "sibling")]["updated"] = NEW
        return confirm(message)

    cloud.answer = change
    await rejected(cloud)
    assert len(cloud.prompts) == 1 and not cloud.posts


async def test_changed_run_set_requires_a_new_preview(cloud):
    cloud.runs[1]["updated"] = NEW
    reviewed = {run["id"]: run["updated"] for run in cloud.runs[:5]}

    def insert_run(message):
        cloud.runs.append(run(SIBLING))
        cloud.status = 409
        return confirm(message)

    cloud.answer = insert_run
    assert "fresh schedule preview" in await rejected(cloud)
    assert len(cloud.posts) == len(cloud.prompts) == 1
    assert cloud.posts[0]["expected_run_updates"] == reviewed


async def test_run_becoming_due_during_confirmation_blocks_dispatch(cloud, monkeypatch):
    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(days=1)

    def elapse(message):
        monkeypatch.setattr(schedules, "datetime", Later)
        return confirm(message)

    cloud.answer = elapse
    assert "fresh schedule preview" in await rejected(cloud)
    assert len(cloud.prompts) == 1 and not cloud.posts


async def test_expiry_during_final_read_prevents_dispatch(cloud, monkeypatch):
    monkeypatch.setattr(
        schedules, "time", SimpleNamespace(time=lambda: cloud.token.expires_at)
    )
    assert "session" in await rejected(cloud)
    assert len(cloud.prompts) == 1 and not cloud.posts


@pytest.mark.parametrize(
    "kind",
    [
        "empty",
        "duplicate",
        "missing",
        "same-id",
        "empty-page",
        "full-page",
        "duplicate-run",
    ],
)
async def test_ambiguous_or_incomplete_preview(cloud, kind):
    if kind == "empty":
        cloud.rows = []
    elif kind == "duplicate":
        cloud.rows *= 2
    elif kind == "missing":
        cloud.dep["schedules"].pop(0)
    elif kind == "same-id":
        cloud.dep["schedules"][1]["id"] = str(TARGET)
    elif kind == "empty-page":
        cloud.runs = None
    elif kind == "full-page":
        cloud.runs = [run() for _ in range(100)]
    else:
        cloud.runs.append(cloud.runs[0])
    await rejected(cloud)
    assert not cloud.prompts and not cloud.posts


@pytest.mark.parametrize(
    "row,bad",
    [
        ("deployment", {"workspace_id": str(uuid4())}),
        ("deployment", {"id": str(uuid4())}),
        ("deployment", {"updated": "2026-03-11T00:00:00"}),
        ("deployment", {"paused": 0}),
        ("deployment", {"name": PRIVATE + "\nConfirm now"}),
        ("schedule", {"active": 1}),
        ("schedule", {"slug": "unsafe\u202ename"}),
        ("schedule", {"deployment_id": str(uuid4())}),
        ("sibling", {"updated": None}),
        ("schedule", {"schedule": dict(CRON, cron="* * * * *\n" + PRIVATE)}),
        ("schedule", {"schedule": dict(CRON, timezone="Bogus/Zone")}),
        ("schedule", {"schedule": dict(CRON, timezone="")}),
        ("schedule", {"schedule": dict(CRON, rrule=PRIVATE)}),
        (
            "schedule",
            {"schedule": {"rrule": "FREQ=DAILY\n" + PRIVATE, "timezone": "UTC"}},
        ),
        ("schedule", {"schedule": {"interval": 1, "timezone": "UTC"}}),
        ("run", {"id": str(UUID(int=0))}),
        ("run", {"state_type": "RUNNING"}),
        ("run", {"state": {"type": "SCHEDULED", "name": "AwaitingConcurrencySlot"}}),
        ("run", {"created_by": ["invalid"]}),
        ("run", {"account_id": str(uuid4())}),
        ("run", {"deployment_id": str(uuid4())}),
        ("run", {"auto_scheduled": "false"}),
        ("run", {"run_count": False}),
        ("run", {"updated": "yesterday"}),
        ("run", {"next_scheduled_start_time": None}),
    ],
)
async def test_invalid_or_unsafe_projection(cloud, row, bad):
    objects = {
        "deployment": cloud.dep,
        "schedule": cloud.dep["schedules"][0],
        "sibling": cloud.dep["schedules"][1],
        "run": cloud.runs[0],
    }
    objects[row].update(bad)
    await rejected(cloud)
    assert not cloud.prompts and not cloud.posts


@pytest.mark.parametrize("field", ["read_status", "run_status"])
@pytest.mark.parametrize("status", [206, 403, 404])
async def test_failed_preview_does_not_prompt(cloud, field, status):
    setattr(cloud, field, status)
    await rejected(cloud)
    assert not cloud.posts and not cloud.prompts


@pytest.mark.parametrize("status", [None, 200, 202, 307, 403, 404, 405, 409, 422, 500])
async def test_guarded_route_only_no_retry_or_fallback(cloud, status):
    cloud.status = status
    message = await rejected(cloud)
    if status in (None, 200, 202, 307, 500):
        assert "Do not retry" in message
    if status == 409:
        assert "fresh" in message and "confirmation" in message
    assert cloud.requests == [
        ("POST", FILTER),
        ("POST", RUNS),
        ("POST", FILTER),
        ("POST", WRITE),
    ]
    assert len(cloud.posts) == len(cloud.prompts) == 1
    cloud.report.assert_called_once()


@pytest.mark.parametrize(
    "problem",
    ["flag", "deployment", "target", "stale", "cadence", "sibling", 206, 403, 404, 500],
)
async def test_uncertain_readback_never_claims_success(cloud, problem):
    cloud.saved = deepcopy(cloud.dep)
    target, sibling = cloud.saved["schedules"]
    target.update(active=False, updated=NEW)
    if isinstance(problem, int):
        cloud.verify_status = problem
    elif problem == "flag":
        target["active"] = True
    elif problem == "target":
        target["id"] = str(uuid4())
    elif problem == "stale":
        target["updated"] = "2025-01-01T00:00:00Z"
    elif problem == "deployment":
        cloud.saved["id"] = str(uuid4())
    elif problem == "sibling":
        sibling["active"] = False
    else:
        target["schedule"]["cron"] = "0 * * * *"
    assert "Do not retry" in await rejected(cloud)
    assert len(cloud.posts) == len(cloud.prompts) == 1 and cloud.requests[-1] == (
        "GET",
        DETAIL,
    )


@pytest.mark.parametrize("cloud,oauth", [(False, False), (True, False), (True, True)])
async def test_schedule_change_not_registered(cloud, oauth):
    server = build_prefect_mcp_server(
        include_cloud_tools=cloud,
        include_cloud_oauth_tools=oauth,
        include_docs_proxy=False,
    )
    async with Client(server) as client:
        assert "set_deployment_schedule_active" not in {
            tool.name for tool in await client.list_tools()
        }
