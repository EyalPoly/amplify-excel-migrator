import threading
import time

import pandas as pd
import pytest

from amplify_excel_migrator.agent.models import ApprovalResult
from amplify_excel_migrator.agent.pipeline import PreparationPipeline
from amplify_excel_migrator.agent.resolvers.fk import FkResolution
from amplify_excel_migrator.agent.resolvers.missing_required import MissingRequiredResolution
from amplify_excel_migrator.agent.work_ahead import WorkAhead
from amplify_excel_migrator.agent.workbook import WorkbookEditor
from tests.agent.test_pipeline import (
    AnsweringHandler,
    FakeHeaderResolver,
    FakeOrchestrator,
    FakeValueResolver,
    _failing_then_clean,
    _fix,
    _fk_failure,
    _missing_failure,
    ASK_HUMAN,
    PEOPLE_IN_CELL,
    _parse_failure,
    _pick_pipeline,
    _reporter_frame,
    _plan,
    _schema_provider,
    _value_pipeline,
)

TIMEOUT = 5
MAIN = threading.main_thread().name


def _candidates(name):
    return [{"name": name.upper(), "id": f"id-{name}", "score": 0.7}]


class LoggingFkResolver:
    def __init__(self, log, delay_by_value=None, on_call=None):
        self.log, self._delay, self._on_call = log, delay_by_value or {}, on_call
        self.calls = 0
        self._lock = threading.Lock()

    def resolve(self, sheet_name, column, bad_value, closest_existing):
        with self._lock:
            self.calls += 1
        self.log.append(("ask", bad_value, threading.current_thread().name))
        if self._on_call:
            self._on_call(bad_value)
        time.sleep(self._delay.get(bad_value, 0))
        return FkResolution("map", closest_existing[0]["name"])


class LoggingApproval:
    def __init__(self, log, on_review=None):
        self.log, self._on_review = log, on_review

    def review_renames(self, proposal):
        return ApprovalResult(approved_ids=[r.id for r in proposal.renames], rejected_ids=[])

    def review_value_mappings(self, proposal):
        self.log.append(("approve", proposal.mappings[0].from_value, threading.current_thread().name))
        if self._on_review:
            self._on_review(proposal.mappings[0].from_value)
        return ApprovalResult(approved_ids=[m.id for m in proposal.mappings], rejected_ids=[])

    def review_upload(self, ready):
        return set(ready)


def _fk_pipeline(values, resolver, approval, work_ahead, events=None):
    wb = WorkbookEditor({"Observation": pd.DataFrame({"reporterId": values, "count": [1] * len(values)})})
    failures = [_fk_failure("reporter", v, _candidates(v)) for v in values]
    orch = FakeOrchestrator([_plan("Observation", failures), _plan("Observation", [])])
    return PreparationPipeline(
        None,
        orch,
        wb,
        approval,
        _schema_provider,
        events.append if events is not None else (lambda e: None),
        FakeHeaderResolver([]),
        resolver,
        work_ahead=work_ahead,
        review_batch=1,
    )


def _work_ahead_threads():
    return [t for t in threading.enumerate() if t.name.startswith("work-ahead")]


def test_negative_setting_is_rejected():
    with pytest.raises(ValueError):
        _fk_pipeline(["a"], None, None, work_ahead=-1)


def test_zero_asks_each_question_only_when_reached():
    log = []
    pipe = _fk_pipeline(["a", "b"], LoggingFkResolver(log), LoggingApproval(log), work_ahead=0)

    pipe.run()

    assert log == [("ask", "a", MAIN), ("approve", "a", MAIN), ("ask", "b", MAIN), ("approve", "b", MAIN)]
    assert _work_ahead_threads() == []


def test_next_question_is_asked_while_a_proposal_is_reviewed():
    log, second_asked, seen = [], threading.Event(), []
    resolver = LoggingFkResolver(log, on_call=lambda v: second_asked.set() if v == "b" else None)

    def review(value):
        if value == "a":
            seen.append(second_asked.wait(TIMEOUT))

    pipe = _fk_pipeline(["a", "b"], resolver, LoggingApproval(log, on_review=review), work_ahead=1)
    pipe.run()

    assert seen == [True]
    assert [entry[2] for entry in log if entry[0] == "approve"] == [MAIN, MAIN]
    assert all(entry[2].startswith("work-ahead") for entry in log if entry[0] == "ask")


def test_same_proposals_and_events_for_any_setting():
    values = ["a", "b", "c", "d"]
    delays = {v: 0.03 * (len(values) - i) for i, v in enumerate(values)}
    runs = {}
    for setting in (0, 1, 4):
        log, events = [], []
        pipe = _fk_pipeline(values, LoggingFkResolver(log, delays), LoggingApproval(log), setting, events)
        pipe.run()
        runs[setting] = (
            [(e.kind, e.payload) for e in events],
            [(kind, value) for kind, value, _ in log if kind == "approve"],
        )
    assert runs[0] == runs[1] == runs[4]
    assert [value for _, value in runs[0][1]] == values


