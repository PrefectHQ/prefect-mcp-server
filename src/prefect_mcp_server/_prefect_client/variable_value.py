"""Cloud transport for replacing the value of an existing workspace variable."""

import json
import math
import re
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
from pydantic import HttpUrl

from prefect_mcp_server._prefect_client.deployment_runs import (
    Grant,
    Rejected,
    _comparable_inputs,
    parse_timestamp,
)
from prefect_mcp_server.writes import WriteResult


@dataclass(frozen=True, repr=False)
class Variable:
    id: UUID
    name: str
    updated: str
    tags: tuple[str, ...]
    comparable_value: object

    def has_value(self, encoded: str) -> bool:
        return self.comparable_value == _comparable_inputs(encoded)

    def result(self, grant: Grant, *, changed: bool) -> WriteResult:
        return WriteResult(
            object_id=self.id,
            state={"changed": changed, "updated": self.updated},
            ui_url=HttpUrl(
                f"https://app.prefect.cloud/account/{grant.account}/workspace/{grant.workspace}/variables"
            ),
        )


def exact_number(raw: str) -> float:
    number = float(raw)
    if not math.isfinite(number) or Decimal(str(number)) != Decimal(raw):
        raise ValueError("Number cannot round-trip")
    return number


def encode(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
    )


async def read_variable(client: httpx.AsyncClient, variable_id: UUID) -> Variable:
    response = await client.get(f"variables/{variable_id}")
    if response.status_code == 403:
        raise Rejected("permission", "read_variables")
    if response.status_code != 200:
        raise Rejected("rule", "an accessible workspace variable")
    row = response.json(parse_float=exact_number)
    if (
        row["id"] != str(variable_id)
        or not re.fullmatch(r"[a-z0-9]+(?:[_-]+[a-z0-9]+)*", row["name"])
        or len(row["name"]) > 255
        or not isinstance(row["tags"], list)
        or not all(isinstance(t, str) for t in row["tags"])
    ):
        raise Rejected("rule", "a verifiable workspace variable")
    parse_timestamp(row["updated"])
    if not row["updated"].endswith(("Z", "+00:00")):
        raise Rejected("rule", "a UTC variable revision")
    return Variable(
        variable_id,
        row["name"],
        row["updated"],
        tuple(row["tags"]),
        _comparable_inputs(encode(row["value"])),
    )


async def replace_value(
    client: httpx.AsyncClient, grant: Grant, target: Variable, encoded: str
) -> WriteResult:
    if grant.expires <= time.time():
        raise Rejected("permission", "current individual Cloud session")
    response = await client.post(
        f"variables/{target.id}/set_value_if_unchanged",
        json={"expected_updated": target.updated, "value": json.loads(encoded)},
    )
    if response.status_code == 403:
        raise Rejected("permission", "write_variables")
    if response.status_code in {404, 405}:
        raise Rejected("rule", "access to guarded updates for this variable")
    if response.status_code in {409, 415, 422}:
        raise Rejected("rule", "a valid value and a fresh variable confirmation")
    if response.status_code != 204 or response.content:
        raise ValueError("Unverified update")
    try:
        current = await read_variable(client, target.id)
    except Rejected:
        # Even a permission error on readback can follow a successful write.
        raise ValueError("Unverified update") from None
    if (
        current.name != target.name
        or current.tags != target.tags
        or not current.has_value(encoded)
        or parse_timestamp(current.updated) <= parse_timestamp(target.updated)
    ):
        raise ValueError("Unverified update")
    return current.result(grant, changed=True)
