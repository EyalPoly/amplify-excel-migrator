from amplify_excel_migrator.agent.llm.base import AssistantTurn, ToolCall
from amplify_excel_migrator.agent.resolvers.missing_required import (
    MissingRequiredResolution,
    MissingRequiredResolver,
)

COUNT = {"name": "count", "type": "Int", "required": True, "is_id": False}
NOTES = {"name": "notes", "type": "String", "required": True, "is_id": False}
GROUP = {"name": "groupId", "type": "ID", "required": True, "is_id": True}
SAMPLES = [{"Code": "a1", "Species": "Mobula mobular"}]


class SequenceProvider:
    """Returns one scripted tool call per generate(); None => no tool call. Records each user prompt."""

    def __init__(self, args_list):
        self._args_list = list(args_list)
        self.calls = 0
        self.users = []

    def generate(self, system, messages, tools):
        self.calls += 1
        self.users.append(messages[0].content)
        args = self._args_list.pop(0)
        calls = [] if args is None else [ToolCall(id="1", name="submit_missing_required", arguments=args)]
        return AssistantTurn(text="", tool_calls=calls)


def test_default_for_string_scalar_returns_the_value():
    provider = SequenceProvider([{"action": "default", "value": "n/a"}])
    res = MissingRequiredResolver(provider).resolve("Observation", NOTES, SAMPLES)
    assert res == MissingRequiredResolution(action="default", value="n/a")


def test_default_on_fk_field_is_retried_then_none():
    provider = SequenceProvider(
        [
            {"action": "default", "value": "Sharks"},
            {"action": "default", "value": "Sharks"},
        ]
    )
    assert MissingRequiredResolver(provider).resolve("Observation", GROUP, SAMPLES) is None
    assert provider.calls == 2


def test_default_on_fk_field_can_be_corrected_to_ask_human():
    provider = SequenceProvider(
        [
            {"action": "default", "value": "Sharks"},
            {"action": "ask_human", "value": None},
        ]
    )
    res = MissingRequiredResolver(provider).resolve("Observation", GROUP, SAMPLES)
    assert res == MissingRequiredResolution(action="ask_human", value=None)


def test_ask_human_drops_any_value_the_model_sent():
    provider = SequenceProvider([{"action": "ask_human", "value": "maybe 1"}])
    res = MissingRequiredResolver(provider).resolve("Observation", COUNT, SAMPLES)
    assert res.action == "ask_human" and res.value is None


def test_default_without_a_value_is_retried():
    provider = SequenceProvider(
        [
            {"action": "default", "value": None},
            {"action": "default", "value": "n/a"},
        ]
    )
    res = MissingRequiredResolver(provider).resolve("Observation", NOTES, SAMPLES)
    assert res.value == "n/a" and provider.calls == 2


def test_echoed_input_without_an_action_is_retried():
    provider = SequenceProvider(
        [
            {"sheet": "Observation", "field": "count"},
            {"action": "ask_human", "value": None},
        ]
    )
    res = MissingRequiredResolver(provider).resolve("Observation", COUNT, SAMPLES)
    assert res.action == "ask_human" and provider.calls == 2


def test_no_tool_call_returns_none():
    provider = SequenceProvider([None, None])
    assert MissingRequiredResolver(provider).resolve("Observation", COUNT, SAMPLES) is None


def test_prompt_is_prose_naming_the_field_and_sample_values():
    provider = SequenceProvider([{"action": "ask_human", "value": None}])
    MissingRequiredResolver(provider).resolve("Observation", COUNT, SAMPLES)
    prompt = provider.users[0]
    assert '"count"' in prompt and "Int" in prompt
    assert "Mobula mobular" in prompt
    assert '{"' not in prompt  # no JSON for qwen to echo back as its answer


def test_fk_prompt_says_the_field_cannot_be_defaulted():
    provider = SequenceProvider([{"action": "ask_human", "value": None}])
    MissingRequiredResolver(provider).resolve("Observation", GROUP, SAMPLES)
    assert "cannot be defaulted" in provider.users[0]


DATE = {"name": "date", "type": "AWSDateTime", "required": True, "is_id": False}
FLAG = {"name": "verified", "type": "Boolean", "required": True, "is_id": False}


def test_default_on_a_date_field_is_retried_then_none():
    bad = {"action": "default", "value": "2015-06-19T00:00:00Z"}
    provider = SequenceProvider([bad, bad])
    assert MissingRequiredResolver(provider).resolve("Observation", DATE, SAMPLES) is None
    assert provider.calls == 2


def test_default_on_a_numeric_field_can_be_corrected_to_ask_human():
    provider = SequenceProvider(
        [
            {"action": "default", "value": 0},
            {"action": "ask_human", "value": None},
        ]
    )
    res = MissingRequiredResolver(provider).resolve("Observation", COUNT, SAMPLES)
    assert res.action == "ask_human"


def test_default_on_a_boolean_field_is_still_allowed():
    provider = SequenceProvider([{"action": "default", "value": False}])
    res = MissingRequiredResolver(provider).resolve("Observation", FLAG, SAMPLES)
    assert res.action == "default" and res.value is False


def test_prompt_for_a_measured_field_says_it_cannot_be_defaulted():
    provider = SequenceProvider([{"action": "ask_human", "value": None}])
    MissingRequiredResolver(provider).resolve("Observation", DATE, SAMPLES)
    assert "cannot be defaulted" in provider.users[0]


def test_tool_asks_for_no_rationale_or_confidence():
    class Capture:
        def generate(self, system, messages, tools):
            self.system, self.user, self.tool = system, messages[0].content, tools[0]
            return AssistantTurn(text="", tool_calls=[])

    provider = Capture()
    MissingRequiredResolver(provider).resolve("Observation", COUNT, SAMPLES)

    assert set(provider.tool.input_schema["properties"]) == {"action", "value"}
    assert set(provider.tool.input_schema["required"]) == {"action", "value"}
    for word in ("rationale", "confidence"):
        assert word not in provider.system and word not in provider.user
