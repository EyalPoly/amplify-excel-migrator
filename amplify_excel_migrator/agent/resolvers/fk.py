"""FK resolver: decide how to handle a foreign-key value that matches no existing entity."""

import json
import threading
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

from amplify_excel_migrator.agent.llm.base import LLMProvider, ToolSpec
from amplify_excel_migrator.agent.resolvers.base import RESOLVER_MAX_TOKENS, structured_call

_ACTIONS = {"map", "create", "ask_human"}

_SYSTEM = (
    "A foreign-key value in a spreadsheet matches no existing record. You are given the value and "
    "the closest existing records. Decide: 'map' if the value is a typo/variant of one candidate "
    "(set to_value to that candidate's exact name); 'create' if it is clearly a real new entity that "
    "does not exist yet and should be added; 'ask_human' if it is ambiguous or unusable."
)

_TOOL = ToolSpec(
    name="submit_fk_resolution",
    description="Decide how to resolve one unmatched foreign-key value.",
    input_schema={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["map", "create", "ask_human"]},
            "to_value": {"type": ["string", "null"], "description": "On 'map', the candidate name; else null."},
        },
        "required": ["action", "to_value"],
        "additionalProperties": False,
    },
)


@dataclass
class FkResolution:
    action: str
    to_value: Optional[str]


class FkResolverBase:
    def __init__(self) -> None:
        self._resolutions: Dict[Tuple[str, FrozenSet[Tuple[str, str]]], FkResolution] = {}
        self._lock = threading.Lock()
        self._in_flight: Dict[Tuple[str, FrozenSet[Tuple[str, str]]], threading.Event] = {}

    def resolve(
        self,
        sheet_name: str,
        column: str,
        bad_value: Any,
        closest_existing: List[Dict[str, Any]],
    ) -> Optional[FkResolution]:
        # sheet, column and score are left out so columns that ask the same question share one answer
        key = (
            json.dumps(bad_value, default=str),
            frozenset((c["name"], c["id"]) for c in closest_existing),
        )
        while True:
            with self._lock:
                if key in self._resolutions:
                    return self._resolutions[key]
                in_flight = self._in_flight.get(key)
                if in_flight is None:
                    in_flight = self._in_flight[key] = threading.Event()
                    break
            # A waiter re-checks the cache afterwards, so a failed answer is never remembered.
            in_flight.wait()
        try:
            resolution = self._ask(sheet_name, column, bad_value, closest_existing)
            if resolution is not None:
                with self._lock:
                    self._resolutions[key] = resolution
            return resolution
        finally:
            with self._lock:
                del self._in_flight[key]
            in_flight.set()

    def _ask(
        self, sheet_name: str, column: str, bad_value: Any, closest_existing: List[Dict[str, Any]]
    ) -> Optional[FkResolution]:
        raise NotImplementedError


class FkResolver(FkResolverBase):
    def __init__(self, provider: LLMProvider, max_tokens: int = RESOLVER_MAX_TOKENS):
        super().__init__()
        self._provider = provider
        self._max_tokens = max_tokens

    def _ask(
        self, sheet_name: str, column: str, bad_value: Any, closest_existing: List[Dict[str, Any]]
    ) -> Optional[FkResolution]:
        names = {c["name"] for c in closest_existing}
        user = json.dumps(
            {"sheet": sheet_name, "column": column, "value": bad_value, "candidates": closest_existing},
            default=str,
        )

        def validate(args: Dict[str, Any]) -> Optional[str]:
            if args.get("action") not in _ACTIONS:
                return "action must be one of map, create, ask_human."
            if args["action"] == "map" and args.get("to_value") not in names:
                return "On 'map', to_value must be exactly one of the candidate names."
            return None

        args = structured_call(self._provider, _SYSTEM, user, _TOOL, validate=validate, max_tokens=self._max_tokens)
        if args is None:
            return None
        return FkResolution(action=args["action"], to_value=args.get("to_value"))
