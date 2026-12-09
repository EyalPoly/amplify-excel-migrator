import threading
from types import SimpleNamespace

import pytest

from amplify_excel_migrator.agent.llm.base import (
    AssistantTurn,
    LLMProvider,
    RETRY_REASON,
    ToolCall,
    UserMessage,
)
from amplify_excel_migrator.agent.timing import TimedProvider, TimingRecorder, format_summary, person_waits, summarize


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


def _recorder():
    clock = FakeClock()
    return TimingRecorder(clock=clock), clock


def _call(rec, clock, duration, retry_reason=None, prompt=10, completion=5):
    start = rec.now()
    clock.advance(duration)
    rec.record_call(start, duration, prompt, completion, retry_reason, 1)


def test_stage_records_duration_and_name():
    rec, clock = _recorder()
    with rec.stage("fk"):
        clock.advance(2.0)
    (record,) = rec.records
    assert record["stage"] == "fk"
    assert record["duration_s"] == 2.0


def test_nested_stage_path():
    rec, clock = _recorder()
    with rec.stage("fk"):
        with rec.stage("approval"):
            clock.advance(1.0)
        assert rec.current_stage() == "fk"
    assert rec.current_stage() == ""
    inner = rec.records[0]
    assert inner["stage"] == "fk/approval"
    assert inner["name"] == "approval"


def test_stage_unwinds_on_exception():
    rec, clock = _recorder()
    with pytest.raises(ValueError):
        with rec.stage("fk"):
            clock.advance(1.0)
            raise ValueError("boom")
    assert rec.current_stage() == ""
    assert rec.records[0]["duration_s"] == 1.0


def test_record_call_takes_current_stage():
    rec, clock = _recorder()
    with rec.stage("fk"):
        _call(rec, clock, 1.0)
    llm = [r for r in rec.records if r["type"] == "llm"]
    assert llm[0]["stage"] == "fk"


def test_summarize_aggregates():
    rec, clock = _recorder()
    _call(rec, clock, 1.0)
    _call(rec, clock, 2.0, retry_reason="no tool call")
    _call(rec, clock, 3.0)
    for _ in range(2):
        with rec.stage("build_plan"):
            clock.advance(0.5)
    summary = summarize(rec)
    calls = summary["calls"]
    assert calls["count"] == 3
    assert calls["mean_s"] == 2.0
    assert calls["p50_s"] == 2.0
    assert calls["max_s"] == 3.0
    assert calls["reasks"] == 1
    assert calls["errors"] == 0
    assert calls["prompt_tokens"] == 30
    assert summary["by_stage"]["build_plan"]["count"] == 2
    assert calls["slowest"][0]["duration_s"] == 3.0
    assert summary["llm_vs_local"] == {"waiting_s": 6.0, "local_s": 1.0, "pacing_s": 0.0, "other_s": 0.0}
    assert summary["total_s"] == 7.0


def test_summarize_empty_recorder():
    rec, _ = _recorder()
    summary = summarize(rec)
    calls = summary["calls"]
    assert calls["count"] == 0
    assert calls["mean_s"] == 0.0
    assert calls["p95_s"] == 0.0
    assert calls["slowest"] == []
    assert isinstance(format_summary(summary), str)


def test_summarize_single_call_percentiles():
    rec, clock = _recorder()
    _call(rec, clock, 4.0)
    calls = summarize(rec)["calls"]
    assert calls["p50_s"] == calls["p95_s"] == calls["max_s"] == 4.0


def test_tokens_none_are_skipped_in_sum():
    rec, clock = _recorder()
    _call(rec, clock, 1.0, prompt=None, completion=None)
    _call(rec, clock, 1.0, prompt=7, completion=3)
    calls = summarize(rec)["calls"]
    assert calls["prompt_tokens"] == 7
    assert calls["completion_tokens"] == 3


def test_llm_vs_local_ignores_nested_spans():
    rec, clock = _recorder()
    with rec.stage("fk"):
        with rec.stage("approval"):
            clock.advance(1.0)
        clock.advance(1.0)
    assert summarize(rec)["llm_vs_local"]["local_s"] == 2.0


class FakeInner(LLMProvider):
    def __init__(self, clock=None, raw=None, error=None, elapsed=1.0, tool_calls=None, usage=None):
        self._clock, self._raw, self._error, self._elapsed = clock, raw, error, elapsed
        self._usage = usage
        self._tool_calls = tool_calls or []

    def generate(self, system, messages, tools):
        if self._clock:
            self._clock.advance(self._elapsed)
        if self._error:
            raise self._error
        return AssistantTurn(text="", tool_calls=self._tool_calls, raw=self._raw, usage=self._usage)


