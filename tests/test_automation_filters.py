"""Automation lookups must match every requested filter before truncation."""

from unittest.mock import AsyncMock, patch
from uuid import uuid4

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


@pytest.mark.parametrize("enabled", [False, True])
async def test_name_and_state_filter_before_limit(enabled):
    first = rule("monitor", enabled=not enabled)
    second = rule("monitor", enabled=enabled)
    client = AsyncMock()
    client.read_automations_by_name.return_value = [first, second]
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
    client.read_automations_by_name.assert_awaited_once_with("monitor")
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
