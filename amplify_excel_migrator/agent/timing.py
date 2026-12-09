"""Wall-clock accounting for a pipeline run: nested stage spans plus one record per LLM call."""

import math
import threading
import time
from collections import Counter
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from amplify_excel_migrator.agent.llm.base import RETRY_REASON, AssistantTurn, LLMProvider, Message, ToolSpec

SLOWEST_CALLS = 10


class TimingRecorder:
    def __init__(self, clock: Callable[[], float] = time.perf_counter):
        self._clock = clock
        self._origin = clock()
        self._owner = threading.current_thread()
        self._local = threading.local()
        self.records: List[Dict[str, Any]] = []

    @property
    def _stack(self) -> List[str]:
        stack: Optional[List[str]] = getattr(self._local, "stack", None)
        if stack is None:
            stack = self._local.stack = []
        return stack

    def _is_background(self) -> bool:
        return threading.current_thread() is not self._owner

    @contextmanager
    def attributed(self, stage: str) -> Iterator[None]:
        """Name the current thread's stage for the calls and spans it records, without recording a span."""
        previous = self._local.__dict__.get("stack")
        self._local.stack = stage.split("/") if stage else []
        try:
            yield
        finally:
            self._local.stack = previous if previous is not None else []

    def now(self) -> float:
        return self._clock() - self._origin

    def current_stage(self) -> str:
        return "/".join(self._stack)

    @contextmanager
    def stage(self, name: str, kind: str = "local") -> Iterator[None]:
        self._stack.append(name)
        path = self.current_stage()
        start = self.now()
        try:
            yield
        finally:
            duration = self.now() - start
            self._stack.pop()
            self.records.append(
                {
                    "type": "span",
                    "stage": path,
                    "name": name,
                    "kind": kind,
                    "start_s": start,
                    "duration_s": duration,
                    "background": self._is_background(),
                }
            )

    def record_call(
        self,
        start_s: float,
        duration_s: float,
        prompt_tokens: Optional[int],
        completion_tokens: Optional[int],
        retry_reason: Optional[str],
        tool_calls: int,
        error: bool = False,
        truncated: bool = False,
    ) -> None:
        self.records.append(
            {
                "type": "llm",
                "stage": self.current_stage(),
                "start_s": start_s,
                "duration_s": duration_s,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "retry": retry_reason is not None,
                "retry_reason": retry_reason,
                "tool_calls": tool_calls,
                "error": error,
                "truncated": truncated,
                "background": self._is_background(),
            }
        )


def _usage_tokens(turn: AssistantTurn) -> Tuple[Optional[int], Optional[int]]:
    # Anthropic keeps usage off `raw` (raw is the content blocks), so `turn.usage` is checked first.
    usage = turn.usage if turn.usage is not None else getattr(turn.raw, "usage", None)
    if usage is None:
        return None, None
    prompt = getattr(usage, "prompt_tokens", None)
    completion = getattr(usage, "completion_tokens", None)
    if prompt is None:
        prompt = getattr(usage, "input_tokens", None)
    if completion is None:
        completion = getattr(usage, "output_tokens", None)
    return prompt, completion


class TimedProvider(LLMProvider):
    def __init__(self, inner: LLMProvider, recorder: TimingRecorder):
        self._inner = inner
        self._recorder = recorder

    def generate(self, system: str, messages: List[Message], tools: List[ToolSpec]) -> AssistantTurn:
        start = self._recorder.now()
        turn: Optional[AssistantTurn] = None
        try:
            turn = self._inner.generate(system, messages, tools)
            return turn
        finally:
            prompt, completion = _usage_tokens(turn) if turn else (None, None)
            self._recorder.record_call(
                start_s=start,
                duration_s=self._recorder.now() - start,
                prompt_tokens=prompt,
                completion_tokens=completion,
                retry_reason=RETRY_REASON.get(),
                tool_calls=len(turn.tool_calls) if turn else 0,
                error=turn is None,
                truncated=turn.truncated if turn else False,
            )


def _percentile(sorted_values: List[float], p: float) -> float:
    if not sorted_values:
        return 0.0
    rank = max(1, math.ceil(p * len(sorted_values)))
    return sorted_values[min(rank, len(sorted_values)) - 1]


def _token_sum(calls: List[Dict[str, Any]], key: str) -> Optional[int]:
    reported = [c[key] for c in calls if c[key] is not None]
    return sum(reported) if reported else None


