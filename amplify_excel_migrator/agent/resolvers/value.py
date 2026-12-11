"""Value resolver: decide what to do with one cell value the parser rejects.

The model may only re-express what the cell already says, or hand the question to a human. Deterministic
validators enforce that, because a small local model will otherwise invent a plausible number or date."""

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from amplify_excel_migrator.agent.llm.base import LLMProvider, ToolSpec
from amplify_excel_migrator.agent.resolvers.base import RESOLVER_MAX_TOKENS, structured_call
from amplify_excel_migrator.schema import FieldParser

_ACTIONS = {"map", "ask_human"}
_NUMBER_TYPES = {"Int", "Integer", "Float"}
_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_SAYS_NOT_AVAILABLE = {"na", "n/a", "none", "unknown", "-"}

_SYSTEM = (
    "A value in a spreadsheet cell cannot be imported as its field's type. Your default is 'map': set "
    "to_value to the corrected value whenever the cell already says it. That covers a number with a symbol or "
    "unit mark around it (drop the decoration and keep the digits), a different spelling, case or "
    "abbreviation, and, for an enum, the allowed value whose meaning matches the cell. Answer 'ask_human' "
    "(to_value null) only when the cell does not say the value, or says it in a way that needs a person to "
    "confirm. Never produce a number or a date that the cell does not contain; answering 'ask_human' is "
    "better than a guess. Asking costs a person a manual answer, so do not ask when a clear reading exists."
)

_TOOL = ToolSpec(
    name="submit_value_resolution",
    description="Map one bad cell value to a valid one, or ask a human.",
    input_schema={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["map", "ask_human"]},
            "to_value": {"type": ["string", "null"], "description": "On 'map', the corrected value; else null."},
        },
        "required": ["action", "to_value"],
        "additionalProperties": False,
    },
)


@dataclass
class ValueResolution:
    action: str
    to_value: Optional[str]


