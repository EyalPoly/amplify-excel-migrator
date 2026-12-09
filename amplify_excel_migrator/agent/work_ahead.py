"""A small thread pool that lets the pipeline have the model answer upcoming questions in the background.

Threads rather than async because the LLM providers are synchronous. Only model calls belong in jobs:
approval, workbook edits, events and schema access stay on the main thread.
"""

from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import nullcontext
from typing import Callable, List, Optional, Sequence, TypeVar

from amplify_excel_migrator.agent.timing import TimingRecorder

T = TypeVar("T")

DEFAULT_WORK_AHEAD = 1


class WorkAhead:
    def __init__(self, workers: int, timing: Optional[TimingRecorder] = None):
        if workers < 1:
            raise ValueError("workers must be at least 1")
        self._timing = timing
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="work-ahead")

    def submit(self, stage: str, job: Callable[[], T]) -> "Future[T]":
        def attributed_job() -> T:
            with self._timing.attributed(stage) if self._timing else nullcontext():
                return job()

        return self._pool.submit(attributed_job)

    def result(self, future: "Future[T]") -> T:
        with self._timing.stage("wait", kind="waiting") if self._timing else nullcontext():
            return future.result()

    def run_all(self, jobs: Sequence[Callable[[], T]]) -> List[T]:
        stage = self._timing.current_stage() if self._timing else ""
        futures = [self.submit(stage, job) for job in jobs]
        try:
            return [self.result(future) for future in futures]
        except BaseException:
            for future in futures:
                future.cancel()
            raise

    def close(self) -> None:
        self._pool.shutdown(wait=True, cancel_futures=True)
