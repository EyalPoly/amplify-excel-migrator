"""Deterministic driver: reconcile headers, then resolve FK and missing-required failures via
single-shot LLM resolvers, with a human approving every proposal. No agentic loop."""

import json
import re
import sys
from concurrent.futures import Future
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Any, Callable, ContextManager, Dict, FrozenSet, List, Optional, Set, Tuple, Union

import pandas as pd

from amplify_excel_migrator.agent.group_form import GroupRow, build_proposal, check_answer
from amplify_excel_migrator.agent.models import (
    AgentEvent,
    ApprovalResult,
    ColumnRename,
    ColumnRenameProposal,
    NewRecord,
    NewRecordDecision,
    NewRecordProposal,
    ValueMapping,
    ValueMappingProposal,
)
from amplify_excel_migrator.agent.resolvers.fk import FkResolution
from amplify_excel_migrator.agent.timing import TimingRecorder
from amplify_excel_migrator.agent.work_ahead import DEFAULT_WORK_AHEAD, WorkAhead
from amplify_excel_migrator.agent.workbook import WorkbookEditor
from amplify_excel_migrator.data.transformer import DataTransformer, normalize_name
from amplify_excel_migrator.graphql.executor import STATUS_FIELDS
from amplify_excel_migrator.graphql.team_scope import EDITOR_GROUPS_FIELD, TEAM_FIELD
from amplify_excel_migrator.migration.failure_grouping import summarize_failures
from amplify_excel_migrator.schema import FieldParser
from amplify_excel_migrator.schema.field_parser import INT_TYPES


def fk_workbook_column(df: Any, group_column: str, bad_value: Any) -> Optional[str]:
    for cand in (group_column, f"{group_column}Id"):
        if cand in df.columns:
            return cand
    # A 'Reporter' header is read as the reporter field. Scanning for the value instead would find whichever
    # column holds it first, and a second FK column holding the same text would be written into the wrong one.
    for cand in (group_column, f"{group_column}Id"):
        header = workbook_column_for(df, cand)
        if header is not None:
            return header
    for col in df.columns:
        try:
            if (df[col] == bad_value).any():
                return str(col)
        except Exception:
            continue
    return None


# Never a rename target: a spreadsheet cell written there would set a record's access or delete state.
_SYSTEM_FIELDS = frozenset({EDITOR_GROUPS_FIELD, *STATUS_FIELDS, "deletedBy", "lastEditedBy", "lastEditedAt"})


def unmatched_headers(
    columns: List[str], fields: List[Dict[str, Any]], sub_fields: Optional[Dict[str, List[str]]] = None
) -> Tuple[List[str], List[str]]:
    """Split columns into those the transformer already matches to a schema field and those it does not.

    The transformer matches a column when its camelCase form equals a field name, OR (for is_id
    foreign-key fields like 'reporterId') when the camelCase form equals the field name minus 'Id' —
    so a 'Reporter' column resolves 'reporterId' with no rename. A column that is a sub-field of a
    custom-type field ('Stage', or 'individualGroups.stage') is matched too, because the transformer builds
    the custom type from such columns. `uncovered` returns the field names left unmatched, offered to the
    resolver as rename targets; a custom-type field is never one, since renaming onto it makes every row
    fail with "can't be imported as one cell"."""
    field_names = {f["name"] for f in fields}
    id_field_by_stripped = {
        f["name"][:-2]: f["name"] for f in fields if f.get("is_id") and f["name"].endswith("Id") and len(f["name"]) > 2
    }
    camel_columns = [DataTransformer.to_camel_case(str(col)) for col in columns]
    # Once a custom type has dotted columns, the transformer ignores its bare ones.
    sub_field_names = {
        name
        for parent, names in (sub_fields or {}).items()
        if not any(col.startswith(f"{parent}.") for col in camel_columns)
        for name in names
    }
    dotted_columns = {f"{parent}.{name}" for parent, names in (sub_fields or {}).items() for name in names}

    covered_field_names: set = set()
    unmatched: List[str] = []
    for col in columns:
        camel = DataTransformer.to_camel_case(col)
        if camel in field_names:
            covered_field_names.add(camel)
        elif camel in id_field_by_stripped:
            covered_field_names.add(id_field_by_stripped[camel])
        elif camel in sub_field_names or col in dotted_columns:
            continue
        else:
            unmatched.append(col)
    uncovered = [
        f["name"]
        for f in fields
        if f["name"] not in covered_field_names and f["name"] not in _SYSTEM_FIELDS and not f.get("is_custom_type")
    ]
    return unmatched, uncovered


def sub_field_targets(
    columns: List[str], fields: List[Dict[str, Any]], sub_fields: Dict[str, List[Dict[str, Any]]]
) -> List[Dict[str, Any]]:
    """The sub-fields of list custom types that no column feeds yet, as rename targets.

    A dash in such a column splits the row into groups. A name the top level also has (`count`, or `reporter`
    beside `reporterId`) would feed both, so it is offered only dotted."""
    camel_columns = {DataTransformer.to_camel_case(str(col)) for col in columns}
    taken = {f["name"] for f in fields}
    taken |= {f["name"][:-2] for f in fields if f.get("is_id") and f["name"].endswith("Id")}

    targets: Dict[str, Dict[str, Any]] = {}
    for parent in fields:
        if not (parent.get("is_custom_type") and parent.get("is_list")):
            continue
        prefix = f"{parent['name']}."
        dotted = any(col.startswith(prefix) for col in camel_columns)
        for sub in sub_fields.get(parent["name"], []):
            if sub.get("is_custom_type") or sub.get("is_id"):
                continue
            name = prefix + sub["name"] if dotted else sub["name"]
            if name in camel_columns or (not dotted and name in taken):
                continue
            targets.setdefault(name, {"name": name, "type": sub.get("type"), "required": sub.get("is_required", False)})
    return list(targets.values())


HEADER_QUESTION = re.compile(r"^Sheet '(.*?)': which field is column '(.*?)'\? ")


def header_question(sheet_name: str, header: str, samples: List[Any], kept_as: Optional[str] = None) -> str:
    values = f"Sample values: {', '.join(str(v) for v in samples)}. " if samples else ""
    blank = f"keep it as '{kept_as}'" if kept_as else "leave it out"
    return f"Sheet '{sheet_name}': which field is column '{header}'? {values}Leave blank to {blank}."


def mismatched_columns(
    df: Any, fields: List[Dict[str, Any]], field_parser: FieldParser, sample_size: int = 20
) -> Dict[str, str]:
    """Columns that match a field by name but whose values mostly don't fit it ('Time' holding 'Light').

    Foreign keys are skipped: their cells are names, which can't be judged against an id."""
    field_by_name = {f["name"]: f for f in fields if not f.get("is_id") and not f.get("is_custom_type")}
    mismatched: Dict[str, str] = {}
    for col in df.columns:
        matched = field_by_name.get(DataTransformer.to_camel_case(str(col)))
        if matched is None:
            continue
        values = [v for v in df[col].dropna().unique().tolist() if str(v).strip()][:sample_size]
        if not values:
            continue
        failing = sum(1 for v in values if not field_parser.value_fits(matched, v))
        if failing * 2 > len(values):
            mismatched[str(col)] = matched["name"]
    return mismatched


