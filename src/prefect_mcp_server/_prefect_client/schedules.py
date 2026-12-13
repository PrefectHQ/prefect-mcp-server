"""Read the full impact of a single schedule change and submit it conditionally."""

import re
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx
from prefect.client.schemas.schedules import (
    CronSchedule,
    IntervalSchedule,
    RRuleSchedule,
)
from pydantic import HttpUrl

from prefect_mcp_server._prefect_client.deployment_runs import (
    Grant,
    Rejected,
    confirmation_label,
)
from prefect_mcp_server.writes import WriteResult

_PAGE_SIZE = 100
_MAX_SCHEDULES = 1500


def _timestamp(value: str) -> datetime:
    if not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2})",
        value,
    ):
        raise ValueError("Expected a timestamp with an offset")
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _cadence(schedule: dict[str, Any]) -> str:
    timezone_name = schedule.get("timezone")
    if "cron" in schedule and timezone_name is None:
        timezone_name = "UTC"
    zone = ZoneInfo(confirmation_label(timezone_name))
    if "cron" in schedule:
        if (
            not re.fullmatch(r"[A-Za-z0-9 */?,#@-]{1,120}", schedule["cron"])
            or type(schedule.get("day_or", True)) is not bool
        ):
            raise ValueError("Unsafe cron expression")
        cron = CronSchedule.model_validate(schedule)
        return f"Cron {cron.cron} (day match {'OR' if cron.day_or else 'AND'}), {zone}"
    if "interval" in schedule:
        _timestamp(schedule["anchor_date"])
        interval = schedule["interval"]
        if isinstance(interval, str):
            if not re.fullmatch(r"P[0-9YMWDTHS.]{1,60}", interval):
                raise ValueError("Unsafe interval")
            duration = interval
        elif type(interval) in (int, float):
            duration = f"{interval} seconds"
        else:
            raise ValueError("Invalid interval")
        IntervalSchedule.model_validate(schedule)
        return f"Every {duration} from {schedule['anchor_date']}, {zone}"
    # Don't display arbitrary iCalendar text or multiline instructions.
    if not re.fullmatch(r"(?:RRULE:)?FREQ=[A-Z0-9=;,+-]{1,150}", schedule["rrule"]):
        raise ValueError("Unsupported recurrence rule")
    rule = RRuleSchedule.model_validate(schedule)
    return f"Recurrence {rule.rrule}, {zone}"


def _check_scope(
    row: dict[str, Any], grant: Grant, deployment_id: UUID, *, parent: bool = False
) -> None:
    for key, expected in (
        ("workspace_id", grant.workspace),
        ("account_id", grant.account),
    ):
        if key in row and row[key] != str(expected):
            raise ValueError("Unexpected workspace")
    if row["id" if parent else "deployment_id"] != str(deployment_id):
        raise ValueError("Unexpected deployment")


def _id(row: dict[str, Any]) -> str:
    value = row["id"]
    parsed = UUID(value)
    if not parsed.int or str(parsed) != value:
        raise ValueError("Invalid identifier")
    return value


@dataclass(frozen=True, repr=False)
class Schedule:
    deployment_id: UUID
    deployment_name: str
    deployment_updated: str
    paused: bool
    disabled: bool
    schedule_id: UUID
    slug: str | None
    cadence: str
    active: bool
    active_siblings: frozenset[str]
    updates: dict[str, str]

    def result(self, grant: Grant, *, changed: bool) -> WriteResult:
        return WriteResult(
            object_id=self.schedule_id,
            state={
                "changed": changed,
                "active": self.active,
                "deployment_id": str(self.deployment_id),
                "paused": self.paused,
                "disabled": self.disabled,
            },
            ui_url=HttpUrl(
                f"https://app.prefect.cloud/account/{grant.account}/workspace/{grant.workspace}/deployments/deployment/{self.deployment_id}"
            ),
        )


