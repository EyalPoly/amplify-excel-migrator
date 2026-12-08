from unittest.mock import MagicMock

import pytest

from amplify_excel_migrator.agent.llm.base import (
    OUTPUT_LIMIT,
    ToolSpec,
    ToolCall,
    UserMessage,
    AssistantMessage,
    ToolResultMessage,
)
from amplify_excel_migrator.agent.llm.claude import ClaudeProvider


def _block(type_, **kw):
    b = MagicMock()
    b.type = type_
    for k, v in kw.items():
        setattr(b, k, v)
    return b


def test_generate_parses_text_and_tool_calls():
    client = MagicMock()
    response = MagicMock()
    response.content = [
        _block("text", text="Inspecting."),
        _block("tool_use", id="toolu_1", name="read_sheet", input={"sheet": "Reporter"}),
    ]
    client.messages.create.return_value = response

    provider = ClaudeProvider(client=client, model="claude-opus-4-8")
    turn = provider.generate(
        system="You are a migration agent.",
        messages=[UserMessage(content="Start")],
        tools=[ToolSpec("read_sheet", "Read a sheet", {"type": "object", "properties": {}})],
    )

    assert turn.text == "Inspecting."
    assert turn.usage is response.usage
    assert turn.tool_calls == [ToolCall(id="toolu_1", name="read_sheet", arguments={"sheet": "Reporter"})]

    _, kwargs = client.messages.create.call_args
    assert kwargs["model"] == "claude-opus-4-8"
    assert kwargs["tools"][0]["name"] == "read_sheet"
    assert kwargs["tools"][0]["input_schema"] == {"type": "object", "properties": {}}


def test_tool_result_message_maps_to_user_tool_result_block():
    client = MagicMock()
    client.messages.create.return_value = MagicMock(content=[_block("text", text="ok")])
    provider = ClaudeProvider(client=client, model="claude-opus-4-8")

    provider.generate(
        system="s",
        messages=[
            UserMessage(content="start"),
            AssistantMessage(text="", tool_calls=[ToolCall("toolu_1", "read_sheet", {})]),
            ToolResultMessage(tool_call_id="toolu_1", content="cols: a,b", is_error=False),
        ],
        tools=[],
    )

    sent = client.messages.create.call_args.kwargs["messages"]
    # assistant turn carries a tool_use block; tool result is a user message with a tool_result block
    assert sent[1]["role"] == "assistant"
    assert sent[1]["content"][0]["type"] == "tool_use"
    assert sent[2]["role"] == "user"
    assert sent[2]["content"][0] == {
        "type": "tool_result",
        "tool_use_id": "toolu_1",
        "content": "cols: a,b",
        "is_error": False,
    }


def test_assistant_raw_content_is_round_tripped_verbatim():
    # When an AssistantMessage carries raw provider blocks (e.g. thinking + tool_use), send them unchanged.
    client = MagicMock()
    client.messages.create.return_value = MagicMock(content=[_block("text", text="ok")])
    provider = ClaudeProvider(client=client, model="claude-opus-4-8")
    raw_blocks = [
        {"type": "thinking", "thinking": "..."},
        {"type": "tool_use", "id": "toolu_1", "name": "dry_run", "input": {}},
    ]

    provider.generate(
        system="s",
        messages=[
            UserMessage(content="start"),
            AssistantMessage(text="", tool_calls=[ToolCall("toolu_1", "dry_run", {})], raw=raw_blocks),
        ],
        tools=[],
    )

    sent = client.messages.create.call_args.kwargs["messages"]
    assert sent[1] == {"role": "assistant", "content": raw_blocks}


def test_temperature_forwarded_only_when_set():
    client = MagicMock()
    client.messages.create.return_value = MagicMock(content=[_block("text", text="ok")])

    ClaudeProvider(client=client, model="claude-opus-4-8").generate("s", [UserMessage("x")], [])
    assert "temperature" not in client.messages.create.call_args.kwargs

    # 0.0 is a meaningful value (deterministic) and must be forwarded despite being falsy.
    ClaudeProvider(client=client, model="claude-opus-4-8", temperature=0.0).generate("s", [UserMessage("x")], [])
    assert client.messages.create.call_args.kwargs["temperature"] == 0.0


@pytest.mark.parametrize("limit, sent", [(600, 4000), (8000, 8000), (None, 16000)])
def test_output_limit_leaves_room_for_thinking(limit, sent):
    client = MagicMock()
    client.messages.create.return_value = MagicMock(content=[_block("text", text="ok")])

    token = OUTPUT_LIMIT.set(limit)
    try:
        ClaudeProvider(client=client).generate("s", [UserMessage("x")], [])
    finally:
        OUTPUT_LIMIT.reset(token)

    assert client.messages.create.call_args.kwargs["max_tokens"] == sent


@pytest.mark.parametrize("stop_reason, truncated", [("max_tokens", True), ("tool_use", False)])
def test_cut_off_answer_is_flagged(stop_reason, truncated):
    client = MagicMock()
    client.messages.create.return_value = MagicMock(content=[], stop_reason=stop_reason)

    turn = ClaudeProvider(client=client).generate("s", [UserMessage("x")], [])

    assert turn.truncated is truncated
