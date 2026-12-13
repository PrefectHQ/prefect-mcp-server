"""Read Cloud deployment history without exposing configuration values."""

from typing import Any, cast
from uuid import UUID

import httpx
from fastmcp.exceptions import ToolError
from pydantic import JsonValue

from prefect_mcp_server._prefect_client.cloud_reads import cloud_workspace
from prefect_mcp_server.types import DeploymentVersionChange, DeploymentVersionsResult

# Never return arbitrary keys, parameters, job variables or source credentials.
_VERSION_FIELDS = (
    "version_info",
    "description",
    "tags",
    "labels",
    "entrypoint",
    "pull_steps",
    "parameters",
    "parameter_openapi_schema",
    "enforce_parameter_schema",
    "work_queue_id",
    "work_queue_name",
    "work_pool_name",
    "job_variables",
)


def _same_json(left: JsonValue, right: JsonValue) -> bool:
    # Python equates True with 1 and False with 0, even inside lists and dicts.
    pending = [(left, right)]
    while pending:
        a, b = pending.pop()
        if isinstance(a, dict) and isinstance(b, dict):
            if a.keys() != b.keys():
                return False
            pending.extend((value, b[key]) for key, value in a.items())
        elif isinstance(a, list) and isinstance(b, list):
            if len(a) != len(b):
                return False
            pending.extend(zip(a, b))
        elif isinstance(a, bool) != isinstance(b, bool) or a != b:
            return False
    return True


def _change(
    version: dict[str, Any], previous: dict[str, Any] | None
) -> DeploymentVersionChange:
    return {
        "version_id": version["id"],
        "created": version["created"],
        "compared_to_id": previous["id"] if previous else None,
        "compared_to_created": previous["created"] if previous else None,
        "changed_fields": [
            key
            for key in _VERSION_FIELDS
            if not _same_json(version.get(key), previous.get(key))
        ]
        if previous
        else None,
    }


async def get_deployment_versions(
    *,
    deployment_id: UUID,
    from_version_id: UUID | None,
    to_version_id: UUID | None,
    page: int,
    limit: int,
    workspace_id: UUID | None,
) -> DeploymentVersionsResult:
    if (from_version_id is None) != (to_version_id is None):
        raise ToolError("Provide both from_version_id and to_version_id to compare.")

    path = f"/deployments/{deployment_id}/versions"
    try:
        async with cloud_workspace(workspace_id) as client:
            if from_version_id is not None:
                versions = []
                for version_id in (from_version_id, to_version_id):
                    response = await client.request(
                        "GET", cast(Any, f"{path}/{version_id}")
                    )
                    response.raise_for_status()
                    versions.append(response.json())
                return {
                    "versions": [_change(versions[1], versions[0])],
                    "next_page": None,
                }

            async def read_page(number: int, size: int) -> dict[str, Any]:
                response = await client.request(
                    "POST",
                    cast(Any, f"{path}/paginate"),
                    json={"page": number, "limit": size},
                )
                response.raise_for_status()
                return response.json()

            history = await read_page(page, limit)
            versions = history["results"]
            next_page = page + 1 if page < history["pages"] else None
            # Changing the limit changes page numbers. Keep the next page's
            # offset and fetch only its first version for the comparison.
            older = []
            if versions and next_page is not None:
                older = (await read_page(page * limit + 1, size=1))["results"]
            previous = versions[1:] + (older[:1] or [None])
            return {
                "versions": [_change(v, p) for v, p in zip(versions, previous)],
                "next_page": next_page,
            }
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            raise ToolError("Deployment or deployment version not found.") from None
        if exc.response.status_code == 403:
            raise ToolError("Permission to read deployments is required.") from None
        raise ToolError("Cloud could not read deployment versions.") from None
