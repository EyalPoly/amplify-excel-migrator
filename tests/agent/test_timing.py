from types import SimpleNamespace

import pytest

from amplify_excel_migrator.agent.llm.base import (
    AssistantMessage,
    AssistantTurn,
    LLMProvider,
    ToolCall,
    UserMessage,
)
from amplify_excel_migrator.agent.timing import TimedProvider, TimingRecorder, format_summary, summarize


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


def _call(rec, clock, duration, retry=False, prompt=10, completion=5):
    start = rec.now()
    clock.advance(duration)
    rec.record_call(start, duration, prompt, completion, retry, 1)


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
    _call(rec, clock, 2.0, retry=True)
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
    assert summary["llm_vs_local"] == {"llm_s": 6.0, "local_s": 1.0, "pacing_s": 0.0, "other_s": 0.0}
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


def test_retry_flag_when_messages_carry_history():
    rec, clock = _recorder()
    history = [UserMessage(content="a"), AssistantMessage(text="b", tool_calls=[]), UserMessage(content="c")]
    TimedProvider(FakeInner(clock), rec).generate("s", history, [])
    assert _llm_records(rec)[0]["retry"] is True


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
    assert summary["llm_vs_local"] == {"llm_s": 4.0, "local_s": 2.0, "pacing_s": 3.0, "other_s": 1.0}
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
