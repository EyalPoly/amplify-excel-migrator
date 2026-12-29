import threading

import pytest

from amplify_excel_migrator.agent.llm.base import AssistantTurn, ToolCall
from amplify_excel_migrator.agent.resolvers.fk import FkResolution, FkResolver, FkResolverBase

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


class GatedProvider:
    """Blocks inside generate until released, so a test can hold a call in flight."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0
        self.entered = threading.Event()
        self.release = threading.Event()
        self._lock = threading.Lock()

    def generate(self, system, messages, tools):
        with self._lock:
            self.calls += 1
            outcome = self.outcomes.pop(0)
        self.entered.set()
        assert self.release.wait(5)
        if isinstance(outcome, Exception):
            raise outcome
        calls = [] if outcome is None else [ToolCall(id="1", name="submit_fk_resolution", arguments=outcome)]
        return AssistantTurn(text="", tool_calls=calls)


def _resolve_in_thread(resolver, column, results, key):
    def run():
        try:
            results[key] = resolver.resolve("Observation", column, "Drorr", CANDIDATES)
        except Exception as error:  # noqa: BLE001
            results[key] = error

    thread = threading.Thread(target=run)
    thread.start()
    return thread


def _start_second_after_first_is_in_flight(provider, resolver, results):
    first = _resolve_in_thread(resolver, "reporter", results, "first")
    assert provider.entered.wait(5)
    second = _resolve_in_thread(resolver, "photographer", results, "second")
    return first, second


def test_same_question_in_flight_is_sent_once():
    provider = GatedProvider([{"action": "map", "to_value": "Dror Gilat"}])
    resolver, results = FkResolver(provider), {}
    first, second = _start_second_after_first_is_in_flight(provider, resolver, results)
    provider.release.set()
    first.join(5)
    second.join(5)
    assert provider.calls == 1
    assert results["first"] == results["second"] == FkResolution(action="map", to_value="Dror Gilat")


def test_failed_in_flight_answer_gives_the_next_column_its_own_try():
    provider = GatedProvider([None, None, {"action": "map", "to_value": "Dror Gilat"}])
    resolver, results = FkResolver(provider), {}
    first, second = _start_second_after_first_is_in_flight(provider, resolver, results)
    provider.release.set()
    first.join(5)
    second.join(5)
    assert results["first"] is None
    assert results["second"] == FkResolution(action="map", to_value="Dror Gilat")
    assert provider.calls == 3


def test_raising_in_flight_call_releases_the_waiter():
    provider = GatedProvider([RuntimeError("down"), {"action": "create", "to_value": None}])
    resolver, results = FkResolver(provider), {}
    first, second = _start_second_after_first_is_in_flight(provider, resolver, results)
    provider.release.set()
    first.join(5)
    second.join(5)
    assert isinstance(results["first"], RuntimeError)
    assert results["second"] == FkResolution(action="create", to_value=None)


class CountingResolver(FkResolverBase):
    def __init__(self, answers):
        super().__init__()
        self._answers = list(answers)
        self.asked = 0

    def _ask(self, sheet_name, column, bad_value, closest_existing):
        self.asked += 1
        return self._answers.pop(0)


def test_subclass_overriding_ask_shares_one_answer_per_question():
    resolver = CountingResolver([FkResolution("create", None)])

    first = resolver.resolve("Observation", "reporter", "v", CANDIDATES)
    second = resolver.resolve("Sighting", "photographer", "v", CANDIDATES)

    assert first == second == FkResolution("create", None)
    assert resolver.asked == 1


def test_failed_ask_is_not_cached():
    resolver = CountingResolver([None, FkResolution("create", None)])

    assert resolver.resolve("S", "c", "v", CANDIDATES) is None
    assert resolver.resolve("S", "c", "v", CANDIDATES) == FkResolution("create", None)
    assert resolver.asked == 2