def _llm_records(rec):
    return [r for r in rec.records if r["type"] == "llm"]


def test_timed_provider_records_call():
    rec, clock = _recorder()
    raw = SimpleNamespace(usage=SimpleNamespace(prompt_tokens=12, completion_tokens=7))
    turn_calls = [ToolCall(id="1", name="t", arguments={})]
    inner = FakeInner(clock, raw=raw, tool_calls=turn_calls, elapsed=2.0)
    turn = TimedProvider(inner, rec).generate("sys", [UserMessage(content="hi")], [])
    (record,) = _llm_records(rec)
    assert turn.raw is raw
    assert (record["prompt_tokens"], record["completion_tokens"]) == (12, 7)
    assert record["retry"] is False
    assert record["error"] is False
    assert record["tool_calls"] == 1
    assert record["duration_s"] == 2.0


def test_anthropic_usage_names():
    rec, clock = _recorder()
    usage = SimpleNamespace(input_tokens=3, output_tokens=4)
    TimedProvider(FakeInner(clock, raw=["blocks"], usage=usage), rec).generate("s", [UserMessage(content="x")], [])
    record = _llm_records(rec)[0]
    assert (record["prompt_tokens"], record["completion_tokens"]) == (3, 4)


@pytest.mark.parametrize("raw", [None, SimpleNamespace()])
def test_missing_usage_gives_none(raw):
    rec, clock = _recorder()
    TimedProvider(FakeInner(clock, raw=raw), rec).generate("s", [UserMessage(content="x")], [])
    record = _llm_records(rec)[0]
    assert record["prompt_tokens"] is None
    assert record["completion_tokens"] is None


def test_timed_provider_records_the_retry_reason():
    rec, clock = _recorder()
    provider = TimedProvider(FakeInner(clock), rec)
    provider.generate("s", [UserMessage(content="a")], [])
    token = RETRY_REASON.set("no tool call")
    try:
        provider.generate("s", [UserMessage(content="a")], [])
    finally:
        RETRY_REASON.reset(token)

    first, second = _llm_records(rec)
    assert (first["retry"], first["retry_reason"]) == (False, None)
    assert (second["retry"], second["retry_reason"]) == (True, "no tool call")


def test_exception_still_records_and_propagates():
    rec, clock = _recorder()
    inner = FakeInner(clock, error=RuntimeError("down"), elapsed=1.5)
    with pytest.raises(RuntimeError):
        TimedProvider(inner, rec).generate("s", [UserMessage(content="x")], [])
    (record,) = _llm_records(rec)
    assert record["duration_s"] == 1.5
    assert record["tool_calls"] == 0
    assert record["error"] is True
    assert summarize(rec)["calls"]["errors"] == 1


def test_stage_label_from_enclosing_span():
    rec, clock = _recorder()
    with rec.stage("missing_required"):
        TimedProvider(FakeInner(clock), rec).generate("s", [UserMessage(content="x")], [])
    assert _llm_records(rec)[0]["stage"] == "missing_required"


def test_local_time_excludes_llm_and_pacing_inside_spans():
    rec, clock = _recorder()
    with rec.stage("fk"):
        clock.advance(2.0)  # local work
        with rec.stage("pace", kind="pacing"):
            clock.advance(3.0)
        _call(rec, clock, 4.0)
    clock.advance(1.0)  # outside any span
    summary = summarize(rec)
    assert summary["llm_vs_local"] == {"waiting_s": 4.0, "local_s": 2.0, "pacing_s": 3.0, "other_s": 1.0}
    parts = summary["llm_vs_local"]
    assert sum(parts.values()) == pytest.approx(summary["total_s"])


def test_by_stage_reports_llm_time_per_stage():
    rec, clock = _recorder()
    with rec.stage("fk"):
        _call(rec, clock, 4.0)
        with rec.stage("approval"):
            _call(rec, clock, 1.0)
    by_stage = summarize(rec)["by_stage"]
    assert by_stage["fk"]["llm_s"] == 4.0
    assert by_stage["approval"]["llm_s"] == 1.0


def test_tokens_are_none_when_no_call_reports_usage():
    rec, clock = _recorder()
    _call(rec, clock, 1.0, prompt=None, completion=None)
    summary = summarize(rec)
    assert summary["calls"]["prompt_tokens"] is None
    assert summary["calls"]["completion_tokens"] is None
    assert "Tokens: n/a" in format_summary(summary)


def test_summary_table_says_reasks_not_retries():
    rec, clock = _recorder()
    _call(rec, clock, 1.0)
    text = format_summary(summarize(rec))
    assert "re-asks" in text
    assert "retries" not in text


