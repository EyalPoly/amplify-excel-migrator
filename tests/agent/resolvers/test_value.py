import pandas as pd
import pytest

from amplify_excel_migrator.agent.llm.base import AssistantTurn, ToolCall
from amplify_excel_migrator.agent.resolvers.value import ValueResolution, ValueResolver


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
        calls = [] if args is None else [ToolCall(id="1", name="submit_value_resolution", arguments=args)]
        return AssistantTurn(text="", tool_calls=calls)


def _f(name, type_, **kw):
    return {
        "name": name,
        "type": type_,
        "is_required": False,
        "is_list": False,
        "is_scalar": True,
        "is_id": False,
        "is_enum": False,
        "is_custom_type": False,
        "inline_enum_values": [],
        "in_groups": False,
        **kw,
    }


COND = _f(
    "individualGroups.condition",
    "IndividualGroupCondition",
    is_enum=True,
    is_scalar=False,
    inline_enum_values=["ALIVE_AND_FREE", "FOUND_DEAD"],
    in_groups=True,
)
TEMP = _f("temperature", "Float")
DEPTH = _f("depth", "Float")
WIDTH = _f("individualGroups.width", "Float", in_groups=True)
DATE = _f("date", "AWSDate")
COUNT = _f("count", "Int")


def _map(v):
    return {"action": "map", "to_value": v}


ASK = {"action": "ask_human", "to_value": None}


def _resolve(field, bad, answers):
    provider = SequenceProvider(answers)
    return ValueResolver(provider).resolve("Observation", field, bad, 3), provider


PLATFORM = _f(
    "mediaPlatfrom",
    "ObservationMediaPlatfrom",
    is_enum=True,
    inline_enum_values=["FACEBOOK", "FB_SHARKS_GROUP", "FB_PM"],
)
IN_USE = [("FB sharks group", "FB_SHARKS_GROUP", 3099), ("FB PM", "FB_PM", 81)]
UNCLAIMED = "no other label in this column already stands for"


def test_prompt_shows_the_values_already_in_use():
    provider = SequenceProvider([ASK])

    ValueResolver(provider).resolve("Observation", PLATFORM, "FB", 655, in_use=IN_USE)

    assert "Already in this column: FB sharks group (3099 rows) -> FB_SHARKS_GROUP, FB PM (81 rows) -> FB_PM." in (
        provider.users[0]
    )


def test_prompt_points_an_abbreviation_at_the_allowed_value_no_other_label_uses():
    provider = SequenceProvider([ASK])

    ValueResolver(provider).resolve("Observation", PLATFORM, "FB", 655, in_use=IN_USE)

    assert f"'FB' may abbreviate an allowed value {UNCLAIMED}: FACEBOOK." in provider.users[0]


def test_prompt_has_no_abbreviation_hint_when_every_fitting_value_is_in_use():
    provider = SequenceProvider([ASK])

    ValueResolver(provider).resolve("Observation", PLATFORM, "FB", 655, in_use=IN_USE + [("Facebook", "FACEBOOK", 9)])

    assert UNCLAIMED not in provider.users[0]


def test_prompt_has_no_abbreviation_hint_for_a_label_of_several_words():
    provider = SequenceProvider([ASK])

    ValueResolver(provider).resolve("Observation", PLATFORM, "FB PM x", 5, in_use=IN_USE)

    assert "Already in this column" in provider.users[0]
    assert UNCLAIMED not in provider.users[0]
    assert "ask a human" not in provider.users[0].split("Already in this column")[1].split("Map it")[0]


@pytest.mark.parametrize("in_use", [None, []])
def test_prompt_has_no_evidence_lines_without_in_use(in_use):
    provider = SequenceProvider([ASK])

    ValueResolver(provider).resolve("Observation", PLATFORM, "FB", 655, in_use=in_use)

    assert "Already in this column" not in provider.users[0]
    assert UNCLAIMED not in provider.users[0]


def test_evidence_does_not_let_the_model_map_outside_the_allowed_values():
    provider = SequenceProvider([_map("FB_SHARKS_GROUPS"), _map("FB_SHARKS_GROUPS")])

    res = ValueResolver(provider).resolve("Observation", PLATFORM, "FB", 655, in_use=IN_USE)

    assert res is None and provider.calls == 2


def test_enum_map_to_an_allowed_value_is_returned():
    res, _ = _resolve(COND, "Alive", [_map("ALIVE_AND_FREE")])
    assert res == ValueResolution("map", "ALIVE_AND_FREE")


def test_enum_map_outside_the_list_is_retried_then_none():
    res, provider = _resolve(COND, "Alive", [_map("ALIVE"), _map("ALIVE")])
    assert res is None and provider.calls == 2


def test_in_groups_enum_map_checks_each_dash_part():
    res, _ = _resolve(COND, "Alive-Dead", [_map("ALIVE_AND_FREE-FOUND_DEAD")])
    assert res.action == "map"


def test_number_reformatted_from_the_cell_is_accepted():
    res, _ = _resolve(TEMP, "23-26°", [_map("23-26")])
    assert res.to_value == "23-26"
    res, _ = _resolve(DEPTH, ">700", [_map("700")])
    assert res.to_value == "700"


def test_number_not_in_the_cell_is_rejected():
    res, _ = _resolve(DEPTH, "??", [_map("5"), _map("5")])
    assert res is None
    res, _ = _resolve(TEMP, "23-26°", [_map("24.5"), _map("24.5")])
    assert res is None


