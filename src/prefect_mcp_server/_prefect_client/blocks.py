"""Masked block document reads."""

from typing import Any
from uuid import UUID

from prefect.exceptions import ObjectNotFound

from prefect_mcp_server._prefect_client.client import get_prefect_client
from prefect_mcp_server.types import BlockInfo, BlocksResult

_JSON_TYPES = {"object", "array", "string", "number", "integer", "boolean", "null"}


def _schema_summary(fields: dict[str, Any]) -> dict[str, Any]:
    """Expose field structure only. Even a secret field can have a plain default."""
    properties = {}
    for name, spec in fields.get("properties", {}).items():
        kind = spec.get("type") if isinstance(spec, dict) else None
        properties[name] = (
            {"type": kind} if isinstance(kind, str) and kind in _JSON_TYPES else {}
        )
    return {
        "properties": properties,
        "required": [
            name
            for name in fields.get("required", [])
            if isinstance(name, str) and name in properties
        ],
        "secret_fields": fields.get("secret_fields", []),
    }


async def get_blocks(
    *,
    block_document_id: UUID | None,
    limit: int,
    offset: int,
    workspace_id: UUID | None,
) -> BlocksResult:
    async with get_prefect_client(workspace_id=workspace_id) as client:
        if block_document_id is None:
            page = await client.read_block_documents(
                include_secrets=False, limit=limit + 1, offset=offset
            )
        elif offset:
            page = []
        else:
            try:
                page = [
                    await client.read_block_document(
                        block_document_id, include_secrets=False
                    )
                ]
            except ObjectNotFound:
                page = []

    blocks: list[BlockInfo] = []
    for doc in page[:limit]:
        info: BlockInfo = {
            "id": str(doc.id),
            "name": doc.name,
            "block_type_id": str(doc.block_type_id),
            "block_type_name": doc.block_type.name
            if doc.block_type
            else doc.block_type_name,
            "block_schema_id": str(doc.block_schema_id),
        }
        if block_document_id is not None and doc.block_schema is not None:
            fields = doc.block_schema.fields
            info["schema"] = _schema_summary(fields)
            # Prefect can leave part of a masked value visible. Hide the whole
            # property for nested paths and wildcard secrets as well.
            hidden = {path.split(".", 1)[0] for path in fields.get("secret_fields", [])}
            # An inline child can contain secrets absent from the parent schema.
            hidden.update(doc.block_document_references)
            hidden.update(
                name
                for name, spec in fields.get("properties", {}).items()
                if isinstance(spec, dict)
                and (spec.get("writeOnly") is True or spec.get("format") == "password")
            )
            info["data"] = {
                key: "********" if "*" in hidden or key in hidden else value
                for key, value in doc.data.items()
            }
        blocks.append(info)
    return {
        "success": True,
        "blocks": blocks,
        "next_offset": offset + limit if len(page) > limit else None,
        "error": None,
    }
