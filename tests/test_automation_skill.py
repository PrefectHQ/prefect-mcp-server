"""The automation examples in the plugin are executable, disabled drafts."""

import re
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator
from prefect.events.schemas.automations import AutomationCore

from prefect_mcp_server.server import get_object_schema

SKILL = (
    Path(__file__).resolve().parents[1] / "plugins/prefect/skills/automations/SKILL.md"
)


async def test_automation_examples_are_disabled_and_match_their_action_schemas():
    examples = re.findall(r"^```yaml\n(.*?)\n```$", SKILL.read_text(), re.M | re.S)
    full = Draft202012Validator(await get_object_schema("automation"))
    seen = set()
    for example in examples:
        draft = yaml.safe_load(example)
        assert draft["enabled"] is False
        full.validate(draft)
        (action,) = draft["actions"]
        focused = await get_object_schema("automation", action_type=action["type"])
        Draft202012Validator(focused).validate(draft)
        automation = AutomationCore.model_validate(draft)
        assert not automation.enabled
        seen.add((draft["trigger"]["posture"], action["type"]))

    assert ("Reactive", "run-deployment") in seen
    assert ("Proactive", "cancel-flow-run") in seen
