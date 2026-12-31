"""Terminal review of the pipeline's proposals. An empty answer never approves anything."""

import re
from typing import Any, Dict, List, Optional, Set, Tuple

from amplify_excel_migrator.agent.models import (
    ApprovalResult,
    ChangeProposal,
    ColumnRenameProposal,
    ValueMappingProposal,
)

_SELECTION_HELP = "Answer 'all', 'none', or numbers such as 1,3-5."


def printable(text: Any) -> str:
    """Escape line breaks, terminal codes and text-direction marks, which could make a cell look like another one."""
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode() for c in str(text))


def confirmed(question: str) -> bool:
    return input(f"{question} (yes/no): ").strip().lower() == "yes"


def parse_selection(answer: str, count: int) -> Optional[Set[int]]:
    """The 1-based items an answer approves, None when it can't be read."""
    answer = answer.strip().lower()
    if answer in ("", "none", "no", "n"):
        return set()
    if answer == "all" or (count == 1 and answer in ("yes", "y")):
        return set(range(1, count + 1))
    selected: Set[int] = set()
    for part in re.split(r"[,\s]+", re.sub(r"\s*-\s*", "-", answer).strip(", ")):
        match = re.fullmatch(r"([0-9]+)(?:-([0-9]+))?", part)
        if match is None:
            return None
        first, last = int(match[1]), int(match[2] or match[1])
        if not 1 <= first <= last <= count:
            return None
        selected.update(range(first, last + 1))
    return selected


class TerminalApprovalHandler:
    def __init__(self, backend: str, dry_run: bool = False):
        self._backend = backend
        self._dry_run = dry_run

    def review_changes(self, proposal: ChangeProposal) -> ApprovalResult:
        return self._review(
            proposal.summary,
            [
                (c.id, f"{c.sheet_name}.{c.column} row {c.row}: {c.current_value!r} → {c.proposed_value!r}")
                for c in proposal.changes
            ],
        )

    def review_renames(self, proposal: ColumnRenameProposal) -> ApprovalResult:
        return self._review(
            proposal.summary, [(r.id, f"column {r.current_name!r} → {r.new_name!r}") for r in proposal.renames]
        )

    def review_value_mappings(self, proposal: ValueMappingProposal) -> ApprovalResult:
        items = []
        for m in proposal.mappings:
            before = "(empty)" if m.from_value is None else repr(m.from_value)
            items.append((m.id, f"{before} → {m.to_value!r} ({m.rows} row(s))"))
        return self._review(proposal.summary, items)

    def review_upload(self, plan_summary: Dict[str, int]) -> Set[str]:
        selected = set()
        print()
        for sheet_name, record_count in plan_summary.items():
            if self._dry_run:
                print(f"Dry run: {record_count} records of {printable(sheet_name)} are ready. Nothing is uploaded.")
            elif confirmed(f"Upload {record_count} records of {printable(sheet_name)} to {self._backend}?"):
                selected.add(sheet_name)
        return selected

    def answer(self, question: str, choices: Optional[List[str]] = None) -> str:
        print(f"\n{printable(question)}")
        if not choices:
            return input("Answer (Enter to skip): ").strip()
        for number, choice in enumerate(choices, 1):
            print(f"  {number}. {printable(choice)}")
        answer = input("Number or name (Enter to skip): ").strip()
        if re.fullmatch(r"[0-9]+", answer) and 1 <= int(answer) <= len(choices):
            return choices[int(answer) - 1]
        return answer

    @staticmethod
    def _review(summary: str, items: List[Tuple[str, str]]) -> ApprovalResult:
        print(f"\n{printable(summary)}")
        for number, (_, line) in enumerate(items, 1):
            print(f"  {number}. {printable(line)}")
        selected = parse_selection(input("Approve which? (all/none/numbers) [none]: "), len(items))
        while selected is None:
            print(_SELECTION_HELP)
            selected = parse_selection(input("Approve which? (all/none/numbers) [none]: "), len(items))
        return ApprovalResult(
            approved_ids=[item_id for number, (item_id, _) in enumerate(items, 1) if number in selected],
            rejected_ids=[item_id for number, (item_id, _) in enumerate(items, 1) if number not in selected],
        )