def _as_text(value: Any) -> Optional[str]:
    """The model often sends a number as a JSON number although the tool asks for text."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return str(value)
    return value if isinstance(value, str) else None


_FILLER_WORDS = {"and", "or", "of", "na"}


def _enum_hint(allowed: List[str], cell_text: str) -> List[str]:
    """Allowed values sharing a word with the cell. The 7B model sometimes misses 'Alive' in ALIVE_AND_FREE
    and asks a person about thousands of rows, so the match is pointed out; the model still decides."""
    # An abbreviation such as 'FB' would otherwise point at FB_SHARKS_GROUP over the FACEBOOK it means.
    cell_words = {w for w in re.findall(r"\w+", cell_text.casefold()) if len(w) > 2} - _FILLER_WORDS
    return [v for v in allowed if cell_words & (set(v.casefold().split("_")) - _FILLER_WORDS)]


def _letters(text: str) -> str:
    return "".join(ch for ch in text.casefold() if ch.isalnum())


def _unclaimed_values(allowed: List[str], cell_text: str, in_use: List[Tuple[str, str, int]]) -> List[str]:
    """Allowed values a one-word cell could abbreviate (its letters appear in order) that the sheet's other labels
    do not already stand for, so 'FB' beside 'FB sharks group' and 'FB PM' points at FACEBOOK."""
    cell = _letters(cell_text)
    if len(cell_text.split()) != 1 or len(cell) < 2:
        return []
    claimed = {value for _, value, _ in in_use}

    def abbreviates(value: str) -> bool:
        remaining = iter(_letters(value))
        return all(ch in remaining for ch in cell)

    return [v for v in allowed if v not in claimed and abbreviates(v)]


def _numbers(text: str) -> set:
    return {float(n) for n in _NUMBER.findall(text)}


def _numbers_in_cell(text: str) -> set:
    found = _numbers(text)
    # "19.6.2015" is a date, whose parts are the integers between the dots
    if re.search(r"\d\.\d+\.\d", text):
        found |= {float(n) for n in re.findall(r"\d+", text)}
    return found


def _prompt(
    sheet_name: str,
    field: Dict[str, Any],
    bad_text: str,
    rows: int,
    expected: str,
    in_use: Optional[List[Tuple[str, str, int]]] = None,
) -> str:
    lines = [
        f'Sheet: "{sheet_name}"',
        f'Field: "{field["name"]}", expected {expected}',
        f"The cell value '{bad_text}' cannot be imported ({rows} row(s) have it).",
    ]
    if field.get("in_groups"):
        lines.append(
            "A dash in this cell separates groups: '25-40' means one group of 25 and one group of 40, "
            "and each part must be valid on its own."
        )
    if field.get("is_enum") and field.get("inline_enum_values"):
        shared = _enum_hint(field["inline_enum_values"], bad_text)
        if shared:
            lines.append(f"Allowed values that share a word with the cell: {', '.join(shared)}.")
        lines.append(
            "The allowed values are identifiers made of words joined by underscores. Match the cell to the one "
            "whose words contain or mean it: the cell 'Closed' fits PERMANENTLY_CLOSED."
        )
    if in_use:
        used = ", ".join(f"{cell} ({count} rows) -> {value}" for cell, value, count in in_use)
        lines.append(f"Already in this column: {used}.")
        unclaimed = _unclaimed_values(field.get("inline_enum_values") or [], bad_text, in_use)
        if unclaimed:
            lines.append(
                f"'{bad_text}' may abbreviate an allowed value no other label in this column already stands for: "
                f"{', '.join(unclaimed)}."
            )
    lines.append(
        "Map it when the cell clearly says the value: for example the cell '30°' is the number 30, the cell '>5' "
        "is the number 5, the cell '4-6°' is the range 4-6 written without the symbol, and "
        "the cell 'Cancelled' is the allowed value CANCELED. Ask a human only if no allowed value or number in the "
        "cell fits. Never produce a number or date the cell does not contain."
    )
    lines.append(
        "Call submit_value_resolution with action = map or ask_human, to_value = the corrected value " "(or null)."
    )
    return "\n".join(lines)


class ValueResolver:
    def __init__(
        self,
        provider: LLMProvider,
        field_parser: Optional[FieldParser] = None,
        max_tokens: int = RESOLVER_MAX_TOKENS,
    ):
        self._provider = provider
        self._max_tokens = max_tokens
        self._parser = field_parser or FieldParser()

    def resolve(
        self,
        sheet_name: str,
        field: Dict[str, Any],
        bad_value: Any,
        rows: int,
        in_use: Optional[List[Tuple[str, str, int]]] = None,
    ) -> Optional[ValueResolution]:
        bad_text = str(bad_value)
        # A word or unit means only a person can confirm the number it stands for, so no model answer could be used.
        if field.get("type") in _NUMBER_TYPES and any(ch.isalpha() for ch in bad_text):
            return ValueResolution("ask_human", None)
        expected = FieldParser.expected_format(field)
        in_groups = bool(field.get("in_groups"))

        def validate(args: Dict[str, Any]) -> Optional[str]:
            if args.get("action") not in _ACTIONS:
                return "action must be one of map, ask_human."
            if args["action"] == "ask_human":
                return None
            to_value = _as_text(args.get("to_value"))
            if to_value is None or not to_value.strip():
                return (
                    "On 'map', to_value must be one corrected value written as text (a range stays text like '23-26'). "
                    "If you cannot give one, answer 'ask_human'."
                )
            if to_value == bad_text:
                return "to_value is the same as the cell value. Give a corrected value, or answer 'ask_human'."
            return self._check_value(field, bad_text, to_value, expected, in_groups)

        args = structured_call(
            self._provider,
            _SYSTEM,
            _prompt(sheet_name, field, bad_text, rows, expected, in_use),
            _TOOL,
            validate=validate,
            max_tokens=self._max_tokens,
        )
        if args is None:
            return None
        action = args["action"]
        return ValueResolution(
            action=action,
            to_value=_as_text(args.get("to_value")) if action == "map" else None,
        )

    def _check_value(
        self, field: Dict[str, Any], bad_text: str, to_value: str, expected: str, in_groups: bool
    ) -> Optional[str]:
        allowed: List[str] = field.get("inline_enum_values") or []
        if field.get("is_enum") and allowed:
            parts = [p.strip() for p in to_value.split("-")] if in_groups else [to_value]
            if any(part not in allowed for part in parts):
                return f"to_value must be exactly one of: {', '.join(allowed)}. If none fits, answer 'ask_human'."
            # Mapping to NA blanks what the cell says, which only a person may decide.
            if "NA" in parts and bad_text.strip().casefold() not in _SAYS_NOT_AVAILABLE:
                return "NA would discard what the cell says. Pick the value it means, or answer 'ask_human'."
            return None

        if not self._parser.value_fits(field, to_value, in_groups=in_groups):
            return f"'{to_value}' is not a valid {expected}. Give a valid value from the cell, or answer 'ask_human'."
        if not _numbers(to_value) <= _numbers_in_cell(bad_text):
            return "to_value contains a number that is not in the cell. Never invent numbers; answer 'ask_human'."
        return None
