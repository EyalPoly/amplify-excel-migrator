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

    save_partial(str(out), "qwen", [{"kind": "dry_run", "payload": {}, "ts": 1.0}], recorder, RuntimeError("down"))

    data = json.loads(out.read_text())
    assert data["model"] == "qwen"
    assert data["crashed"] == "RuntimeError: down"
    assert data["timing"]["by_stage"]["fk"]["total_s"] == 2.0
    assert data["events"][0]["kind"] == "dry_run"
