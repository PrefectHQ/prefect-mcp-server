import json
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastmcp.client import Client
from mcp_types import TextContent
from prefect.client.orchestration import PrefectClient
from prefect.client.schemas.actions import ArtifactCreate
from prefect.client.schemas.objects import Artifact

from prefect_mcp_server.server import build_prefect_mcp_server
from prefect_mcp_server.settings import settings


async def test_artifacts_filter_and_page_without_returning_payloads(
    prefect_client: PrefectClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(settings.experimental, "additional_tools_enabled", True)
    server = build_prefect_mcp_server(include_docs_proxy=False)
    key = f"report-{uuid4()}"
    run_id = uuid4()
    first = await prefect_client.create_artifact(
        ArtifactCreate(key=key, type="table", flow_run_id=run_id, data=[{"sales": 42}])
    )
    second = await prefect_client.create_artifact(
        ArtifactCreate(
            key=key,
            type="markdown",
            flow_run_id=run_id,
            description="Current report",
            data="## Report",
        )
    )
    await prefect_client.create_artifact(
        ArtifactCreate(key=key, type="markdown", flow_run_id=uuid4(), data="other")
    )

    async with Client(server) as client:
        args = {"key": key, "flow_run_id": str(run_id), "limit": 1}
        page = (await client.call_tool("get_artifacts", args)).structured_content
        assert page and page["next_offset"] == 1
        assert len(page["artifacts"]) == 1
        summary = page["artifacts"][0]
        assert summary["id"] == str(second.id)
        assert summary["flow_run_id"] == str(run_id)
        assert summary["key"] == key
        assert "data" not in summary and "description" not in summary
        assert "truncated_fields" not in summary

        page_two = await client.call_tool("get_artifacts", {**args, "offset": 1})
        older = page_two.structured_content
        assert older and older["next_offset"] is None
        assert older["artifacts"][0]["id"] == str(first.id)

        tables = await client.call_tool(
            "get_artifacts", {**args, "artifact_type": "table"}
        )
        assert tables.structured_content == older
        empty = await client.call_tool("get_artifacts", {**args, "key": "absent"})
        assert empty.structured_content and empty.structured_content["artifacts"] == []

        for item in (first, second):
            result = await client.call_tool(
                "get_artifacts", {"artifact_id": str(item.id)}
            )
            assert result.structured_content
            detail = result.structured_content["artifacts"][0]
            assert item.created and detail["created"] == item.created.isoformat()
            assert detail["description"] == item.description
            assert detail["data"] == item.data
            assert "truncated_fields" not in detail


@pytest.mark.parametrize(
    "kind,description,data,omitted",
    [
        pytest.param("markdown", "Daily", "x" * 300_000, ["data"], id="long-report"),
        pytest.param("markdown", "📚" * 5000, "OK", ["description"], id="unicode"),
        pytest.param(
            "table", "Daily", [{"cell": '"\\\n'}] * 2000, ["data"], id="table"
        ),
        pytest.param("table", "Daily", "\x01" * 3000, ["data"], id="escaped-control"),
        pytest.param("markdown", "Daily", "\x01" * 2650, [], id="near-limit"),
        pytest.param("markdown", "d" * 8000, "m" * 9000, ["data"], id="combined"),
        pytest.param(
            "markdown", "d" * 20_000, "m" * 20_000, ["data", "description"], id="both"
        ),
        pytest.param("table", "Résumé", [{"cell": '📚"\\\n'}], [], id="small-table"),
        pytest.param("x" * 20_000, "Daily", "OK", ["type"], id="long-type"),
    ],
)
async def test_artifact_detail_size_is_bounded_in_both_mcp_representations(
    monkeypatch: pytest.MonkeyPatch, kind, description, data, omitted
):
    monkeypatch.setattr(settings.experimental, "additional_tools_enabled", True)
    item = Artifact(
        key="daily",
        type=kind,
        description=description,
        data=data,
        flow_run_id=uuid4(),
        task_run_id=uuid4(),
    )
    monkeypatch.setattr(PrefectClient, "read_artifacts", AsyncMock(return_value=[item]))
    server = build_prefect_mcp_server(include_docs_proxy=False)
    async with Client(server) as client:
        result = await client.session.call_tool(
            "get_artifacts", {"artifact_id": str(item.id)}
        )

    assert not result.is_error and result.structured_content
    (content,) = result.content
    assert isinstance(content, TextContent)
    assert json.loads(content.text) == result.structured_content
    (detail,) = result.structured_content["artifacts"]
    assert (
        len(json.dumps(detail, ensure_ascii=False, separators=(",", ":")).encode())
        <= 16 * 1024
    )
    assert (
        len(result.model_dump_json(by_alias=True, exclude_none=True).encode())
        < 64 * 1024
    )
    assert sorted(detail.get("truncated_fields", [])) == omitted
    assert detail["id"] == str(item.id)
    assert detail["key"] == item.key
    assert detail["flow_run_id"] == str(item.flow_run_id)
    assert detail["task_run_id"] == str(item.task_run_id)
    for field in ("data", "description", "type"):
        assert detail[field] == (None if field in omitted else getattr(item, field))
