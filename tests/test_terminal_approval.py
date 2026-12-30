from unittest.mock import patch

import pytest

from amplify_excel_migrator.agent.models import (
    ChangeProposal,
    ColumnRename,
    ColumnRenameProposal,
    ProposedChange,
    ValueMapping,
    ValueMappingProposal,
)
from amplify_excel_migrator.cli.terminal_approval import TerminalApprovalHandler, parse_selection, printable


def _typed(*answers):
    return patch("builtins.input", side_effect=list(answers))


def _mappings(count):
    return ValueMappingProposal(
        summary=f"Replace {count} values",
        mappings=[ValueMapping(f"id{i}", "Observation", "group", f"old{i}", f"new{i}", "", i) for i in range(count)],
    )


@pytest.mark.parametrize(
    "answer, count, expected",
    [
        ("", 3, set()),
        ("none", 3, set()),
        ("no", 1, set()),
        ("ALL", 3, {1, 2, 3}),
        ("yes", 1, {1}),
        ("yes", 2, None),
        ("1, 3", 3, {1, 3}),
        ("1 3", 3, {1, 3}),
        ("2 - 3", 3, {2, 3}),
        ("1,3-5", 5, {1, 3, 4, 5}),
        ("0", 3, None),
        ("4", 3, None),
        ("3-1", 3, None),
        ("1,x", 3, None),
        ("-1", 3, None),
        (",", 3, None),
        ("²", 3, None),
    ],
)
def test_parse_selection(answer, count, expected):
    assert parse_selection(answer, count) == expected


def test_only_the_chosen_mappings_are_approved():
    with _typed("1,3"):
        result = TerminalApprovalHandler("dev").review_value_mappings(_mappings(3))

    assert result.approved_ids == ["id0", "id2"]
    assert result.rejected_ids == ["id1"]


def test_enter_approves_nothing():
    with _typed(""):
        result = TerminalApprovalHandler("dev").review_value_mappings(_mappings(2))

    assert result.approved_ids == []
    assert result.rejected_ids == ["id0", "id1"]


def test_an_unreadable_selection_is_asked_again(capsys):
    with _typed("5", "2"):
        result = TerminalApprovalHandler("dev").review_value_mappings(_mappings(2))

    assert result.approved_ids == ["id1"]
    assert "Answer 'all', 'none', or numbers" in capsys.readouterr().out


def test_renames_and_changes_show_the_old_and_new_value(capsys):
    renames = ColumnRenameProposal("Headers", [ColumnRename("r", "Observation", "By", "byUser", "")])
    changes = ChangeProposal("Cells", [ProposedChange("c", "Observation", 4, "sex", "f", "FEMALE", "")])
    with _typed("all", "all"):
        assert TerminalApprovalHandler("dev").review_renames(renames).approved_ids == ["r"]
        assert TerminalApprovalHandler("dev").review_changes(changes).approved_ids == ["c"]

    out = capsys.readouterr().out
    assert "'By' → 'byUser'" in out
    assert "row 4: 'f' → 'FEMALE'" in out


@pytest.mark.parametrize(
    "typed, expected",
    [("2", "Tigers"), ("Lions", "Lions"), ("", ""), ("3", "3"), ("0", "0")],
)
def test_a_pick_is_a_number_or_typed_text(typed, expected):
    with _typed(typed):
        assert TerminalApprovalHandler("dev").answer("Which group?", choices=["Sharks", "Tigers"]) == expected


def test_a_number_without_choices_is_the_value_itself():
    with _typed("1"):
        assert TerminalApprovalHandler("dev").answer("How many?") == "1"


def test_upload_needs_the_word_yes_for_each_sheet():
    with _typed("yes", "y", ""):
        assert TerminalApprovalHandler("dev").review_upload({"A": 1, "B": 2, "C": 3}) == {"A"}


def test_dry_run_never_asks_to_upload(capsys):
    with _typed() as asked:
        assert TerminalApprovalHandler("dev", dry_run=True).review_upload({"A": 1}) == set()

    asked.assert_not_called()
    assert "Nothing is uploaded" in capsys.readouterr().out


def test_control_and_direction_characters_are_escaped_but_hebrew_is_not():
    assert printable("a\n\x1b[2K\u202eשלום") == "a\\n\\x1b[2K\\u202eשלום"
