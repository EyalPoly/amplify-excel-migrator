"""Group split resolver: does a size cell describe one value, or several groups of animals?

The model only reports what the cell distinguishes. `draft_groups` adds the row's other values, and a person
saves or corrects the result."""

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from amplify_excel_migrator.agent.group_form import NUMBER_TYPES, GroupRow, read_value
from amplify_excel_migrator.agent.llm.base import LLMProvider, ToolSpec
from amplify_excel_migrator.agent.resolvers.base import RESOLVER_MAX_TOKENS, structured_call
from amplify_excel_migrator.agent.resolvers.value import numbers, numbers_in_cell
from amplify_excel_migrator.schema import FieldParser

ONE_VALUE = "one_value"
GROUPS = "groups"

_SYSTEM = (
    "A spreadsheet row describes one or more animals. One of its cells could not be read as a single value. "
    "Decide whether the cell gives one value ('one_value') or describes several groups of animals with "
    "different values ('groups'). For 'groups', list each group with only what that cell says about it. "
    "Never add a number that the row does not contain."
)


@dataclass
class GroupSplit:
    action: str  # "one_value" | "groups"
    groups: List[Dict[str, Any]]  # the `split` of draft_groups; [] when no draft passed the checks


def _tool(sub_fields: List[Dict[str, Any]]) -> ToolSpec:
    properties: Dict[str, Any] = {
        "animals": {
            "type": ["integer", "null"],
            "description": "How many animals are in this group; null when the cell does not say.",
        }
    }
    for field in sub_fields:
        properties[field["name"]] = {
            "type": ["string", "null"],
            "description": f"{FieldParser.expected_format(field)}; null when the cell does not say it.",
        }
    return ToolSpec(
        name="submit_groups",
        description="Say whether the cell is one value or several groups, and list the groups.",
        input_schema={
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": [ONE_VALUE, GROUPS]},
                "groups": {
                    "type": "array",
                    "description": "On 'groups', one entry per group; on 'one_value', an empty list.",
                    "items": {
                        "type": "object",
                        "properties": properties,
                        "required": list(properties),
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["action", "groups"],
            "additionalProperties": False,
        },
    )


def _prompt(sheet_name: str, row: GroupRow) -> str:
    lines = [f'Sheet: "{sheet_name}"']
    lines += [f"The '{name}' cell to read: '{row.cells[name]}'" for name in row.failing]
    context = [
        f"{name} = '{value}'"
        for name, value in row.cells.items()
        if name not in row.failing and name != row.total_field
    ]
    if context:
        lines.append(f"Other cells of the row, for context only: {', '.join(context)}.")
    lines.append(f"Number of animals in the row: {'not given' if row.total is None else row.total}.")
    lines += [
        "Rules:",
        "- Answer 'one_value' when the cell is a single measurement, even with a unit, a sign or a part name: "
        "'100+', '1.7 מטר' and '95+60 tail' are each one value.",
        "- Answer 'groups' when the cell gives different sizes for different animals. List every group.",
        "- animals is the number in that one group, never the row's total. When the cell names a single animal, such "
        "as 'a male of 65', it is 1. When the cell does not say, it is null.",
        "- '4 at 110 and 2 at 75' is two groups: animals 4, size '110', and animals 2, size '75'.",
        "- Give only what the cell to read says. Use null for everything else, also when another cell says it.",
        "- Copy sizes as written, digits only: '80-90' stays '80-90'. '100+' or 'above 100' is '100'.",
        "- '3*60' is 3 animals of size 60: animals 3, size '60'.",
        "Call submit_groups.",
    ]
    return "\n".join(lines)


def _as_text(value: Any) -> Any:
    """The model often sends a number as a JSON number although the tool asks for text."""
    return str(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else value


def _as_count(value: Any) -> Any:
    """The reverse slip: a count sent as text."""
    if isinstance(value, str):
        text = value.strip()
        return int(text) if text.isdecimal() else text or None
    return value


class GroupSplitResolver:
    def __init__(
        self,
        provider: LLMProvider,
        field_parser: Optional[FieldParser] = None,
        max_tokens: int = RESOLVER_MAX_TOKENS,
    ):
        self._provider = provider
        self._parser = field_parser or FieldParser()
        self._max_tokens = max_tokens

    def resolve(self, sheet_name: str, row: GroupRow) -> Optional[GroupSplit]:
        """None when the model gave no usable answer."""
        # Offered another size field, a small model files the widths under length.
        sub_fields = [
            field
            for field in row.fields
            if field["name"] != row.total_field and (field["type"] not in NUMBER_TYPES or field["name"] in row.failing)
        ]
        # structured_call returns None both for a draft that failed the checks and for no answer at all.
        said_groups = False

        def validate(args: Dict[str, Any]) -> Optional[str]:
            nonlocal said_groups
            action = args.get("action")
            if action == ONE_VALUE:
                return None
            if action != GROUPS:
                return f"action must be one of {ONE_VALUE}, {GROUPS}."
            said_groups = True
            return self._check_groups(row, sub_fields, args.get("groups"))

        args = structured_call(
            self._provider,
            _SYSTEM,
            _prompt(sheet_name, row),
            _tool(sub_fields),
            validate=validate,
            max_tokens=self._max_tokens,
        )
        if args is None:
            return GroupSplit(GROUPS, []) if said_groups else None
        if args["action"] == ONE_VALUE:
            return GroupSplit(ONE_VALUE, [])
        return GroupSplit(GROUPS, [_split_entry(group, row.total_field) for group in args["groups"]])

    def _check_groups(self, row: GroupRow, sub_fields: List[Dict[str, Any]], groups: Any) -> Optional[str]:
        if not isinstance(groups, list) or not all(isinstance(group, dict) for group in groups):
            return "groups must be a list with one object per group."
        if len(groups) < 2:
            return f"'{GROUPS}' needs at least two groups. List every group, or answer '{ONE_VALUE}'."
        by_name = {field["name"]: field for field in sub_fields}
        in_row = {number for cell in row.cells.values() for number in numbers_in_cell(str(cell))}
        for position, group in enumerate(groups, start=1):
            error = self._check_group(group, by_name, in_row)
            if error:
                return f"Group {position}: {error}"
        if not any(name in _split_entry(group, row.total_field) for group in groups for name in row.failing):
            return f"No group has a value for {' or '.join(row.failing)}. Give the values the cell says."
        return None

    def _check_group(self, group: Dict[str, Any], by_name: Dict[str, Dict[str, Any]], in_row: set) -> Optional[str]:
        animals = _as_count(group.get("animals"))
        if animals is not None and (isinstance(animals, bool) or not isinstance(animals, int) or animals < 1):
            return f"animals must be a whole number of at least 1, or null (got {animals})."
        for name, value in _split_entry(group, None).items():
            if name not in by_name:
                return f"unknown property '{name}'. Use animals, {', '.join(by_name)}."
            field = by_name[name]
            try:
                read_value(field, value, self._parser)
            except (ValueError, TypeError):
                return f"{name} '{value}' is not a valid {FieldParser.expected_format(field)}. Correct it, or use null."
            if field["type"] in NUMBER_TYPES and not numbers(str(value)) <= in_row:
                return f"{name} '{value}' has a number that is not in the row. Copy the numbers as written."
        return None


def _split_entry(group: Dict[str, Any], total_field: Optional[str]) -> Dict[str, Any]:
    entry = {}
    animals = _as_count(group.get("animals"))
    if total_field is not None and animals is not None:
        entry[total_field] = animals
    for name, value in group.items():
        value = _as_text(value)
        if name != "animals" and value is not None and not (isinstance(value, str) and not value.strip()):
            entry[name] = value
    return entry
