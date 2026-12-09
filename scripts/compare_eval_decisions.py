"""List the FK and value decisions that really differ between two eval_pipeline.py output files.

PYTHONPATH=$PWD .venv/bin/python scripts/compare_eval_decisions.py OLD.json NEW.json
"""

import argparse
import json
from typing import Any, Dict, List, Optional, Tuple

from amplify_excel_migrator.data.transformer import normalize_name

_KINDS = ("fk_resolution", "value_resolution")

Key = Tuple[str, str, str, str]
Decision = Tuple[str, Optional[str]]


def decisions(events: List[Dict[str, Any]]) -> Dict[Key, Decision]:
    found: Dict[Key, Decision] = {}
    for event in events:
        if event["kind"] not in _KINDS:
            continue
        payload = event["payload"]
        key = (event["kind"], payload["sheet"], payload["column"], str(payload["value"]))
        # The pipeline treats a missing answer like a request for a human.
        action = "ask_human" if payload["action"] == "no_output" else payload["action"]
        # Only a map uses to_value; the model often writes "None" or a name there for other actions.
        found[key] = (action, payload["to_value"] if action == "map" else None)
    return found


def _linked_in_code(key: Key, decision: Decision) -> bool:
    """A map the new run never asked about because the lookup itself now makes it."""
    action, to_value = decision
    return key[0] == "fk_resolution" and action == "map" and normalize_name(key[3]) == normalize_name(to_value)


def _describe(decision: Optional[Decision]) -> str:
    if decision is None:
        return "not asked"
    action, to_value = decision
    return action if to_value is None else f"{action} {to_value!r}"


def real_differences(old_events: List[Dict[str, Any]], new_events: List[Dict[str, Any]]) -> List[str]:
    old, new = decisions(old_events), decisions(new_events)
    lines = []
    for key in sorted(old.keys() | new.keys()):
        before, after = old.get(key), new.get(key)
        if before == after or (after is None and before is not None and _linked_in_code(key, before)):
            continue
        kind, sheet, column, value = key
        lines.append(f"{kind} {sheet}.{column} {value!r}: {_describe(before)} -> {_describe(after)}")
    return lines


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("old")
    parser.add_argument("new")
    args = parser.parse_args(argv)

    events = []
    for path in (args.old, args.new):
        with open(path, encoding="utf-8") as fh:
            events.append(json.load(fh)["events"])

    differences = real_differences(*events)
    for line in differences:
        print(line)
    print(f"{len(differences)} real difference(s)")


if __name__ == "__main__":
    main()
