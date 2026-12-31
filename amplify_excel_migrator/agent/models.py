"""Structured proposal/approval/event types for the agent engine."""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class ProposedChange:
    id: str
    sheet_name: str
    row: int
    column: str
    current_value: Any
    proposed_value: Any
    rationale: str


@dataclass
class ChangeProposal:
    summary: str
    changes: List[ProposedChange]

    def change_ids(self) -> List[str]:
        return [c.id for c in self.changes]


@dataclass
class ColumnRename:
    id: str
    sheet_name: str
    current_name: str
    new_name: str
    rationale: str


@dataclass
class ColumnRenameProposal:
    summary: str
    renames: List[ColumnRename]

    def rename_ids(self) -> List[str]:
        return [r.id for r in self.renames]


@dataclass
class ValueMapping:
    id: str
    sheet_name: str
    column: str
    from_value: Any
    to_value: Any
    rationale: str
    rows: int = 0


@dataclass
class ValueMappingProposal:
    summary: str
    mappings: List[ValueMapping]

    def mapping_ids(self) -> List[str]:
        return [m.id for m in self.mappings]


@dataclass
class ApprovalResult:
    approved_ids: List[str] = field(default_factory=list)
    rejected_ids: List[str] = field(default_factory=list)

    def is_approved(self, change_id: str) -> bool:
        return change_id in self.approved_ids


@dataclass
class GroupFormField:
    name: str
    type: str
    required: bool
    allowed_values: List[str]


@dataclass
class GroupFormError:
    group: Optional[int]  # 0-based; None: about the whole form
    field: Optional[str]  # None: about the whole group
    message: str


@dataclass
class GroupSplitProposal:
    sheet_name: str
    row: int  # as Excel numbers it
    field_name: str  # the custom-type field, "individualGroups"
    cells: Dict[str, str]  # failing workbook column -> original text
    context: Dict[str, Any]  # the whole row, blanks left out
    total: Optional[int]
    fields: List[GroupFormField]
    groups: List[Dict[str, Any]]  # the draft, or the person's own values after an invalid save
    drafted_by_model: bool
    single_group: Dict[str, Any]  # the row as one group, for when the cell is not several groups after all
    unread: Dict[str, str]  # sub-field -> shared value that could not be read
    errors: List[GroupFormError] = field(default_factory=list)


@dataclass
class NewRecord:
    id: str
    model: str
    name: str
    columns: List[str]  # every "Sheet.column" that holds the name
    rows: int
    team: Optional[str]  # None when the model has no team
    closest_existing: List[str]


@dataclass
class NewRecordProposal:
    summary: str
    records: List[NewRecord]


@dataclass
class NewRecordDecision:
    action: str  # "add", "use" another record's `name`, or "skip"
    name: Optional[str] = None


@dataclass
class AgentEvent:
    """A trajectory record. `kind` is an open label chosen by the emitter, not a closed set —
    sinks must tolerate kinds they don't know."""

    kind: str
    payload: Dict[str, Any]
