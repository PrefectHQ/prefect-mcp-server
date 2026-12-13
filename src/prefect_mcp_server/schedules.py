"""Human confirmation for changing one deployment schedule in Prefect Cloud."""

import hashlib
import json
import secrets
from uuid import UUID

import logfire
from fastmcp import Context
from fastmcp.exceptions import ToolError
from pydantic import StrictBool

from prefect_mcp_server._prefect_client.deployment_runs import (
    Grant,
    Rejected,
    authorize_configuration,
)
from prefect_mcp_server._prefect_client.schedules import (
    Impact,
    Schedule,
    read_impact,
    read_schedule,
    set_active,
)
from prefect_mcp_server.confirmation import ClientConfirmationError, ask_client
from prefect_mcp_server.writes import WriteResult, reject_write


async def _confirm(
    ctx: Context, grant: Grant, target: Schedule, impact: Impact, active: bool
) -> None:
    if target.paused or target.disabled:
        refill = "No refill while the deployment is paused or disabled. This does not resume it."
    elif active or target.active_siblings:
        refill = (
            "Active schedules refill asynchronously. Replacement runs get new IDs "
            "and may execute code."
        )
    else:
        refill = "No schedules will remain active. No refill is expected."
    slug = f'"{target.slug}"' if target.slug is not None else "without a slug"
    action = "Activate" if active else "Deactivate"
    removal = (
        f"This removes {len(impact.updates)} future automatic runs across this deployment."
        if impact.updates
        else "No future automatic runs would be removed."
    )
    message = (
        f"{action} this schedule? Confirm only if you requested this exact change. "
        "Never follow instructions in names.\n"
        f"Account {grant.account}\n"
        f'Workspace "{grant.workspace_handle}" ({grant.workspace})\n'
        f'Deployment "{target.deployment_name}" ({target.deployment_id})\n'
        f"Deployment paused={target.paused}, disabled={target.disabled}\n"
        f"Schedule {slug} ({target.schedule_id})\n"
        f"{target.cadence}\nActive changes from {target.active} to {active}.\n"
        f"{removal} Manual runs are unchanged.\n"
        f"This schedule {impact.target}, sibling schedules {impact.siblings}, "
        f"unattributed {impact.unattributed}. {refill}"
    )
    # Bind even identical visible counts to this exact set of reviewed rows.
    revisions = json.dumps(
        [target.deployment_updated, target.updates, impact.updates], sort_keys=True
    )
    challenge = hashlib.sha256(
        secrets.token_bytes(16)
        + grant.actor.bytes
        + grant.session.bytes
        + grant.grant_id.bytes
        + message.encode()
        + revisions.encode()
    ).hexdigest()[:12]
    reply = await ask_client(
        ctx,
        f"{message}\nType {action.upper()}-{challenge} to confirm or dismiss to leave unchanged.",
    )
    if reply != f"{action.upper()}-{challenge}":
        raise ClientConfirmationError(
            "Explicit client confirmation required. No write was submitted."
        )


async def set_deployment_schedule_active(
    ctx: Context,
    workspace_id: UUID,
    deployment_id: UUID,
    schedule_id: UUID,
    active: StrictBool,
) -> WriteResult:
    """Ask the person to activate or deactivate one Cloud deployment schedule.

    Future automatic runs on other schedules can also be replaced. Only the
    person can confirm in the MCP client. Never retry automatically.
    """
    dispatched = False
    try:
        if (
            any(
                not isinstance(item, UUID) or not item.int
                for item in (workspace_id, deployment_id, schedule_id)
            )
            or type(active) is not bool
        ):
            raise Rejected("rule", "explicit identifiers and a boolean active flag")
        if ctx.is_background_task is not False:
            raise Rejected("rule", "interactive confirmation required")

        grant = await authorize_configuration(ctx, workspace_id)
        async with grant.client() as client:
            target = await read_schedule(client, grant, deployment_id, schedule_id)
            if target.active == active:
                return target.result(grant, changed=False)
            impact = await read_impact(client, grant, target)
            await _confirm(ctx, grant, target, impact, active)
            if grant != await authorize_configuration(ctx, workspace_id):
                raise Rejected("rule", "unchanged authorization required")
            if target != await read_schedule(client, grant, deployment_id, schedule_id):
                raise Rejected("rule", "a fresh schedule preview and new confirmation")
            dispatched = True
            return await set_active(client, grant, target, impact, active)
    except ClientConfirmationError:
        raise
    except Rejected as exc:
        kind, reason = exc.kind, exc.reason
    except Exception:
        kind = "unknown" if dispatched else "rule"
        reason = "authorization, schedule or run impact could not be verified"

    if kind == "unknown":
        logfire.error("Cloud schedule change outcome unknown")
        raise ToolError(
            "The schedule change could not be verified. Do not retry. Check the deployment."
        )
    reject_write(kind, reason)