def field_for_failure_column(column: str, fields: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The schema field a failure column reports on. The transformer reports an FK under the field name
    minus 'Id' ('group' for groupId), so a column also matches an is_id field via '+Id'."""
    by_name = {f["name"]: f for f in fields}
    camel = DataTransformer.to_camel_case(column)
    if camel in by_name:
        return by_name[camel]
    fk = by_name.get(f"{camel}Id")
    return fk if fk is not None and fk.get("is_id") else None


def workbook_column_for(df: Any, column: str) -> Optional[str]:
    """The workbook header the transformer reads as `column`: it camelCases headers before parsing, so a
    'Count' header carries the 'count' failure."""
    for col in df.columns:
        if DataTransformer.to_camel_case(str(col)) == column:
            return str(col)
    return None


def sub_field_workbook_column(df: Any, parent: str, sub_field: str) -> Optional[str]:
    """The column a custom-type sub-field is read from: the dotted `parent.sub` one if present (the transformer
    then ignores bare columns), else the bare column whose camelCase is the sub-field name."""
    dotted = f"{parent}.{sub_field}"
    if dotted in df.columns:
        return dotted
    return workbook_column_for(df, sub_field)


def _matching_cells(df: Any, column: str, value: Any) -> List[Any]:
    """The distinct raw cells the failure `value` was reported for; the transformer reports the cleaned cell."""
    cells = []
    for cell in df[column].dropna().unique().tolist():
        try:
            if bool(cell == value) or bool(FieldParser.clean_input(cell) == value):
                cells.append(cell)
        except (TypeError, ValueError):
            continue
    return cells


def enum_in_use(
    df: Any, workbook_column: str, field: Dict[str, Any], field_parser: FieldParser, limit: int = 8
) -> List[Tuple[str, str, int]]:
    """How the sheet already spells the field's enum values, most frequent first: `(cell, value, rows)`."""
    allowed = field.get("inline_enum_values")
    if not field.get("is_enum") or not allowed or field.get("in_groups"):
        return []
    in_use = []
    for cell, rows in df[workbook_column].dropna().value_counts().items():
        text = str(cell)
        if text in allowed:
            continue
        value = field_parser.parse_field_input(field, field["name"], FieldParser.clean_input(cell))
        if value is not None:
            in_use.append((text, str(value), int(rows)))
    return in_use[:limit]


DEFAULT_REVIEW_BATCH = 10

# The pick that means "add the value as a new record". A cell can't hold a NUL, so it is no record's name.
_CREATE = "\0create"
_UNLINKED = "the record was added, but these rows still don't link to it; run again, or check that you can read it"


@dataclass
class _PendingMapping:
    mapping: ValueMapping
    summary: str
    on_approved: Callable[[], bool]
    on_rejected: Callable[[], bool]


@dataclass
class _HeldRecord:
    """A new record waiting for its list, with every failure group of the round that names it."""

    record: NewRecord
    groups: List[Tuple[str, Dict[str, Any]]]


@dataclass
class _ValueTarget:
    schema_field: Dict[str, Any]
    workbook_column: str
    resolver_field: Dict[str, Any]
    in_use: List[Tuple[str, str, int]]


# A form with errors is shown again this many times before the row counts as skipped.
_MAX_REOPENED = 3

# (sheet name, row label in the workbook frame)
_RowKey = Tuple[str, Any]


@dataclass
class _SplitRow:
    """A row with cells that may describe several groups of the custom type `parent`."""

    parent: str
    failing: Dict[str, str]  # sub-field -> the workbook column it is read from
    row: GroupRow


@dataclass
class PipelineReport:
    uploaded: int = 0
    final_clean: bool = False
    needs_create: List[Dict[str, Any]] = field(default_factory=list)
    needs_human: List[Dict[str, Any]] = field(default_factory=list)
    needs_value: List[Dict[str, Any]] = field(default_factory=list)
    unresolved_headers: List[Dict[str, Any]] = field(default_factory=list)
    remaining_groups: List[Dict[str, Any]] = field(default_factory=list)
    failing_rows: int = 0


def _rename_id(sheet: str, current: str, new: str) -> str:
    return f"{sheet}:{current}->{new}"


def _mapping_id(sheet: str, column: str, from_value: Any, to_value: Any) -> str:
    return f"{sheet}:{column}:{from_value}->{to_value}"


def _without_rationale(change: Any) -> Dict[str, Any]:
    return {key: value for key, value in vars(change).items() if key != "rationale"}


def _sample_rows(df: Any, limit: int = 3) -> List[Dict[str, Any]]:
    return [{k: v for k, v in row.items() if pd.notna(v)} for row in df.head(limit).to_dict("records")]


def _names_several_people(group: Dict[str, Any]) -> bool:
    """A cell that lists people the sheet has records for is a choice only a person can make."""
    return any(candidate.get("part") for candidate in group["closest_existing"])


def _matching_name(answer: str, known: List[str]) -> Optional[str]:
    if answer in known:
        return answer
    same_spelling = {name for name in known if normalize_name(name) == normalize_name(answer)}
    return same_spelling.pop() if len(same_spelling) == 1 else None


def _fk_pick_key(group: Dict[str, Any]) -> Tuple[str, FrozenSet[Tuple[str, str]]]:
    return str(group["value"]), frozenset((c["name"], c["id"]) for c in group["closest_existing"])


def _pick_question(sheet_name: str, group: Dict[str, Any]) -> str:
    return (
        f"Sheet '{sheet_name}': '{group['value']}' in '{group['column']}' ({group['count']} row(s)) "
        "matches no record. Pick the one it means, type a name, or leave blank to skip."
    )


def _group_question(sheet_name: str, excel_row: int, column: str, value: Any) -> str:
    # The row number also keeps two skipped rows with the same text apart in the report.
    return f"Sheet '{sheet_name}', row {excel_row}: '{value}' in '{column}' may describe several groups. What are they?"


def _row_values(df: Any, label: Any) -> Dict[str, Any]:
    """A row's cells by workbook column, blanks left out, as plain Python values."""
    values = {str(column): df.at[label, column] for column in df.columns}
    return {
        column: value.item() if hasattr(value, "item") else value
        for column, value in values.items()
        if not FieldParser.is_blank(value)
    }


def _excel_row(df: Any, label: Any) -> int:
    return int(df.index.get_loc(label)) + 2


def _fk_record(sheet_name: str, group: Dict[str, Any], question: Optional[str] = None) -> Dict[str, Any]:
    return {
        "sheet": sheet_name,
        "column": group["column"],
        "value": group["value"],
        "rows": group["count"],
        "question": question,
    }


def _missing_value_question(sheet_name: str, group: Dict[str, Any], schema_field: Dict[str, Any]) -> str:
    if schema_field.get("is_id"):
        expected = f"a reference to an existing {schema_field.get('related_model') or 'related'} record; give its name"
    else:
        expected = f"of type {schema_field.get('type')}"
    return (
        f"Sheet '{sheet_name}': required field '{schema_field['name']}' is empty in {group['count']} row(s) "
        f"and has no safe default. It is {expected}. What value should fill it?"
    )


def _bad_value_question(sheet_name: str, group: Dict[str, Any], expected: str) -> str:
    return (
        f"Sheet '{sheet_name}': the value {str(group['value'])!r} in '{group['column']}' ({group['count']} row(s)) "
        f"is not a valid {expected}. What value should replace it? Leave blank to keep it as is."
    )


class PreparationPipeline:
    def __init__(
        self,
        provider: Any,
        orchestrator: Any,
        workbook: WorkbookEditor,
        approval_handler: Any,
        schema_provider: Callable[..., Dict[str, Any]],
        event_sink: Callable[[AgentEvent], None],
        header_resolver: Any,
        fk_resolver: Any,
        missing_required_resolver: Any = None,
        value_resolver: Any = None,
        max_rounds: int = 5,
        max_failure_groups: int = 50,
        timing: Optional[TimingRecorder] = None,
        work_ahead: int = DEFAULT_WORK_AHEAD,
        review_batch: int = DEFAULT_REVIEW_BATCH,
        group_split_resolver: Any = None,
    ):
        if work_ahead < 0:
            raise ValueError("work_ahead must not be negative")
        if review_batch < 1:
            raise ValueError("review_batch must be at least 1")
        if group_split_resolver is not None and value_resolver is None:
            raise ValueError("group_split_resolver needs a value_resolver")
        self.review_batch = review_batch
        self._pending: List[_PendingMapping] = []
        # By model, then by normalized name.
        self._held_records: Dict[str, Dict[str, _HeldRecord]] = {}
        self.provider = provider
        self.orchestrator = orchestrator
        self.workbook = workbook
        self.approval = approval_handler
        self.schema_provider = schema_provider
        self.emit = event_sink
        self.header_resolver = header_resolver
        self.fk_resolver = fk_resolver
        self.missing_required_resolver = missing_required_resolver
        self.value_resolver = value_resolver
        self.max_rounds = max_rounds
        self.max_failure_groups = max_failure_groups
        self.timing = timing
        self.work_ahead = work_ahead
        self._work_ahead: Optional[WorkAhead] = None
        self._queued: Dict[Tuple[str, str, str, str], "Future[Any]"] = {}
        self._needs_create: List[Dict[str, Any]] = []
        self._needs_human: List[Dict[str, Any]] = []
        self._needs_value: List[Dict[str, Any]] = []
        self._fk_picks: Dict[Tuple[str, FrozenSet[Tuple[str, str]]], Optional[str]] = {}
        # Keyed by (model, normalized value), since a dry run matches names apart from case and spacing.
        self._created: Dict[Tuple[str, str], str] = {}
        self.group_split_resolver = group_split_resolver
        self._reset_group_splits()
        self._field_parser = FieldParser()

    def _reset_group_splits(self) -> None:
        self._split_rows: Dict[_RowKey, _SplitRow] = {}  # this round's rows still to be asked about
        self._split_checked: Set[_RowKey] = set()
        self._split_drafts: Dict[_RowKey, Tuple[_SplitRow, List[Dict[str, Any]]]] = {}  # forms to open this round
        # (sheet, workbook column) -> labels of rows a form decides, so a value typed for other rows with the same
        # text is not written into them.
        self._claimed: Dict[Tuple[str, str], Set[Any]] = {}

    def _span(self, name: str) -> ContextManager[Any]:
        return self.timing.stage(name) if self.timing else nullcontext()

    def run(self) -> PipelineReport:
        self._needs_create = []
        self._needs_human = []
        self._needs_value = []
        self._fk_picks = {}
        self._created = {}
        self._pending = []
        self._reset_group_splits()
        self._held_records = {}
        self._work_ahead = WorkAhead(self.work_ahead, self.timing) if self.work_ahead > 0 else None
        try:
            return self._run()
        finally:
            if self._work_ahead is not None:
                self._work_ahead.close()
            self._work_ahead = None
            self._queued = {}

    def _run(self) -> PipelineReport:
        with self._span("headers"):
            unresolved_headers = self._reconcile_headers()
        self._resolve_failures()

        with self._span("final_build_plan"):
            final_plan = self.orchestrator.build_plan()
        ready = {s.sheet_name: s.record_count for s in final_plan.sheets if s.status == "ready" and s.record_count}
        uploaded = 0
        if ready:
            links = final_plan.fk_links_by_sheet()
            if links:
                self.emit(AgentEvent(kind="fk_links", payload={"sheets": links}))
            with self._span("approval"):
                selected = self.approval.review_upload(ready)
            with self._span("upload"):
                result = self.orchestrator.execute(final_plan, selected_sheets=selected)
            uploaded = result.total_success
            self.emit(AgentEvent(kind="upload_result", payload={"total_success": uploaded}))

        remaining_groups: List[Dict[str, Any]] = []
        failed_total = 0
        for sheet in final_plan.sheets:
            self._record_unlinked(sheet.sheet_name, sheet.parsing_failures)
            summary = summarize_failures(sheet.parsing_failures, self.max_failure_groups)
            failed_total += summary["total_failed_rows"]
            for group in summary["groups"]:
                if not (group["kind"] == "fk_not_found" and group["closest_existing"]):
                    remaining_groups.append({"sheet": sheet.sheet_name, **group})

        report = PipelineReport(
            uploaded=uploaded,
            final_clean=failed_total == 0,
            needs_create=self._needs_create,
            needs_human=self._needs_human,
            needs_value=self._needs_value,
            unresolved_headers=unresolved_headers,
            remaining_groups=remaining_groups,
            failing_rows=failed_total,
        )
        self.emit(AgentEvent(kind="report", payload=vars(report)))
        return report

    def _fields_for(self, sheet_name: str) -> List[Dict[str, Any]]:
        fields: List[Dict[str, Any]] = (self.schema_provider(model=sheet_name) or {}).get("fields", [])
        return fields

    def _reconcile_headers(self) -> List[Dict[str, Any]]:
        unresolved: List[Dict[str, Any]] = []
        for sheet_name, df in self.workbook.sheets().items():
            fields = self._fields_for(sheet_name)
            sub_fields = {f["name"]: self._fields_for(f["type"]) for f in fields if f.get("is_custom_type")}
            sub_names = {name: [sub["name"] for sub in subs] for name, subs in sub_fields.items()}
            headers, uncovered = unmatched_headers(list(df.columns), fields, sub_names)
            mismatched = mismatched_columns(df, fields, self._field_parser)
            for column, matched_field in mismatched.items():
                headers.append(column)
                uncovered.append(matched_field)
            if not headers:
                continue
            candidate_fields = [
                {"name": f["name"], "type": f.get("type"), "required": f.get("is_required", False)}
                for f in fields
                if f["name"] in uncovered
            ]
            sub_targets = sub_field_targets(list(df.columns), fields, sub_fields)
            candidate_fields += sub_targets
            samples = {h: [v for v in df[h].dropna().unique().tolist()[:5]] for h in headers}
            mappings = self.header_resolver.resolve(
                sheet_name,
                headers,
                candidate_fields,
                samples,
                run_all=self._work_ahead.run_all if self._work_ahead else None,
            )
            self.emit(
                AgentEvent(
                    kind="header_resolution",
                    payload={"sheet": sheet_name, "mappings": [vars(m) for m in mappings]},
                )
            )

            # Only an uncovered field is a legal target: a covered one is already fed by some column
            # (possibly via Id-stripping, e.g. 'Reporter' -> reporterId), so renaming onto it would
            # leave two columns writing the same field.
            # A mismatched column's own field is no target for another column: that column would still
            # be feeding it.
            rename_targets = set(uncovered) - set(mismatched.values())
            rename_targets |= {target["name"] for target in sub_targets}
            seen_targets: set = set()
            valid: List[ColumnRename] = []
            leftovers: List[str] = []
            for m in mappings:
                if m.header in mismatched and m.field in (None, mismatched[m.header]):
                    continue
                if m.field is None or m.field not in rename_targets or m.field in seen_targets:
                    leftovers.append(m.header)
                    continue
                seen_targets.add(m.field)
                valid.append(
                    ColumnRename(
                        id=_rename_id(sheet_name, m.header, m.field),
                        sheet_name=sheet_name,
                        current_name=m.header,
                        new_name=m.field,
                        rationale="",
                    )
                )

            rejected: Dict[str, str] = {}
            if valid:
                proposal = ColumnRenameProposal(
                    summary=f"Reconcile {len(valid)} header(s) in {sheet_name}", renames=valid
                )
                self.emit(
                    AgentEvent(
                        kind="rename_proposal",
                        payload={"summary": proposal.summary, "renames": [_without_rationale(r) for r in valid]},
                    )
                )
                with self._span("approval"):
                    result: ApprovalResult = self.approval.review_renames(proposal)
                for rn in valid:
                    if result.is_approved(rn.id):
                        self.workbook.rename_column(rn.sheet_name, rn.current_name, rn.new_name)
                    else:
                        leftovers.append(rn.current_name)
                        rejected[rn.current_name] = rn.new_name

            targets = [c["name"] for c in candidate_fields]
            for header in sorted(leftovers, key=headers.index):
                choices = self._free_targets(sheet_name, targets, mismatched, rejected.get(header))
                if not self._ask_header(sheet_name, header, choices, samples[header], mismatched.get(header)):
                    if header not in mismatched:
                        unresolved.append({"sheet": sheet_name, "header": header, "samples": samples[header]})
        return unresolved

    def _free_targets(
        self, sheet_name: str, targets: List[str], mismatched: Dict[str, str], rejected: Optional[str]
    ) -> List[str]:
        columns = set(self.workbook.sheets()[sheet_name].columns)
        # A mismatched column still under its own name goes on feeding its field.
        held = {field_name for column, field_name in mismatched.items() if column in columns}
        return [t for t in targets if t not in columns and t not in held and t != rejected]

    def _ask_header(
        self, sheet_name: str, header: str, choices: List[str], samples: List[Any], kept_as: Optional[str]
    ) -> bool:
        """Ask which field a column the review left unplaced goes into; False when it stays as it is."""
        if not choices:
            return False
        question = header_question(sheet_name, header, samples, kept_as)
        asked = question
        for _ in range(2):
            with self._span("approval"):
                answer = self.approval.answer(asked, choices=choices).strip()
            self.emit(
                AgentEvent(
                    kind="human_answer",
                    payload={
                        "sheet": sheet_name,
                        "column": header,
                        "question": asked,
                        "answer": answer,
                        "choices": choices,
                    },
                )
            )
            if not answer:
                break
            name = _matching_name(answer, choices)
            if name is not None:
                self.workbook.rename_column(sheet_name, header, name)
                return True
            asked = f"No field is named {answer!r}. {question}"
        return False

    def _resolve_failures(self) -> None:
        attempted_fk: set = set()
        attempted_missing: set = set()
        attempted_value: set = set()
        prev_total: Optional[int] = None
        prev_picture: frozenset = frozenset()
        for _ in range(self.max_rounds):
            with self._span("build_plan"):
                plan = self.orchestrator.build_plan()
            sheets = self.workbook.sheets()
            total = 0
            failure_keys: List[Tuple[Any, ...]] = []
            actionable: List[Tuple[str, Dict[str, Any]]] = []
            for sheet in plan.sheets:
                # Routing needs every group: asked-and-blank ones would otherwise keep their slots in a capped
                # list and hide the rest. The cap only limits the final report.
                summary = summarize_failures(sheet.parsing_failures, sys.maxsize)
                total += summary["total_failed_rows"]
                for group in summary["groups"]:
                    failure_keys.append(
                        (sheet.sheet_name, group["column"], str(group["value"]), group["kind"], group["count"])
                    )
                    if self._is_actionable(group):
                        actionable.append((sheet.sheet_name, group))
            self.emit(AgentEvent(kind="dry_run", payload={"total_failed_rows": total}))

            if total == 0:
                return
            # A fill can turn one failure into another on the same rows (a blank FK filled with a name that
            # matches nothing becomes fk_not_found), so an equal row count is a stall only when the failures
            # themselves are unchanged.
            picture = frozenset(failure_keys)
            if prev_total is not None and (total > prev_total or (total == prev_total and picture == prev_picture)):
                return
            prev_total, prev_picture = total, picture

            # A cell that fails as the top-level `count` and as `individualGroups.count` is resolved once, as the
            # total, so the top-level group goes first whatever order the failures came in.
            # Foreign keys go last: their resolver may be a second local model, and two that do not fit in GPU
            # memory together are swapped on every change of kind.
            actionable.sort(
                key=lambda item: (
                    item[1]["kind"] == "fk_not_found",
                    item[1]["kind"] == "parse" and "." in str(item[1]["column"]),
                )
            )
            progressed = False
            self._collect_split_rows(actionable, sheets)
            # Missing-required questions are asked on this thread, so foreign keys are not worked ahead until the
            # last one is answered: the two models would otherwise still take turns on the GPU.
            unasked_missing = {(s, g["column"]) for s, g in actionable if g["kind"] == "missing_required"}
            unasked_missing -= attempted_missing
            held = [item for item in actionable if unasked_missing and item[1]["kind"] == "fk_not_found"]
            self._queue_ahead([item for item in actionable if item not in held], sheets, attempted_fk, attempted_value)
            try:
                for sheet_name, group in actionable:
                    if group["kind"] == "parse":
                        with self._span("value"):
                            progressed |= self._resolve_value(sheet_name, group, sheets, attempted_value)
                    elif group["kind"] == "fk_not_found":
                        key = (sheet_name, group["column"], str(group["value"]))
                        if key in attempted_fk:
                            # An applied map removes the failure, so meeting the same key again means it was
                            # rejected or left unresolved; asking again would only repeat the question.
                            continue
                        attempted_fk.add(key)
                        with self._span("fk"):
                            progressed |= self._resolve_fk(sheet_name, group, sheets)
                    elif (sheet_name, group["column"]) not in attempted_missing:
                        # A fill that worked removes the failure, so meeting it again means the default was
                        # rejected or no value was given; asking again would only repeat the question.
                        attempted_missing.add((sheet_name, group["column"]))
                        progressed |= self._flush_mappings()
                        with self._span("missing_required"):
                            progressed |= self._resolve_missing_required(sheet_name, group, sheets)
                        unasked_missing.discard((sheet_name, group["column"]))
                        if not unasked_missing:
                            self._queue_ahead(held, sheets, attempted_fk, attempted_value)
                # Before the last mappings, so that a rejected one can be answered with a name added here.
                for model in list(self._held_records):
                    progressed |= self._review_new_records(model, sheets)
                progressed |= self._flush_mappings()
                # Last, so that they show the values corrected in this round.
                progressed |= self._open_group_forms(attempted_value)
            finally:
                self._pending = []
                self._split_rows = {}
                self._split_drafts = {}
                self._held_records = {}
                for future in self._queued.values():
                    future.cancel()
                self._queued = {}
            if not progressed:
                return

    def _queue_ahead(
        self,
        actionable: List[Tuple[str, Dict[str, Any]]],
        sheets: Dict[str, Any],
        attempted_fk: set,
        attempted_value: set,
    ) -> None:
        """Queue the FK and value questions the round will ask, in the order it asks them."""
        if self._work_ahead is None:
            return
        for sheet_name, group in actionable:
            if group["kind"] == "fk_not_found":
                tail = (sheet_name, group["column"], str(group["value"]))
                key = ("fk", *tail)
                if tail in attempted_fk or key in self._queued or _names_several_people(group):
                    continue
                job = partial(
                    self.fk_resolver.resolve, sheet_name, group["column"], group["value"], group["closest_existing"]
                )
                self._queued[key] = self._work_ahead.submit("fk", job)
            elif group["kind"] == "parse":
                target = self._value_target(sheet_name, group["column"], sheets[sheet_name])
                if isinstance(target, str):
                    continue
                rows = group["count"]
                if self.group_split_resolver is not None and target.resolver_field["in_groups"]:
                    if self._queue_splits(sheet_name, group, sheets[sheet_name], target.workbook_column):
                        # The value question depends on the verdicts, so it waits until they are in.
                        continue
                    rows = self._unclaimed_count(
                        sheet_name, group["column"], sheets[sheet_name], target.workbook_column, group
                    )
                    if rows == 0:
                        continue
                tail = (sheet_name, target.workbook_column, str(group["value"]))
                key = ("value", *tail)
                if tail in attempted_value or key in self._queued:
                    continue
                if not _matching_cells(sheets[sheet_name], target.workbook_column, group["value"]):
                    continue
                job = partial(
                    self.value_resolver.resolve,
                    sheet_name,
                    target.resolver_field,
                    group["value"],
                    rows,
                    target.in_use,
                )
                self._queued[key] = self._work_ahead.submit("value", job)

    def _queue_splits(self, sheet_name: str, group: Dict[str, Any], df: Any, workbook_column: str) -> bool:
        """Queue the split question of each row holding this value; whether any is still to be asked."""
        assert self._work_ahead is not None
        labels = self._rows_holding(df, group["column"].partition(".")[0], workbook_column, group["value"])
        row_keys = [(sheet_name, label) for label in labels if (sheet_name, label) in self._split_rows]
        for row_key in row_keys:
            key = self._split_key(row_key)
            if key not in self._queued:
                job = partial(self.group_split_resolver.resolve, sheet_name, self._split_rows[row_key].row)
                self._queued[key] = self._work_ahead.submit("group_split", job)
        return bool(row_keys)

    def _answer(self, key: Tuple[str, str, str, str], ask: Callable[[], Any]) -> Any:
        future = self._queued.pop(key, None)
        if future is None or self._work_ahead is None:
            return ask()
        return self._work_ahead.result(future)

    def _is_actionable(self, group: Dict[str, Any]) -> bool:
        if group["kind"] == "fk_not_found":
            return bool(group["closest_existing"])
        if group["kind"] == "parse":
            return self.value_resolver is not None
        return group["kind"] == "missing_required" and self.missing_required_resolver is not None

    def _resolve_fk(self, sheet_name: str, group: Dict[str, Any], sheets: Dict[str, Any]) -> bool:
        if _names_several_people(group):
            res = FkResolution("ask_human", None)
        else:
            res = self._answer(
                ("fk", sheet_name, group["column"], str(group["value"])),
                partial(
                    self.fk_resolver.resolve, sheet_name, group["column"], group["value"], group["closest_existing"]
                ),
            )
        self.emit(
            AgentEvent(
                kind="fk_resolution",
                payload={
                    "sheet": sheet_name,
                    "column": group["column"],
                    "value": group["value"],
                    "action": res.action if res else "no_output",
                    "to_value": res.to_value if res else None,
                },
            )
        )
        if res is not None and res.action == "map":
            return self._apply_fk_map(sheet_name, group, res, sheets)
        create = res is not None and res.action == "create"
        if create and self.review_batch > 1 and hasattr(self.approval, "review_new_records"):
            return self._hold_new_record(sheet_name, group, sheets)
        return self._pick_fk(sheet_name, group, sheets, create=create)

    def _hold_new_record(self, sheet_name: str, group: Dict[str, Any], sheets: Dict[str, Any]) -> bool:
        """Keep a new record for the list of its model, or settle it now when it can't be on one."""
        name = normalize_name(group["value"])
        if (self._related_model(sheet_name, group["column"]), name) in self._created:
            return True
        new_record = self._new_record(sheet_name, group)
        if (
            new_record is None
            or _fk_pick_key(group) in self._fk_picks
            or not self._fk_cells(sheet_name, group, sheets)[1]
        ):
            return self._pick_fk(sheet_name, group, sheets, create=True)
        model, data = new_record
        held = self._held_records.setdefault(model, {})
        if name not in held:
            held[name] = _HeldRecord(
                NewRecord(
                    id=f"{model}:{group['value']}",
                    model=model,
                    name=str(group["value"]),
                    columns=[],
                    rows=0,
                    team=self._team_name(model, data),
                    closest_existing=[c["name"] for c in group["closest_existing"]],
                ),
                [],
            )
        item = held[name]
        item.groups.append((sheet_name, group))
        item.record.columns.append(f"{sheet_name}.{group['column']}")
        item.record.rows += group["count"]
        return False

    def _team_name(self, model: str, data: Dict[str, Any]) -> Optional[str]:
        if TEAM_FIELD not in data:
            return None
        names = self.orchestrator.lookup_names(self.orchestrator.new_record_shape(model).team_model)
        return next((name for name, team_id in names.items() if team_id == data[TEAM_FIELD]), str(data[TEAM_FIELD]))

    def _review_new_records(self, model: str, sheets: Dict[str, Any]) -> bool:
        held = list(self._held_records.pop(model, {}).values())
        progressed = False
        for start in range(0, len(held), self.review_batch):
            progressed |= self._review_new_record_list(model, held[start : start + self.review_batch], sheets)
        return progressed

    def _review_new_record_list(self, model: str, items: List[_HeldRecord], sheets: Dict[str, Any]) -> bool:
        # The single question already offers every choice in one step.
        decisions = self._ask_new_records(model, [item.record for item in items]) if len(items) > 1 else {}
        undecided = NewRecordDecision("")
        # Added ones first, so that a name given for another item can be one of them; questions last.
        order = {"add": 0, "use": 1, "skip": 1}
        reviewed = [(item, decisions.get(item.record.id, undecided)) for item in items]
        reviewed.sort(key=lambda pair: order.get(pair[1].action, 2))

        progressed = False
        for item, decision in reviewed:
            for sheet_name, group in item.groups:
                if (model, normalize_name(group["value"])) in self._created:
                    progressed = True
                    continue
                self._record_new_record_pick(sheet_name, group, decision)
                progressed |= self._pick_fk(sheet_name, group, sheets, create=True)
        return progressed

    def _record_new_record_pick(self, sheet_name: str, group: Dict[str, Any], decision: NewRecordDecision) -> None:
        """Answer the single question in advance; without a usable decision it is still asked."""
        key = _fk_pick_key(group)
        if decision.action == "add":
            self._fk_picks[key] = _CREATE
        elif decision.action == "skip":
            self._fk_picks[key] = None
        elif decision.action == "use":
            known = self._known_names(sheet_name, group["column"], [c["name"] for c in group["closest_existing"]])
            name = _matching_name((decision.name or "").strip(), known)
            if name is not None:
                self._fk_picks[key] = name

    def _ask_new_records(self, model: str, records: List[NewRecord]) -> Dict[str, NewRecordDecision]:
        summary = f"{len(records)} new {model} records"
        self.emit(
            AgentEvent(
                kind="new_record_proposal", payload={"summary": summary, "records": [dict(vars(r)) for r in records]}
            )
        )
        with self._span("approval"):
            decisions: Dict[str, NewRecordDecision] = self.approval.review_new_records(
                NewRecordProposal(summary=summary, records=records)
            )
        self.emit(
            AgentEvent(
                kind="new_record_review",
                payload={"summary": summary, "decisions": {key: dict(vars(d)) for key, d in decisions.items()}},
            )
        )
        return decisions

    def _fk_cells(self, sheet_name: str, group: Dict[str, Any], sheets: Dict[str, Any]) -> Tuple[str, List[Any]]:
        """The workbook column a foreign-key failure came from and its cells, no cells when it can't be found."""
        column = fk_workbook_column(sheets[sheet_name], group["column"], group["value"])
        if column is None:
            return "", []
        return column, _matching_cells(sheets[sheet_name], column, group["value"])

    def _pick_fk(self, sheet_name: str, group: Dict[str, Any], sheets: Dict[str, Any], create: bool = False) -> bool:
        """Put an unresolved foreign key to the human as a pick among the candidate records."""
        skipped = self._needs_create if create else self._needs_human
        column, cells = self._fk_cells(sheet_name, group, sheets)
        if not cells:
            skipped.append(_fk_record(sheet_name, group))
            return False
        key = _fk_pick_key(group)
        if key not in self._fk_picks:
            self._fk_picks[key] = self._ask_fk_pick(sheet_name, group, create)
        pick = self._fk_picks[key]
        if pick is None:
            skipped.append(_fk_record(sheet_name, group, _pick_question(sheet_name, group)))
            return False
        if pick == _CREATE:
            return self._create_fk_record(sheet_name, group)
        self._write_cells(sheet_name, column, cells, pick)
        return True

    def _ask_fk_pick(self, sheet_name: str, group: Dict[str, Any], create: bool) -> Optional[str]:
        candidates = group["closest_existing"]
        choices = list(
            dict.fromkeys([c["name"] for c in candidates if c.get("part")] + [c["name"] for c in candidates])
        )
        question = _pick_question(sheet_name, group)
        known = self._known_names(sheet_name, group["column"], choices)
        add_new = None
        new_record = self._new_record(sheet_name, group)
        if new_record is not None:
            add_new = f"Add {str(group['value'])!r} as a new {new_record[0]}"
            choices = [add_new, *choices] if create else [*choices, add_new]
        asked = question
        for _ in range(2):
            with self._span("approval"):
                answer = self.approval.answer(asked, choices=choices).strip()
            self.emit(
                AgentEvent(
                    kind="human_answer",
                    payload={
                        "sheet": sheet_name,
                        "column": group["column"],
                        "question": asked,
                        "answer": answer,
                        "choices": choices,
                    },
                )
            )
            if not answer:
                break
            if add_new is not None and normalize_name(answer) == normalize_name(add_new):
                return _CREATE
            name = _matching_name(answer, known)
            if name is not None:
                return name
            asked = f"No record is named {answer!r}. {question}"
        return None

    def _related_model(self, sheet_name: str, column: str) -> Optional[str]:
        schema_field = field_for_failure_column(column, self._fields_for(sheet_name))
        return DataTransformer._get_related_model(schema_field) if schema_field else None

    def _known_names(self, sheet_name: str, column: str, choices: List[str]) -> List[str]:
        related_model = self._related_model(sheet_name, column)
        added = [name for (model, _), name in self._created.items() if model == related_model]
        return list(dict.fromkeys([*choices, *self.orchestrator.record_names(related_model), *added]))

    def _new_record(self, sheet_name: str, group: Dict[str, Any]) -> Optional[Tuple[str, Dict[str, Any]]]:
        """The model and data that would add the value as a new record, None when it takes more than the value."""
        if _names_several_people(group):
            return None
        model = self._related_model(sheet_name, group["column"])
        shape = self.orchestrator.new_record_shape(model) if model else None
        if model is None or shape is None:
            return None
        data = {shape.primary_field: str(group["value"])}
        if shape.team_model is not None:
            team_id = self._referring_team(model, group["value"], shape.team_model)
            if team_id is None:
                return None
            data[TEAM_FIELD] = team_id
        return model, data

    def _columns_referring_to(self, sheet_name: str, df: Any, model: str) -> List[str]:
        columns = []
        for schema_field in self._fields_for(sheet_name):
            if schema_field.get("is_id") and DataTransformer._get_related_model(schema_field) == model:
                name = schema_field["name"]
                column = workbook_column_for(df, name[:-2]) or workbook_column_for(df, name)
                if column is not None:
                    columns.append(column)
        return columns

    def _referring_team(self, model: str, value: Any, team_model: str) -> Optional[str]:
        """The one team of every row that will link to the record, None when they have none, several or an
        unknown one."""
        key = normalize_name(value)
        cells: List[Any] = []
        for sheet_name, df in self.workbook.sheets().items():
            # The order the transformer reads them in: a 'group' column wins over a 'groupId' one.
            team_column = workbook_column_for(df, TEAM_FIELD[:-2]) or workbook_column_for(df, TEAM_FIELD)
            if team_column is None:
                continue
            for column in self._columns_referring_to(sheet_name, df, model):
                rows = df[column].map(lambda cell: pd.notna(cell) and normalize_name(cell) == key).astype(bool)
                cells.extend(df.loc[rows, team_column].dropna().tolist())

        names = self.orchestrator.lookup_names(team_model)
        teams: set = set()
        for cell in set(cells):
            text = str(FieldParser.clean_input(cell))
            name = _matching_name(text, list(names))
            teams.add(names[name] if name is not None else (text if text in names.values() else None))
        return teams.pop() if len(teams) == 1 else None

    def _record_unlinked(self, sheet_name: str, failures: List[Any]) -> None:
        """A record added this run that the last dry run still misses would otherwise be in no report list."""
        if not self._created:
            return
        listed = {(g["sheet"], g["column"], str(g["value"])) for g in [*self._needs_create, *self._needs_human]}
        for group in summarize_failures(failures, sys.maxsize)["groups"]:
            if group["kind"] != "fk_not_found" or (sheet_name, group["column"], str(group["value"])) in listed:
                continue
            model = self._related_model(sheet_name, group["column"])
            if (model, normalize_name(group["value"])) in self._created:
                record = _fk_record(sheet_name, group, _pick_question(sheet_name, group))
                self._needs_create.append({**record, "error": _UNLINKED})

    def _create_fk_record(self, sheet_name: str, group: Dict[str, Any]) -> bool:
        """Add the value as a new record. The cells are left as they are: they now name it."""
        value = group["value"]
        if (self._related_model(sheet_name, group["column"]), normalize_name(value)) in self._created:
            return True
        skipped = _fk_record(sheet_name, group, _pick_question(sheet_name, group))
        new_record = self._new_record(sheet_name, group)
        if new_record is None:
            self._needs_create.append(skipped)
            return False
        model, data = new_record
        error = self.orchestrator.create_record(model, data)
        if error is not None:
            self._needs_create.append({**skipped, "error": error})
            return False
        self._created[(model, normalize_name(value))] = str(value)
        self.emit(
            AgentEvent(
                kind="record_created",
                payload={"sheet": sheet_name, "column": group["column"], "model": model, "value": value},
            )
        )
        return True

    def _apply_fk_map(self, sheet_name: str, group: Dict[str, Any], res: Any, sheets: Dict[str, Any]) -> bool:
        column, cells = self._fk_cells(sheet_name, group, sheets)
        if not cells:
            return self._pick_fk(sheet_name, group, sheets)
        mapping = ValueMapping(
            id=_mapping_id(sheet_name, column, group["value"], res.to_value),
            sheet_name=sheet_name,
            column=column,
            from_value=group["value"],
            to_value=res.to_value,
            rationale="",
            rows=group["count"],
        )

        def apply() -> bool:
            self._write_cells(sheet_name, column, cells, res.to_value)
            return True

        return self._queue_mapping(
            mapping,
            f"Map {group['value']!r} → {res.to_value!r} in {sheet_name}.{column}",
            apply,
            lambda: self._pick_fk(sheet_name, group, sheets),
        )

    def _queue_mapping(
        self, mapping: ValueMapping, summary: str, on_approved: Callable[[], bool], on_rejected: Callable[[], bool]
    ) -> bool:
        """Hold a model-proposed mapping so the mappings of one column are reviewed together. Returns whether
        flushing the held ones made progress; the mapping itself is acted on when its batch is flushed."""
        progressed = False
        if self._pending and (self._pending[0].mapping.sheet_name, self._pending[0].mapping.column) != (
            mapping.sheet_name,
            mapping.column,
        ):
            progressed = self._flush_mappings()
        self._pending.append(_PendingMapping(mapping, summary, on_approved, on_rejected))
        if len(self._pending) >= self.review_batch:
            progressed |= self._flush_mappings()
        return progressed

    def _flush_mappings(self) -> bool:
        pending, self._pending = self._pending, []
        if not pending:
            return False
        first = pending[0].mapping
        summary = (
            pending[0].summary
            if len(pending) == 1
            else f"Replace {len(pending)} values in {first.sheet_name}.{first.column}"
        )
        result = self._review_mappings(summary, [p.mapping for p in pending])
        progressed = False
        for item in pending:
            progressed |= item.on_approved() if result.is_approved(item.mapping.id) else item.on_rejected()
        return progressed

    def _review_mappings(self, summary: str, mappings: List[ValueMapping]) -> ApprovalResult:
        self.emit(
            AgentEvent(
                kind="value_mapping_proposal",
                payload={"summary": summary, "mappings": [_without_rationale(m) for m in mappings]},
            )
        )
        with self._span("approval"):
            result: ApprovalResult = self.approval.review_value_mappings(
                ValueMappingProposal(summary=summary, mappings=mappings)
            )
        return result

    def _value_schema_field(self, sheet_name: str, column: str) -> Optional[Dict[str, Any]]:
        fields = self._fields_for(sheet_name)
        parent_name, _, sub_name = column.partition(".")
        if not sub_name:
            return field_for_failure_column(column, fields)
        parent = field_for_failure_column(parent_name, fields)
        if parent is None or not parent.get("is_custom_type"):
            return None
        sub_field = next((f for f in self._fields_for(parent["type"]) if f["name"] == sub_name), None)
        return None if sub_field is None else {**sub_field, "in_groups": bool(parent.get("is_list"))}

    def _value_target(self, sheet_name: str, column: str, df: Any) -> Union[_ValueTarget, str]:
        """Where a failing value lives, or why it can't be resolved. One place for the question that is queued
        ahead and the one that is answered, so they cannot disagree."""
        schema_field = self._value_schema_field(sheet_name, column)
        if schema_field is None:
            return "no schema field matches this column"
        parent_name, _, sub_name = column.partition(".")
        workbook_column = (
            sub_field_workbook_column(df, parent_name, sub_name) if sub_name else workbook_column_for(df, column)
        )
        if workbook_column is None:
            return "no workbook column holds this value"
        resolver_field = {**schema_field, "name": column, "in_groups": bool(schema_field.get("in_groups"))}
        in_use = enum_in_use(df, workbook_column, resolver_field, self._field_parser)
        return _ValueTarget(schema_field, workbook_column, resolver_field, in_use)

    def _resolve_value(self, sheet_name: str, group: Dict[str, Any], sheets: Dict[str, Any], attempted: set) -> bool:
        column = group["column"]
        df = sheets[sheet_name]
        target = self._value_target(sheet_name, column, df)
        if isinstance(target, str):
            self._record_needs_value(sheet_name, group, target)
            return False
        schema_field, workbook_column, resolver_field = (
            target.schema_field,
            target.workbook_column,
            target.resolver_field,
        )
        if self.group_split_resolver is not None and resolver_field["in_groups"]:
            self._decide_splits(sheet_name, column, df, workbook_column, group["value"])
            unclaimed = self._unclaimed_count(sheet_name, column, df, workbook_column, group)
            if unclaimed == 0:
                return False
            group = {**group, "count": unclaimed}
        key = (sheet_name, workbook_column, str(group["value"]))
        if key in attempted:
            # An applied fix removes the failure, so meeting the key again means it was rejected, left blank,
            # or the same cell already failed under another field; asking again would only repeat the question.
            return False
        attempted.add(key)
        cells = _matching_cells(df, workbook_column, group["value"])
        if not cells:
            self._record_needs_value(sheet_name, group, "value not found in column")
            return False

        res = self._answer(
            ("value", *key),
            partial(
                self.value_resolver.resolve, sheet_name, resolver_field, group["value"], group["count"], target.in_use
            ),
        )
        self.emit(
            AgentEvent(
                kind="value_resolution",
                payload={
                    "sheet": sheet_name,
                    "column": column,
                    "field": schema_field["name"],
                    "value": group["value"],
                    "action": res.action if res else "no_output",
                    "to_value": res.to_value if res else None,
                },
            )
        )
        if res is not None and res.action == "map":
            mapping = ValueMapping(
                id=_mapping_id(sheet_name, workbook_column, group["value"], res.to_value),
                sheet_name=sheet_name,
                column=workbook_column,
                from_value=group["value"],
                to_value=res.to_value,
                rationale="",
                rows=group["count"],
            )
            summary = (
                f"Replace {group['value']!r} with {res.to_value!r} in {sheet_name}.{workbook_column} "
                f"({group['count']} row(s))"
            )

            def apply() -> bool:
                self._write_cells(sheet_name, workbook_column, cells, res.to_value)
                return True

            return self._queue_mapping(
                mapping,
                summary,
                apply,
                lambda: self._ask_for_value(sheet_name, group, resolver_field, workbook_column, cells),
            )
        return self._ask_for_value(sheet_name, group, resolver_field, workbook_column, cells)

    def _ask_for_value(
        self,
        sheet_name: str,
        group: Dict[str, Any],
        resolver_field: Dict[str, Any],
        workbook_column: str,
        cells: List[Any],
    ) -> bool:
        question = _bad_value_question(sheet_name, group, FieldParser.expected_format(resolver_field))
        with self._span("approval"):
            answer = self.approval.answer(question).strip()
        self.emit(
            AgentEvent(
                kind="human_answer",
                payload={"sheet": sheet_name, "column": group["column"], "question": question, "answer": answer},
            )
        )
        if not answer:
            self._record_needs_value(sheet_name, group, "no answer given", question)
            return False
        self._write_cells(sheet_name, workbook_column, cells, answer)
        return True

    def _write_cells(self, sheet_name: str, column: str, cells: List[Any], value: Any) -> None:
        claimed = self._claimed.get((sheet_name, column), set())
        for cell in cells:
            self.workbook.apply_value_mapping(sheet_name, column, cell, value, skip_rows=claimed)

    def _collect_split_rows(self, actionable: List[Tuple[str, Dict[str, Any]]], sheets: Dict[str, Any]) -> None:
        """Find the rows whose failing cell may describe several groups. Failures are grouped by value, so the rows
        are looked up in the workbook."""
        self._split_rows = {}
        if self.group_split_resolver is None:
            return
        failing: Dict[_RowKey, Tuple[str, Dict[str, str]]] = {}
        for sheet_name, group in actionable:
            parent, _, sub_name = str(group["column"]).partition(".")
            if group["kind"] != "parse" or not sub_name or not any(ch.isdigit() for ch in str(group["value"])):
                continue
            df = sheets[sheet_name]
            target = self._value_target(sheet_name, group["column"], df)
            if isinstance(target, str) or not target.resolver_field["in_groups"]:
                continue
            # A failing `count` is the total itself, and has its own question.
            if sub_name == self._total_field(sheet_name, parent):
                continue
            for label in self._rows_holding(df, parent, target.workbook_column, group["value"]):
                key = (sheet_name, label)
                if key in self._split_checked:
                    continue
                first_parent, columns = failing.setdefault(key, (parent, {}))
                if first_parent == parent:
                    columns[sub_name] = target.workbook_column
        for (sheet_name, label), (parent, columns) in failing.items():
            row = self._group_row(sheet_name, label, parent, list(columns), sheets[sheet_name])
            if row.total != 1:
                self._split_rows[(sheet_name, label)] = _SplitRow(parent, columns, row)

    def _rows_holding(self, df: Any, parent: str, workbook_column: str, value: Any) -> List[Any]:
        """Labels of the rows with this cell, except those whose groups are written out and so don't read it."""
        holding = df[workbook_column].isin(_matching_cells(df, workbook_column, value))
        groups_column = workbook_column_for(df, parent)
        if groups_column is not None:
            holding &= df[groups_column].isna()
        return list(df.index[holding])

    def _sub_fields(self, sheet_name: str, parent: str) -> List[Dict[str, Any]]:
        parent_field = field_for_failure_column(parent, self._fields_for(sheet_name))
        if parent_field is None:
            return []
        return [f for f in self._fields_for(parent_field["type"]) if not f.get("is_custom_type")]

    def _total_field(self, sheet_name: str, parent: str) -> Optional[str]:
        """The whole-number sub-field the model also has at the top level: there it is the total of the groups."""
        top_level = {f["name"] for f in self._fields_for(sheet_name)}
        names = [f["name"] for f in self._sub_fields(sheet_name, parent) if f["type"] in INT_TYPES]
        return next((name for name in names if name in top_level), None)

    def _group_row(self, sheet_name: str, label: Any, parent: str, failing: List[str], df: Any) -> GroupRow:
        sub_fields = self._sub_fields(sheet_name, parent)
        by_header = {DataTransformer.to_camel_case(column): value for column, value in _row_values(df, label).items()}
        # As in the transformer, one dotted column means the bare ones are not read.
        dotted = any(DataTransformer.to_camel_case(str(column)).startswith(f"{parent}.") for column in df.columns)
        prefix = f"{parent}." if dotted else ""
        total_field = self._total_field(sheet_name, parent)
        total = None
        if total_field in by_header:
            [top_level] = [f for f in self._fields_for(sheet_name) if f["name"] == total_field]
            total = self._field_parser.parse_field_input(top_level, total_field, by_header[total_field])
        return GroupRow(
            fields=sub_fields,
            cells={f["name"]: by_header[prefix + f["name"]] for f in sub_fields if prefix + f["name"] in by_header},
            failing=failing,
            total_field=total_field,
            total=total,
        )

    def _split_key(self, row_key: _RowKey) -> Tuple[str, str, str, str]:
        sheet_name, label = row_key
        return ("group_split", sheet_name, str(label), "")

    def _decide_splits(self, sheet_name: str, column: str, df: Any, workbook_column: str, value: Any) -> None:
        """Ask, once per row, whether a cell describes several groups, and claim the rows where it does."""
        parent = column.partition(".")[0]
        for label in self._rows_holding(df, parent, workbook_column, value):
            row_key = (sheet_name, label)
            split_row = self._split_rows.pop(row_key, None)
            if split_row is None:
                continue
            self._split_checked.add(row_key)
            with self._span("group_split"):
                split = self._answer(
                    self._split_key(row_key), partial(self.group_split_resolver.resolve, sheet_name, split_row.row)
                )
            self.emit(
                AgentEvent(
                    kind="group_split_resolution",
                    payload={
                        "sheet": sheet_name,
                        "row": _excel_row(df, label),
                        "cells": self._failing_cells(df, label, split_row),
                        "action": split.action if split else "no_output",
                        "groups": split.groups if split else [],
                    },
                )
            )
            if split is not None and split.action == "groups":
                self._split_drafts[row_key] = (split_row, split.groups)
                for failing_column in split_row.failing.values():
                    self._claimed.setdefault((sheet_name, failing_column), set()).add(label)

    @staticmethod
    def _failing_cells(df: Any, label: Any, split_row: _SplitRow) -> Dict[str, str]:
        return {column: str(df.at[label, column]) for column in split_row.failing.values()}

    def _unclaimed_count(
        self, sheet_name: str, column: str, df: Any, workbook_column: str, group: Dict[str, Any]
    ) -> int:
        """How many of the value's rows no form decides."""
        claimed = self._claimed.get((sheet_name, workbook_column))
        rows = self._rows_holding(df, column.partition(".")[0], workbook_column, group["value"]) if claimed else []
        if not claimed or claimed.isdisjoint(rows):
            return int(group["count"])
        return len(set(rows) - claimed)

    def _open_group_forms(self, attempted_value: set) -> bool:
        progressed = False
        for (sheet_name, label), (split_row, draft) in self._split_drafts.items():
            df = self.workbook.sheets()[sheet_name]
            row = self._group_row(sheet_name, label, split_row.parent, list(split_row.failing), df)
            if row.total == 1:
                # One animal can't be several groups, so the next round asks for its value like any other.
                for column in split_row.failing.values():
                    self._claimed[(sheet_name, column)].discard(label)
                    attempted_value.discard((sheet_name, column, str(df.at[label, column])))
                continue
            progressed |= self._open_group_form(sheet_name, label, replace(split_row, row=row), draft, df)
        return progressed

    def _open_group_form(
        self, sheet_name: str, label: Any, split_row: _SplitRow, draft: List[Dict[str, Any]], df: Any
    ) -> bool:
        excel_row = _excel_row(df, label)
        row = split_row.row
        cells = self._failing_cells(df, label, split_row)
        proposal = build_proposal(
            sheet_name, excel_row, split_row.parent, cells, _row_values(df, label), row, draft, self._field_parser
        )
        drafted = [dict(group) for group in proposal.groups]
        saved: Optional[List[Dict[str, Any]]] = None
        shown = 0
        while saved is None and shown <= _MAX_REOPENED:
            shown += 1
            with self._span("approval"):
                answer = self.approval.split_groups(proposal)
            if answer is None:
                break
            groups, errors = check_answer(row.fields, row.total_field, answer, self._field_parser)
            if errors:
                readable = isinstance(answer, list) and all(isinstance(group, dict) for group in answer)
                proposal = replace(proposal, groups=answer if readable else proposal.groups, errors=errors)
            else:
                saved = groups
        self.emit(
            AgentEvent(
                kind="group_form",
                payload={
                    "sheet": sheet_name,
                    "row": excel_row,
                    "field": split_row.parent,
                    "cells": cells,
                    "drafted_by_model": proposal.drafted_by_model,
                    "draft": drafted,
                    "outcome": "skipped" if saved is None else "saved",
                    "saved": saved,
                    "shown": shown,
                },
            )
        )
        if saved is None:
            for sub_name, workbook_column in split_row.failing.items():
                column, value = f"{split_row.parent}.{sub_name}", df.at[label, workbook_column]
                self._record_needs_value(
                    sheet_name,
                    {"column": column, "value": value, "count": 1},
                    "no answer given",
                    _group_question(sheet_name, excel_row, column, value),
                )
            return False
        groups_column = workbook_column_for(df, split_row.parent) or split_row.parent
        self.workbook.set_cell(sheet_name, label, groups_column, json.dumps(saved, ensure_ascii=False))
        return True

    def _resolve_missing_required(self, sheet_name: str, group: Dict[str, Any], sheets: Dict[str, Any]) -> bool:
        schema_field = field_for_failure_column(group["column"], self._fields_for(sheet_name))
        if schema_field is None:
            self._record_needs_value(sheet_name, group, "no schema field matches this column")
            return False
        resolver_field = {
            "name": schema_field["name"],
            "type": schema_field.get("type"),
            "required": schema_field.get("is_required", False),
            "is_id": schema_field.get("is_id", False),
        }
        res = self.missing_required_resolver.resolve(sheet_name, resolver_field, _sample_rows(sheets[sheet_name]))
        self.emit(
            AgentEvent(
                kind="missing_required_resolution",
                payload={
                    "sheet": sheet_name,
                    "column": group["column"],
                    "field": schema_field["name"],
                    "action": res.action if res else "no_output",
                    "value": res.value if res else None,
                },
            )
        )
        if schema_field.get("is_id") and (res is None or res.action == "default"):
            # A foreign key can only come from the human; a model that insists on a default (or says
            # nothing) must not stop the question from being asked.
            return self._fill_from_human(sheet_name, group, schema_field, sheets)
        if res is None:
            self._record_needs_value(sheet_name, group, "resolver produced no output")
            return False
        if res.action == "default":
            return self._fill_default(sheet_name, group, res, sheets)
        return self._fill_from_human(sheet_name, group, schema_field, sheets)

    def _fill_default(self, sheet_name: str, group: Dict[str, Any], res: Any, sheets: Dict[str, Any]) -> bool:
        column = workbook_column_for(sheets[sheet_name], group["column"]) or group["column"]
        mapping = ValueMapping(
            id=_mapping_id(sheet_name, column, None, res.value),
            sheet_name=sheet_name,
            column=column,
            from_value=None,
            to_value=res.value,
            rationale="",
            rows=group["count"],
        )
        summary = f"Fill {group['count']} empty {column!r} cell(s) in {sheet_name} with {res.value!r}"
        if not self._review_mappings(summary, [mapping]).is_approved(mapping.id):
            self._record_needs_value(sheet_name, group, "default rejected")
            return False
        self._fill_missing(sheet_name, group["column"], res.value, sheets)
        return True

    def _fill_from_human(
        self, sheet_name: str, group: Dict[str, Any], schema_field: Dict[str, Any], sheets: Dict[str, Any]
    ) -> bool:
        question = _missing_value_question(sheet_name, group, schema_field)
        with self._span("approval"):
            answer = self.approval.answer(question).strip()
        self.emit(
            AgentEvent(
                kind="human_answer",
                payload={"sheet": sheet_name, "column": group["column"], "question": question, "answer": answer},
            )
        )
        if not answer:
            self._record_needs_value(sheet_name, group, "no answer given", question)
            return False
        self._fill_missing(sheet_name, group["column"], answer, sheets)
        return True

    def _fill_missing(self, sheet_name: str, failure_column: str, value: Any, sheets: Dict[str, Any]) -> None:
        column = workbook_column_for(sheets[sheet_name], failure_column)
        if column is None:
            self.workbook.add_column(sheet_name, failure_column, value)
        else:
            self.workbook.apply_value_mapping(sheet_name, column, None, value)

    def _record_needs_value(
        self, sheet_name: str, group: Dict[str, Any], reason: str, question: Optional[str] = None
    ) -> None:
        record = {
            "sheet": sheet_name,
            "column": group["column"],
            "value": group["value"],
            "rows": group["count"],
            "reason": reason,
            "question": question,
        }
        # A group with no schema field is met again every round; one entry is enough for the report.
        if record not in self._needs_value:
            self._needs_value.append(record)
