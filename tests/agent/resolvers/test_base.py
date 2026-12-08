from typing import Any, Dict, List, Optional

import pytest

from amplify_excel_migrator.agent.llm.base import (
    OUTPUT_LIMIT,
    RETRY_REASON,
    AssistantTurn,
    ToolCall,
    ToolSpec,
    UserMessage,
)
from amplify_excel_migrator.agent.resolvers.base import RESOLVER_MAX_TOKENS, structured_call
from amplify_excel_migrator.agent.resolvers.fk import FkResolver
from amplify_excel_migrator.agent.resolvers.header import HeaderResolver
from amplify_excel_migrator.agent.resolvers.missing_required import MissingRequiredResolver
from amplify_excel_migrator.agent.resolvers.value import ValueResolver

_TOOL = ToolSpec(name="submit", description="", input_schema={"type": "object"})


class SequenceProvider:
    """Returns scripted turns in order; records how many times generate was called."""

    def __init__(self, turns: List[AssistantTurn]):
        self._turns = list(turns)
        self.calls = 0

    def generate(self, system, messages, tools) -> AssistantTurn:
        self.calls += 1
        return self._turns.pop(0)


def _turn_with(args: Dict[str, Any], name: str = "submit") -> AssistantTurn:
    return AssistantTurn(text="", tool_calls=[ToolCall(id="1", name=name, arguments=args)])


def _empty_turn() -> AssistantTurn:
    return AssistantTurn(text="no call", tool_calls=[])


def test_returns_arguments_of_matching_tool_call():
    provider = SequenceProvider([_turn_with({"x": 1})])
    assert structured_call(provider, "sys", "user", _TOOL) == {"x": 1}
    assert provider.calls == 1


def test_no_tool_call_retries_then_returns_none():
    provider = SequenceProvider([_empty_turn(), _empty_turn()])
    assert structured_call(provider, "sys", "user", _TOOL, max_retries=1) is None
    assert provider.calls == 2


def test_wrong_tool_name_is_not_accepted():
    provider = SequenceProvider([_turn_with({"x": 1}, name="other"), _empty_turn()])
    assert structured_call(provider, "sys", "user", _TOOL, max_retries=1) is None


def test_validate_failure_retries_then_succeeds():
    provider = SequenceProvider([_turn_with({"x": 1}), _turn_with({"x": 2})])

    def validate(args: Dict[str, Any]) -> Optional[str]:
        return None if args.get("x") == 2 else "x must be 2"

    assert structured_call(provider, "sys", "user", _TOOL, validate=validate, max_retries=1) == {"x": 2}
    assert provider.calls == 2


class ReasonRecorder:
    def __init__(self, turns):
        self._turns = list(turns)
        self.reasons = []

    def generate(self, system, messages, tools):
        self.reasons.append(RETRY_REASON.get())
        return self._turns.pop(0)


def test_retry_reason_is_visible_to_the_provider():
    provider = ReasonRecorder([_empty_turn(), _turn_with({"x": 1})])
    structured_call(provider, "sys", "user", _TOOL)
    assert provider.reasons == [None, "no tool call"]

    provider = ReasonRecorder([_turn_with({"x": 1}), _turn_with({"x": 2})])
    structured_call(provider, "sys", "user", _TOOL, validate=lambda a: None if a["x"] == 2 else "bad")
    assert provider.reasons == [None, "bad"]
    assert RETRY_REASON.get() is None


def test_retry_reason_is_reset_when_the_provider_raises():
    class Failing:
        def __init__(self):
            self.calls = 0

        def generate(self, system, messages, tools):
            self.calls += 1
            if self.calls == 1:
                return _empty_turn()
            raise RuntimeError("down")

    with pytest.raises(RuntimeError):
        structured_call(Failing(), "sys", "user", _TOOL)
    assert RETRY_REASON.get() is None


class CallRecorder:
    def __init__(self, turns):
        self._turns = list(turns)
        self.messages, self.reasons, self.limits = [], [], []

    def generate(self, system, messages, tools):
        self.messages.append(list(messages))
        self.reasons.append(RETRY_REASON.get())
        self.limits.append(OUTPUT_LIMIT.get())
        return self._turns.pop(0)


def _cut_off_turn():
    turn = _turn_with({"x": 1})
    turn.truncated = True
    return turn


def test_cut_off_answer_is_retried_from_scratch():
    provider = CallRecorder([_cut_off_turn(), _turn_with({"x": 2})])

    assert structured_call(provider, "sys", "user", _TOOL) == {"x": 2}
    assert provider.messages[1] == [UserMessage(content="user")]
    assert provider.reasons[1] == "cut off"


def test_cut_off_after_another_retry_drops_the_history_too():
    provider = CallRecorder([_empty_turn(), _cut_off_turn(), _turn_with({"x": 2})])

    structured_call(provider, "sys", "user", _TOOL, max_retries=2)

    assert provider.messages[2] == [UserMessage(content="user")]


def test_two_cut_offs_return_none():
    provider = CallRecorder([_cut_off_turn(), _cut_off_turn()])
    assert structured_call(provider, "sys", "user", _TOOL) is None


def test_other_retries_keep_history():
    provider = CallRecorder([_empty_turn(), _turn_with({"x": 1})])
    structured_call(provider, "sys", "user", _TOOL)
    assert len(provider.messages[1]) == 3


def test_limit_is_set_during_the_call_and_reset_after():
    provider = CallRecorder([_turn_with({"x": 1}), _turn_with({"x": 1})])

    structured_call(provider, "sys", "user", _TOOL)
    structured_call(provider, "sys", "user", _TOOL, max_tokens=900)

    assert provider.limits == [RESOLVER_MAX_TOKENS, 900] == [600, 900]
    assert OUTPUT_LIMIT.get() is None


@pytest.mark.parametrize(
    "ask",
    [
        lambda p, **kw: HeaderResolver(p, **kw).resolve("S", ["By"], [{"name": "byUserId"}], {}),
        lambda p, **kw: FkResolver(p, **kw).resolve("S", "reporter", "v", [{"name": "n", "id": "1"}]),
        lambda p, **kw: ValueResolver(p, **kw).resolve("S", {"name": "d", "type": "Float"}, "??", 1),
        lambda p, **kw: MissingRequiredResolver(p, **kw).resolve("S", {"name": "n", "type": "String"}, []),
    ],
    ids=["header", "fk", "value", "missing_required"],
)
def test_every_resolver_caps_its_answers(ask):
    provider = CallRecorder([_empty_turn()] * 4)

    ask(provider)
    ask(provider, max_tokens=900)

    assert provider.limits == [600, 600, 900, 900]


def test_each_cut_off_answer_is_logged_with_how_to_raise_the_limit(caplog):
    provider = CallRecorder([_cut_off_turn(), _cut_off_turn()])

    structured_call(provider, "sys", "user", _TOOL, max_tokens=900)

    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 2
    assert all("submit" in w and "900" in w and "--max-tokens" in w for w in warnings)


def test_a_complete_answer_logs_no_warning(caplog):
    structured_call(CallRecorder([_turn_with({"x": 1})]), "sys", "user", _TOOL)

    assert caplog.records == []
