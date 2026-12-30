"""Drafting the groups of one row, and checking the groups a person saves. No model, workbook or UI."""

import math
from dataclasses import dataclass
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

from amplify_excel_migrator.schema import FieldParser

INT_TYPES = {"Int", "Integer"}
NUMBER_TYPES = INT_TYPES | {"Float"}


@dataclass(frozen=True)
class GroupRow:
    fields: List[Dict[str, Any]]  # the custom type's sub-fields, in schema_provider shape
    cells: Dict[str, Any]  # sub-field name -> the row's raw cell, blanks left out
    failing: List[str]  # sub-fields whose cell may describe several groups
    total_field: Optional[str]  # the sub-field the model also has at the top level ("count")
    total: Optional[int]  # the row's parsed total, None when blank or unreadable


def read_value(field: Dict[str, Any], value: Any, parser: FieldParser) -> Any:
    """One group's value, a range as its midpoint. Raises ValueError where the parser alone would let
    "nan" through or cut 2.5 animals down to 2."""
    parsed = parser.parse_group_value(field, parser.clean_input(value), average_ranges=True)
    if isinstance(parsed, float) and not math.isfinite(parsed):
        raise ValueError(f"'{field['name']}' must be a number (value: '{value}')")
    if field["type"] in INT_TYPES and len(_dash_parts(value)) < 2 and float(value) != parsed:
        raise ValueError(f"'{field['name']}' must be a whole number (value: '{value}')")
    return parsed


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
            columns[name] = [read_value(field, group[name], parser) if name in group else None for group in split]
        elif name == row.total_field:
            columns[name] = _divide_count(field, row, size, parser)
        elif name in row.cells and name not in row.failing:
            try:
                columns[name] = _shared_values(field, row.cells[name], size, parser)
            except ValueError:
                unread[name] = str(row.cells[name])

    groups = [{name: values[i] for name, values in columns.items() if values[i] is not None} for i in range(size)]
    return groups, unread


def _dash_parts(value: Any) -> List[str]:
    return [part.strip() for part in value.split("-") if part.strip()] if isinstance(value, str) else []


def _divide_count(field: Dict[str, Any], row: GroupRow, size: int, parser: FieldParser) -> List[Any]:
    parts = _dash_parts(row.cells.get(field["name"]))
    if len(parts) > 1 and len(parts) == size:
        try:
            return [read_value(field, part, parser) for part in parts]
        except ValueError:
            pass
    if row.total is None or row.total < size:
        return [None] * size
    share, extra = divmod(row.total, size)
    return [share + 1 if i < extra else share for i in range(size)]


def _shared_values(field: Dict[str, Any], cell: Any, size: int, parser: FieldParser) -> List[Any]:
    if field["type"] in NUMBER_TYPES and isinstance(cell, date):
        raise ValueError("Excel turned a range into a date")
    parts = _dash_parts(cell)
    if len(parts) > 1:
        if len(parts) != size:
            raise ValueError("the dash separates another number of groups")
        return [read_value(field, part, parser) for part in parts]
    return [read_value(field, cell, parser)] * size
