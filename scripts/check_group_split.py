"""Check the group split prompt on real cells. The cases file holds real data, so it is never committed.

    python scripts/check_group_split.py --cases scripts/group_split_cases.json

The file is {"fields": [...], "cases": [{"kind", "cells", "failing", "total", "expected"}]}; `expected` is null
when the cell is one value, and a case may carry "row" to name it in the output."""

import argparse
import json
import logging
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from eval_agent_trajectory import build_provider  # noqa: E402

from amplify_excel_migrator.agent.group_form import GroupRow, draft_groups  # noqa: E402
from amplify_excel_migrator.agent.resolvers.base import RESOLVER_MAX_TOKENS  # noqa: E402
from amplify_excel_migrator.agent.resolvers.group_split import GroupSplitResolver  # noqa: E402
from amplify_excel_migrator.schema import FieldParser  # noqa: E402

COUNT = "count"
NEVER_CHECKED = "never_checked"  # a row the pipeline would not send to the model


def is_correct(drafted: List[Dict[str, Any]], expected: List[Dict[str, Any]]) -> bool:
    """Same number of groups and, in any order, equal on the keys of `expected`."""
    if len(drafted) != len(expected):
        return False
    if not expected:
        return True
    first, rest = expected[0], expected[1:]
    return any(
        all(key in group and group[key] == value for key, value in first.items())
        and is_correct(drafted[:i] + drafted[i + 1 :], rest)
        for i, group in enumerate(drafted)
    )


def check_case(
    resolver: GroupSplitResolver, parser: FieldParser, fields: List[Dict[str, Any]], case: Dict[str, Any], sheet: str
) -> Tuple[str, List[Dict[str, Any]], bool]:
    """The verdict, the draft a person would see, and whether it is right apart from the counts."""
    row = GroupRow(
        fields=fields,
        cells=case["cells"],
        failing=case["failing"],
        total_field=COUNT,
        total=case["total"],
    )
    split = resolver.resolve(sheet, row)
    verdict = split.action if split else "no_output"
    if split is None or verdict != "groups":
        return verdict, [], case["expected"] is None
    drafted = draft_groups(row, split.groups, parser)[0] if split.groups else []
    if case["expected"] is None:
        return verdict, drafted, False
    # The person enters the counts, so the model is not judged on them.
    expected = [{key: value for key, value in group.items() if key != COUNT} for group in case["expected"]]
    return verdict, drafted, is_correct(drafted, expected)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--cases", default="scripts/group_split_cases.json")
    p.add_argument("--sheet-as", default="Observation")
    p.add_argument("--model", default="qwen3.5-text:4b")
    p.add_argument("--base-url", default="http://localhost:11434/v1")
    p.add_argument("--api-key", default="ollama")
    p.add_argument("--temperature", type=float, default=0.1)
    p.add_argument("--reasoning-effort", default="none", choices=["none", "low", "medium", "high"])
    p.add_argument("--max-tokens", type=int, default=None)
    return p


def main(argv: Optional[List[str]] = None) -> None:
    args = build_parser().parse_args(argv)
    with open(args.cases, encoding="utf-8") as fh:
        data = json.load(fh)

    parser = FieldParser()
    resolver = GroupSplitResolver(build_provider(args), parser, max_tokens=args.max_tokens or RESOLVER_MAX_TOKENS)
    right: Counter = Counter()
    called_groups: Counter = Counter()
    seen: Counter = Counter()
    for case in data["cases"]:
        kind = case["kind"]
        if kind == NEVER_CHECKED:
            continue
        verdict, drafted, correct = check_case(resolver, parser, data["fields"], case, args.sheet_as)
        seen[kind] += 1
        right[kind] += correct
        called_groups[kind] += verdict == "groups"
        texts = " | ".join(f"{name}: {case['cells'][name]}" for name in case["failing"])
        print(f"[{'ok' if correct else 'WRONG'}] {kind} row {case.get('row', '?')}  {texts}")
        print(f"    {verdict}  {json.dumps(drafted, ensure_ascii=False)}")
        if not correct:
            print(f"    expected  {json.dumps(case['expected'], ensure_ascii=False)}")

    print()
    for kind, total in seen.items():
        print(f"{kind}: {right[kind]} of {total} right apart from counts, {called_groups[kind]} called groups")


if __name__ == "__main__":
    logging.getLogger("amplify_excel_migrator").setLevel(logging.ERROR)
    main()
