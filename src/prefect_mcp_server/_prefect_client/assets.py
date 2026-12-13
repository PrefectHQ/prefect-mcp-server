"""Cloud asset catalog and flow run lineage."""

from datetime import datetime, timedelta, timezone
from typing import Any, cast
from urllib.parse import unquote, urlsplit
from uuid import UUID

import httpx
from fastmcp.exceptions import ToolError

from prefect_mcp_server._prefect_client.cloud_reads import cloud_workspace
from prefect_mcp_server.types import AssetInfo, AssetsResult


def _page_token(link: str | None) -> str | None:
    if not link:
        return None
    # Use only the opaque cursor. Never send credentials to a returned URL.
    # The token can include literal '+' characters in its base64 encoding.
    for pair in urlsplit(link).query.split("&"):
        name, _, value = pair.partition("=")
        if name == "page-token" and value:
            return unquote(value)
    raise ToolError("Cloud returned an invalid asset page token.")


def _local_run(event: dict[str, Any], workspace: str) -> str | None:
    if event.get("originating_workspace_id") not in (None, workspace):
        return None
    return event.get("flow_run_id")


def _safe_key(key: str) -> bool:
    # Keys can look like connection URLs. Do not expose embedded credentials.
    try:
        parts = urlsplit(key)
    except ValueError:
        return False
    return parts.username is None and not parts.query and not parts.fragment


def _summary(item: dict[str, Any], workspace: str) -> AssetInfo:
    key = item["key"]
    return {
        "key": key if _safe_key(key) else "[redacted]",
        "latest_materialization_flow_run_id": _local_run(
            item.get("latest_materialization") or {}, workspace
        ),
        "latest_reference_flow_run_id": _local_run(
            item.get("latest_reference") or {}, workspace
        ),
    }


async def get_assets(
    *,
    workspace_id: UUID | None,
    asset_key: str | None,
    page_token: str | None,
    since: datetime | None,
    until: datetime | None,
    offset: int,
    limit: int,
) -> AssetsResult:
    if asset_key is None and (since or until or offset):
        raise ToolError("Run history filters require an asset_key.")
    if asset_key is not None and page_token:
        raise ToolError("A page_token is only valid when listing assets.")
    if asset_key is not None and not _safe_key(asset_key):
        raise ToolError("Provide an asset key without credentials or query strings.")
    until = until or datetime.now(timezone.utc)
    since = since or until - timedelta(days=7)
    if since > until:
        raise ToolError("The start of the history window must precede its end.")

    async with cloud_workspace(workspace_id) as client:
        workspace = urlsplit(str(client.api_url)).path.rstrip("/").split("/")[-1]

        async def read(path: str, **params: Any) -> Any:
            try:
                if path == "/assets/filter":
                    response = await client.request(
                        "POST", cast(Any, path), json={"limit": limit}
                    )
                else:
                    response = await client.request(
                        "GET", cast(Any, path), params=params
                    )
                response.raise_for_status()
                return response.json()
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 404:
                    if path == "/assets/key" and "Asset not found" in exc.response.text:
                        raise ToolError("Asset not found.") from None
                    raise ToolError("Assets are not available on this plan.") from None
                if exc.response.status_code == 403:
                    raise ToolError("Asset access or page token denied.") from None
                raise ToolError("Cloud could not read assets.") from None
            except httpx.RequestError:
                raise ToolError("Could not connect to Cloud to read assets.") from None

        if asset_key is None:
            catalog = (
                await read("/assets/filter/next", **{"page-token": page_token})
                if page_token
                else await read("/assets/filter")
            )
            return {
                "assets": [_summary(item, workspace) for item in catalog["assets"]],
                "next_page_token": _page_token(catalog.get("next_page")),
                "runs": None,
            }

        item = await read("/assets/key", key=asset_key)
        window = {
            "key": asset_key,
            "since": since.isoformat(),
            "until": until.isoformat(),
        }

        async def runs(path: str, *, producers: bool) -> list[str]:
            events = await read(path, **window)
            # Several tasks in one flow can reference the same asset. Retain
            # the first occurrence in the server's newest-first ordering.
            return list(
                dict.fromkeys(
                    run
                    for event in events
                    if (not producers or event["status"] == "succeeded")
                    and (run := _local_run(event, workspace))
                )
            )

        producers = await runs("/assets/materializations", producers=True)
        consumers = await runs("/assets/references", producers=False)
        end = offset + limit
        return {
            "assets": [_summary(item, workspace)],
            "next_page_token": None,
            "runs": {
                "since": window["since"],
                "until": window["until"],
                "producer_flow_run_ids": producers[offset:end],
                "downstream_flow_run_ids": consumers[offset:end],
                "next_offset": end
                if max(len(producers), len(consumers)) > end
                else None,
            },
        }