def _approvals(rec, clock, *windows):
    for start, end in windows:
        clock.advance(start - clock.t)
        with rec.stage("approval"):
            clock.advance(end - start)


def test_person_waits():
    rec, clock = _recorder()
    _approvals(rec, clock, (10, 11), (13, 14))
    with rec.stage("fk"):
        _approvals(rec, clock, (20, 21))

    assert person_waits(rec.records) == {
        "prompts": 3,
        "first_prompt_s": 10.0,
        "total_gap_s": 8.0,
        "longest_gap_s": 6.0,
    }
    assert summarize(rec)["person_waits"] == person_waits(rec.records)


def test_person_waits_without_prompts():
    assert person_waits([]) == {"prompts": 0, "first_prompt_s": None, "total_gap_s": 0.0, "longest_gap_s": 0.0}


def test_summary_reports_calls_and_answer_tokens_per_stage():
    rec, clock = _recorder()
    with rec.stage("fk"):
        _call(rec, clock, 1.0)
        _call(rec, clock, 1.0, retry_reason="bad name")
        with rec.stage("approval"):
            clock.advance(1.0)
    with rec.stage("value"):
        _call(rec, clock, 1.0, retry_reason="cut off", completion=None)
        _call(rec, clock, 1.0, retry_reason="cut off", completion=None)

    summary = summarize(rec)

    by_stage = summary["by_stage"]
    assert (by_stage["fk"]["calls"], by_stage["fk"]["completion_tokens"]) == (2, 10)
    assert (by_stage["value"]["calls"], by_stage["value"]["completion_tokens"]) == (2, None)
    assert (by_stage["approval"]["calls"], by_stage["approval"]["completion_tokens"]) == (0, None)
    assert summary["calls"]["retry_reasons"] == [
        {"stage": "value", "reason": "cut off", "count": 2},
        {"stage": "fk", "reason": "bad name", "count": 1},
    ]
    text = format_summary(summary)
    assert "mean answer 5 tok" in text
    assert "Retry reasons:" in text and "value: 2x cut off" in text
    assert "first prompt" in text


def test_timed_provider_records_a_cut_off():
    class CutOff(LLMProvider):
        def generate(self, system, messages, tools):
            return AssistantTurn(text="", tool_calls=[], truncated=True)

    rec, clock = _recorder()
    TimedProvider(CutOff(), rec).generate("s", [UserMessage(content="x")], [])
    TimedProvider(FakeInner(clock), rec).generate("s", [UserMessage(content="x")], [])

    assert [r["truncated"] for r in _llm_records(rec)] == [True, False]


def _in_thread(fn):
    thread = threading.Thread(target=fn)
    thread.start()
    thread.join(5)


def test_attributed_background_call_keeps_the_main_stage_untouched():
    rec, clock = _recorder()
    seen = {}

    def background():
        with rec.attributed("fk"):
            with rec.stage("pace", kind="pacing"):
                clock.advance(1.0)
            _call(rec, clock, 2.0)
            seen["stage"] = rec.current_stage()

    with rec.stage("value"):
        _in_thread(background)
        assert rec.current_stage() == "value"
    (span,) = [r for r in rec.records if r["type"] == "span" and r["name"] == "pace"]
    (call,) = [r for r in rec.records if r["type"] == "llm"]
    (main_span,) = [r for r in rec.records if r["type"] == "span" and r["name"] == "value"]
    assert (span["stage"], span["background"]) == ("fk/pace", True)
    assert (call["stage"], call["background"]) == ("fk", True)
    assert main_span["background"] is False
    assert seen["stage"] == "fk"


def test_foreground_records_are_not_background():
    rec, clock = _recorder()
    with rec.stage("fk"):
        _call(rec, clock, 1.0)
    assert [r["background"] for r in rec.records] == [False, False]


def test_overlapping_background_calls_do_not_distort_the_split():
    rec, clock = _recorder()
    with rec.stage("fk"):
        clock.advance(6.0)  # local work

        def background():
            for _ in range(2):
                rec.record_call(0.0, 8.0, 1, 1, None, 1)

        _in_thread(background)
        with rec.stage("wait", kind="waiting"):
            clock.advance(4.0)
    summary = summarize(rec)
    parts = summary["llm_vs_local"]
    assert parts == {"waiting_s": 4.0, "local_s": 6.0, "pacing_s": 0.0, "other_s": 0.0}
    assert summary["calls"]["total_s"] == 16.0
    assert sum(parts.values()) == pytest.approx(summary["total_s"])


def test_summary_wording_for_waiting_on_the_model():
    rec, clock = _recorder()
    _call(rec, clock, 1.0)
    assert "waiting on model" in format_summary(summarize(rec))