def test_numbers_compare_by_value():
    res, _ = _resolve(DATE, "19.6.2015", [_map("2015-06-19")])
    assert res.to_value == "2015-06-19"


def test_map_that_does_not_parse_is_rejected():
    res, provider = _resolve(WIDTH, "25/40", [_map("25 to 40"), ASK])
    assert res.action == "ask_human" and provider.calls == 2


def test_map_equal_to_the_bad_value_is_rejected():
    res, _ = _resolve(DEPTH, "5", [_map("5"), ASK])
    assert res.action == "ask_human"


class ExplodingProvider:
    def generate(self, system, messages, tools):
        raise AssertionError("the model must not be called")


@pytest.mark.parametrize(
    "type_, cell",
    [("Int", "5 pups"), ("Float", "23C"), ("Integer", "about 3"), ("Float", "1.2 מטר"), ("Float", "3.10 m")],
)
def test_number_cell_with_a_letter_asks_a_human_without_the_model(type_, cell):
    field = {"name": "count", "type": type_}
    assert ValueResolver(ExplodingProvider()).resolve("S", field, cell, 1) == ValueResolution("ask_human", None)


def test_empty_to_value_retry_tells_the_model_it_may_ask():
    class Recording(SequenceProvider):
        def generate(self, system, messages, tools):
            self.last = messages[-1].content
            return super().generate(system, messages, tools)

    provider = Recording([_map(""), ASK])
    ValueResolver(provider).resolve("Observation", DEPTH, "??", 1)

    assert provider.last.endswith("If you cannot give one, answer 'ask_human'.")


def test_symbols_in_a_number_cell_still_allow_a_map():
    res, _ = _resolve(WIDTH, "100+", [_map("100")])
    assert res.action == "map"


def test_ask_human_drops_any_value():
    res, _ = _resolve(DEPTH, "??", [{**ASK, "to_value": "maybe"}])
    assert res.to_value is None


def test_non_string_bad_value_is_rendered_as_text():
    _, provider = _resolve(COUNT, pd.Timestamp("2020-04-03"), [ASK])
    assert "2020-04-03" in provider.users[0]


def test_non_string_bad_value_is_compared_as_text():
    res, _ = _resolve(COUNT, pd.Timestamp("2020-04-03"), [_map("2020-04-03 00:00:00"), ASK])
    assert res.action == "ask_human"


def test_prompt_is_prose_and_lists_allowed_values():
    _, provider = _resolve(COND, "Alive", [ASK])
    prompt = provider.users[0]
    assert '{"' not in prompt
    assert "ALIVE_AND_FREE" in prompt and "Alive" in prompt and "3" in prompt


def test_in_groups_prompt_explains_the_dash():
    _, provider = _resolve(WIDTH, "25/40", [ASK])
    assert "dash" in provider.users[0].lower()


def test_no_tool_call_returns_none():
    res, _ = _resolve(DEPTH, "??", [None, None])
    assert res is None


def test_number_sent_as_a_json_number_is_read_as_text():
    res, _ = _resolve(WIDTH, "100+", [{**_map(100), "to_value": 100}])
    assert res.action == "map" and res.to_value == "100"


def test_invented_json_number_is_still_rejected():
    res, _ = _resolve(DEPTH, ">700", [{**_map(700.1), "to_value": 700.1}, {**_map(700.1), "to_value": 700.1}])
    assert res is None


def _cond(*values):
    return {**COND, "inline_enum_values": list(values)}


def test_prompt_names_the_allowed_value_that_shares_a_word_with_the_cell():
    field = _cond("NA", "ALIVE_AND_FREE", "FOUND_DEAD", "CAUGHT_AND_RELEASED")
    _, provider = _resolve(field, "Released", [ASK])
    assert "share a word with the cell: CAUGHT_AND_RELEASED." in provider.users[0]


def test_hint_ignores_filler_words_and_gives_none_when_nothing_matches():
    field = _cond("NA", "ALIVE_AND_FREE", "FOUND_DEAD")
    _, provider = _resolve(field, "and F", [ASK])
    assert "share a word" not in provider.users[0]


def test_hint_ignores_a_two_letter_abbreviation():
    field = _cond("FACEBOOK", "FB_SHARKS_GROUP")
    _, provider = _resolve(field, "FB", [ASK])
    assert "share a word" not in provider.users[0]


def test_map_to_na_is_rejected_unless_the_cell_says_so():
    field = _cond("NA", "FACEBOOK")
    res, _ = _resolve(field, "FB", [_map("NA"), ASK])
    assert res.action == "ask_human"
    res, _ = _resolve(field, "n/a", [_map("NA")])
    assert res.to_value == "NA"


def test_tool_asks_for_no_rationale_or_confidence():
    class Capture:
        def generate(self, system, messages, tools):
            self.system, self.user, self.tool = system, messages[0].content, tools[0]
            return AssistantTurn(text="", tool_calls=[])

    provider = Capture()
    ValueResolver(provider).resolve("Observation", DEPTH, "??", 1)

    assert set(provider.tool.input_schema["properties"]) == {"action", "to_value"}
    assert set(provider.tool.input_schema["required"]) == {"action", "to_value"}
    for word in ("rationale", "confidence"):
        assert word not in provider.system and word not in provider.user
