"""Measure whether the local model server answers several requests at once faster than one at a time.

Replays prompts saved by `eval_pipeline.py --save-prompts` at each concurrency level and prints the
speed-up and the level to use as the work-ahead default. Run it with nothing else on the GPU.

Example:
    PYTHONPATH=$PWD .venv/bin/python scripts/gpu_parallel_test.py --prompts scripts/prompts_v11.jsonl
"""

import argparse
import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional

from amplify_excel_migrator.agent.llm.base import OUTPUT_LIMIT, ToolSpec, UserMessage
from amplify_excel_migrator.agent.llm.openai_compatible import OpenAICompatibleProvider
from amplify_excel_migrator.agent.resolvers.base import RESOLVER_MAX_TOKENS

MIN_SPEEDUP = 1.25
NEAR_FASTEST = 1.10


def choose_level(seconds_by_level: Dict[int, float]) -> int:
    baseline = seconds_by_level[1]
    qualifying = {
        level: seconds for level, seconds in seconds_by_level.items() if level > 1 and baseline / seconds >= MIN_SPEEDUP
    }
    if not qualifying:
        return 1
    fastest = min(qualifying.values())
    return min(level for level, seconds in qualifying.items() if seconds <= fastest * NEAR_FASTEST)


def load_prompts(path: Path, count: int) -> List[Dict[str, Any]]:
    by_stage: Dict[str, List[Dict[str, Any]]] = {"fk": [], "value": []}
    for line in path.read_text().splitlines():
        prompt = json.loads(line)
        if prompt["stage"] in by_stage:
            by_stage[prompt["stage"]].append(prompt)
    half = count // 2
    chosen = by_stage["fk"][:half] + by_stage["value"][: count - half]
    if len(chosen) < count:
        raise SystemExit(f"Only {len(chosen)} fk/value prompts in {path}; need {count}.")
    return chosen


def run_level(provider: OpenAICompatibleProvider, prompts: List[Dict[str, Any]], workers: int) -> float:
    def ask(prompt: Dict[str, Any]) -> None:
        token = OUTPUT_LIMIT.set(RESOLVER_MAX_TOKENS)
        try:
            provider.generate(prompt["system"], [UserMessage(content=prompt["user"])], [ToolSpec(**prompt["tool"])])
        finally:
            OUTPUT_LIMIT.reset(token)

    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(ask, prompts))
    return time.perf_counter() - started


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser()
    p.add_argument("--prompts", required=True)
    p.add_argument("--base-url", default="http://127.0.0.1:11435/v1")
    p.add_argument("--api-key", default="ollama")
    p.add_argument("--model", default="qwen3.5-text:4b")
    p.add_argument("--count", type=int, default=40)
    p.add_argument("--levels", default="1,2,4")
    return p


def main(argv: Optional[List[str]] = None) -> None:
    args = build_parser().parse_args(argv)
    levels = [int(n) for n in args.levels.split(",")]
    if 1 not in levels:
        raise SystemExit("--levels must include 1, the baseline.")
    prompts = load_prompts(Path(args.prompts), args.count)
    provider = OpenAICompatibleProvider(
        model=args.model,
        base_url=args.base_url,
        api_key=args.api_key,
        tool_choice="auto",
        temperature=0.1,
        reasoning_effort="none",
    )
    seconds: Dict[int, float] = {}
    for level in levels:
        run_level(provider, prompts[:level], level)  # untimed warm-up
        seconds[level] = run_level(provider, prompts, level)
    print(f"{'parallel':>8} {'seconds':>8} {'speed-up':>9}")
    for level in levels:
        print(f"{level:>8} {seconds[level]:>8.1f} {seconds[1] / seconds[level]:>8.2f}x")
    print(f"Chosen work-ahead: {choose_level(seconds)}")


if __name__ == "__main__":
    main()
