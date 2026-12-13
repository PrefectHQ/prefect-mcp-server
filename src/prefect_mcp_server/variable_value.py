"""In-client entry and confirmation for one non-secret variable value."""

import hashlib
import json
import re
import secrets
from typing import Any
from uuid import UUID

import logfire
from fastmcp import Context
from fastmcp.exceptions import ToolError

from prefect_mcp_server._prefect_client.deployment_runs import (
    Rejected,
    authorize_configuration,
)
from prefect_mcp_server._prefect_client.variable_value import (
    encode,
    exact_number,
    read_variable,
    replace_value,
)
from prefect_mcp_server.confirmation import ClientConfirmationError, ask_client
from prefect_mcp_server.writes import WriteResult, reject_write

_SENSITIVE = re.compile(
    r"secret|password|token|credential|(?:api|private|access)[_-]?key|authorization",
    re.IGNORECASE,
)


def _fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs) or any(_SENSITIVE.search(k) for k in fields):
        raise ValueError("Ambiguous or sensitive object")
    return fields


def _check_json(value: Any) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            _check_json(key)
            _check_json(item)
    elif isinstance(value, list):
        for item in value:
            _check_json(item)
    elif isinstance(value, str):
        if "\x00" in value:
            raise ValueError("Invalid text")
    elif isinstance(value, int) and not -(2**63) <= value < 2**64:
        raise ValueError("Integer outside the supported range")


def _parse_value(raw: str) -> str:
    try:
        if len(raw) <= 5000:
            value = json.loads(raw, object_pairs_hook=_fields, parse_float=exact_number)
            encoded = encode(value)
            # Reject characters the database cannot store before confirmation.
            if len(encoded.encode("utf-8")) <= 5000:
                _check_json(value)
                return encoded
    except (ValueError, RecursionError):
        pass
    raise Rejected("rule", "valid non-secret JSON within the variable size limit")


async def set_variable_value(
    ctx: Context, workspace_id: UUID, variable_id: UUID
) -> WriteResult:
    """Ask a person to replace a non-secret variable value in the client.

    The person supplies JSON and separately confirms it. Never request a value
    in chat. Do not retry an unverified change.
    """
    dispatched = False
    try:
        if not all(isinstance(i, UUID) and i.int for i in (workspace_id, variable_id)):
            raise Rejected("rule", "explicit workspace and variable IDs")
        if ctx.is_background_task is not False:
            raise Rejected("rule", "interactive confirmation required")

        grant = await authorize_configuration(ctx, workspace_id)
        async with grant.client() as client:
            target = await read_variable(client, variable_id)
            if _SENSITIVE.search(target.name):
                raise Rejected("rule", "a non-secret variable")
            label = (
                f"{grant.confirmation_workspace}\n"
                f'Variable "{target.name}" ({variable_id})\nRevision {target.updated}'
            )
            raw = await ask_client(
                ctx,
                f"{label}\nEnter one replacement value as JSON. Quote strings. "
                "Never enter secrets. Workspace users and event consumers can see "
                "variable values. Dismiss to leave the variable unchanged.",
            )
            encoded = _parse_value(raw)
            changed = not target.has_value(encoded)
            if changed:
                # Bind the second prompt to the input without displaying it again.
                code = hashlib.sha256(
                    secrets.token_bytes(16)
                    + grant.actor.bytes
                    + grant.session.bytes
                    + grant.grant_id.bytes
                    + label.encode()
                    + encoded.encode()
                ).hexdigest()[:12]
                reply = await ask_client(
                    ctx,
                    f"{label}\nReplace the entire value with the JSON you just entered? "
                    "This may affect running and future workflows. The name and tags "
                    f"will stay the same. Type SET-{code} to confirm or dismiss.",
                )
                if reply != f"SET-{code}":
                    raise ClientConfirmationError(
                        "Explicit confirmation required. No write was submitted."
                    )
            if grant != await authorize_configuration(ctx, workspace_id):
                raise Rejected("rule", "unchanged authorization required")
            if target != await read_variable(client, variable_id):
                raise Rejected("rule", "fresh variable confirmation required")
            if not changed:
                return target.result(grant, changed=False)
            dispatched = True
            return await replace_value(client, grant, target, encoded)
    except ClientConfirmationError:
        raise
    except Rejected as exc:
        kind, reason = exc.kind, exc.reason
    except Exception:
        kind = "unknown" if dispatched else "rule"
        reason = "authorization or variable could not be verified"

    if kind == "unknown":
        logfire.error("Cloud variable change outcome unknown")
        raise ToolError(
            "The variable update could not be verified. Do not retry. Check the variable."
        )
    reject_write(kind, reason)
