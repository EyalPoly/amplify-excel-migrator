import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from eval_pipeline import save_partial, stamp_event  # noqa: E402

from amplify_excel_migrator.agent.models import AgentEvent  # noqa: E402
from amplify_excel_migrator.agent.timing import TimingRecorder  # noqa: E402


def test_stamp_event_adds_ts():
    now = [0.0]
    recorder = TimingRecorder(clock=lambda: now[0])
    now[0] = 5.0

    stamped = stamp_event(AgentEvent(kind="dry_run", payload={"total_failed_rows": 3}), recorder)

    assert stamped == {"kind": "dry_run", "payload": {"total_failed_rows": 3}, "ts": 5.0}


def test_paced_provider_sleep_is_reported_as_pacing(monkeypatch):
    from eval_pipeline import _TimedPacedProvider

    class Inner:
        def generate(self, system, messages, tools):
            return "turn"

    now = [0.0]
    recorder = TimingRecorder(clock=lambda: now[0])
    monkeypatch.setattr("eval_pipeline.time.sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))

    assert _TimedPacedProvider(Inner(), 2.5, recorder).generate("s", [], []) == "turn"

    (span,) = recorder.records
    assert (span["name"], span["kind"], span["duration_s"]) == ("pace", "pacing", 2.5)


def test_save_partial_writes_timing_and_events_for_a_crashed_run(tmp_path):
    import json

    now = [0.0]
    recorder = TimingRecorder(clock=lambda: now[0])
    with recorder.stage("fk"):
        now[0] = 2.0
    out = tmp_path / "partial.json"

    save_partial(
        str(out),
        {"model": "qwen", "fk_resolver": "jebadiah"},
        [{"kind": "dry_run", "payload": {}, "ts": 1.0}],
        recorder,
        RuntimeError("down"),
    )

    data = json.loads(out.read_text())
    assert data["model"] == "qwen"
    assert data["fk_resolver"] == "jebadiah"
    assert data["crashed"] == "RuntimeError: down"
    assert data["timing"]["by_stage"]["fk"]["total_s"] == 2.0
    assert data["events"][0]["kind"] == "dry_run"


def test_prompt_recorder_saves_first_attempts_of_fk_and_value(tmp_path):
    import json

    from eval_pipeline import PromptRecorder

    from amplify_excel_migrator.agent.llm.base import RETRY_REASON, ToolSpec, UserMessage

    class Inner:
        def generate(self, system, messages, tools):
            return "turn"

    recorder = TimingRecorder()
    path = tmp_path / "prompts.jsonl"
    path.write_text("left over from an earlier run\n", encoding="utf-8")
    provider = PromptRecorder(Inner(), recorder, str(path))
    tool = ToolSpec("submit", "S", {"type": "object"})

    def ask(stage, user, retry_reason=None):
        token = RETRY_REASON.set(retry_reason)
        try:
            with recorder.stage(stage):
                return provider.generate("sys", [UserMessage(content=user)], [tool])
        finally:
            RETRY_REASON.reset(token)

    assert ask("headers", "h") == "turn"
    ask("fk", "דרור")
    ask("fk", "again", retry_reason="no tool call")
    ask("value", "v")

    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [(line["stage"], line["user"]) for line in lines] == [("fk", "דרור"), ("value", "v")]
    assert lines[0]["system"] == "sys"
    assert lines[0]["tool"] == {"name": "submit", "description": "S", "input_schema": {"type": "object"}}


class _RecordingReviewer:
    def review_renames(self, proposal):
        return ("renames", proposal)

    def review_value_mappings(self, proposal):
        return ("mappings", proposal)

    def review_new_records(self, proposal):
        return ("new records", proposal)

    def review_upload(self, ready):
        return ("upload", ready)

    def split_groups(self, proposal):
        return ("groups", proposal)

    def answer(self, question, choices=None):
        return ("answer", question) if choices is None else ("answer", question, choices)


def test_delayed_reviewer_passes_choices_through():
    from eval_pipeline import DelayedReviewer

    reviewer = DelayedReviewer(_RecordingReviewer(), 0.0, sleep=lambda seconds: None)

    assert reviewer.answer("q", choices=["A", "B"]) == ("answer", "q", ["A", "B"])


def test_delayed_reviewer_sleeps_once_before_each_review_and_returns_the_inner_result():
    from eval_pipeline import DelayedReviewer

    log = []
    reviewer = DelayedReviewer(_RecordingReviewer(), 3.0, sleep=lambda seconds: log.append(("sleep", seconds)))

    assert reviewer.review_renames("p") == ("renames", "p")
    assert reviewer.review_value_mappings("m") == ("mappings", "m")
    assert reviewer.review_new_records("n") == ("new records", "n")
    assert reviewer.review_upload({"S": 1}) == ("upload", {"S": 1})
    assert reviewer.answer("q") == ("answer", "q")
    assert reviewer.split_groups("g") == ("groups", "g")
    assert log == [("sleep", 3.0)] * 6