def test_background_failure_surfaces_at_its_question():
    log, gate_released = [], threading.Event()

    class Failing(LoggingFkResolver):
        def resolve(self, sheet_name, column, bad_value, closest_existing):
            if bad_value == "b":
                self.calls += 1
                raise RuntimeError("model server down")
            if bad_value == "c":
                threading.Timer(0.3, gate_released.set).start()
                gate_released.wait(TIMEOUT)
            return super().resolve(sheet_name, column, bad_value, closest_existing)

    resolver = Failing(log)
    pipe = _fk_pipeline(list("abcde"), resolver, LoggingApproval(log), work_ahead=1)

    with pytest.raises(RuntimeError, match="model server down"):
        pipe.run()

    assert [entry[:2] for entry in log if entry[0] == "approve"] == [("approve", "a")]
    assert resolver.calls == 3
    assert _work_ahead_threads() == []


def test_interrupt_leaves_nothing_running():
    log = []

    def interrupt(value):
        raise KeyboardInterrupt

    resolver = LoggingFkResolver(log, {v: 0.01 for v in map(str, range(10))})
    pipe = _fk_pipeline([str(i) for i in range(10)], resolver, LoggingApproval(log, on_review=interrupt), 1)

    with pytest.raises(KeyboardInterrupt):
        pipe.run()

    calls_at_exit = resolver.calls
    assert _work_ahead_threads() == []
    time.sleep(0.1)
    assert resolver.calls == calls_at_exit
    assert calls_at_exit < 10


@pytest.mark.parametrize("setting", [1, 8])
def test_more_workers_than_questions(setting):
    log = []
    pipe = _fk_pipeline(["a"], LoggingFkResolver(log), LoggingApproval(log), work_ahead=setting)
    assert pipe.run().final_clean


def test_no_questions():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"count": [1]})})
    orch = FakeOrchestrator([_plan("Observation", [])])
    pipe = PreparationPipeline(
        None,
        orch,
        wb,
        LoggingApproval([]),
        _schema_provider,
        lambda e: None,
        FakeHeaderResolver([]),
        None,
        work_ahead=3,
    )
    assert pipe.run().final_clean
    assert _work_ahead_threads() == []


class ThreadNamingValueResolver(FakeValueResolver):
    def resolve(self, sheet_name, field, bad_value, rows, in_use=None):
        self.threads = getattr(self, "threads", []) + [threading.current_thread().name]
        return super().resolve(sheet_name, field, bad_value, rows, in_use)


def _value_pipeline_with_pool(wb, orch, resolver, approval):
    pipe = _value_pipeline(wb, orch, approval, resolver)
    pipe._work_ahead = WorkAhead(1)
    return pipe


def test_same_cell_failing_twice_is_asked_once():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"Count": ["80+"]})})
    resolver = ThreadNamingValueResolver({"80+": _fix("80")})
    failure = _parse_failure(("individualGroups.count", "80+"), ("count", "80+"))
    pipe = _value_pipeline_with_pool(wb, _failing_then_clean(failure), resolver, AnsweringHandler())
    try:
        pipe._resolve_failures()
    finally:
        pipe._work_ahead.close()

    assert len(resolver.calls) == 1
    assert resolver.calls[0][0]["name"] == "count"
    assert resolver.threads[0].startswith("work-ahead")
    assert wb.sheets()["Observation"]["Count"].tolist() == ["80"]


@pytest.mark.parametrize("setting", [0, 1, 4])
def test_batches_are_identical_for_any_work_ahead(setting):
    wb = WorkbookEditor({"Observation": pd.DataFrame({"Depth": [f"d{i}" for i in range(7)]})})
    resolver = FakeValueResolver({f"d{i}": _fix(str(i)) for i in range(7)})
    approval = AnsweringHandler()
    failures = [_parse_failure(("depth", f"d{i}")) for i in range(7)]
    pipe = _value_pipeline(wb, _failing_then_clean(*failures), approval, resolver, review_batch=3)
    if setting:
        pipe._work_ahead = WorkAhead(setting)
    try:
        pipe._resolve_failures()
    finally:
        if pipe._work_ahead:
            pipe._work_ahead.close()

    proposed = [[m.from_value for m in p.mappings] for p in approval.seen_value_mapping_proposals]
    assert proposed == [["d0", "d1", "d2"], ["d3", "d4", "d5"], ["d6"]]


def test_moot_value_answer_is_discarded():
    wb = WorkbookEditor({"Observation": pd.DataFrame({"Count": ["80+"], "individualGroups.count": ["80+"]})})
    resolver = ThreadNamingValueResolver({"80+": _fix("80")})
    failure = _parse_failure(("individualGroups.count", "80+"), ("count", "80+"))
    pipe = _value_pipeline_with_pool(wb, _failing_then_clean(failure), resolver, AnsweringHandler())
    try:
        pipe._resolve_failures()
        assert pipe._queued == {}
    finally:
        pipe._work_ahead.close()

    assert wb.sheets()["Observation"]["Count"].tolist() == ["80"]


