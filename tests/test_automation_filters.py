"""Automation lookups must match every requested filter before truncation."""

from unittest.mock import AsyncMock, call, patch
from uuid import uuid4

import httpx
import pytest
from fastmcp import Client
from prefect.events.schemas.automations import Automation

from prefect_mcp_server._prefect_client import automations
from prefect_mcp_server.server import get_automations, mcp


def rule(name: str, *, enabled: bool) -> Automation:
    return Automation.model_validate(
        {
            "id": uuid4(),
            "name": name,
            "enabled": enabled,
            "trigger": {"type": "event", "expect": ["prefect.flow-run.Failed"]},
            "actions": [],
        }
    )


def page(*rows: Automation):
    return httpx.Response(
        200,
        request=httpx.Request("POST", "https://example.invalid/automations/filter"),
        json=[row.model_dump(mode="json") for row in rows],
    )


@pytest.mark.parametrize("enabled", [False, True])
async def test_name_and_state_filter_before_limit(enabled):
    first = rule("monitor", enabled=not enabled)
    second = rule("monitor", enabled=enabled)
    client = AsyncMock()
    client.request.side_effect = [page(first), page(second), page()]
    with patch.object(automations, "get_prefect_client") as factory:
        factory.return_value.__aenter__.return_value = client
        result = await get_automations(
            filter={
                "name": {"any_": ["monitor", "monitor"]},
                "enabled": {"eq_": enabled},
            },
            limit=1,
        )

    assert result["success"]
    assert result["count"] == 1
    assert [item["id"] for item in result["automations"]] == [str(second.id)]
    assert not result["detail"]
    assert result["truncated"] is False
    assert client.request.await_args_list == [
        call(
            "POST",
            "/automations/filter",
            json={
                "offset": offset,
                "sort": "UPDATED_DESC",
                "automations": {"name": {"any_": ["monitor"]}},
            },
        )
        for offset in range(3)
    ]
    client.read_automations.assert_not_awaited()


async def test_id_lookup_also_checks_name_and_state():
    rules = [
        rule("other", enabled=False),
        rule("monitor", enabled=True),
        rule("monitor", enabled=False),
    ]
    client = AsyncMock()
    client.read_automation.side_effect = rules
    with patch.object(automations, "get_prefect_client") as factory:
        factory.return_value.__aenter__.return_value = client
        result = await get_automations(
            filter={
                "id": {"any_": [str(item.id) for item in rules]},
                "name": {"any_": ["monitor"]},
                "enabled": {"eq_": False},
            }
        )

    assert result["success"]
    assert result["detail"]
    assert result["count"] == 1
    (match,) = result["automations"]
    assert match["id"] == str(rules[2].id)
    assert match["trigger"]["type"] == "event"
    client.read_automations_by_name.assert_not_awaited()
    client.read_automations.assert_not_awaited()


@pytest.mark.parametrize(
    "invalid",
    [
        {"id": {"any_": [str(uuid4()), "monitor"]}},
        {"name": {"any_": "monitor"}},
        {"enabled": {"eq_": "false"}},
        {"enabled": {"eq_": False, "typo": True}},
        {"enabld": {"eq_": False}},
    ],
)
async def test_invalid_filter_cannot_broaden_a_lookup(invalid):
    with patch.object(automations, "get_prefect_client") as factory:
        result = await get_automations(
            filter={"id": {"any_": [str(uuid4())]}, **invalid}
        )

    assert not result["success"]
    assert result["automations"] == []
    factory.assert_not_called()


async def test_mcp_does_not_return_an_enabled_rule_for_a_disabled_lookup():
    active = rule("monitor", enabled=True)
    with patch.object(automations, "get_prefect_client") as factory:
        api = factory.return_value.__aenter__.return_value
        api.read_automation = AsyncMock(return_value=active)
        async with Client(mcp) as client:
            response = await client.call_tool(
                "get_automations",
                {
                    "filter": {
                        "id": {"any_": [str(active.id)]},
                        "enabled": {"eq_": False},
                    }
                },
            )
        api.read_automation.assert_awaited_once_with(active.id)
    result = response.structured_content
    assert result["success"]
    assert result["count"] == 0
    assert result["automations"] == []


@pytest.mark.parametrize("limit", [1, 2])
async def test_duplicate_names_across_small_api_pages(limit):
    first, second = rule("same", enabled=False), rule("same", enabled=False)
    client = AsyncMock()
    client.request.side_effect = [page(first), page(second), page()]
    with patch.object(automations, "get_prefect_client") as factory:
        factory.return_value.__aenter__.return_value = client
        async with Client(mcp) as session:
            response = await session.call_tool(
                "get_automations",
                {
                    "filter": {"name": {"any_": ["same"]}},
                    "limit": limit,
                },
            )
    result = response.structured_content
    assert result["success"] and result["count"] == limit
    assert result["truncated"] is (limit == 1)
    assert [item["id"] for item in result["automations"]] == [
        str(first.id),
        str(second.id),
    ][:limit]
    assert client.request.await_count == limit + 1


async def test_empty_name_list_does_not_fetch_all_automations():
    client = AsyncMock()
    with patch.object(automations, "get_prefect_client") as factory:
        factory.return_value.__aenter__.return_value = client
        result = await get_automations(filter={"name": {"any_": []}})
    assert result["success"] and result["automations"] == []
    client.request.assert_not_awaited()


@pytest.mark.parametrize("repeat", [False, True])
async def test_incomplete_scan_does_not_report_no_matches(monkeypatch, repeat):
    monkeypatch.setattr(automations, "_MAX_PAGES", 2)
    client = AsyncMock()
    first = rule("first", enabled=True)
    second = first if repeat else rule("second", enabled=True)
    client.request.side_effect = [page(first), page(second)]
    with patch.object(automations, "get_prefect_client") as factory:
        factory.return_value.__aenter__.return_value = client
        result = await get_automations(filter={"enabled": {"eq_": False}})
    assert client.request.await_count == 2
    assert not result["success"] and result["automations"] == []
    assert result["error"] and "incomplete" in result["error"].lower()


@pytest.mark.parametrize(
    "missing", [None, RuntimeError("https://example.invalid/private")]
)
async def test_unavailable_id_fails_the_batch_without_exposing_request(missing):
    client = AsyncMock()
    item = rule("found", enabled=False)
    client.read_automation.side_effect = [item, missing]
    with patch.object(automations, "get_prefect_client") as factory:
        factory.return_value.__aenter__.return_value = client
        result = await get_automations(
            filter={"id": {"any_": [str(item.id), str(uuid4())]}}
        )
    assert not result["success"] and result["automations"] == []
    assert result["error"] and "example.invalid" not in result["error"]


async def test_id_limit_is_explicit():
    first, second = rule("first", enabled=False), rule("second", enabled=False)
    client = AsyncMock()
    client.read_automation.side_effect = [first, second]
    with patch.object(automations, "get_prefect_client") as factory:
        factory.return_value.__aenter__.return_value = client
        result = await get_automations(
            filter={"id": {"any_": [str(first.id), str(second.id)]}}, limit=1
        )
    assert result["success"] and result["truncated"] is True
    assert result["count"] == 1 and result["automations"][0]["id"] == str(first.id)
