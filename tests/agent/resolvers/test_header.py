from amplify_excel_migrator.agent.llm.base import AssistantTurn, ToolCall
from amplify_excel_migrator.agent.resolvers.header import HeaderMapping, HeaderResolver

CANDIDATES = [
    {"name": "byUserId", "type": "ID", "required": True},
    {"name": "observationMethod", "type": "String", "required": False},
]


class SequenceProvider:
    """Returns one scripted single-object tool call per generate(); None => no tool call."""

    def __init__(self, args_list):
        self._args_list = list(args_list)
        self.calls = 0

    def generate(self, system, messages, tools):
        self.calls += 1
        args = self._args_list.pop(0)
        calls = [] if args is None else [ToolCall(id="1", name="submit_header_mapping", arguments=args)]
        return AssistantTurn(text="", tool_calls=calls)


def test_resolves_each_header_with_its_own_call():
    provider = SequenceProvider(
        [
            {"field": "byUserId"},
            {"field": "observationMethod"},
        ]
    )
    result = HeaderResolver(provider).resolve(
        "Observation", ["By", "Report type"], CANDIDATES, {"By": ["u1"], "Report type": ["camera"]}
    )
    assert result == [
        HeaderMapping(header="By", field="byUserId"),
        HeaderMapping(header="Report type", field="observationMethod"),
    ]
    assert provider.calls == 2  # one call per header, not one batched call


def test_unmappable_header_returns_none_field():
    provider = SequenceProvider([{"field": None}])
    result = HeaderResolver(provider).resolve("Observation", ["Mystery"], CANDIDATES, {"Mystery": ["x"]})
    assert result == [HeaderMapping(header="Mystery", field=None)]


def test_hallucinated_field_retried_then_none():
    provider = SequenceProvider(
        [
            {"field": "notAField"},
            {"field": "alsoNot"},
        ]
    )
    result = HeaderResolver(provider).resolve("Observation", ["By"], CANDIDATES, {"By": ["u1"]})
    assert result == [HeaderMapping(header="By", field=None)]
    assert provider.calls == 2  # invalid field triggers one retry, then gives up


def test_no_tool_call_yields_none_for_that_header():
    provider = SequenceProvider([None, None])
    result = HeaderResolver(provider).resolve("Observation", ["By"], CANDIDATES, {"By": ["u1"]})
    assert result == [HeaderMapping(header="By", field=None)]


class CapturingProvider:
    def __init__(self, args):
        self._args = args
        self.user = None

    def generate(self, system, messages, tools):
        self.user = messages[0].content
        return AssistantTurn(text="", tool_calls=[ToolCall(id="1", name="submit_header_mapping", arguments=self._args)])


def test_echoed_input_without_field_key_is_rejected_then_retried():
    # qwen's failure mode: it parrots the input JSON back (keys sheet/header/samples), with no
    # 'field' key. That must be rejected and retried, not accepted as a null mapping.
    provider = SequenceProvider(
        [
            {"sheet": "Observation", "header": "By", "samples": ["u1"]},
            {"field": "byUserId"},
        ]
    )
    result = HeaderResolver(provider).resolve("Observation", ["By"], CANDIDATES, {"By": ["u1"]})
    assert result == [HeaderMapping(header="By", field="byUserId")]
    assert provider.calls == 2


def test_user_prompt_is_prose_not_echobait_json():
    provider = CapturingProvider({"field": None})
    HeaderResolver(provider).resolve("Observation", ["Report type"], CANDIDATES, {"Report type": ["camera"]})
    u = provider.user
    assert "Report type" in u  # the header
    assert "byUserId" in u  # a candidate field name
    assert '"schema_fields"' not in u  # NOT the parrotable JSON blob


def test_tool_asks_for_no_rationale_or_confidence():
    class Capture:
        def generate(self, system, messages, tools):
            self.system, self.user, self.tool = system, messages[0].content, tools[0]
            return AssistantTurn(text="", tool_calls=[])

    provider = Capture()
    HeaderResolver(provider).resolve("Observation", ["By"], CANDIDATES, {})

    assert set(provider.tool.input_schema["properties"]) == {"field"}
    assert set(provider.tool.input_schema["required"]) == {"field"}
    for word in ("rationale", "confidence"):
        assert word not in provider.system and word not in provider.user


class ByHeaderProvider:
    def generate(self, system, messages, tools):
        field = "byUserId" if '"By"' in messages[0].content else "observationMethod"
        return AssistantTurn(
            text="", tool_calls=[ToolCall(id="1", name="submit_header_mapping", arguments={"field": field})]
        )


def test_headers_are_resolved_through_run_all_in_order():
    seen = []

    def run_all(jobs):
        seen.append(len(jobs))
        return [job() for job in reversed(jobs)][::-1]

    result = HeaderResolver(ByHeaderProvider()).resolve(
        "Observation", ["By", "Report type"], CANDIDATES, {}, run_all=run_all
    )
    assert seen == [2]
    assert result == [
        HeaderMapping(header="By", field="byUserId"),
        HeaderMapping(header="Report type", field="observationMethod"),
    ]


def test_without_run_all_headers_are_resolved_directly():
    result = HeaderResolver(ByHeaderProvider()).resolve("Observation", ["By"], CANDIDATES, {})
    assert result == [HeaderMapping(header="By", field="byUserId")]
