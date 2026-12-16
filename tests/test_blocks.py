from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastmcp.client import Client
from prefect.blocks.system import Secret
from prefect.client.orchestration import PrefectClient
from prefect.client.schemas.objects import BlockDocument, BlockSchema
from pydantic import SecretStr

from prefect_mcp_server._prefect_client import blocks
from prefect_mcp_server.server import build_prefect_mcp_server
from prefect_mcp_server.settings import settings


async def test_secret_block_reads_are_masked(
    prefect_client: PrefectClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(settings.experimental, "additional_tools_enabled", True)
    server = build_prefect_mcp_server(include_docs_proxy=False)
    name = f"masked-{uuid4()}"
    secret = Secret(value=SecretStr("example-sensitive-value"))
    block_id = await secret.asave(name, client=prefect_client)
    async with Client(server) as client:
        listed = (await client.call_tool("get_blocks", {})).structured_content
        assert listed
        summary = next(item for item in listed["blocks"] if item["id"] == str(block_id))
        assert summary["name"] == name
        assert summary["block_type_name"] == "Secret"
        assert "data" not in summary and "schema" not in summary

        result = await client.call_tool(
            "get_blocks", {"block_document_id": str(block_id)}
        )
        assert result.structured_content
        detail = result.structured_content["blocks"][0]
        assert detail["block_schema_id"] == summary["block_schema_id"]
        assert "value" in detail["schema"]["secret_fields"]
        assert detail["data"] == {"value": "********"}
        assert "example-sensitive-value" not in str(result)


async def test_never_requests_secrets_and_masks_nested_values(
    monkeypatch: pytest.MonkeyPatch,
):
    block_type_id = uuid4()
    schema = BlockSchema(
        block_type_id=block_type_id,
        checksum="example",
        fields={
            "secret_fields": ["credentials.password", "tokens.*"],
            "properties": {
                "credentials": {"$ref": "#/definitions/Example"},
                "tokens": {"default": {"a": "private-default"}},
                "inner": {"examples": ["private-example"]},
                "port": {"type": "integer", "description": "private-description"},
                "passphrase": {"type": "string", "writeOnly": True},
                "token": {"type": "string", "format": "password"},
                "other": {"type": ["object", "null"]},
                "custom": {"type": "private-type"},
            },
            "definitions": {
                "Example": {
                    "properties": {
                        "password": {"type": "string", "default": "private-nested"}
                    }
                },
            },
            "required": ["port"],
            "x-extension": "private-extension",
        },
    )
    doc = BlockDocument(
        name="example",
        block_schema_id=schema.id,
        block_type_id=block_type_id,
        block_schema=schema,
        block_document_references={
            "inner": {"block_document": {"id": str(uuid4())}},
        },
        data={
            "credentials": {"password": "value"},
            "tokens": {"x": "value"},
            "inner": {"value": {"token": "private-child-value"}},
            "port": 42,
            "passphrase": "private-input",
            "token": "private-token",
        },
    )
    sdk = AsyncMock()
    sdk.read_block_document.return_value = doc
    sdk.read_block_documents.return_value = [doc]

    @asynccontextmanager
    async def client(*, workspace_id):
        yield sdk

    monkeypatch.setattr(blocks, "get_prefect_client", client)
    await blocks.get_blocks(
        block_document_id=None, limit=5, offset=0, workspace_id=None
    )
    sdk.read_block_documents.assert_awaited_once_with(
        include_secrets=False, limit=6, offset=0
    )
    result = await blocks.get_blocks(
        block_document_id=doc.id, limit=5, offset=0, workspace_id=None
    )
    sdk.read_block_document.assert_awaited_once_with(doc.id, include_secrets=False)
    assert result["blocks"][0]["data"] == {
        "credentials": "********",
        "tokens": "********",
        "inner": "********",
        "port": 42,
        "passphrase": "********",
        "token": "********",
    }
    returned = result["blocks"][0]["schema"]
    assert returned["properties"]["port"] == {"type": "integer"}
    assert returned["required"] == ["port"]
    assert returned["secret_fields"] == ["credentials.password", "tokens.*"]
    assert "private-" not in str(result)
    assert doc.block_schema is not None
    assert "private-nested" in str(doc.block_schema.fields)
