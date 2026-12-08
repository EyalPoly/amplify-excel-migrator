import pytest

from amplify_excel_migrator.agent.llm.base import AssistantTurn, ToolCall
from amplify_excel_migrator.agent.resolvers.fk import FkResolution, FkResolver

CANDIDATES = [
    {"name": "Dror Gilat", "id": "id-1", "score": 0.65},
    {"name": "Arik", "id": "id-2", "score": 0.5},
]


class OneCallProvider:
    def __init__(self, args):
        self._args = args

    def generate(self, system, messages, tools):
        return AssistantTurn(text="", tool_calls=[ToolCall(id="1", name="submit_fk_resolution", arguments=self._args)])


class SequenceProvider:
    def __init__(self, args_list):
        self._args_list = list(args_list)
        self.calls = 0

    def generate(self, system, messages, tools):
        self.calls += 1
        args = self._args_list.pop(0)
        calls = [] if args is None else [ToolCall(id="1", name="submit_fk_resolution", arguments=args)]
        return AssistantTurn(text="", tool_calls=calls)


class NoCallProvider:
    def generate(self, system, messages, tools):
        return AssistantTurn(text="nope", tool_calls=[])


def test_map_to_candidate_name():
    provider = OneCallProvider({"action": "map", "to_value": "Dror Gilat"})
    res = FkResolver(provider).resolve("Observation", "reporter", "Drorr Gilat", CANDIDATES)
    assert res == FkResolution(action="map", to_value="Dror Gilat")


def test_create_verdict_passes_through():
    provider = OneCallProvider({"action": "create", "to_value": None})
    res = FkResolver(provider).resolve("Observation", "reporter", "Brand New", CANDIDATES)
    assert res.action == "create" and res.to_value is None


def test_map_with_unknown_to_value_retries_then_none():
    provider = SequenceProvider(
        [
            {"action": "map", "to_value": "Not A Candidate"},
            {"action": "map", "to_value": "Still Wrong"},
        ]
    )
    res = FkResolver(provider).resolve("Observation", "reporter", "v", CANDIDATES)
    assert res is None and provider.calls == 2


def test_no_tool_call_returns_none():
    assert FkResolver(NoCallProvider()).resolve("Observation", "reporter", "v", CANDIDATES) is None


MAP = {"action": "map", "to_value": "Dror Gilat"}
ASK = {"action": "ask_human", "to_value": None}


def test_repeat_question_calls_model_once_across_sheets_and_columns():
    provider = SequenceProvider([MAP])
    resolver = FkResolver(provider)
    reordered = [{**c, "score": 0.1} for c in reversed(CANDIDATES)]

    first = resolver.resolve("Observation", "reporter", "Drorr Gilat", CANDIDATES)
    second = resolver.resolve("Sighting", "photographer", "Drorr Gilat", reordered)

    assert first == second == FkResolution(action="map", to_value="Dror Gilat")
    assert provider.calls == 1


@pytest.mark.parametrize(
    "value, candidates",
    [
        ("Dror Gila", CANDIDATES),
        ("Drorr Gilat", CANDIDATES[:1]),
        ("Drorr Gilat", [{**CANDIDATES[0], "id": "id-9"}, CANDIDATES[1]]),
        ("Drorr Gilat", [{**CANDIDATES[0], "name": "Dror G"}, CANDIDATES[1]]),
    ],
)
def test_different_value_or_candidates_asks_again(value, candidates):
    provider = SequenceProvider([ASK, ASK])
    resolver = FkResolver(provider)

    resolver.resolve("Observation", "reporter", "Drorr Gilat", CANDIDATES)
    resolver.resolve("Observation", "reporter", value, candidates)

    assert provider.calls == 2


def test_values_of_different_types_are_different_questions():
    provider = SequenceProvider([ASK, ASK])
    resolver = FkResolver(provider)

    resolver.resolve("Observation", "reporter", 1, CANDIDATES)
    resolver.resolve("Observation", "reporter", "1", CANDIDATES)

    assert provider.calls == 2


def test_failed_answer_is_asked_again():
    provider = SequenceProvider([None, None, MAP])  # the first resolve uses its retry too
    resolver = FkResolver(provider)

    assert resolver.resolve("Observation", "reporter", "Drorr Gilat", CANDIDATES) is None
    assert resolver.resolve("Observation", "photographer", "Drorr Gilat", CANDIDATES).action == "map"
    assert provider.calls == 3


def test_tool_asks_for_no_rationale_or_confidence():
    class Capture:
        def generate(self, system, messages, tools):
            self.system, self.user, self.tool = system, messages[0].content, tools[0]
            return AssistantTurn(text="", tool_calls=[])

    provider = Capture()
    FkResolver(provider).resolve("Observation", "reporter", "v", CANDIDATES)

    assert set(provider.tool.input_schema["properties"]) == {"action", "to_value"}
    assert set(provider.tool.input_schema["required"]) == {"action", "to_value"}
    for word in ("rationale", "confidence"):
        assert word not in provider.system and word not in provider.user


def test_extra_keys_from_the_model_are_ignored():
    args = {"action": "map", "to_value": "Dror Gilat", "confidence": 0.7, "rationale": "typo"}
    res = FkResolver(OneCallProvider(args)).resolve("Observation", "reporter", "Drorr Gilat", CANDIDATES)
    assert res == FkResolution("map", "Dror Gilat")
