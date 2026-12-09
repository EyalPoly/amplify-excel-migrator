import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from compare_eval_decisions import decisions, main, real_differences  # noqa: E402


def _event(action, to_value=None, kind="fk_resolution", value="Drorr", column="reporter"):
    payload = {"sheet": "Observation", "column": column, "value": value, "action": action, "to_value": to_value}
    return {"kind": kind, "payload": payload}


def test_decisions_are_keyed_by_kind_sheet_column_and_value_and_the_last_event_wins():
    events = [
        _event("ask_human"),
        _event("map", "Dror"),
        _event("no_output", kind="value_resolution", value=5, column="count"),
        {"kind": "dry_run", "payload": {}},
    ]

    assert decisions(events) == {
        ("fk_resolution", "Observation", "reporter", "Drorr"): ("map", "Dror"),
        ("value_resolution", "Observation", "count", "5"): ("ask_human", None),
    }


@pytest.mark.parametrize(
    "old, new",
    [
        ([_event("map", "Dror")], [_event("map", "Dror")]),
        ([_event("no_output")], [_event("ask_human")]),
        ([_event("map", "Meron Segev", value="meron  segev")], []),
    ],
    ids=["identical", "no_output_is_ask_human", "linked_in_code"],
)
def test_no_real_difference(old, new):
    assert real_differences(old, new) == []


@pytest.mark.parametrize(
    "old, new",
    [
        ([_event("map", "Dror")], [_event("map", "Dror Gilat")]),
        ([_event("map", "Dror Gilat")], []),
        ([_event("ask_human", value="meron segev")], []),
        ([_event("map", "Meron Segev", kind="value_resolution", value="meron segev")], []),
        ([], [_event("create")]),
    ],
    ids=["changed_target", "only_old", "only_old_not_a_map", "only_old_value_question", "only_new"],
)
def test_each_real_difference_is_one_line(old, new):
    [line] = real_differences(old, new)
    assert "Observation" in line and "reporter" in line


def test_cli_prints_the_differences_of_two_output_files(tmp_path, capsys):
    old, new = tmp_path / "old.json", tmp_path / "new.json"
    old.write_text(json.dumps({"events": [_event("map", "Dror")]}), encoding="utf-8")
    new.write_text(json.dumps({"events": [_event("create")]}), encoding="utf-8")

    main([str(old), str(new)])

    out = capsys.readouterr().out
    assert "'Drorr'" in out and "create" in out
    assert "1 real difference(s)" in out


@pytest.mark.parametrize("old, new", [(None, "None"), ("None", "x")], ids=["null_vs_text", "text_vs_text"])
@pytest.mark.parametrize("action", ["ask_human", "create"])
def test_to_value_only_matters_for_a_map(action, old, new):
    assert real_differences([_event(action, old)], [_event(action, new)]) == []
