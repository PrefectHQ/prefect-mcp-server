"""Read a specific pause and submit a single guarded Cloud resume."""

import hashlib
import json
import re
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

import httpx
from prefect.input import keyset_from_base_key
from pydantic import HttpUrl

from prefect_mcp_server._prefect_client.deployment_runs import (
    Grant,
    Rejected,
    confirmation_label,
)
from prefect_mcp_server.writes import WriteResult

_UNSUPPORTED = "one required boolean named approved or value, without defaults"
_PAUSED = "a current pause on the selected flow run"


@dataclass(frozen=True, repr=False)
class Pause:
    run_id: UUID
    run_name: str
    state_id: UUID
    reschedule: bool
    expires: float | None
    pause_key: str | None
    field: str | None
    schema_sha256: str | None


def _unique_keys(items: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(items)
    if len(obj) != len(items):
        raise Rejected("rule", _UNSUPPORTED)
    return obj


def _field(raw: bytes) -> str:
    """Admit only a single explicit boolean. Never render schema text."""
    schema = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys)
    allowed = {"type", "title", "required", "properties", "additionalProperties"}
    if (
        not isinstance(schema, dict)
        or schema.keys() - allowed
        or schema.get("type") != "object"
        or not isinstance(schema.get("title", ""), str)
        or schema.get("additionalProperties", False) is not False
        or schema.get("required") not in (["approved"], ["value"])
    ):
        raise Rejected("rule", _UNSUPPORTED)
    field = schema["required"][0]
    properties = schema.get("properties")
    if not isinstance(properties, dict) or properties.keys() != {field}:
        raise Rejected("rule", _UNSUPPORTED)
    node = properties[field]
    if (
        not isinstance(node, dict)
        or node.keys() - {"title", "type"}
        or node.get("type") != "boolean"
        or node.get("title", field.title()) != field.title()
    ):
        raise Rejected("rule", _UNSUPPORTED)
    return field


async def _schema(client: httpx.AsyncClient, run_id: UUID, key: str) -> bytes:
    # The normal HTTPX client logs the URL at INFO, including the private
    # pause key. Use its configured request and send directly via transport.
    request = client.build_request("GET", f"flow_runs/{run_id}/input/{key}")
    async with httpx.AsyncHTTPTransport(trust_env=False) as transport:
        response = await transport.handle_async_request(request)
        try:
            if response.status_code == 403:
                raise Rejected("permission", "see_flows")
            if response.status_code != 200:
                raise Rejected("rule", "available pause input schema")
            raw = bytearray()
            async for chunk in response.aiter_bytes():
                if len(raw) + len(chunk) > 16 * 1024:
                    raise Rejected("rule", _UNSUPPORTED)
                raw.extend(chunk)
            return bytes(raw)
        finally:
            await response.aclose()


async def read_pause(client: httpx.AsyncClient, run_id: UUID) -> Pause:
    response = await client.get(f"flow_runs/{run_id}")
    if response.status_code == 403:
        raise Rejected("permission", "see_flows")
    run = response.raise_for_status().json()
    if run.get("id") != str(run_id) or run.get("state_type") != "PAUSED":
        raise Rejected("rule", _PAUSED)
    run_name = confirmation_label(run.get("name"))
    state = run["state"]
    state_id = UUID(state["id"])
    details = state["state_details"]
    reschedule = details["pause_reschedule"]
    if (
        not state_id.int
        or run["state_id"] != str(state_id)
        or state["type"] != "PAUSED"
        or details["flow_run_id"] != str(run_id)
        or details.get("task_run_id") is not None
        or not isinstance(reschedule, bool)
        or state["name"] != ("Suspended" if reschedule else "Paused")
    ):
        raise Rejected("rule", _PAUSED)
    expires = None
    if details.get("pause_timeout") is not None:
        timeout = datetime.fromisoformat(
            details["pause_timeout"].replace("Z", "+00:00")
        )
        if timeout.tzinfo is None or timeout.timestamp() <= time.time():
            raise Rejected("rule", _PAUSED)
        expires = timeout.timestamp()

    pause_key = details.get("pause_key")
    keys = details["run_input_keyset"]
    field = digest = None
    if keys is not None:
        if not isinstance(pause_key, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]{1,160}", pause_key
        ):
            raise Rejected("rule", "a verifiable pause input key")
        # Flow-authored keysets cannot select an arbitrary input, response or
        # description. Older keysets omit the optional description key.
        expected = keyset_from_base_key(f"{state['name'].lower()}-{pause_key}")
        if keys != expected and keys != {
            "schema": expected["schema"],
            "response": expected["response"],
        }:
            raise Rejected("rule", "a verifiable pause input key")
        raw = await _schema(client, run_id, expected["schema"])
        field = _field(raw)
        digest = hashlib.sha256(raw).hexdigest()
    return Pause(
        run_id, run_name, state_id, reschedule, expires, pause_key, field, digest
    )


