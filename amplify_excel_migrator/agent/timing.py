"""Wall-clock accounting for a pipeline run: nested stage spans plus one record per LLM call."""

import math
import time
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from amplify_excel_migrator.agent.llm.base import AssistantTurn, LLMProvider, Message, ToolSpec

SLOWEST_CALLS = 10


class TimingRecorder:
    def __init__(self, clock: Callable[[], float] = time.perf_counter):
        self._clock = clock
        self._origin = clock()
        self._stack: List[str] = []
        self.records: List[Dict[str, Any]] = []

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
                {"type": "span", "stage": path, "name": name, "kind": kind, "start_s": start, "duration_s": duration}
            )

    def record_call(
        self,
        start_s: float,
        duration_s: float,
        prompt_tokens: Optional[int],
        completion_tokens: Optional[int],
        retry: bool,
        tool_calls: int,
        error: bool = False,
    ) -> None:
        self.records.append(
            {
                "type": "llm",
                "stage": self.current_stage(),
                "start_s": start_s,
                "duration_s": duration_s,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "retry": retry,
                "tool_calls": tool_calls,
                "error": error,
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
                # structured_call resends the earlier exchange when it retries, so history means a retry.
                retry=len(messages) > 1,
                tool_calls=len(turn.tool_calls) if turn else 0,
                error=turn is None,
            )


def _percentile(sorted_values: List[float], p: float) -> float:
    if not sorted_values:
        return 0.0
    rank = max(1, math.ceil(p * len(sorted_values)))
    return sorted_values[min(rank, len(sorted_values)) - 1]


def _token_sum(calls: List[Dict[str, Any]], key: str) -> Optional[int]:
    reported = [c[key] for c in calls if c[key] is not None]
    return sum(reported) if reported else None


def summarize(recorder: TimingRecorder) -> Dict[str, Any]:
    spans = [r for r in recorder.records if r["type"] == "span"]
    calls = [r for r in recorder.records if r["type"] == "llm"]

    by_stage: Dict[str, Dict[str, Any]] = {}
    for span in spans:
        entry = by_stage.setdefault(span["name"], {"count": 0, "total_s": 0.0, "llm_s": 0.0})
        entry["count"] += 1
        entry["total_s"] += span["duration_s"]
    for call in calls:
        stage_name = call["stage"].rsplit("/", 1)[-1]
        if stage_name in by_stage:
            by_stage[stage_name]["llm_s"] += call["duration_s"]

    durations = sorted(c["duration_s"] for c in calls)
    llm_s = sum(durations)
    pacing_s = sum(s["duration_s"] for s in spans if s["kind"] == "pacing")
    # LLM calls and pacing sleeps run inside the top-level spans, so they are taken out to leave local work.
    # Nested spans (e.g. fk/approval) are already inside a top-level span and must not be added again.
    top_level_s = sum(s["duration_s"] for s in spans if "/" not in s["stage"])
    llm_in_spans_s = sum(c["duration_s"] for c in calls if c["stage"])
    local_s = max(0.0, top_level_s - llm_in_spans_s - pacing_s)
    total_s = recorder.now()
    other_s = max(0.0, total_s - llm_s - pacing_s - local_s)

    return {
        "total_s": total_s,
        "by_stage": by_stage,
        "llm_vs_local": {"llm_s": llm_s, "local_s": local_s, "pacing_s": pacing_s, "other_s": other_s},
        "calls": {
            "count": len(calls),
            "mean_s": llm_s / len(calls) if calls else 0.0,
            "p50_s": _percentile(durations, 0.5),
            "p95_s": _percentile(durations, 0.95),
            "max_s": durations[-1] if durations else 0.0,
            "prompt_tokens": _token_sum(calls, "prompt_tokens"),
            "completion_tokens": _token_sum(calls, "completion_tokens"),
            "reasks": sum(1 for c in calls if c["retry"]),
            "errors": sum(1 for c in calls if c["error"]),
            "slowest": sorted(calls, key=lambda c: c["duration_s"], reverse=True)[:SLOWEST_CALLS],
        },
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
        f"Run time: {total:.1f}s  (LLM {split['llm_s']:.1f}s {share(split['llm_s'])}, "
        f"local {split['local_s']:.1f}s {share(split['local_s'])}, "
        f"pacing {split['pacing_s']:.1f}s {share(split['pacing_s'])}, "
        f"other {split['other_s']:.1f}s {share(split['other_s'])})",
        f"LLM calls: {calls['count']}  mean {calls['mean_s']:.2f}s  p50 {calls['p50_s']:.2f}s  "
        f"p95 {calls['p95_s']:.2f}s  max {calls['max_s']:.2f}s  "
        f"re-asks {calls['reasks']}  errors {calls['errors']}",
        f"Tokens: {_format_tokens(calls)}",
        "Stages (inclusive of nested stages and the LLM time inside them):",
    ]
    for name, entry in sorted(summary["by_stage"].items(), key=lambda kv: kv[1]["total_s"], reverse=True):
        lines.append(f"  {name:<20} {entry['count']:>5}x  {entry['total_s']:>8.1f}s  (LLM {entry['llm_s']:.1f}s)")
    if calls["slowest"]:
        lines.append("Slowest LLM calls:")
        for c in calls["slowest"][:5]:
            lines.append(f"  {c['duration_s']:>7.2f}s  stage={c['stage'] or '-'}  retry={c['retry']}")
    return "\n".join(lines)
