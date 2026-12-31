"""Approval boundary: the agent never edits or uploads without going through this."""

from typing import Any, Dict, List, Optional, Protocol, Set

from amplify_excel_migrator.agent.models import (
    ApprovalResult,
    ChangeProposal,
    ColumnRenameProposal,
    GroupSplitProposal,
    ValueMappingProposal,
)


class ApprovalHandler(Protocol):
    def review_changes(self, proposal: ChangeProposal) -> ApprovalResult:
        """Block until the human approves/rejects each change; return the partition."""
        ...

    def review_upload(self, plan_summary: Dict[str, int]) -> Set[str]:
        """Block until the human chooses which sheets to upload; return their names."""
        ...

    def review_renames(self, proposal: ColumnRenameProposal) -> ApprovalResult:
        """Block until the human approves/rejects each rename; return the partition."""
        ...

    def review_value_mappings(self, proposal: ValueMappingProposal) -> ApprovalResult:
        """Block until the human approves/rejects each value mapping; return the partition."""
        ...

    def answer(self, question: str, choices: Optional[List[str]] = None) -> str:
        """Block until the human answers a question; return the answer text.

        With `choices`, return one of them, a typed value, or "" to skip."""
        ...

    def split_groups(self, proposal: GroupSplitProposal) -> Optional[List[Dict[str, Any]]]:
        """Block until the human saves the groups of one row, or skips it (None).

        Return one dict per group, by sub-field name, with typed text or parsed values; blanks may be None or "".
        An invalid answer comes back as a new proposal that holds it, with `errors` set. Called only when the
        pipeline has a `group_split_resolver`."""
        ...


class RecordingApprovalHandler:
    """Test double: returns scripted decisions and records what it was asked."""

    def __init__(
        self,
        change_results: List[ApprovalResult],
        upload_selections: List[Set[str]],
        rename_results: Optional[List[ApprovalResult]] = None,
        value_mapping_results: Optional[List[ApprovalResult]] = None,
        answers: Optional[List[str]] = None,
        group_answers: Optional[List[Optional[List[Dict[str, Any]]]]] = None,
    ):
        self._change_results = list(change_results)
        self._upload_selections = list(upload_selections)
        self._rename_results = list(rename_results or [])
        self._value_mapping_results = list(value_mapping_results or [])
        self._answers = list(answers or [])
        self._group_answers = list(group_answers or [])
        self.seen_proposals: List[ChangeProposal] = []
        self.seen_upload_summaries: List[Dict[str, int]] = []
        self.seen_rename_proposals: List[ColumnRenameProposal] = []
        self.seen_value_mapping_proposals: List[ValueMappingProposal] = []
        self.seen_questions: List[str] = []
        self.seen_group_proposals: List[GroupSplitProposal] = []
        self.seen_choices: List[Optional[List[str]]] = []

    def review_changes(self, proposal: ChangeProposal) -> ApprovalResult:
        self.seen_proposals.append(proposal)
        return self._change_results.pop(0)

    def review_upload(self, plan_summary: Dict[str, int]) -> Set[str]:
        self.seen_upload_summaries.append(plan_summary)
        return self._upload_selections.pop(0)

    def review_renames(self, proposal: ColumnRenameProposal) -> ApprovalResult:
        self.seen_rename_proposals.append(proposal)
        return self._rename_results.pop(0)

    def review_value_mappings(self, proposal: ValueMappingProposal) -> ApprovalResult:
        self.seen_value_mapping_proposals.append(proposal)
        return self._value_mapping_results.pop(0)

    def answer(self, question: str, choices: Optional[List[str]] = None) -> str:
        self.seen_questions.append(question)
        self.seen_choices.append(choices)
        return self._answers.pop(0)

    def split_groups(self, proposal: GroupSplitProposal) -> Optional[List[Dict[str, Any]]]:
        self.seen_group_proposals.append(proposal)
        return self._group_answers.pop(0)
