from unittest.mock import patch

import pytest

from amplify_excel_migrator.agent.models import (
    ChangeProposal,
    ColumnRename,
    ColumnRenameProposal,
    NewRecord,
    NewRecordDecision,
    NewRecordProposal,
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


def _new_records(*names, team="Sharks"):
    records = [NewRecord(f"id-{n}", "Reporter", n, ["Observation.reporter"], 2, team, ["Dan Levin"]) for n in names]
    return NewRecordProposal(f"{len(names)} new Reporter records", records)


def test_new_records_are_added_renamed_or_skipped_in_one_list(capsys):
    handler = TerminalApprovalHandler("dev")
    # 1 is added and 4 skipped; 2 gets the name of 1, and the question about 3 is left blank.
    with _typed("1", "yes", "4", "2", "") as asked:
        decisions = handler.review_new_records(_new_records("Dana Levi", "Dana Levy", "Omer", "Noa"))

    assert decisions == {
        "id-Dana Levi": NewRecordDecision("add"),
        "id-Dana Levy": NewRecordDecision("use", "Dana Levi"),
        "id-Omer": NewRecordDecision("skip"),
        "id-Noa": NewRecordDecision("skip"),
    }
    assert handler.confirmed_records == {("Reporter", "Dana Levi")}
    assert "Add 1 new Reporter record(s) to dev now?" in asked.call_args_list[1].args[0]
    out = capsys.readouterr().out
    assert "1. 'Dana Levi' (2 row(s), team 'Sharks'). Closest records: Dan Levin" in out


def test_enter_adds_no_new_record():
    handler = TerminalApprovalHandler("dev")
    with _typed("", "", "", ""):
        decisions = handler.review_new_records(_new_records("Dana", "Omer", team=None))

    assert {d.action for d in decisions.values()} == {"skip"}
    assert handler.confirmed_records == set()


def test_the_one_record_left_out_of_a_list_is_asked_about():
    with _typed("1-9", "yes", "Dan Levin") as asked:
        decisions = TerminalApprovalHandler("dev").review_new_records(_new_records(*(f"P{i}" for i in range(1, 11))))

    assert [d.action for d in decisions.values()] == ["add"] * 9 + ["use"]
    assert decisions["id-P10"].name == "Dan Levin"
    assert asked.call_count == 3


def test_new_records_can_all_be_skipped_at_once():
    with _typed("none", "all"):
        decisions = TerminalApprovalHandler("dev").review_new_records(_new_records("Dana", "Omer"))

    assert {d.action for d in decisions.values()} == {"skip"}


def test_new_records_not_confirmed_are_asked_again():
    handler = TerminalApprovalHandler("dev")
    with _typed("all", "no", "2", "yes", ""):
        decisions = handler.review_new_records(_new_records("Dana", "Omer"))

    assert [d.action for d in decisions.values()] == ["skip", "add"]
    assert handler.confirmed_records == {("Reporter", "Omer")}


def test_dry_run_confirms_no_new_record():
    handler = TerminalApprovalHandler("dev", dry_run=True)
    with _typed("all"):
        decisions = handler.review_new_records(_new_records("Dana", "Omer"))

    assert [d.action for d in decisions.values()] == ["add", "add"]
    assert handler.confirmed_records == set()
