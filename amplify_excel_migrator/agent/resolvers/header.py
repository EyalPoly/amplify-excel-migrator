"""Header resolver: map each unmatched workbook header to a schema field with its own call.

One small single-object call per header, not one batched array — small local models reliably
emit a single object but fail to produce a large batched array in one structured output. The
prompt is prose, not a JSON blob: a JSON input is echo bait — qwen 7B parrots the input keys
back as the tool arguments instead of filling the output schema."""

from dataclasses import dataclass
from functools import partial
from typing import Any, Callable, Dict, List, Optional, Sequence

from amplify_excel_migrator.agent.llm.base import LLMProvider, ToolSpec
from amplify_excel_migrator.agent.resolvers.base import RESOLVER_MAX_TOKENS, structured_call

_SYSTEM = (
    "You reconcile one spreadsheet column header to a GraphQL schema. Choose the single schema "
    "field this header should be renamed to, using the field names, types, and the sample values. "
    "If no field is a plausible match, return field=null. Never invent a field name."
)

_TOOL = ToolSpec(
    name="submit_header_mapping",
    description="Return the schema field this header should be renamed to, or null if none fits.",
    input_schema={
        "type": "object",
        "properties": {
            "field": {"type": ["string", "null"]},
        },
        "required": ["field"],
        "additionalProperties": False,
    },
)


@dataclass
class HeaderMapping:
    header: str
    field: Optional[str]


def _prompt(header: str, samples: List[Any], candidate_fields: List[Dict[str, Any]]) -> str:
    lines = [f'Column header to classify: "{header}"']
    if samples:
        lines.append("Sample values from that column: " + ", ".join(str(s) for s in samples))
    lines.append("Candidate schema fields (name : type):")
    for c in candidate_fields:
        lines.append(f"- {c['name']} : {c.get('type')}")
    lines.append(
        "Call submit_header_mapping with field = the single best-matching field name (or null if " "none fits)."
    )
    return "\n".join(lines)


class HeaderResolver:
    def __init__(self, provider: LLMProvider, max_tokens: int = RESOLVER_MAX_TOKENS):
        self._provider = provider
        self._max_tokens = max_tokens

    def resolve(
        self,
        sheet_name: str,
        unmatched_headers: List[str],
        candidate_fields: List[Dict[str, Any]],
        samples: Dict[str, List[Any]],
        run_all: Optional[Callable[[Sequence[Callable[[], HeaderMapping]]], List[HeaderMapping]]] = None,
    ) -> List[HeaderMapping]:
        field_names = {f["name"] for f in candidate_fields}

        def validate(args: Dict[str, Any]) -> Optional[str]:
            if "field" not in args:
                return "Return the result as 'field': a field name or null."
            field = args.get("field")
            if field is not None and field not in field_names:
                return "field must be exactly one of the given schema field names, or null."
            return None

        def resolve_one(header: str) -> HeaderMapping:
            user = _prompt(header, samples.get(header, []), candidate_fields)
            args = structured_call(self._provider, _SYSTEM, user, _TOOL, validate=validate, max_tokens=self._max_tokens)
            if args is None:
                return HeaderMapping(header, None)
            field = args.get("field")
            return HeaderMapping(header=header, field=field if isinstance(field, str) and field else None)

        jobs = [partial(resolve_one, header) for header in unmatched_headers]
        return run_all(jobs) if run_all else [job() for job in jobs]
