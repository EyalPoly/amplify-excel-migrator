import threading
import time

import pytest

from amplify_excel_migrator.agent.timing import TimingRecorder, summarize
from amplify_excel_migrator.agent.work_ahead import WorkAhead

TIMEOUT = 5


def test_submit_returns_the_job_result():
    pool = WorkAhead(2)
    try:
        assert pool.result(pool.submit("fk", lambda: 41 + 1)) == 42
    finally:
        pool.close()


def test_job_runs_on_a_work_ahead_thread_attributed_to_its_stage():
    rec = TimingRecorder()
    pool = WorkAhead(1, rec)
    try:
        seen = pool.result(pool.submit("fk", lambda: (threading.current_thread().name, rec.current_stage())))
        assert seen[0].startswith("work-ahead")
        assert seen[1] == "fk"
        assert rec.current_stage() == ""
    finally:
        pool.close()


def test_result_records_a_waiting_span():
    rec = TimingRecorder()
    pool = WorkAhead(1, rec)
    try:
        pool.result(pool.submit("fk", lambda: None))
    finally:
        pool.close()
    waits = [r for r in rec.records if r["type"] == "span" and r["kind"] == "waiting"]
    assert [w["name"] for w in waits] == ["wait"]
    assert waits[0]["background"] is False
    assert summarize(rec)["llm_vs_local"]["waiting_s"] == pytest.approx(waits[0]["duration_s"])


def test_run_all_returns_results_in_job_order_when_jobs_finish_in_reverse():
    release = [threading.Event() for _ in range(3)]
    finished = []

    def job(i):
        def run():
            release[i].wait(TIMEOUT)
            finished.append(i)
            if i > 0:
                release[i - 1].set()
            return i

        return run

    pool = WorkAhead(3)
    try:
        release[2].set()
        assert pool.run_all([job(0), job(1), job(2)]) == [0, 1, 2]
        assert finished == [2, 1, 0]
    finally:
        pool.close()


def test_run_all_submits_under_the_callers_stage():
    rec = TimingRecorder()
    pool = WorkAhead(1, rec)
    try:
        with rec.stage("headers"):
            assert pool.run_all([lambda: rec.current_stage()]) == ["headers"]
    finally:
        pool.close()


def test_run_all_raises_the_first_error_and_cancels_the_rest():
    started = []

    def boom():
        raise RuntimeError("down")

    def later():
        started.append(1)

    pool = WorkAhead(1)
    try:
        with pytest.raises(RuntimeError):
            pool.run_all([boom] + [later] * 5)
    finally:
        pool.close()
    assert len(started) < 5


def test_close_cancels_queued_jobs_and_waits_for_the_running_one():
    running, release, cancelled = threading.Event(), threading.Event(), threading.Event()
    pool = WorkAhead(1)
    first = pool.submit("fk", lambda: (running.set(), release.wait(TIMEOUT)))
    second = pool.submit("fk", lambda: None)
    second.add_done_callback(lambda f: cancelled.set())
    assert running.wait(TIMEOUT)
    closer = threading.Thread(target=pool.close)
    closer.start()
    assert cancelled.wait(TIMEOUT)
    assert second.cancelled()
    assert closer.is_alive()
    release.set()
    closer.join(TIMEOUT)
    assert not closer.is_alive()
    assert first.done()


def test_workers_must_be_positive():
    with pytest.raises(ValueError):
        WorkAhead(0)
