import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from eval_pipeline import stamp_event  # noqa: E402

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
