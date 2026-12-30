import pytest

from amplify_excel_migrator.agent.group_form import GroupRow
from amplify_excel_migrator.agent.llm.base import AssistantTurn, ToolCall
from amplify_excel_migrator.agent.resolvers.group_split import GroupSplit, GroupSplitResolver


class SequenceProvider:
    """Returns one scripted tool call per generate(); None => no tool call. Records messages and tools."""

    def __init__(self, args_list):
        self._args_list = list(args_list)
        self.messages = []
        self.tools = []

    @property
    def calls(self):
        return len(self.messages)

    def generate(self, system, messages, tools):
        self.messages.append([message for message in messages])
        self.tools.append(tools[0])
        args = self._args_list.pop(0)
        calls = [] if args is None else [ToolCall(id="1", name="submit_groups", arguments=args)]
        return AssistantTurn(text="", tool_calls=calls)


def _f(name, type_, values=()):
    return {"name": name, "type": type_, "is_enum": bool(values), "inline_enum_values": list(values)}


FIELDS = [
    _f("count", "Int"),
    _f("width", "Float"),
    _f("length", "Float"),
    _f("sex", "Sex", ["NA", "MALE", "FEMALE", "BOTH"]),
]


def _row(total_field="count", failing=("width",), total=4, **cells):
    cells = {"count": 4, "width": "3 ברוחב 50 ו-1 ברוחב 30", "sex": "Both", **cells}
    return GroupRow(fields=FIELDS, cells=cells, failing=list(failing), total_field=total_field, total=total)


def _group(animals=None, width=None, sex=None, **other):
    return {"animals": animals, "width": width, "sex": sex, **other}


def _groups(*groups):
    return {"action": "groups", "groups": list(groups)}


GOOD = _groups(_group(3, "50"), _group(1, "30"))
GOOD_SPLIT = GroupSplit("groups", [{"count": 3, "width": "50"}, {"count": 1, "width": "30"}])
ONE_VALUE = {"action": "one_value", "groups": []}


def _resolve(answers, row=None):
    provider = SequenceProvider(answers)
    return GroupSplitResolver(provider).resolve("Observation", row or _row()), provider


def test_groups_are_returned_by_sub_field_name():
    result, provider = _resolve([GOOD])
    assert result == GOOD_SPLIT
    assert provider.calls == 1


def test_blank_and_numeric_answers_are_normalised():
    result, _ = _resolve([_groups(_group(3, 50, sex=" "), _group(1, 30.0))])
    assert result == GroupSplit("groups", [{"count": 3, "width": "50"}, {"count": 1, "width": "30.0"}])


def test_one_value_is_returned():
    result, provider = _resolve([ONE_VALUE])
    assert result == GroupSplit("one_value", [])
    assert provider.calls == 1


@pytest.mark.parametrize(
    "bad, reason",
    [
        (_groups(_group(4, "50")), "at least two groups"),
        (_groups(_group(3, "55"), _group(1, "30")), "'55' has a number that is not in the row"),
        (_groups(_group(3, "tail"), _group(1, "30")), "'tail' is not a valid Float"),
        (_groups(_group(3, "nan"), _group(1, "30")), "'nan' is not a valid Float"),
        (_groups(_group(3, "50", sex="HERMAPHRODITE"), _group(1, "30")), "HERMAPHRODITE"),
        (_groups(_group(0, "50"), _group(1, "30")), "animals must be"),
        (_groups(_group(1.5, "50"), _group(1, "30")), "animals must be"),
        (_groups(_group(True, "50"), _group(1, "30")), "animals must be"),
        (_groups(_group(3), _group(1)), "No group has a value for width"),
        (_groups({"count": 3, "width": "50"}, _group(1, "30")), "unknown property 'count'"),
        (_groups(_group("three", "50"), _group(1, "30")), "animals must be"),
        (_groups(_group(3, length="50"), _group(1, length="30")), "unknown property 'length'. Use animals, width, sex"),
        ({"action": "groups"}, "must be a list"),
        (_groups("50", "30"), "must be a list"),
        ({"action": "split", "groups": []}, "action must be"),
    ],
)
def test_a_bad_draft_is_sent_back_once_with_the_reason(bad, reason):
    result, provider = _resolve([bad, GOOD])
    assert result == GOOD_SPLIT
    assert provider.calls == 2
    assert reason in provider.messages[1][-1].content


def test_a_draft_that_still_fails_keeps_the_verdict():
    result, provider = _resolve([_groups(_group(4, "50")), _groups(_group(3, "55"), _group(1, "30"))])
    assert result == GroupSplit("groups", [])
    assert provider.calls == 2


def test_a_failed_draft_followed_by_no_tool_call_keeps_the_verdict():
    assert _resolve([_groups(_group(4, "50")), None])[0] == GroupSplit("groups", [])


def test_no_tool_call_twice_is_no_answer():
    assert _resolve([None, None])[0] is None


def test_an_invalid_draft_then_one_value_is_one_value():
    assert _resolve([_groups(_group(4, "50")), ONE_VALUE])[0] == GroupSplit("one_value", [])


def test_a_verdict_from_one_row_is_not_kept_for_the_next():
    resolver = GroupSplitResolver(SequenceProvider([_groups(_group(4, "50")), None, None, None]))
    assert resolver.resolve("Observation", _row()) == GroupSplit("groups", [])
    assert resolver.resolve("Observation", _row()) is None


def test_a_number_from_another_group_cell_is_allowed():
    result, _ = _resolve([_groups(_group(3, "120"), _group(1, "30"))], _row(length=120))
    assert result.groups[0]["width"] == "120"


def test_animals_are_dropped_without_a_total_field():
    result, _ = _resolve([GOOD], _row(total_field=None))
    assert result.groups == [{"width": "50"}, {"width": "30"}]


def test_prompt_holds_the_cell_the_other_values_and_the_count():
    _, provider = _resolve([GOOD], _row(total=7))
    prompt = provider.messages[0][0].content
    assert "'width' cell to read: '3 ברוחב 50 ו-1 ברוחב 30'" in prompt
    assert "sex = 'Both'" in prompt
    assert "Number of animals in the row: 7." in prompt
    assert "Number of animals in the row: not given." in _resolve([GOOD], _row(total=None))[1].messages[0][0].content


@pytest.mark.parametrize(
    "failing, offered",
    [(["width"], ["animals", "width", "sex"]), (["width", "length"], ["animals", "width", "length", "sex"])],
)
def test_the_tool_offers_animals_and_only_the_size_fields_that_failed(failing, offered):
    _, provider = _resolve([GOOD], _row(failing=failing, length="x"))
    group = provider.tools[0].input_schema["properties"]["groups"]["items"]["properties"]
    assert list(group) == offered


def test_a_count_sent_as_text_is_read():
    result, provider = _resolve([_groups(_group("3", "50"), _group("", "30"))])
    assert result == GroupSplit("groups", [{"count": 3, "width": "50"}, {"width": "30"}])
    assert provider.calls == 1
