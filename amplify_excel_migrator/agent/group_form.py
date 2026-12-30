"""Drafting the groups of one row, and checking the groups a person saves. No model, workbook or UI."""

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from amplify_excel_migrator.agent.models import GroupFormError, GroupFormField, GroupSplitProposal
from amplify_excel_migrator.schema import FieldParser


@dataclass(frozen=True)
class GroupRow:
    fields: List[Dict[str, Any]]  # the custom type's sub-fields, in schema_provider shape
    cells: Dict[str, Any]  # sub-field name -> the row's raw cell, blanks left out
    failing: List[str]  # sub-fields whose cell may describe several groups
    total_field: Optional[str]  # the sub-field the model also has at the top level ("count")
    total: Optional[int]  # the row's parsed total, None when blank or unreadable


def draft_groups(
    row: GroupRow, split: List[Dict[str, Any]], parser: FieldParser
) -> Tuple[List[Dict[str, Any]], Dict[str, str]]:
    """The groups with parsed values, and the original text of the shared values that had to be left blank.

    `split` holds one dict per group with only what the failing cell distinguishes."""
    size = len(split)
    columns: Dict[str, List[Any]] = {}
    unread: Dict[str, str] = {}

    for field in row.fields:
        name = field["name"]
        if any(name in group for group in split):
            # Not shared with the other groups: a sex given for one says the row's own `Both` is not each group's.
            columns[name] = [parser.read_group_value(field, group[name]) if name in group else None for group in split]
        elif name == row.total_field:
            columns[name] = _counts(field, row, size, parser)
        elif name in row.cells and name not in row.failing:
            try:
                columns[name] = _shared_values(field, row.cells[name], size, parser)
            except ValueError:
                unread[name] = str(row.cells[name])

    groups = [{name: values[i] for name, values in columns.items() if values[i] is not None} for i in range(size)]
    return groups, unread


def build_proposal(
    sheet_name: str,
    excel_row: int,
    field_name: str,
    cells: Dict[str, str],
    context: Dict[str, Any],
    row: GroupRow,
    split: List[Dict[str, Any]],
    parser: FieldParser,
) -> GroupSplitProposal:
    """The form for one row. Without a draft (`split` empty) it opens with two groups of shared values."""
    groups, unread = draft_groups(row, split or [{}, {}], parser)
    [single_group], single_unread = draft_groups(row, [{}], parser)
    return GroupSplitProposal(
        sheet_name=sheet_name,
        row=excel_row,
        field_name=field_name,
        cells=cells,
        context=context,
        total=row.total,
        fields=[
            GroupFormField(f["name"], f["type"], f["is_required"], list(f.get("inline_enum_values") or []))
            for f in row.fields
        ],
        groups=groups,
        drafted_by_model=bool(split),
        single_group=single_group,
        unread={**single_unread, **unread},
    )


def check_answer(
    fields: List[Dict[str, Any]], total_field: Optional[str], answer: Any, parser: FieldParser
) -> Tuple[List[Dict[str, Any]], List[GroupFormError]]:
    """The groups with parsed values, or every error of the form at once."""
    if not isinstance(answer, list) or not answer:
        return [], [GroupFormError(None, None, "Add at least one group, or skip the row.")]
    groups = []
    errors = []
    for i, group in enumerate(answer):
        values, problems = parser.read_group(group, fields)
        if total_field in values and (len(parser.dash_pieces(group[total_field])) > 1 or values[total_field] < 1):
            problems.append((total_field, f"'{total_field}' must be a whole number of at least 1"))
        groups.append(values)
        errors += [GroupFormError(i, name, message) for name, message in problems]
    return ([], errors) if errors else (groups, [])


def _counts(field: Dict[str, Any], row: GroupRow, size: int, parser: FieldParser) -> List[Any]:
    """Blank unless the sheet itself says them: a total divided evenly looks right in the form and rarely is."""
    if size == 1:
        return [row.total]
    parts = parser.dash_pieces(row.cells.get(field["name"]))
    if len(parts) > 1 and len(parts) == size:
        try:
            return [parser.read_group_value(field, part) for part in parts]
        except ValueError:
            pass
    return [None] * size


def _shared_values(field: Dict[str, Any], cell: Any, size: int, parser: FieldParser) -> List[Any]:
    parts = parser.dash_pieces(cell)
    if len(parts) > 1:
        if len(parts) != size:
            raise ValueError("the dash separates another number of groups")
        return [parser.read_group_value(field, part) for part in parts]
    return [parser.read_group_value(field, cell)] * size
