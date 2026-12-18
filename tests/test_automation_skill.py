"""The automation examples in the plugin are executable, disabled drafts."""

import json
import re
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import yaml
from jsonschema import Draft202012Validator
from prefect.events.actions import CancelFlowRun, RunDeployment
from prefect.events.schemas.automations import AutomationCore, EventTrigger, Posture

from prefect_mcp_server.server import get_object_schema

SKILL = (
    Path(__file__).resolve().parents[1] / "plugins/prefect/skills/automations/SKILL.md"
)


def test_marketplace_lists_the_bundled_automation_skill():
    root = Path(__file__).resolve().parents[1]
    marketplace = json.loads((root / ".claude-plugin/marketplace.json").read_text())
    [plugin] = [entry for entry in marketplace["plugins"] if entry["name"] == "prefect"]
    resources = {
        root / plugin["source"] / path / "SKILL.md" for path in plugin["skills"]
    }
    assert SKILL in resources
    assert SKILL.parent.parent / "workflows" / "SKILL.md" in resources
    assert all(path.is_file() for path in resources)


class UniqueKeyLoader(yaml.SafeLoader):
    """Catch duplicate keys before an earlier value silently disappears."""

    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep=deep)
        assert len(mapping) == len(node.value), "Duplicate key in automation example"
        return mapping


async def test_automation_examples_are_disabled_and_match_their_action_schemas():
    expected = {
        "run-deployment": (
            EventTrigger(
                posture=Posture.Reactive,
                expect={"prefect.flow-run.Failed"},
                threshold=1,
            ),
            RunDeployment(
                source="selected",
                deployment_id=UUID("00000000-0000-4000-8000-000000000001"),
            ),
        ),
        "cancel-flow-run": (
            EventTrigger(
                posture=Posture.Proactive,
                after={"prefect.flow-run.Pending"},
                expect={"prefect.flow-run.Running", "prefect.flow-run.Crashed"},
                for_each={"prefect.resource.id"},
                threshold=1,
                within=timedelta(seconds=300),
            ),
            CancelFlowRun(),
        ),
    }
    examples = re.findall(r"^```yaml\n(.*?)\n```$", SKILL.read_text(), re.M | re.S)
    full = Draft202012Validator(await get_object_schema("automation"))
    for example in examples:
        draft = yaml.load(example, Loader=UniqueKeyLoader)
        assert "enabled: false" in example.splitlines()
        assert draft["enabled"] is False
        full.validate(draft)
        (action,) = draft["actions"]
        assert action["type"] in expected
        expected_trigger, expected_action = expected.pop(action["type"])
        assert draft["trigger"]["type"] == expected_trigger.type
        assert draft["trigger"]["posture"] == expected_trigger.posture
        assert draft["trigger"]["threshold"] == expected_trigger.threshold
        focused = await get_object_schema("automation", action_type=action["type"])
        Draft202012Validator(focused).validate(draft)

        automation = AutomationCore.model_validate(draft)
        assert automation.enabled is False
        assert automation.trigger == expected_trigger
        assert automation.actions == [expected_action]
        assert not automation.actions_on_trigger
        assert not automation.actions_on_resolve

        # The SDK ignores unknown fields, including misspelled scope filters.
        assert draft.keys() == automation.model_fields_set
        assert draft["trigger"].keys() == automation.trigger.model_fields_set
        assert action.keys() == automation.actions[0].model_fields_set

    assert not expected
