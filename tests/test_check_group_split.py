import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import pytest  # noqa: E402

import check_group_split  # noqa: E402
from check_group_split import is_correct  # noqa: E402

from amplify_excel_migrator.agent.llm.base import AssistantTurn, ToolCall  # noqa: E402

A = {"count": 3, "width": 50.0}
B = {"count": 1, "width": 30.0}


@pytest.mark.parametrize(
    "drafted, expected, correct",
    [
        ([B, A], [A, B], True),
        ([{**A, "sex": "BOTH"}, B], [A, B], True),
        ([A], [A, B], False),
        ([{**A, "count": 2}, B], [A, B], False),
        ([A, B], [A, A], False),
        ([A], [A, A], False),
        ([A, A], [A], False),
        ([{"width": 50.0}, B], [A, B], False),
        # the draft that fits the loose expectation is also the only one that fits the strict one
        ([A, {"count": 3}], [{"count": 3}, A], True),
    ],
)
def test_is_correct(drafted, expected, correct):
    assert is_correct(drafted, expected) is correct


def test_main_counts_each_kind(tmp_path, monkeypatch, capsys):
    answers = [
        {
            "action": "groups",
            "groups": [{"width": "50"}, {"width": "30"}],
        },
        {"action": "one_value", "groups": []},
        {"action": "one_value", "groups": []},
    ]

    class Provider:
        def generate(self, system, messages, tools):
            return AssistantTurn(text="", tool_calls=[ToolCall(id="1", name="submit_groups", arguments=answers.pop(0))])

    def case(kind, width, expected):
        return {"kind": kind, "cells": {"width": width}, "failing": ["width"], "total": 4, "expected": expected}

    cases = tmp_path / "cases.json"
    cases.write_text(
        json.dumps(
            {
                "fields": [{"name": "count", "type": "Int"}, {"name": "width", "type": "Float"}],
                "cases": [
                    case("clear", "3*50, 30", [A, B]),
                    case("clear", "60, 70", [{"width": 60.0}, {"width": 70.0}]),
                    case("negative", "100+", None),
                    case("never_checked", "1, 2", [{}, {}]),
                ],
            }
        )
    )
    monkeypatch.setattr(check_group_split, "build_provider", lambda args: Provider())

    check_group_split.main(["--cases", str(cases)])

    out = capsys.readouterr().out
    assert "clear: 1 of 2 right apart from counts, 1 called groups" in out
    assert "negative: 1 of 1 right apart from counts, 0 called groups" in out
    assert "never_checked" not in out
