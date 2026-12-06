import pytest

from amplify_excel_migrator.agent.timing import TimingRecorder, format_summary, summarize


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
    assert calls["retries"] == 1
    assert calls["prompt_tokens"] == 30
    assert summary["by_stage"]["build_plan"]["count"] == 2
    assert calls["slowest"][0]["duration_s"] == 3.0
    assert summary["llm_vs_local"] == {"llm_s": 6.0, "local_s": 1.0}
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