@pytest.mark.parametrize("setting", [0, 1])
def test_pick_is_the_same_for_any_work_ahead(setting):
    people = "Ran Golan , Naama Alon"
    values = ["a", people, "b"]
    failures = [_fk_failure("reporter", v, PEOPLE_IN_CELL if v == people else _candidates(v)) for v in values]
    approval = AnsweringHandler(answers=["A", "Naama Alon", "B"])
    pipe, wb, fk = _pick_pipeline(
        _reporter_frame(*values), failures, approval, [ASK_HUMAN, ASK_HUMAN], work_ahead=setting
    )
    pipe.header_resolver = FakeHeaderResolver([])

    pipe.run()

    assert fk.calls == 2
    assert [q.split("'")[3] for q in approval.seen_questions] == values
    assert approval.seen_choices == [["A"], ["Ran Golan", "Naama Alon", "Dror Gilat"], ["B"]]
    assert wb.sheets()["Observation"]["reporterId"].tolist() == ["A", "Naama Alon", "B"]
    assert _work_ahead_threads() == []


def test_foreign_keys_are_queued_after_values():
    log = []

    class LoggingValueResolver(FakeValueResolver):
        def resolve(self, sheet_name, field, bad_value, rows, in_use=None):
            log.append(("ask", bad_value, threading.current_thread().name))
            return super().resolve(sheet_name, field, bad_value, rows, in_use)

    wb = WorkbookEditor({"Observation": pd.DataFrame({"reporterId": ["a", "b"], "Depth": ["d0", "d1"]})})
    failures = [
        _fk_failure("reporter", "a", _candidates("a")),
        _parse_failure(("depth", "d0")),
        _fk_failure("reporter", "b", _candidates("b")),
        _parse_failure(("depth", "d1")),
    ]
    values = LoggingValueResolver({"d0": _fix("0"), "d1": _fix("1")})
    pipe = _value_pipeline(wb, _failing_then_clean(*failures), AnsweringHandler(), values)
    pipe.fk_resolver = LoggingFkResolver(log)
    pipe._work_ahead = WorkAhead(1)
    try:
        pipe._resolve_failures()
    finally:
        pipe._work_ahead.close()

    assert [value for _, value, _ in log] == ["d0", "d1", "a", "b"]
    assert all(thread.startswith("work-ahead") for _, _, thread in log)


class LoggingMissingResolver:
    """Gives a foreign-key job the chance to start while a missing-required question is being answered."""

    def __init__(self, log, fk_started):
        self.log, self._fk_started = log, fk_started

    def resolve(self, sheet_name, field, samples):
        self._fk_started.wait(0.2)
        self.log.append(("missing", field["name"], threading.current_thread().name))
        return MissingRequiredResolution("default", 1)


def _mixed_pipeline(log, plans):
    fk_started = threading.Event()
    wb = WorkbookEditor({"Observation": pd.DataFrame({"reporterId": ["a", "b"], "code": ["x", "y"]})})
    pipe = _value_pipeline(wb, FakeOrchestrator(plans), AnsweringHandler(), FakeValueResolver({}))
    pipe.fk_resolver = LoggingFkResolver(log, on_call=lambda value: fk_started.set())
    pipe.missing_required_resolver = LoggingMissingResolver(log, fk_started)
    pipe._work_ahead = WorkAhead(1)
    return pipe


def _run_resolve(pipe):
    try:
        pipe._resolve_failures()
    finally:
        pipe._work_ahead.close()


def test_foreign_keys_are_not_asked_until_missing_required_questions_are_answered():
    log = []
    failures = [
        _fk_failure("reporter", "a", _candidates("a")),
        _missing_failure("count"),
        _fk_failure("reporter", "b", _candidates("b")),
        _missing_failure("depth"),
    ]
    pipe = _mixed_pipeline(log, [_plan("Observation", failures), _plan("Observation", [])])

    _run_resolve(pipe)

    assert [value for _, value, _ in log] == ["count", "depth", "a", "b"]
    assert all(thread.startswith("work-ahead") for kind, _, thread in log if kind == "ask")


def test_an_already_asked_missing_required_group_does_not_hold_foreign_keys_back():
    log = []
    missing = _missing_failure("count")
    pipe = _mixed_pipeline(
        log,
        [
            _plan("Observation", [missing, _fk_failure("reporter", "a", _candidates("a"))]),
            _plan("Observation", [missing, _fk_failure("reporter", "b", _candidates("b"))]),
            _plan("Observation", []),
        ],
    )

    _run_resolve(pipe)

    assert [value for _, value, _ in log] == ["count", "a", "b"]
    assert all(thread.startswith("work-ahead") for kind, _, thread in log if kind == "ask")