def person_waits(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    """How long a person reviewing the run would have waited before and between prompts."""
    prompts = sorted(
        (r for r in records if r["type"] == "span" and r["name"] == "approval"), key=lambda r: r["start_s"]
    )
    gaps = [
        after["start_s"] - (before["start_s"] + before["duration_s"]) for before, after in zip(prompts, prompts[1:])
    ]
    return {
        "prompts": len(prompts),
        "first_prompt_s": prompts[0]["start_s"] if prompts else None,
        "total_gap_s": sum(gaps, 0.0),
        "longest_gap_s": max(gaps, default=0.0),
    }


def summarize(recorder: TimingRecorder) -> Dict[str, Any]:
    spans = [r for r in recorder.records if r["type"] == "span"]
    calls = [r for r in recorder.records if r["type"] == "llm"]

    by_stage: Dict[str, Dict[str, Any]] = {}
    for span in spans:
        entry = by_stage.setdefault(
            span["name"], {"count": 0, "total_s": 0.0, "llm_s": 0.0, "calls": 0, "completion_tokens": None}
        )
        entry["count"] += 1
        entry["total_s"] += span["duration_s"]
    retry_reasons: Counter = Counter()
    for call in calls:
        stage_name = call["stage"].rsplit("/", 1)[-1]
        if call["retry_reason"] is not None:
            retry_reasons[(stage_name, call["retry_reason"])] += 1
        if stage_name in by_stage:
            entry = by_stage[stage_name]
            entry["llm_s"] += call["duration_s"]
            entry["calls"] += 1
            if call["completion_tokens"] is not None:
                entry["completion_tokens"] = (entry["completion_tokens"] or 0) + call["completion_tokens"]

    durations = sorted(c["duration_s"] for c in calls)
    calls_total_s = sum(durations)
    # Background calls overlap the main thread, so only the main thread's own time is split: calls it made
    # itself plus the spans where it waited for a background answer. Subtracting overlapping calls would be wrong.
    foreground_spans = [s for s in spans if not s["background"]]
    foreground_calls = [c for c in calls if not c["background"]]
    waiting_s = sum(c["duration_s"] for c in foreground_calls) + sum(
        s["duration_s"] for s in foreground_spans if s["kind"] == "waiting"
    )
    pacing_s = sum(s["duration_s"] for s in foreground_spans if s["kind"] == "pacing")
    # Calls, waits and pacing sleeps run inside the top-level spans, so they are taken out to leave local work.
    # Nested spans (e.g. fk/approval) are already inside a top-level span and must not be added again.
    top_level_s = sum(s["duration_s"] for s in foreground_spans if "/" not in s["stage"])
    waiting_in_spans_s = sum(c["duration_s"] for c in foreground_calls if c["stage"]) + sum(
        s["duration_s"] for s in foreground_spans if s["kind"] == "waiting"
    )
    local_s = max(0.0, top_level_s - waiting_in_spans_s - pacing_s)
    total_s = recorder.now()
    other_s = max(0.0, total_s - waiting_s - pacing_s - local_s)

    return {
        "total_s": total_s,
        "by_stage": by_stage,
        "llm_vs_local": {"waiting_s": waiting_s, "local_s": local_s, "pacing_s": pacing_s, "other_s": other_s},
        "calls": {
            "count": len(calls),
            "total_s": calls_total_s,
            "mean_s": calls_total_s / len(calls) if calls else 0.0,
            "p50_s": _percentile(durations, 0.5),
            "p95_s": _percentile(durations, 0.95),
            "max_s": durations[-1] if durations else 0.0,
            "prompt_tokens": _token_sum(calls, "prompt_tokens"),
            "completion_tokens": _token_sum(calls, "completion_tokens"),
            "reasks": sum(1 for c in calls if c["retry"]),
            "errors": sum(1 for c in calls if c["error"]),
            "retry_reasons": [
                {"stage": stage, "reason": reason, "count": count}
                for (stage, reason), count in retry_reasons.most_common()
            ],
            "slowest": sorted(calls, key=lambda c: c["duration_s"], reverse=True)[:SLOWEST_CALLS],
        },
        "person_waits": person_waits(recorder.records),
        "records": recorder.records,
    }


def _format_tokens(calls: Dict[str, Any]) -> str:
    if calls["prompt_tokens"] is None and calls["completion_tokens"] is None:
        return "n/a (provider reported no usage)"
    return f"prompt {calls['prompt_tokens']}  completion {calls['completion_tokens']}"


def format_summary(summary: Dict[str, Any]) -> str:
    total = summary["total_s"]
    split = summary["llm_vs_local"]
    calls = summary["calls"]
    share = lambda s: f"{100 * s / total:.0f}%" if total else "n/a"

    lines = [
        f"Run time: {total:.1f}s  (waiting on model {split['waiting_s']:.1f}s {share(split['waiting_s'])}, "
        f"local {split['local_s']:.1f}s {share(split['local_s'])}, "
        f"pacing {split['pacing_s']:.1f}s {share(split['pacing_s'])}, "
        f"other {split['other_s']:.1f}s {share(split['other_s'])})",
        f"LLM calls: {calls['count']}  total {calls['total_s']:.1f}s (may exceed run time)  mean {calls['mean_s']:.2f}s  p50 {calls['p50_s']:.2f}s  "
        f"p95 {calls['p95_s']:.2f}s  max {calls['max_s']:.2f}s  "
        f"re-asks {calls['reasks']}  errors {calls['errors']}",
        f"Tokens: {_format_tokens(calls)}",
        "Stages (inclusive of nested stages; LLM time is that of the calls the stage asked for and may overlap it):",
    ]
    for name, entry in sorted(summary["by_stage"].items(), key=lambda kv: kv[1]["total_s"], reverse=True):
        line = f"  {name:<20} {entry['count']:>5}x  {entry['total_s']:>8.1f}s  (LLM {entry['llm_s']:.1f}s)"
        if entry["calls"] and entry["completion_tokens"] is not None:
            line += f"  {entry['calls']} calls, mean answer {entry['completion_tokens'] / entry['calls']:.0f} tok"
        lines.append(line)
    waits = summary["person_waits"]
    if waits["prompts"]:
        lines.append(
            f"Waits: first prompt after {waits['first_prompt_s']:.1f}s; {waits['prompts']} prompts, "
            f"between them {waits['total_gap_s']:.1f}s in total, longest {waits['longest_gap_s']:.1f}s"
        )
    if calls["retry_reasons"]:
        lines.append("Retry reasons:")
        for r in calls["retry_reasons"]:
            lines.append(f"  {r['stage'] or '-'}: {r['count']}x {r['reason']}")
    if calls["slowest"]:
        lines.append("Slowest LLM calls:")
        for c in calls["slowest"][:5]:
            lines.append(f"  {c['duration_s']:>7.2f}s  stage={c['stage'] or '-'}  retry={c['retry']}")
    return "\n".join(lines)