def _verify_state(state: dict[str, Any], pause: Pause) -> UUID:
    state_id = UUID(state["id"])
    if (
        not state_id.int
        or state_id == pause.state_id
        or state["type"] != ("SCHEDULED" if pause.reschedule else "RUNNING")
        or state["state_details"]["flow_run_id"] != str(pause.run_id)
        or state["state_details"].get("task_run_id") is not None
    ):
        raise ValueError("Unverified flow run transition")
    return state_id


async def resume(
    client: httpx.AsyncClient, grant: Grant, pause: Pause, inputs: dict[str, bool]
) -> WriteResult:
    if grant.expires <= time.time():
        raise Rejected("permission", "current individual Cloud session")
    if pause.expires is not None and pause.expires <= time.time():
        raise Rejected("rule", _PAUSED)
    expected_fields = {pause.field} if pause.field is not None else set()
    if inputs.keys() != expected_fields or any(
        not isinstance(value, bool) for value in inputs.values()
    ):
        raise Rejected("rule", _UNSUPPORTED)
    # Older servers can ignore extra fields on the ordinary resume endpoint.
    # Only a route that requires the precondition may receive a response.
    response = await client.post(
        f"flow_runs/{pause.run_id}/resume_if_unchanged",
        json={
            "run_input": inputs,
            "expected_pause": {
                "state_id": str(pause.state_id),
                "schema_sha256": pause.schema_sha256,
            },
        },
    )
    if response.status_code == 403:
        raise Rejected("permission", "run_flows")
    if response.status_code in {404, 405}:
        raise Rejected("rule", "support for resuming this exact pause")
    if response.status_code in {400, 409, 422}:
        raise Rejected("rule", "a matching pause and valid input")
    result = response.raise_for_status().json()
    if result["status"] in {"ABORT", "WAIT", "REJECT"}:
        raise Rejected(
            "rule", "pause input validation or orchestration declined the resume"
        )
    if (
        response.status_code not in {200, 201}
        or result["status"] != "ACCEPT"
        or result["details"]["type"] != "accept_details"
    ):
        raise ValueError("Unverified resume")
    state_id = _verify_state(result["state"], pause)
    # The live state can be visible before history catches up. A fast flow
    # can also advance again before we read it. In either case require the
    # exact accepted state ID and never replay the POST.
    current = (await client.get(f"flow_runs/{pause.run_id}")).raise_for_status().json()
    if current["id"] != str(pause.run_id):
        raise ValueError("Unexpected flow run")
    if current["state_id"] == str(state_id):
        if current["state_type"] != result["state"]["type"]:
            raise ValueError("Inconsistent flow run state")
        saved = current["state"]
    else:
        history = await client.get(f"flow_run_states/{state_id}")
        saved = history.raise_for_status().json()
    if _verify_state(saved, pause) != state_id:
        raise ValueError("Unverified saved state")
    return WriteResult(
        object_id=pause.run_id,
        state={"type": result["state"]["type"], "state_id": str(state_id)},
        ui_url=HttpUrl(
            f"https://app.prefect.cloud/account/{grant.account}/workspace/{grant.workspace}/runs/flow-run/{pause.run_id}"
        ),
    )
