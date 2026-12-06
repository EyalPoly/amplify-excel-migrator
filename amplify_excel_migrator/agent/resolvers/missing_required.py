"""Missing-required resolver: decide how to fill a required field that has no data.

A blind type default (count=0) can silently corrupt data, so the model judges per field whether one
value is safe to write into every empty cell, or a human must supply it. One single-object call per
field with a prose prompt — the pattern the header resolver proved on small local models."""

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from amplify_excel_migrator.agent.llm.base import LLMProvider, ToolSpec
from amplify_excel_migrator.agent.resolvers.base import structured_call

_ACTIONS = {"default", "ask_human"}

# A default here would be an invented observation (a date, a count, a measurement), which a model cannot
# know and a quick approval would let through.
_UNDEFAULTABLE_TYPES = {"Int", "Integer", "Float", "AWSDate", "AWSDateTime", "AWSTime", "AWSTimestamp"}


def _can_default(field: Dict[str, Any]) -> bool:
    return not field.get("is_id") and field.get("type") not in _UNDEFAULTABLE_TYPES


_SYSTEM = (
    "A required field in a spreadsheet import is empty in some rows. Decide: 'default' if one value is "
    "obviously safe to write into every empty cell (set value to it); 'ask_human' if no default is safe "
    "because the right value differs per record or would be a guess about real data (set value to null). "
    "A reference to another record, a date or time, and a number such as a count or measurement can never "
    "be defaulted: any value you pick would be invented data, so answer 'ask_human'."
)

_TOOL = ToolSpec(
    name="submit_missing_required",
    description="Decide how to fill one required field that has no data.",
    input_schema={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["default", "ask_human"]},
            "value": {
                "type": ["string", "number", "boolean", "null"],
                "description": "On 'default', the value to write; else null.",
            },
            "confidence": {"type": "number"},
            "rationale": {"type": "string"},
        },
        "required": ["action", "value", "confidence", "rationale"],
        "additionalProperties": False,
    },
)


@dataclass
class MissingRequiredResolution:
    action: str
    value: Any
    confidence: float
    rationale: str


def _prompt(sheet_name: str, field: Dict[str, Any], samples: List[Dict[str, Any]]) -> str:
    lines = [
        f'Sheet: "{sheet_name}"',
        f'Required field with empty cells: "{field["name"]}" (type {field.get("type")})',
    ]
    if field.get("is_id"):
        lines.append("This field is a reference to another record, so it cannot be defaulted.")
    elif not _can_default(field):
        lines.append(
            f"This field is a {field.get('type')} value, which cannot be defaulted: any value would be invented."
        )
    if samples:
        lines.append("Example rows from the sheet:")
        for row in samples:
            lines.append("- " + "; ".join(f"{column} = {value}" for column, value in row.items()))
    lines.append(
        "Call submit_missing_required with action = default or ask_human, value = the default to write "
        "(or null), a confidence between 0 and 1, and a short rationale."
    )
    return "\n".join(lines)


class MissingRequiredResolver:
    def __init__(self, provider: LLMProvider):
        self._provider = provider

    def resolve(
        self,
        sheet_name: str,
        field: Dict[str, Any],
        samples: List[Dict[str, Any]],
    ) -> Optional[MissingRequiredResolution]:
        def validate(args: Dict[str, Any]) -> Optional[str]:
            action = args.get("action")
            if action not in _ACTIONS:
                return "action must be one of default, ask_human."
            if action == "default" and not _can_default(field):
                return f"'{field['name']}' cannot be defaulted (reference, date or number). Use ask_human."
            if action == "default" and args.get("value") in (None, ""):
                return "On 'default', value must be the value to write into the empty cells."
            return None

        args = structured_call(self._provider, _SYSTEM, _prompt(sheet_name, field, samples), _TOOL, validate=validate)
        if args is None:
            return None
        action = args["action"]
        return MissingRequiredResolution(
            action=action,
            value=args.get("value") if action == "default" else None,
            confidence=float(args.get("confidence", 0.0)),
            rationale=str(args.get("rationale", "")),
        )
