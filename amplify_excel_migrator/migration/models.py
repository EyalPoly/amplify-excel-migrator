"""Structured plan and result objects for the headless migration engine."""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


@dataclass
class FieldError:
    column: Optional[str]
    value: Any
    kind: str
    message: str
    closest_existing: List[Dict[str, Any]] = field(default_factory=list)


@dataclass
class RecordFailure:
    primary_field: str
    primary_field_value: Any
    error: str
    original_row: Dict[str, Any]
    field_errors: List[FieldError] = field(default_factory=list)


@dataclass(frozen=True)
class FkLink:
    column: str
    value: str
    record_name: str
    rows: int

    def __str__(self) -> str:
        unit = "row" if self.rows == 1 else "rows"
        return f"{self.column}: {self.value!r} → {self.record_name!r} ({self.rows} {unit})"


@dataclass
class SheetPlan:
    sheet_name: str
    status: str  # "ready" | "skipped"
    skip_reason: Optional[str]
    total_rows: int
    record_count: int
    records: List[Any]
    parsing_failures: List[RecordFailure]
    parsed_model_structure: Optional[Dict[str, Any]]
    row_dict_by_primary: Dict[str, Dict[str, Any]]
    # (record, source row) pairs; several rows can share a primary value.
    record_rows: List[Tuple[Any, Dict[str, Any]]] = field(default_factory=list)
    fk_links: List[FkLink] = field(default_factory=list)


@dataclass
class MigrationPlan:
    sheets: List[SheetPlan] = field(default_factory=list)

    def fk_links_by_sheet(self) -> Dict[str, List[Dict[str, Any]]]:
        return {sheet.sheet_name: [vars(link) for link in sheet.fk_links] for sheet in self.sheets if sheet.fk_links}


@dataclass
class SheetResult:
    sheet_name: str
    success_count: int
    failures: List[RecordFailure]
    skipped_count: int = 0


@dataclass
class MigrationResult:
    sheets: List[SheetResult]
    total_success: int

    def all_failures(self) -> List[RecordFailure]:
        return [failure for sheet in self.sheets for failure in sheet.failures]


@dataclass(frozen=True)
class NewRecordShape:
    """What a related model needs to create a record from a name alone."""

    primary_field: str
    team_model: Optional[str]