async def read_schedule(
    client: httpx.AsyncClient,
    grant: Grant,
    deployment_id: UUID,
    schedule_id: UUID,
    *,
    readback: bool = False,
) -> Schedule:
    # The individual GET can cache scheduler tracking timestamps. Review fresh
    # rows via the filter. The guarded write invalidates the GET on commit.
    if readback:
        response = await client.get(f"deployments/{deployment_id}")
    else:
        response = await client.post(
            "deployments/filter",
            json={
                "deployments": {"id": {"any_": [str(deployment_id)]}},
                "limit": 1,
            },
        )
    if response.status_code == 403:
        raise Rejected("permission", "see_deployments")
    if response.status_code != 200:
        raise ValueError("Expected deployment details")
    dep = response.json()
    if not readback:
        if not isinstance(dep, list) or len(dep) != 1:
            raise Rejected("rule", "one visible deployment in this workspace")
        dep = dep[0]
    _check_scope(dep, grant, deployment_id, parent=True)
    if type(dep["paused"]) is not bool or type(dep["disabled"]) is not bool:
        raise ValueError("Invalid deployment")
    _timestamp(dep["updated"])
    rows = dep["schedules"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= _MAX_SCHEDULES:
        raise Rejected("rule", "a bounded schedule preview")
    updates = {}
    active_siblings = set()
    target = None
    for row in rows:
        _check_scope(row, grant, deployment_id)
        key = _id(row)
        if key in updates or type(row["active"]) is not bool:
            raise ValueError("Ambiguous schedule")
        _timestamp(row["updated"])
        updates[key] = row["updated"]
        if key == str(schedule_id):
            target = row
        elif row["active"]:
            active_siblings.add(key)
    if target is None:
        raise Rejected("rule", "a current schedule on this deployment")
    slug = target["slug"]
    return Schedule(
        deployment_id,
        confirmation_label(dep["name"]),
        dep["updated"],
        dep["paused"],
        dep["disabled"],
        schedule_id,
        confirmation_label(slug) if slug is not None else None,
        _cadence(target["schedule"]),
        target["active"],
        frozenset(active_siblings),
        updates,
    )


@dataclass(frozen=True, repr=False)
class Impact:
    updates: dict[str, str]
    target: int
    siblings: int
    unattributed: int
    earliest: datetime | None


async def read_impact(
    client: httpx.AsyncClient, grant: Grant, target: Schedule
) -> Impact:
    cutoff = datetime.now(timezone.utc)
    response = await client.post(
        "flow_runs/filter",
        json={
            "flow_runs": {
                "deployment_id": {"any_": [str(target.deployment_id)]},
                "state": {"type": {"any_": ["SCHEDULED"]}},
                "next_scheduled_start_time": {"after_": cutoff.isoformat()},
            },
            "limit": _PAGE_SIZE,
            "offset": 0,
        },
    )
    if response.status_code == 403:
        raise Rejected("permission", "see_flows")
    if (
        response.status_code != 200
        or "content-range" in response.headers
        or "next" in response.links
    ):
        raise ValueError("Expected complete scheduled runs")
    runs = response.json()
    # The list endpoint does not advertise a total. A full page is ambiguous.
    if not isinstance(runs, list) or len(runs) >= _PAGE_SIZE:
        raise Rejected("rule", "a complete single page of future scheduled runs")

    updates = {}
    seen = set()
    own = siblings = unattributed = 0
    earliest = None
    for run in runs:
        _check_scope(run, grant, target.deployment_id)
        key = _id(run)
        if (
            key in seen
            or run["state_type"] != "SCHEDULED"
            or not isinstance(run["state_name"], str)
            or not run["state_name"]
            or type(run["auto_scheduled"]) is not bool
            or type(run["run_count"]) is not int
            or run["run_count"] < 0
        ):
            raise ValueError("Inconsistent scheduled run")
        state = run.get("state")
        if state is not None and (
            state["type"] != run["state_type"] or state["name"] != run["state_name"]
        ):
            raise ValueError("Inconsistent scheduled state")
        seen.add(key)
        scheduled = _timestamp(run["next_scheduled_start_time"])
        if (
            scheduled <= cutoff
            or not run["auto_scheduled"]
            or run["run_count"] != 0
            or run["state_name"] == "AwaitingConcurrencySlot"
        ):
            continue
        earliest = min(earliest, scheduled) if earliest is not None else scheduled
        _timestamp(run["updated"])
        updates[key] = run["updated"]
        creator = run.get("created_by")
        if creator is not None and not isinstance(creator, dict):
            raise ValueError("Invalid creator")
        source = (
            creator.get("id") if creator and creator.get("type") == "SCHEDULE" else None
        )
        if source == str(target.schedule_id):
            own += 1
        elif source in target.updates:
            siblings += 1
        else:
            unattributed += 1
    return Impact(updates, own, siblings, unattributed, earliest)


async def set_active(
    client: httpx.AsyncClient,
    grant: Grant,
    target: Schedule,
    impact: Impact,
    active: bool,
) -> WriteResult:
    if grant.expires <= time.time():
        raise Rejected("permission", "current individual Cloud session")
    if impact.earliest is not None and impact.earliest <= datetime.now(timezone.utc):
        raise Rejected("rule", "a fresh schedule preview and new confirmation")
    response = await client.post(
        f"deployments/{target.deployment_id}/schedules/{target.schedule_id}/set_active_if_unchanged",
        json={
            "active": active,
            "expected_deployment_updated": target.deployment_updated,
            "expected_schedule_updates": target.updates,
            "expected_run_updates": impact.updates,
        },
    )
    if response.status_code == 403:
        raise Rejected("permission", "change deployment schedules")
    if response.status_code in {404, 405}:
        raise Rejected("rule", "access to guarded schedule changes on this deployment")
    if response.status_code in {400, 409, 422}:
        raise Rejected("rule", "a fresh schedule preview and new confirmation")
    if response.status_code != 204 or response.content:
        raise ValueError("Unknown schedule change outcome")
    try:
        current = await read_schedule(
            client, grant, target.deployment_id, target.schedule_id, readback=True
        )
    except Rejected:
        raise ValueError("Unverified schedule change") from None
    # Resetting scheduling coverage can advance all schedule revisions. A
    # stale GET or a different configuration cannot verify this operation.
    key = str(target.schedule_id)
    if (
        current != replace(target, active=active, updates=current.updates)
        or current.updates.keys() != target.updates.keys()
        or _timestamp(current.updates[key]) <= _timestamp(target.updates[key])
    ):
        raise ValueError("Unverified schedule change")
    return current.result(grant, changed=True)
